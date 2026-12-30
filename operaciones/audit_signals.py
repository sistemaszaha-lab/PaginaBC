from django.db.models import F
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_save
from django.dispatch import receiver

from .audit import registrar
from .models import Operacion, OperacionColumna


def estado_operacion(obj):
    return {"estado": obj.estado, "columna_id": obj.columna_id,
            "posicion": obj.posicion, "creado_por_id": obj.creado_por_id,
            "eliminado_en": obj.eliminado_en.isoformat() if obj.eliminado_en else None,
            "titulo": obj.titulo, "cliente_id": obj.cliente_id,
            "prioridad": obj.prioridad,
            "fecha_vencimiento": str(obj.fecha_vencimiento) if obj.fecha_vencimiento else None,
            "etd": str(obj.etd) if obj.etd else None,
            "eta": str(obj.eta) if obj.eta else None}


def estado_columna(obj):
    return {"codigo": obj.codigo, "orden": obj.orden, "activa": obj.activa,
            "visible_para_todos": obj.visible_para_todos,
            "creada_por_id": obj.creada_por_id}


@receiver(pre_save, sender=Operacion)
@receiver(pre_save, sender=OperacionColumna)
def capturar_anterior(sender, instance, **kwargs):
    instance._audit_anterior = None
    if instance.pk:
        anterior = sender.objects.filter(pk=instance.pk).first()
        if anterior:
            instance._audit_anterior = estado_operacion(anterior) if sender is Operacion else estado_columna(anterior)


@receiver(post_save, sender=Operacion)
@receiver(post_save, sender=OperacionColumna)
def auditar_guardado(sender, instance, created, **kwargs):
    nuevo = estado_operacion(instance) if sender is Operacion else estado_columna(instance)
    anterior = getattr(instance, "_audit_anterior", None)
    if created or anterior != nuevo:
        cambiados = {campo for campo in nuevo if (anterior or {}).get(campo) != nuevo[campo]}
        registrar("operacion" if sender is Operacion else "columna", instance.pk,
                 "crear" if created else getattr(instance, "_audit_tipo", "actualizar"),
                 {campo: anterior[campo] for campo in cambiados} if anterior else {},
                 {campo: nuevo[campo] for campo in cambiados})
    if sender is Operacion and getattr(instance, "_audit_tipo", "") not in {"mover", "desplazamiento"}:
        antes_columna = (anterior or {}).get("columna_id")
        if created or (anterior and any(anterior.get(k) != nuevo.get(k) for k in ("estado", "columna_id", "posicion", "eliminado_en"))):
            for columna_id in {pk for pk in (antes_columna, instance.columna_id) if pk}:
                OperacionColumna.objects.filter(pk=columna_id).update(
                    movimientos_version=F("movimientos_version") + 1)


@receiver(post_delete, sender=Operacion)
@receiver(post_delete, sender=OperacionColumna)
def auditar_borrado(sender, instance, **kwargs):
    registrar("operacion" if sender is Operacion else "columna", instance.pk,
             "eliminar", estado_operacion(instance) if sender is Operacion else estado_columna(instance))


@receiver(m2m_changed, sender=Operacion.asignados.through)
def auditar_asignaciones(sender, instance, action, pk_set, reverse, **kwargs):
    if reverse:
        return
    if action.startswith("pre_"):
        instance._audit_asignados_antes = list(instance.asignados.order_by("pk").values_list("pk", flat=True))
    elif action in {"post_add", "post_remove", "post_clear"}:
        antes = getattr(instance, "_audit_asignados_antes", [])
        despues = list(instance.asignados.order_by("pk").values_list("pk", flat=True))
        if antes != despues:
            registrar("operacion", instance.pk, "asignaciones",
                     {"usuarios_ids": antes}, {"usuarios_ids": despues})


@receiver(m2m_changed, sender=OperacionColumna.usuarios_visibles.through)
def auditar_visibilidad(sender, instance, action, pk_set, reverse, **kwargs):
    if reverse:
        return
    if action.startswith("pre_"):
        instance._audit_visibles_antes = list(instance.usuarios_visibles.order_by("pk").values_list("pk", flat=True))
    elif action in {"post_add", "post_remove", "post_clear"}:
        antes = getattr(instance, "_audit_visibles_antes", [])
        despues = list(instance.usuarios_visibles.order_by("pk").values_list("pk", flat=True))
        if antes != despues:
            registrar("columna", instance.pk, "visibilidad",
                     {"usuarios_ids": antes}, {"usuarios_ids": despues})
