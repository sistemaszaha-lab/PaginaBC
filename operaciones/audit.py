"""Contexto de solicitud y bitácora de Operaciones.

Las escrituras hechas por SQL directo requieren auditoría explícita en el llamador.
"""
from contextvars import ContextVar
from uuid import uuid4

from .models import OperacionAuditoria

_context = ContextVar("operaciones_audit_context", default=None)


class AuditContextMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        context = {"actor": None, "solicitud_id": str(uuid4()), "origen": "manual"}
        token = _context.set(context)
        try:
            if getattr(request, "user", None) and request.user.is_authenticated:
                context["actor"] = request.user
            response = self.get_response(request)
            response["X-Request-ID"] = context["solicitud_id"]
            return response
        finally:
            _context.reset(token)


def contexto():
    return _context.get() or {}


def registrar(entidad, entidad_id, tipo, anterior=None, nuevo=None, *, origen=None):
    ctx = contexto()
    return OperacionAuditoria.objects.create(
        actor=ctx.get("actor"), entidad=entidad, entidad_id=entidad_id,
        tipo=tipo, anterior=anterior or {}, nuevo=nuevo or {},
        origen=origen or ctx.get("origen", "automatico"),
        solicitud_id=ctx.get("solicitud_id", ""),
    )


def rechazo(request, entidad, entidad_id, tipo):
    """Los rechazos se guardan fuera de la transacción de negocio."""
    registrar(entidad, entidad_id, tipo, origen="rechazo")
