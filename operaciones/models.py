from django.conf import settings
from django.db import models, transaction
from django.db.models import Max
from django.utils import timezone
from django.core.files.storage import FileSystemStorage

from clientes.models import Cliente


operaciones_upload_storage = FileSystemStorage(
    location="uploads",
    base_url="/uploads/",
)


class OperacionColumna(models.Model):
    nombre = models.CharField(max_length=120)
    codigo = models.CharField(max_length=60, unique=True)
    orden = models.PositiveIntegerField(default=0)
    movimientos_version = models.PositiveBigIntegerField(default=0, db_default=0, editable=False)
    activa = models.BooleanField(default=True)
    visible_para_todos = models.BooleanField(default=True)
    usuarios_visibles = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="columnas_operaciones_visibles")
    creada_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="operaciones_columnas_creadas",
    )
    fecha_creacion = models.DateTimeField(auto_now_add=True)
    fecha_actualizacion = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["orden", "id"]
        verbose_name = "Columna de operaciones"
        verbose_name_plural = "Columnas de operaciones"

    def __str__(self):
        return self.nombre

    def save(self, *args, **kwargs):
        with transaction.atomic():
            return super().save(*args, **kwargs)


class _AuditoriaAppendOnlyQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValueError("La auditoría es inmutable.")

    def delete(self):
        raise ValueError("La auditoría no se elimina desde la aplicación.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValueError("La auditoría es inmutable.")


class OperacionAuditoria(models.Model):
    """Registro inmutable de cambios de Operaciones; no se expone en el admin."""

    fecha = models.DateTimeField(default=timezone.now, editable=False, db_index=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                              on_delete=models.SET_NULL, editable=False)
    entidad = models.CharField(max_length=20, editable=False)
    entidad_id = models.PositiveBigIntegerField(editable=False)
    tipo = models.CharField(max_length=40, editable=False)
    anterior = models.JSONField(default=dict, editable=False)
    nuevo = models.JSONField(default=dict, editable=False)
    origen = models.CharField(max_length=30, default="automatico", editable=False)
    solicitud_id = models.CharField(max_length=100, blank=True, editable=False)
    ip = models.GenericIPAddressField(null=True, blank=True, editable=False)
    objects = _AuditoriaAppendOnlyQuerySet.as_manager()

    class Meta:
        indexes = [models.Index(fields=["entidad", "entidad_id", "fecha"]),
                   models.Index(fields=["solicitud_id"])]
        default_permissions = ("view",)

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValueError("La auditoría es inmutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("La auditoría no se elimina desde la aplicación.")


class AuditoriaCredencial(models.Model):
    usuario = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="credencial_auditoria")
    codigo_hash = models.CharField(max_length=255, editable=False)
    version = models.PositiveIntegerField(default=1, editable=False)
    activa = models.BooleanField(default=True, editable=False)
    creada_en = models.DateTimeField(default=timezone.now, editable=False)
    renovada_en = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        default_permissions = ()
        permissions = [("manage_auditoriacredencial", "Puede administrar códigos de auditoría")]

    def __str__(self):
        return f"Credencial de auditoría: {self.usuario}"


class AuditoriaAccesoIntento(models.Model):
    class Resultado(models.TextChoices):
        EXITOSO = "exitoso", "Exitoso"
        FALLIDO = "fallido", "Fallido"
        BLOQUEADO = "bloqueado", "Bloqueado"
        DENEGADO = "denegado", "Sin permiso"

    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="intentos_auditoria")
    fecha = models.DateTimeField(default=timezone.now, db_index=True, editable=False)
    resultado = models.CharField(max_length=12, choices=Resultado.choices, editable=False)
    ip = models.GenericIPAddressField(null=True, blank=True, editable=False)

    class Meta:
        default_permissions = ()
        ordering = ("-fecha", "-pk")
        indexes = [models.Index(fields=["usuario", "resultado", "fecha"])]


class Operacion(models.Model):
    class Estado(models.TextChoices):
        PENDIENTE = "PENDIENTE", "Pendientes"
        REVALIDACIONES = "REVALIDACIONES", "Revalidaciones"
        CONSULTORIA = "CONSULTORIA", "Consultoria"
        SEGUROS = "SEGUROS", "Seguros"
        PRUEBA_VALOR = "PRUEBA_VALOR", "MANIFESTACIÓN DE VALOR"
        EN_ADUANA = "EN_ADUANA", "En aduana"
        TRANSITO_NACIONAL = "TRANSITO_NACIONAL", "Tránsito nacional"
        COORDINAR_PICKUP = "COORDINAR_PICKUP", "Pick up"
        TRANSITO_INTERNACIONAL = "TRANSITO_INTERNACIONAL", "Tránsito internacional"
        EXPEDIENTE_CG = "EXPEDIENTE_CG", "Expediente CG"
        SOLICITUD_CUENTA_GASTOS = "SOLICITUD_CUENTA_GASTOS", "Solicitud de cuenta gastos"

    class Prioridad(models.TextChoices):
        BAJA = "BAJA", "Baja"
        MEDIA = "MEDIA", "Media"
        ALTA = "ALTA", "Alta"

    titulo = models.CharField(max_length=255, blank=True, default="")
    descripcion = models.TextField(blank=True, default="")
    cliente = models.ForeignKey(Cliente, on_delete=models.PROTECT, related_name="operaciones", null=True, blank=True)
    estado = models.CharField(
        max_length=30,
        choices=Estado.choices,
        default=Estado.PENDIENTE,
    )
    columna = models.ForeignKey(
        "OperacionColumna",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="operaciones",
    )
    prioridad = models.CharField(
        max_length=20,
        choices=Prioridad.choices,
        default=Prioridad.MEDIA,
        blank=True,
    )
    asignados = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="operaciones_asignadas",
    )
    creado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="operaciones_creadas",
    )
    fecha_vencimiento = models.DateField(null=True, blank=True, verbose_name="ETD")
    etd = models.DateField(null=True, blank=True, verbose_name="ETD")
    eta = models.DateField(null=True, blank=True, verbose_name="ETA")
    posicion = models.PositiveIntegerField(default=0, db_index=True)
    fecha_creacion = models.DateTimeField(default=timezone.now)
    etiquetas = models.ManyToManyField("OperacionEtiqueta", blank=True, related_name="operaciones")
    opciones = models.ManyToManyField("OperacionOpcion", blank=True, related_name="operaciones")
    referencia_origen = models.OneToOneField(
        "solicitudes.Referencia",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="operacion_generada",
        editable=False,
    )
    eliminado_en = models.DateTimeField(null=True, blank=True, db_index=True)
    eliminado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="operaciones_operacion_eliminadas",
    )

    class Meta:
        ordering = ["posicion", "-fecha_creacion", "-id"]

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = set(update_fields)
        if self.columna_id:
            if self.estado != self.columna.codigo:
                columna = (
                    OperacionColumna.objects.filter(codigo=self.estado)
                    .only("id")
                    .first()
                )
                if columna is not None:
                    self.columna_id = columna.pk
                    if update_fields is not None:
                        update_fields.add("columna")
                else:
                    self.estado = self.columna.codigo
                    if update_fields is not None:
                        update_fields.add("estado")
        elif self.estado:
            columna = (
                OperacionColumna.objects.filter(codigo=self.estado)
                .only("id")
                .first()
            )
            if columna is not None:
                self.columna_id = columna.pk
                if update_fields is not None:
                    update_fields.add("columna")
        if update_fields is not None:
            kwargs["update_fields"] = list(update_fields)
        with transaction.atomic():
            # El mismo orden de bloqueo que usa mover_operacion evita que un alta
            # inserte una posición mientras se renumera la columna.
            if update_fields is None or {"estado", "columna", "posicion"} & update_fields:
                anterior_columna_id = (
                    type(self).objects.filter(pk=self.pk).values_list("columna_id", flat=True).first()
                    if self.pk else None
                )
                ids = sorted({pk for pk in (anterior_columna_id, self.columna_id) if pk})
                list(OperacionColumna.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
                if self._state.adding and self.posicion == 0 and self.columna_id:
                    maximo = (type(self).objects.filter(columna_id=self.columna_id,
                              eliminado_en__isnull=True).aggregate(Max("posicion"))["posicion__max"])
                    if maximo is not None:
                        self.posicion = maximo + 1
            return super().save(*args, **kwargs)

    def __str__(self):
        return self.titulo

    @property
    def esta_eliminada(self):
        return self.eliminado_en is not None
    
    def get_prioridad_color(self):
        """Retorna el color Bootstrap para la prioridad."""
        colors = {
            self.Prioridad.BAJA: "success",
            self.Prioridad.MEDIA: "warning",
            self.Prioridad.ALTA: "danger",
        }
        return colors.get(self.prioridad, "secondary")



class OperacionEtiqueta(models.Model):
    nombre = models.CharField(max_length=100, unique=True)
    color = models.CharField(
        max_length=7,
        default="#3E9FA2",
        help_text="Color en formato hexadecimal (ej: #3E9FA2)"
    )
    fecha_creacion = models.DateTimeField(default=timezone.now)
    eliminado_en = models.DateTimeField(null=True, blank=True, db_index=True)
    eliminado_por = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="operaciones_etiquetas_eliminadas")

    class Meta:
        ordering = ["nombre"]

    def __str__(self):
        return self.nombre


class OperacionOpcion(models.Model):
    nombre = models.CharField(max_length=100, unique=True)
    fecha_creacion = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["nombre"]

    def __str__(self):
        return self.nombre


class OperacionElementoAccion(models.Model):
    operacion = models.ForeignKey(
        Operacion,
        on_delete=models.CASCADE,
        related_name="elementos_accion",
    )
    texto = models.CharField(max_length=255)
    completado = models.BooleanField(default=False)
    orden = models.PositiveIntegerField(default=0)
    fecha_creacion = models.DateTimeField(auto_now_add=True)
    fecha_actualizacion = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["orden", "id"]
        verbose_name = "Elemento de accion"
        verbose_name_plural = "Elementos de accion"

    def __str__(self):
        return self.texto


class OperacionComentario(models.Model):
    operacion = models.ForeignKey(Operacion, on_delete=models.CASCADE, related_name="comentarios")
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    comentario = models.TextField()
    fecha = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["fecha", "id"]


class OperacionArchivo(models.Model):
    operacion = models.ForeignKey(Operacion, on_delete=models.CASCADE, related_name="archivos")
    archivo = models.FileField(storage=operaciones_upload_storage, upload_to="operaciones/archivos/%Y/%m/")
    subido_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    fecha = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-fecha", "-id"]

    def __str__(self):
        return self.archivo.name


class OperacionEnlace(models.Model):
    operacion = models.ForeignKey(Operacion, on_delete=models.CASCADE, related_name="enlaces")
    titulo = models.CharField(max_length=255)
    url = models.URLField(max_length=1000)
    creado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    fecha = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-fecha", "-id"]

    def __str__(self):
        return self.titulo
