import re

from django.conf import settings
from django.db import IntegrityError, models, transaction
from django.contrib.auth.models import User
from datetime import date
from clientes.models import es_integrity_error_duplicado_cliente, normalizar_texto_cliente



ESTADOS = (
    ("Pendiente", "Pendiente"),
    ("Cumplido", "Cumplido"),
    ("No cumplido", "No cumplido"),
    ("Fuera de plazo", "Fuera de plazo"),
)
#=====================
# Modelo solicitud
#=====================

class Solicitud(models.Model):

    anio = models.IntegerField()

    sg = models.CharField(max_length=20, unique=True)

    idempotency_key = models.UUIDField(
        null=True,
        blank=True,
        unique=True,
        db_index=True,
    )

    cliente = models.CharField(max_length=255)
    cliente_catalogo = models.ForeignKey(
        "clientes.Cliente", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="solicitudes", editable=False,
    )

    fecha_recepcion = models.DateField(verbose_name="Fecha de inicio")

    fecha_entrega = models.DateField(null=True, blank=True)

    tipo = models.CharField(max_length=100)

    ejecutivo = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )

    # Transporte seleccionado
    aerea = models.BooleanField(default=False)
    maritima = models.BooleanField(default=False)
    terrestre = models.BooleanField(default=False)

    # Estados
    estado_aereo = models.CharField(max_length=50, blank=True, null=True)
    estado_maritimo = models.CharField(max_length=50, blank=True, null=True)
    estado_terrestre = models.CharField(max_length=50, blank=True, null=True)

    creado = models.DateTimeField(auto_now_add=True)
    fecha_cumplido = models.DateTimeField(null=True, blank=True)
    eliminado_en = models.DateTimeField(null=True, blank=True, db_index=True)
    eliminado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="solicitudes_solicitud_eliminadas",
    )

    def save(self, *args, **kwargs):
        self.cliente = normalizar_texto_cliente(self.cliente)
        if self._state.adding and self.cliente_catalogo_id is None and self.cliente and self.cliente != "SIN CLIENTE":
            from clientes.models import Cliente
            coincidencias = list(Cliente.objects.filter(nombre=self.cliente).values_list("pk", flat=True)[:2])
            if len(coincidencias) == 1:
                self.cliente_catalogo_id = coincidencias[0]
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.sg} - {self.cliente}"

    @property
    def esta_eliminada(self):
        return self.eliminado_en is not None

    # ===============================
    # ESTADO ACTIVO
    # ===============================
    def estado_general(self):
        return (
            self.estado_aereo
            or self.estado_maritimo
            or self.estado_terrestre
        )

    # ===============================
    # DIAS RESTANTES (contador vivo)
    # ===============================
    
    @property
    def dias_restantes(self):
        if not self.fecha_entrega:
            return None

        hoy = date.today()

    #Si cualquier estado ya está finalizado → BLANCO
        if (
        self.estado_aereo in ["Cumplido", "Fuera de plazo"] or
        self    .estado_maritimo in ["Cumplido", "Fuera de plazo"] or
        self.estado_terrestre in ["Cumplido", "Fuera de plazo"]
    ):
            return None

        return (self.fecha_entrega - hoy).days

        return dias

    # ===============================
    # TIEMPO REAL DE ENTREGA
    # ===============================
    def tiempo_real(self):
        estado = self.estado_general()

        if estado in ["Cumplido", "Fuera de plazo"]:
            return (date.today() - self.fecha_recepcion).days

        return None

# ===============================
# MODELO COTIZACION
# ===============================
class Cotizacion(models.Model):

    anio = models.IntegerField(verbose_name="Año")

    consecutivo = models.CharField(
        max_length=20,
        verbose_name="Consecutivo",
        unique=True,
    )

    idempotency_key = models.UUIDField(
        null=True,
        blank=True,
        unique=True,
        db_index=True,
    )

    cliente = models.CharField(
        max_length=255,
        verbose_name="Prospecto de cliente"
    )

    fecha_solicitud = models.DateField(
        verbose_name="Fecha de solicitud"
    )

    fecha_envio = models.DateField(
        null=True,
        blank=True,
        verbose_name="Fecha de envío"
    )

    tipo = models.CharField(
        max_length=150,
        verbose_name="Tipo"
    )

    ejecutivo = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )

    tiempo_entrega = models.CharField(
        max_length=100,
        blank=True
    )

    aerea = models.CharField(max_length=100, blank=True)
    maritima = models.CharField(max_length=100, blank=True)
    terrestre = models.CharField(max_length=100, blank=True)

    creado = models.DateTimeField(auto_now_add=True)
    eliminado_en = models.DateTimeField(null=True, blank=True, db_index=True)
    eliminado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="solicitudes_cotizacion_eliminadas",
    )

    estado = models.CharField(
        max_length=50,
        choices=[
            ("Pendiente", "Pendiente"),
            ("Cumplido", "Cumplido"),
            ("Fuera de plazo", "Fuera de plazo"),
        ],
        default="Pendiente",
    )

    def __str__(self):
        return f"{self.consecutivo} - {self.cliente}"

    def save(self, *args, **kwargs):
        self.cliente = normalizar_texto_cliente(self.cliente)
        if self._state.adding:
            nombre_o_correo = self.cliente
            if nombre_o_correo:
                from django.db.models import Q
                from clientes.models import Cliente

                existente = Cliente.objects.filter(
                    Q(nombre__iexact=nombre_o_correo) | Q(correo__iexact=nombre_o_correo)
                ).first()
                if existente:
                    self.cliente = existente.nombre
                else:
                    try:
                        with transaction.atomic():
                            Cliente.objects.create(
                                nombre=nombre_o_correo,
                                correo="",
                                telefono="",
                                tipo_cliente=Cliente.TIPO_NUEVO,
                            )
                    except IntegrityError as exc:
                        if not es_integrity_error_duplicado_cliente(exc):
                            raise
                        existente = Cliente.objects.filter(
                            nombre=nombre_o_correo,
                            empresa="",
                        ).first()
                        if not existente:
                            raise
                        self.cliente = existente.nombre
        return super().save(*args, **kwargs)

    @property
    def esta_eliminada(self):
        return self.eliminado_en is not None


#===================================
# MODELO REFERENCIAS
#===================================

class Referencia(models.Model):
    MEDIOS = [
        ("aerea", "Aérea"),
        ("maritima", "Marítima"),
        ("terrestre", "Terrestre"),
    ]

    referencia = models.CharField(max_length=50, unique=True)
    consecutivo = models.IntegerField(db_index=True)
    ejecutivo = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )
    cliente = models.CharField(max_length=200, blank=True, null=True)
    servicio = models.CharField(max_length=200, blank=True, null=True)
    medio_operacion = models.CharField(
        max_length=20,
        choices=MEDIOS,
        null=True,
        blank=True,
    )
    agencia_aduanal = models.CharField(max_length=200, blank=True, null=True)
    fecha = models.DateField(blank=True, null=True)
    factura = models.CharField(max_length=100, blank=True, default="")
    eliminado_en = models.DateTimeField(null=True, blank=True, db_index=True)
    eliminado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="solicitudes_referencia_eliminadas",
    )
    solicitud_origen = models.OneToOneField(
        Solicitud,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="referencia_generada",
        editable=False,
    )
    panel_cotizacion_origen = models.OneToOneField(
        "panel_cotizaciones.PanelCotizacion",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="referencia_generada",
        editable=False,
    )

    SERVICIOS_LABELS = {
        "importacion": "Importacion",
        "exportacion": "Exportacion",
        "servicios_transporte": "Servicios y transporte",
        "servicios_consultoria": "Servicios de consultoria",
        "comercializador_importacion": "Comercializador de importacion",
        "comercializador_exportacion": "Comercializador de exportacion",
    }

    @property
    def servicio_legible(self):
        return self.SERVICIOS_LABELS.get(
            self.servicio,
            str(self.servicio).replace("_", " ").strip(),
        )

    @property
    def es_consultoria(self):
        if self.servicio:
            return self.servicio == "servicios_consultoria"
        return bool(re.fullmatch(r"BC\d{2}4(?:\d{3,})?", self.referencia or ""))

    def __str__(self):
        return self.referencia

    def save(self, *args, **kwargs):
        self.cliente = normalizar_texto_cliente(self.cliente)
        factura = (self.factura or "").strip().upper()
        self.factura = factura if not factura else (factura if factura.startswith("BC-") else f"BC-{factura}")
        return super().save(*args, **kwargs)

    @property
    def esta_eliminada(self):
        return self.eliminado_en is not None

    @property
    def utilidad(self):
        from django.db.models import Sum, Case, When, F, DecimalField
        total = self.movimientos.aggregate(total=Sum(Case(
            When(tipo=MovimientoReferencia.INGRESO, then=F("monto")),
            When(tipo=MovimientoReferencia.GASTO, then=-F("monto")),
            output_field=DecimalField(max_digits=14, decimal_places=2),
        )))['total']
        return total or 0


class FacturaReferencia(models.Model):
    referencia = models.ForeignKey(Referencia, on_delete=models.CASCADE, related_name="facturas")
    factura = models.CharField(max_length=100)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["referencia", "factura"], name="factura_unica_por_referencia")]
        ordering = ["pk"]

    def clean(self):
        from django.core.exceptions import ValidationError
        valor = (self.factura or "").strip().upper()
        if not valor or valor == "BC-":
            raise ValidationError({"factura": "La factura no puede estar vacía."})
        self.factura = valor if valor.startswith("BC-") else f"BC-{valor}"


class MovimientoReferencia(models.Model):
    INGRESO = "INGRESO"
    GASTO = "GASTO"
    TIPO_CHOICES = [(INGRESO, "Ingreso"), (GASTO, "Gasto")]
    MONEDA_CHOICES = [("MXN", "MXN — Peso mexicano"), ("USD", "USD — Dólar estadounidense")]
    referencia = models.ForeignKey(Referencia, on_delete=models.CASCADE, related_name="movimientos")
    tipo = models.CharField(max_length=10, choices=TIPO_CHOICES)
    monto = models.DecimalField(max_digits=14, decimal_places=2)
    moneda = models.CharField(max_length=3, choices=MONEDA_CHOICES, default="MXN")
    registrado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="movimientos_referencia")
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-creado_en", "-pk"]

    def clean(self):
        from django.core.exceptions import ValidationError
        es_consultoria = self.referencia.es_consultoria
        if self.monto is None or self.monto < 0 or (self.monto == 0 and not es_consultoria):
            mensaje = "Los montos deben ser mayores o iguales a cero" if es_consultoria and self.monto is not None and self.monto < 0 else "El monto debe ser mayor que cero."
            raise ValidationError({"monto": mensaje})


class ArchivoPurgaPendiente(models.Model):
    """Trabajo durable: sobrevive a una interrupción entre commit y storage.delete."""
    modelo = models.CharField(max_length=120)
    nombre = models.CharField(max_length=500)
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['modelo', 'nombre'], name='purga_archivo_unico')]


class UserProfile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="perfil")
    segundo_nombre = models.CharField(max_length=150, blank=True, default="")

    def __str__(self):
        return f"Perfil de {self.user.username}"
