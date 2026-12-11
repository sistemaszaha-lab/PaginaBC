"""Credenciales individuales y desbloqueo temporal de la consulta de auditoría."""

import ipaddress
import secrets
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password, make_password
from django.db import transaction
from django.utils import timezone

from .audit_access import SESION_AUDITORIA
from .models import AuditoriaAccesoIntento, AuditoriaCredencial


VENTANA = timedelta(minutes=15)


def _ip(request):
    try:
        return str(ipaddress.ip_address(request.META.get("REMOTE_ADDR", "")))
    except ValueError:
        return None


def registrar_intento(request, resultado):
    AuditoriaAccesoIntento.objects.create(
        usuario=request.user if request.user.is_authenticated else None,
        resultado=resultado,
        ip=_ip(request),
    )


def generar_o_renovar(usuario):
    """Devuelve el código una sola vez; el llamador nunca lo guarda en sesión."""
    codigo = secrets.token_urlsafe(24)
    with transaction.atomic():
        get_user_model().objects.select_for_update().get(pk=usuario.pk)
        credencial, creada = AuditoriaCredencial.objects.select_for_update().get_or_create(
            usuario=usuario, defaults={"codigo_hash": make_password(codigo)}
        )
        if not creada:
            credencial.codigo_hash = make_password(codigo)
            credencial.version += 1
            credencial.activa = True
            credencial.renovada_en = timezone.now()
            credencial.save(update_fields=["codigo_hash", "version", "activa", "renovada_en"])
    return codigo


def revocar(usuario):
    with transaction.atomic():
        get_user_model().objects.select_for_update().get(pk=usuario.pk)
        credencial = AuditoriaCredencial.objects.select_for_update().get(usuario=usuario)
        credencial.activa = False
        credencial.version += 1
        credencial.save(update_fields=["activa", "version"])


def verificar_codigo(request, codigo):
    """Serializa intentos por usuario para que el límite funcione entre workers."""
    ahora = timezone.now()
    with transaction.atomic():
        get_user_model().objects.select_for_update().get(pk=request.user.pk)
        credencial = AuditoriaCredencial.objects.filter(usuario=request.user, activa=True).first()
        desde = ahora - VENTANA
        if credencial and credencial.renovada_en > desde:
            desde = credencial.renovada_en
        ultimo_exito = (AuditoriaAccesoIntento.objects.filter(
            usuario=request.user, resultado=AuditoriaAccesoIntento.Resultado.EXITOSO,
            fecha__gte=desde,
        ).order_by("-fecha").values_list("fecha", flat=True).first())
        if ultimo_exito:
            desde = ultimo_exito
        fallos = list(AuditoriaAccesoIntento.objects.filter(
            usuario=request.user, resultado=AuditoriaAccesoIntento.Resultado.FALLIDO,
            fecha__gte=desde,
        ).order_by("-fecha").values_list("fecha", flat=True)[:5])
        if len(fallos) >= 5 and fallos[0] + VENTANA > ahora:
            registrar_intento(request, AuditoriaAccesoIntento.Resultado.BLOQUEADO)
            return False, "Demasiados intentos. Intenta de nuevo en 15 minutos.", 429
        valido = bool(credencial and isinstance(codigo, str) and 0 < len(codigo) <= 128
                      and check_password(codigo, credencial.codigo_hash))
        registrar_intento(request, AuditoriaAccesoIntento.Resultado.EXITOSO if valido else AuditoriaAccesoIntento.Resultado.FALLIDO)
        if not valido:
            return False, "Código inválido.", 400
        version = credencial.version
    request.session.cycle_key()
    request.session[SESION_AUDITORIA] = {
        "usuario": request.user.pk,
        "version": version,
        "vence": (ahora + VENTANA).timestamp(),
    }
    return True, "Acceso concedido.", 200
