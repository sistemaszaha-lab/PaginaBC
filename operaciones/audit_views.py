"""Consulta de solo lectura de la bitácora existente de Operaciones."""

import json
from datetime import datetime, time, timedelta
from io import BytesIO
from zoneinfo import ZoneInfo

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpResponse
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_POST
from openpyxl import Workbook

from .models import OperacionAuditoria
from .audit_access import puede_ver_auditoria, requiere_auditoria_desbloqueada
from .audit_codes import registrar_intento, verificar_codigo
from .models import AuditoriaAccesoIntento


MEXICO_CITY = ZoneInfo("America/Mexico_City")


class FiltrosAuditoria(forms.Form):
    usuario = forms.IntegerField(required=False, min_value=1, max_value=9223372036854775807)
    desde = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    hasta = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    operacion = forms.IntegerField(required=False, min_value=1, max_value=9223372036854775807)
    tipo = forms.CharField(required=False, max_length=40)
    buscar = forms.CharField(required=False, max_length=100)

    def clean(self):
        data = super().clean()
        if data.get("desde") and data.get("hasta") and data["desde"] > data["hasta"]:
            self.add_error("hasta", "La fecha final debe ser igual o posterior a la inicial.")
        return data


def _eventos_filtrados(form):
    eventos = OperacionAuditoria.objects.select_related("actor").order_by("-fecha", "-pk")
    data = form.cleaned_data
    if data.get("usuario"):
        eventos = eventos.filter(actor_id=data["usuario"])
    if data.get("desde"):
        inicio = timezone.make_aware(datetime.combine(data["desde"], time.min), MEXICO_CITY)
        eventos = eventos.filter(fecha__gte=inicio)
    if data.get("hasta"):
        fin = timezone.make_aware(datetime.combine(data["hasta"] + timedelta(days=1), time.min), MEXICO_CITY)
        eventos = eventos.filter(fecha__lt=fin)
    if data.get("operacion"):
        eventos = eventos.filter(entidad="operacion", entidad_id=data["operacion"])
    if data.get("tipo"):
        eventos = eventos.filter(tipo=data["tipo"])
    if data.get("buscar"):
        termino = data["buscar"]
        condicion = (Q(actor__username__icontains=termino) |
                     Q(actor__first_name__icontains=termino) |
                     Q(actor__last_name__icontains=termino) |
                     Q(tipo__icontains=termino) |
                     Q(entidad__icontains=termino) |
                     Q(solicitud_id__icontains=termino))
        if termino.isdecimal() and len(termino) <= 19 and int(termino) <= 9223372036854775807:
            condicion |= Q(entidad_id=int(termino))
        eventos = eventos.filter(condicion)
    return eventos


def _resultado(evento):
    return "Rechazado" if evento.origen == "rechazo" else "Registrado"


def _texto_excel(valor):
    """Impide que un valor controlado por usuarios se interprete como fórmula."""
    texto = str(valor or "")
    return "'" + texto if texto.lstrip().startswith(("=", "+", "-", "@")) else texto


@login_required
@never_cache
@requiere_auditoria_desbloqueada
@require_GET
def lista_auditoria(request):
    form = FiltrosAuditoria(request.GET)
    eventos = _eventos_filtrados(form) if form.is_valid() else OperacionAuditoria.objects.none()
    pagina = Paginator(eventos, 30).get_page(request.GET.get("pagina"))
    for evento in pagina.object_list:
        evento.resultado_consulta = _resultado(evento)
    parametros = request.GET.copy()
    parametros.pop("pagina", None)
    usuarios = (OperacionAuditoria.objects.exclude(actor__isnull=True)
                .values("actor_id", "actor__username").distinct().order_by("actor__username"))
    tipos = OperacionAuditoria.objects.order_by("tipo").values_list("tipo", flat=True).distinct()
    return render(request, "operaciones/auditoria_lista.html", {
        "form": form, "pagina": pagina, "usuarios": usuarios, "tipos": tipos,
        "parametros": parametros.urlencode(),
    })


@login_required
@never_cache
@requiere_auditoria_desbloqueada
@require_GET
def detalle_auditoria(request, pk):
    evento = get_object_or_404(OperacionAuditoria.objects.select_related("actor"), pk=pk)
    return render(request, "operaciones/auditoria_detalle.html", {
        "evento": evento,
        "resultado": _resultado(evento),
        "anterior_json": json.dumps(evento.anterior, ensure_ascii=False, indent=2, sort_keys=True),
        "nuevo_json": json.dumps(evento.nuevo, ensure_ascii=False, indent=2, sort_keys=True),
    })


@login_required
@never_cache
@requiere_auditoria_desbloqueada
@require_GET
def exportar_auditoria(request):
    form = FiltrosAuditoria(request.GET)
    if not form.is_valid():
        return HttpResponse("Filtros inválidos.", status=400, content_type="text/plain; charset=utf-8")
    libro = Workbook(write_only=True)
    hoja = libro.create_sheet("Bitácora")
    hoja.append(["Fecha y hora (Ciudad de México)", "Usuario", "Acción", "Entidad", "ID afectado",
                 "Anterior", "Nuevo", "Origen", "Resultado", "ID de solicitud"])
    for evento in _eventos_filtrados(form).iterator(chunk_size=500):
        hoja.append([
            timezone.localtime(evento.fecha, MEXICO_CITY).replace(tzinfo=None),
            _texto_excel(evento.actor.username if evento.actor else "Sistema / usuario eliminado"),
            _texto_excel(evento.tipo), evento.entidad, evento.entidad_id,
            _texto_excel(json.dumps(evento.anterior, ensure_ascii=False, sort_keys=True)),
            _texto_excel(json.dumps(evento.nuevo, ensure_ascii=False, sort_keys=True)),
            _texto_excel(evento.origen), _resultado(evento), _texto_excel(evento.solicitud_id),
        ])
    contenido = BytesIO()
    libro.save(contenido)
    respuesta = HttpResponse(
        contenido.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    respuesta["Content-Disposition"] = 'attachment; filename="bitacora_operaciones.xlsx"'
    return respuesta


@login_required
@never_cache
@sensitive_post_parameters("codigo")
@csrf_protect
@require_POST
def verificar_acceso_auditoria(request):
    if not puede_ver_auditoria(request.user):
        registrar_intento(request, AuditoriaAccesoIntento.Resultado.DENEGADO)
        return JsonResponse({"ok": False, "error": "Acceso no autorizado."}, status=403)
    correcto, mensaje, estado = verificar_codigo(request, request.POST.get("codigo", ""))
    if not correcto:
        return JsonResponse({"ok": False, "error": mensaje}, status=estado)
    return JsonResponse({"ok": True, "url": reverse("operaciones:auditoria_lista")})
