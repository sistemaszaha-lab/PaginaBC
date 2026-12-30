import json
import logging
import hashlib
from datetime import date

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core import signing
from django.db.models import Count, F, Prefetch, Q, Window
from django.db import IntegrityError, connection, transaction
from django.db.models.functions import RowNumber
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.text import slugify
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from solicitudes.permissions import es_ejecutivo, es_solo_lectura, puede_ver_todo

# pyrefly: ignore [missing-import]
from .forms import (
    OperacionArchivosForm,
    OperacionArchivoUploadForm,
    OperacionComentarioForm,
    OperacionColumnaCreateForm,
    OperacionColumnaUpdateForm,
    OperacionEditarForm,
    OperacionElementoAccionCreateForm,
    OperacionElementoAccionUpdateForm,
    OperacionEnlaceCreateForm,
    OperacionEnlaceForm,
    OperacionEtiquetaAssignForm,
    OperacionEtiquetaCreateForm,
    OperacionForm,
    OperacionInlineCreateForm,
    OperacionOpcionCreateForm,
    OperacionOpcionesSectionForm,
    OperacionQuickEditForm,
)
from .models import (
    Operacion,
    OperacionArchivo,
    OperacionColumna,
    OperacionComentario,
    OperacionElementoAccion,
    OperacionEnlace,
    OperacionEtiqueta,
    OperacionOpcion,
)
from .audit import rechazo
from solicitudes.models import Referencia
from solicitudes_app.trash import enviar_a_papelera
from .services import (
    copiar_operacion_a_columna,
    obtener_initial_operacion_desde_referencia,
)
from cuenta_gastos.services import (
    CuentaGastosTransferError,
    CuentaGastosFleteTransferError,
    crear_copia_anticipo_desde_operacion,
    crear_copia_flete_desde_operacion,
    crear_cuenta_gastos_desde_operacion_si_corresponde,
    operacion_elegible_para_anticipo,
)

User = get_user_model()
logger = logging.getLogger(__name__)


COLUMNAS_INICIALES = (
    (Operacion.Estado.PENDIENTE, "Pendientes"),
    (Operacion.Estado.REVALIDACIONES, "Revalidaciones"),
    (Operacion.Estado.CONSULTORIA, "Consultoria"),
    (Operacion.Estado.SEGUROS, "Seguros"),
    (Operacion.Estado.PRUEBA_VALOR, "MANIFESTACIÓN DE VALOR"),
    (Operacion.Estado.EN_ADUANA, "En aduana"),
    (Operacion.Estado.TRANSITO_NACIONAL, "Tránsito nacional"),
    (Operacion.Estado.COORDINAR_PICKUP, "Pick up"),
    (Operacion.Estado.TRANSITO_INTERNACIONAL, "Tránsito internacional"),
    (Operacion.Estado.EXPEDIENTE_CG, "Expediente CG"),
    (Operacion.Estado.SOLICITUD_CUENTA_GASTOS, "Solicitud de cuenta gastos"),
)
OPERACION_ORDERING = ("posicion", "-fecha_creacion", "-id")
SPECIAL_COLUMN_DATE_ORDERING = {
    Operacion.Estado.COORDINAR_PICKUP: "fecha_vencimiento",
    Operacion.Estado.TRANSITO_INTERNACIONAL: "eta",
}


def _columnas_activas_queryset():
    return OperacionColumna.objects.filter(activa=True).order_by("orden", "id")

def _es_admin_operaciones(user):
    return bool(user and user.is_authenticated and (user.is_superuser or user.is_staff or user.groups.filter(name__iexact="admin").exists()))


def _puede_ordenar_columnas_globalmente(user):
    return bool(user and user.is_authenticated and not es_solo_lectura(user)
                and user.has_perm("operaciones.change_operacioncolumna"))


def _version_columnas(columnas):
    datos = ",".join(f"{columna.pk}:{columna.orden}" for columna in columnas)
    return hashlib.sha256(datos.encode()).hexdigest()


def _bloquear_catalogo_columnas():
    # Bloquea también nuevas filas mientras se valida el orden global.
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("LOCK TABLE operaciones_operacioncolumna IN SHARE ROW EXCLUSIVE MODE")

def _puede_ver_columna(user, columna):
    # La administración de una columna no concede acceso a su contenido.
    return columna.visible_para_todos or columna.usuarios_visibles.filter(pk=user.pk).exists() or (
        columna.creada_por_id is not None and columna.creada_por_id == getattr(user, "pk", None)
    )


def _puede_administrar_columna(user, columna=None):
    if not user or not user.is_authenticated or es_solo_lectura(user):
        return False
    return columna is None or _es_admin_operaciones(user) or columna.creada_por_id == user.pk


def _columnas_activas():
    return list(_columnas_activas_queryset())


def _primer_columna_activa():
    return _columnas_activas_queryset().first()


def _columnas_estado_choices():
    return [(columna.codigo, columna.nombre) for columna in _columnas_activas()]


def _buscar_columna_activa_por_codigo(codigo: str):
    return _columnas_activas_queryset().filter(codigo=codigo).first()


def _buscar_columna_destino(request):
    columna_id = (request.POST.get("columna_id") or "").strip()
    if columna_id.isdigit():
        return _columnas_activas_queryset().filter(pk=int(columna_id)).first()
    estado = (request.POST.get("estado") or "").strip()
    if estado:
        return _buscar_columna_activa_por_codigo(estado)
    return None


def _estado_label(estado):
    columna = _buscar_columna_activa_por_codigo(estado)
    if columna is not None:
        return columna.nombre
    return dict(COLUMNAS_INICIALES).get(estado, estado)


def _estados_disponibles():
    return [codigo for codigo, _nombre in _columnas_estado_choices()]


def _generar_codigo_columna(nombre: str) -> str:
    base = slugify(nombre).replace("-", "_").upper()
    if not base:
        base = "COLUMNA"
    if base[0].isdigit():
        base = f"COLUMNA_{base}"
    candidato = base
    indice = 2
    while OperacionColumna.objects.filter(codigo=candidato).exists():
        candidato = f"{base}_{indice}"
        indice += 1
    return candidato


def _siguiente_orden_columna() -> int:
    ultima = OperacionColumna.objects.order_by("-orden", "-id").first()
    return (ultima.orden + 1) if ultima is not None else 1


def _column_context(*, columna: OperacionColumna, items, count: int, loaded: int):
    return {
        "id": columna.pk,
        "columna_id": columna.pk,
        "codigo": columna.codigo,
        "estado": columna.codigo,
        "nombre": columna.nombre,
        "titulo": columna.nombre,
        "estado_texto": columna.nombre,
        "items": items,
        "count": count,
        "loaded": loaded,
        "movimientos_version": columna.movimientos_version,
        "has_more": False,
        "remaining": 0,
        "load_url": "",
        "visible_para_todos": columna.visible_para_todos,
        "usuarios_visibles_ids": list(columna.usuarios_visibles.values_list("id", flat=True)),
    }


def _ordenar_items_columna(codigo, items):
    date_field = SPECIAL_COLUMN_DATE_ORDERING.get(codigo)
    if date_field is None:
        return items
    return sorted(
        items,
        key=lambda operacion: (
            getattr(operacion, date_field) is None,
            getattr(operacion, date_field) or date.max,
            operacion.id,
        ),
    )


def _nombre_corto_usuario(usuario):
    return (usuario.first_name or "").strip()


def _iniciales_usuario(usuario):
    nombre = _nombre_corto_usuario(usuario)
    if not nombre:
        return ""
    partes = [parte for parte in nombre.split() if parte]
    if len(partes) >= 2:
        return f"{partes[0][0]}{partes[1][0]}".upper()
    return nombre[:2].upper()


def _es_ajax(request):
    return (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in (request.headers.get("Accept") or "")
    )


def _operacion_queryset():
    return (
        Operacion.objects.filter(eliminado_en__isnull=True)
        .select_related("cliente", "creado_por", "columna", "referencia_origen")
        .prefetch_related(
            Prefetch("asignados", queryset=User.objects.order_by("pk")),
            "etiquetas",
            Prefetch(
                "elementos_accion",
                queryset=OperacionElementoAccion.objects.order_by("orden", "id"),
            ),
        )
        .annotate(
            comentarios_count=Count("comentarios", distinct=True),
            archivos_count=Count("archivos", distinct=True),
            enlaces_count=Count("enlaces", distinct=True),
        )
        .order_by("-fecha_creacion", "-id")
    )


def _board_queryset(usuario=None):
    codigos_activos = [codigo for codigo, _nombre in _columnas_estado_choices()]
    queryset = _operacion_queryset().filter(estado__in=codigos_activos).filter(
        Q(columna__activa=True) | Q(columna__isnull=True)
    )
    if usuario is not None:
        if not puede_ver_todo(usuario):
            queryset = queryset.filter(asignados__id=usuario.id).distinct()
        permitidas = [c.codigo for c in _columnas_activas() if _puede_ver_columna(usuario, c)]
        queryset = queryset.filter(estado__in=permitidas)
    return queryset.order_by(*OPERACION_ORDERING)


def _permisos_anticipo_tarjetas(usuario):
    """Calcula una vez los permisos del usuario para renderizar tarjetas."""
    if not usuario or not usuario.is_authenticated or es_solo_lectura(usuario):
        return False, False
    if usuario.is_superuser or usuario.is_staff:
        return True, True
    acceso_global = usuario.groups.filter(
        Q(name__icontains="admin") | Q(name__icontains="ejecutivo")
    ).exists()
    return True, acceso_global


def _puede_solicitar_anticipo_en_tarjeta(usuario, operacion, permisos):
    puede_escribir, acceso_global = permisos
    if not puede_escribir:
        return False
    if not acceso_global and operacion.creado_por_id != usuario.pk:
        # _operacion_queryset() ya precarga asignados para todas las tarjetas.
        if not any(asignado.pk == usuario.pk for asignado in operacion.asignados.all()):
            return False
    return operacion_elegible_para_anticipo(operacion)


def _columnas_kanban(usuario_filtro=None, *, usuario_autenticado):
    columnas = [
        c for c in _columnas_activas()
        if _puede_ver_columna(usuario_autenticado, c)
        and (usuario_filtro is None or _puede_ver_columna(usuario_filtro, c))
    ]
    operaciones = list(
        _board_queryset(usuario_filtro)
        .annotate(
            posicion_columna=Window(
                expression=RowNumber(),
                partition_by=[F("estado")],
                order_by=[
                    F("posicion").asc(),
                    F("fecha_creacion").desc(),
                    F("id").desc(),
                ]
            ),
            total_columna=Window(
                expression=Count("id"),
                partition_by=[F("estado")],
            ),
        )
    )
    items_por_estado = {columna.codigo: [] for columna in columnas}
    totales = {columna.codigo: 0 for columna in columnas}
    permisos_anticipo = _permisos_anticipo_tarjetas(usuario_autenticado)
    for operacion in operaciones:
        operacion.puede_solicitar_anticipo = _puede_solicitar_anticipo_en_tarjeta(
            usuario_autenticado, operacion, permisos_anticipo,
        )
        if operacion.estado in items_por_estado:
            items_por_estado[operacion.estado].append(operacion)
            totales[operacion.estado] = operacion.total_columna
    for columna in columnas:
        items_por_estado[columna.codigo] = _ordenar_items_columna(
            columna.codigo,
            items_por_estado[columna.codigo],
        )

    return [
        _column_context(
            columna=columna,
            items=items_por_estado[columna.codigo],
            count=totales[columna.codigo],
            loaded=len(items_por_estado[columna.codigo]),
        )
        for columna in columnas
    ]


def _safe_next_url(request):
    next_url = (request.POST.get("next") or request.GET.get("next") or "").strip()
    if next_url and url_has_allowed_host_and_scheme(
        url=next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return next_url
    return None


def _puede_modificar_operacion(user, operacion):
    """Retorna True si el usuario tiene permiso para modificar la operacion.

    Reglas (en orden de prioridad):
    - Superusuario → acceso total.
    - Miembro del grupo 'admin' o 'ejecutivo' → acceso total.
    - Creador de la operación → acceso.
    - Usuario asignado a la operación → acceso.
    """
    if not user.is_authenticated:
        return False
    if operacion.columna_id and not _puede_ver_columna(user, operacion.columna):
        return False
    if user.is_superuser:
        return True
    # Los nombres de grupo deben coincidir exactamente.
    if user.groups.filter(name__iexact="admin").exists() or \
       user.groups.filter(name__iexact="ejecutivo").exists():
        return True
    if operacion.creado_por_id == user.id:
        return True
    return operacion.asignados.filter(id=user.id).exists()


def _puede_ver_operacion(user, operacion):
    if not user.is_authenticated:
        return False
    columna = operacion.columna or _buscar_columna_activa_por_codigo(operacion.estado)
    if columna and not _puede_ver_columna(user, columna):
        return False
    return puede_ver_todo(user) or operacion.creado_por_id == user.pk or operacion.asignados.filter(pk=user.pk).exists()


def _puede_mover_operacion(user):
    """Los usuarios autenticados del sistema son administradores o ejecutivos."""
    return bool(user and user.is_authenticated)


def _get_usuario_filter(request):
    usuario_id = (request.GET.get("usuario") or "").strip()
    if not usuario_id.isdigit():
        return None
    return User.objects.filter(pk=int(usuario_id)).first()


def _get_usuario_filter_estricto(request):
    raw_values = [
        value.strip()
        for value in request.GET.getlist("usuario")
        if (value or "").strip()
    ]
    if not raw_values:
        return None, None
    if (
        len(raw_values) != 1
        or not raw_values[0].isdigit()
        or int(raw_values[0]) <= 0
    ):
        return None, JsonResponse(
            {"ok": False, "error": "Filtro de usuario invalido."},
            status=400,
        )
    usuario = User.objects.filter(pk=int(raw_values[0])).first()
    if usuario is None:
        return None, JsonResponse(
            {"ok": False, "error": "Filtro de usuario invalido."},
            status=400,
        )
    return usuario, None



def _usuarios_filtro(selected_user_id=None):
    usuarios = User.objects.filter(is_active=True).order_by("first_name", "last_name", "username", "id")
    return [
        {
            "nombre": usuario.first_name or usuario.get_full_name() or usuario.username,
            "id": usuario.id,
            "seleccionado": usuario.id == selected_user_id,
        }
        for usuario in usuarios
    ]


def _elementos_accion_queryset(operacion):
    prefetched = getattr(operacion, "_prefetched_objects_cache", {}).get(
        "elementos_accion"
    )
    if prefetched is not None:
        return list(prefetched)
    return list(operacion.elementos_accion.order_by("orden", "id"))


def _elementos_accion_resumen(elementos):
    total = len(elementos)
    completados = sum(1 for elemento in elementos if elemento.completado)
    return {
        "completados": completados,
        "total": total,
    }


def _render_elemento_accion_item(request, elemento):
    return render_to_string(
        "operaciones/_elemento_accion_item.html",
        {"elemento": elemento},
        request=request,
    )


def _render_elementos_accion_section(
    request,
    operacion,
    *,
    create_form=None,
    update_form=None,
):
    elementos = _elementos_accion_queryset(operacion)
    resumen = _elementos_accion_resumen(elementos)
    return render_to_string(
        "operaciones/_elementos_accion_section.html",
        {
            "operacion": operacion,
            "csrf_token": get_token(request),
            "elementos_accion": elementos,
            "elementos_accion_resumen": resumen,
            "elemento_accion_form": create_form or OperacionElementoAccionCreateForm(),
            "elemento_accion_update_form": update_form or OperacionElementoAccionUpdateForm(),
        },
        request=request,
    )


def _contexto_modal_operacion(operacion, form=None, archivos_form=None, enlace_form=None, comentario_form=None):
    asignados = [usuario for usuario in operacion.asignados.all() if _nombre_corto_usuario(usuario)]
    comentarios = list(_comentarios_queryset(operacion))
    archivos = list(_archivos_queryset(operacion))
    enlaces = list(_enlaces_queryset(operacion))
    etiquetas = list(_etiquetas_queryset(operacion))
    elementos_accion = _elementos_accion_queryset(operacion)
    elementos_accion_resumen = _elementos_accion_resumen(elementos_accion)
    opciones = list(_opciones_queryset(operacion))
    return {
        "operacion": operacion,
        "edicion_version": _edicion_version(operacion),
        "form": form or OperacionEditarForm(instance=operacion),
        "archivos_form": archivos_form or OperacionArchivoUploadForm(),
        "archivos": archivos,
        "files_count": len(archivos),
        "enlace_form": enlace_form or OperacionEnlaceCreateForm(),
        "enlaces": enlaces,
        "links_count": len(enlaces),
        "etiquetas": etiquetas,
        "etiquetas_count": len(etiquetas),
        "etiquetas_form": OperacionEtiquetaAssignForm(),
        "etiqueta_create_form": OperacionEtiquetaCreateForm(),
        "elementos_accion": elementos_accion,
        "elementos_accion_resumen": elementos_accion_resumen,
        "elemento_accion_form": OperacionElementoAccionCreateForm(),
        "elemento_accion_update_form": OperacionElementoAccionUpdateForm(),
        "opciones": opciones,
        "opciones_count": len(opciones),
        "opciones_form": OperacionOpcionesSectionForm(instance=operacion),
        "opcion_create_form": OperacionOpcionCreateForm(),
        "comentario_form": comentario_form or OperacionComentarioForm(),
        "comentarios": comentarios,
        "comentarios_count": len(comentarios),
        "nombre_corto_asignados": [_nombre_corto_usuario(usuario) for usuario in asignados],
        "iniciales_asignados": [_iniciales_usuario(usuario) for usuario in asignados],
        "asignados_count": len(asignados),
    }


def _comentarios_queryset(operacion):
    return operacion.comentarios.select_related("usuario").order_by("-fecha", "-id")


def _render_comentarios_section(request, operacion, comentario_form=None):
    comentarios = list(_comentarios_queryset(operacion))
    return render_to_string(
        "operaciones/_comentarios_section.html",
        {
            "operacion": operacion,
            "comentario_form": comentario_form or OperacionComentarioForm(),
            "comentarios": comentarios,
            "comentarios_count": len(comentarios),
        },
        request=request,
    )


def _archivos_queryset(operacion):
    return operacion.archivos.order_by("-fecha", "-id")


def _render_archivos_section(request, operacion, archivos_form=None):
    archivos = list(_archivos_queryset(operacion))
    return render_to_string(
        "operaciones/_archivos_section.html",
        {
            "operacion": operacion,
            "archivos_form": archivos_form or OperacionArchivoUploadForm(),
            "archivos": archivos,
            "files_count": len(archivos),
        },
        request=request,
    )


def _enlaces_queryset(operacion):
    return operacion.enlaces.order_by("-fecha", "-id")


def _render_enlaces_section(request, operacion, enlace_form=None, return_count=False):
    enlaces = list(_enlaces_queryset(operacion))
    html = render_to_string(
        "operaciones/_enlaces_section.html",
        {
            "operacion": operacion,
            "enlace_form": enlace_form or OperacionEnlaceCreateForm(),
            "enlaces": enlaces,
            "links_count": len(enlaces),
        },
        request=request,
    )
    if return_count:
        return html, len(enlaces)
    return html


def _etiquetas_queryset(operacion):
    return operacion.etiquetas.filter(eliminado_en__isnull=True).order_by("nombre", "id")


def _etiquetas_data(etiquetas):
    return [
        {"id": etiqueta.id, "nombre": etiqueta.nombre, "color": etiqueta.color}
        for etiqueta in etiquetas
    ]


def _render_etiquetas_section(
    request,
    operacion,
    etiquetas_form=None,
    etiqueta_create_form=None,
    return_data=False,
):
    etiquetas = list(_etiquetas_queryset(operacion))
    html = render_to_string(
        "operaciones/_etiquetas_section.html",
        {
            "operacion": operacion,
            "etiquetas": etiquetas,
            "etiquetas_count": len(etiquetas),
            "etiquetas_form": etiquetas_form or OperacionEtiquetaAssignForm(),
            "etiqueta_create_form": etiqueta_create_form or OperacionEtiquetaCreateForm(),
        },
        request=request,
    )
    if return_data:
        return html, _etiquetas_data(etiquetas)
    return html


def _opciones_queryset(operacion):
    return operacion.opciones.order_by("nombre", "id")


def _opciones_data(opciones):
    return [{"id": opcion.id, "nombre": opcion.nombre} for opcion in opciones]


def _render_opciones_section(
    request,
    operacion,
    opciones_form=None,
    opcion_create_form=None,
    return_data=False,
):
    opciones = list(_opciones_queryset(operacion))
    html = render_to_string(
        "operaciones/_opciones_section.html",
        {
            "operacion": operacion,
            "opciones": opciones,
            "opciones_count": len(opciones),
            "opciones_form": opciones_form or OperacionOpcionesSectionForm(instance=operacion),
            "opcion_create_form": opcion_create_form or OperacionOpcionCreateForm(),
        },
        request=request,
    )
    if return_data:
        return html, _opciones_data(opciones)
    return html


def _guardar_adjuntos_enlaces(request, operacion, enlace_form):
    for archivo in request.FILES.getlist("archivos"):
        OperacionArchivo.objects.create(operacion=operacion, archivo=archivo, subido_por=request.user)

    if (enlace_form.cleaned_data.get("titulo") or "").strip() and (enlace_form.cleaned_data.get("url") or "").strip():
        enlace = enlace_form.save(commit=False)
        enlace.operacion = operacion
        enlace.creado_por = request.user
        enlace.save()


def _guardar_archivos_y_enlaces_inline(request, operacion, form):
    for archivo in request.FILES.getlist("archivos"):
        OperacionArchivo.objects.create(
            operacion=operacion,
            archivo=archivo,
            subido_por=request.user,
        )

    for enlace_data in form.cleaned_data.get("enlaces_payload", []):
        OperacionEnlace.objects.create(
            operacion=operacion,
            titulo=enlace_data["titulo"],
            url=enlace_data["url"],
            creado_por=request.user,
        )


def _estado_inicial_operacion():
    return _primer_columna_activa()


def _columna_manual_permitida():
    return _primer_columna_activa()


def _column_count(columna: OperacionColumna) -> int:
    return Operacion.objects.filter(
        Q(columna=columna) | Q(columna__isnull=True, estado=columna.codigo)
    ).filter(eliminado_en__isnull=True).count()


def _es_columna_base(columna: OperacionColumna) -> bool:
    return columna.codigo in {codigo for codigo, _nombre in COLUMNAS_INICIALES}


def _get_operacion_para_copia(pk: int) -> Operacion:
    return get_object_or_404(
        Operacion.objects.filter(eliminado_en__isnull=True).select_related("columna", "cliente", "creado_por")
        .prefetch_related("asignados", "etiquetas", "opciones"),
        pk=pk,
    )


def _render_card_html(request, operacion):
    # Las respuestas AJAX reutilizan la misma tarjeta enriquecida del tablero.
    operacion = _operacion_queryset().filter(pk=operacion.pk).first() or operacion
    operacion.puede_solicitar_anticipo = _puede_solicitar_anticipo_en_tarjeta(
        request.user, operacion, _permisos_anticipo_tarjetas(request.user),
    )
    return render_to_string(
        "operaciones/_operacion_card.html",
        {
            "operacion": operacion,
            "csrf_token": get_token(request),
            "comentario_form": OperacionComentarioForm(),
            "estados": _columnas_estado_choices(),
        },
        request=request,
    )


def _render_detail_html(request, operacion, form=None):
    contexto = _contexto_modal_operacion(operacion, form=form)
    return render_to_string("operaciones/_detalle_modal_content.html", contexto, request=request)


def _render_inline_create_form(request, form, columna):
    return render_to_string(
        "operaciones/_inline_create_form.html",
        {
            "form": form,
            "estado": columna.codigo,
            "estado_label": columna.nombre,
            "columna": columna,
        },
        request=request,
    )


def _json_error(error_code, *, message=None, errors=None, status=400, **extra):
    payload = {"ok": False, "error_code": error_code}
    if status == 400:
        payload["status"] = "error"
    if message:
        payload["message"] = message
    if errors is not None:
        payload["errors"] = errors
    payload.update(extra)
    return JsonResponse(payload, status=status)


def _operacion_visible_para_edicion_de_fechas(user, operacion):
    if not es_ejecutivo(user):
        return False
    columna = operacion.columna
    if columna is None:
        columna = _columnas_activas_queryset().filter(codigo=operacion.estado).first()
    return bool(columna and columna.activa and _puede_ver_columna(user, columna))


def _render_quick_edit_form(request, operacion, form=None, *, solo_fechas=False):
    return render_to_string(
        "operaciones/_quick_edit_form.html",
        {
            "operacion": operacion,
            "form": form or OperacionQuickEditForm(instance=operacion),
            "solo_fechas": solo_fechas,
            "edicion_version": _edicion_version(operacion),
        },
        request=request,
    )


def _preservar_campos_no_enviados(form, post_data, *field_names):
    for field_name in field_names:
        present_marker = f"{field_name}_present"
        if present_marker not in post_data and field_name not in post_data:
            form.fields.pop(field_name, None)


def _edicion_version(operacion):
    """Firma el estado editable para detectar formularios abiertos antes de otra edición."""
    datos = [operacion.estado, operacion.columna_id, operacion.titulo,
             operacion.cliente_id, operacion.prioridad,
             str(operacion.fecha_vencimiento), str(operacion.eta),
             list(operacion.asignados.order_by("pk").values_list("pk", flat=True)),
             list(operacion.etiquetas.order_by("pk").values_list("pk", flat=True)),
             list(operacion.opciones.order_by("pk").values_list("pk", flat=True))]
    digest = hashlib.sha256(json.dumps(datos, ensure_ascii=False).encode()).hexdigest()
    return signing.dumps([operacion.pk, digest], salt="operaciones-edicion")


def _edicion_obsoleta(operacion, token):
    if not token:
        return False  # Compatibilidad con clientes antiguos que aún no envían versión.
    try:
        return signing.loads(token, salt="operaciones-edicion") != signing.loads(
            _edicion_version(operacion), salt="operaciones-edicion")
    except signing.BadSignature:
        return True


def _guardar_form_operacion(form):
    """Evita que un formulario parcial reescriba estado, posición u otros campos ajenos."""
    obj = form.save(commit=False)
    campos = set(form.fields) & {"titulo", "cliente", "prioridad", "fecha_vencimiento", "eta"}
    if campos:
        obj.save(update_fields=campos)
    form.save_m2m()
    return obj


@login_required
def panel_operaciones(request):
    if "usuario" in request.GET:
        usuario_filtro = _get_usuario_filter(request)
    else:
        # ADMIN/EJECUTIVO start on their own operations, while SOLO_LECTURA
        # retains its complete visibility.  A GET filter remains an explicit
        # selection and is never a permission restriction.
        usuario_filtro = None if es_solo_lectura(request.user) else request.user
    columnas = _columnas_kanban(usuario_filtro, usuario_autenticado=request.user)
    todas = _columnas_activas()
    puede_ordenar = _puede_ordenar_columnas_globalmente(request.user)

    return render(request, "operaciones/panel_operaciones.html", {
        "columnas": columnas,
        "estados": _columnas_estado_choices(),
        "columnas_activas": _columnas_activas(),
        "columna_create_form": OperacionColumnaCreateForm(),
        "usuarios_filtro": _usuarios_filtro(usuario_filtro.id if usuario_filtro else None),
        "etiquetas_generadas": OperacionEtiqueta.objects.filter(eliminado_en__isnull=True).order_by("nombre", "id"),
        "current": "panel_operaciones",
        "today": timezone.localdate(),
        "csrf_token": get_token(request),
        "panel_config": {
            "inlineCreateUrl": reverse("operaciones:crear_operacion_inline"),
            "inlineFormUrl": reverse("operaciones:formulario_operacion_inline"),
            "boardUrl": reverse("operaciones:tablero_partial"),
            "columnCreateUrl": reverse("operaciones:columna_crear"),
            "columnReorderUrl": reverse("operaciones:columna_reordenar") if puede_ordenar else "",
            "canReorderColumns": puede_ordenar,
            "columnOrderVersion": _version_columnas(todas),
        },
    })


@login_required
@require_GET
def tablero_partial(request):
    if "usuario" in request.GET:
        usuario_filtro = _get_usuario_filter(request)
    else:
        usuario_filtro = None if es_solo_lectura(request.user) else request.user
    return render(
        request,
        "operaciones/_tablero.html",
        {
            "columnas": _columnas_kanban(usuario_filtro, usuario_autenticado=request.user),
            "estados": _columnas_estado_choices(),
            "today": timezone.localdate(),
            "csrf_token": get_token(request),
        },
    )



@login_required
def crear_operacion(request):
    next_url = _safe_next_url(request)
    columna_inicial = _estado_inicial_operacion()
    if columna_inicial is None:
        raise PermissionDenied("No hay columnas disponibles en operaciones.")
    if not _puede_ver_columna(request.user, columna_inicial):
        raise PermissionDenied("No tienes acceso a la columna inicial.")
    if request.method == "POST":
        form = OperacionForm(request.POST, require_assigned=True)
        archivos_form = OperacionArchivosForm(request.POST, request.FILES)
        enlace_form = OperacionEnlaceForm(request.POST, prefix="enlace")
        if form.is_valid():
            with transaction.atomic():
                operacion = form.save(commit=False)
                operacion.creado_por = request.user
                operacion.columna = columna_inicial
                operacion.estado = columna_inicial.codigo
                operacion.save()
                form.save_m2m()
                if archivos_form.is_valid() and enlace_form.is_valid():
                    _guardar_adjuntos_enlaces(request, operacion, enlace_form)
                try:
                    crear_cuenta_gastos_desde_operacion_si_corresponde(
                        operacion, creado_por=request.user
                    )
                    crear_copia_flete_desde_operacion(
                        operacion, creado_por=request.user
                    )
                except (CuentaGastosTransferError, CuentaGastosFleteTransferError) as exc:
                    transaction.set_rollback(True)
                    return JsonResponse({"ok": False, "error": str(exc)}, status=400)
            
            if _es_ajax(request):
                return JsonResponse({
                    "success": True,
                    "html": _render_card_html(request, operacion),
                    "estado": operacion.estado,
                    "id": operacion.id,
                })
            
            messages.success(request, "OperaciÃ³n creada exitosamente.")
            if next_url:
                return redirect(next_url)
            return redirect("operaciones:panel_operaciones")
    else:
        form = OperacionForm(require_assigned=True)
        archivos_form = OperacionArchivosForm()
        enlace_form = OperacionEnlaceForm(prefix="enlace")
    
    return render(
        request,
        "operaciones/crear_operacion.html",
        {"form": form, "archivos_form": archivos_form, "enlace_form": enlace_form, "current": "crear_operacion", "next_url": next_url},
    )


@login_required
def enviar_referencia_a_operaciones(request, pk):
    referencia = get_object_or_404(Referencia.objects.filter(eliminado_en__isnull=True), pk=pk)
    columna_pickup = _buscar_columna_activa_por_codigo(Operacion.Estado.COORDINAR_PICKUP)
    if columna_pickup is None or not _puede_ver_columna(request.user, columna_pickup):
        raise PermissionDenied("No tienes acceso a la columna de destino.")
    # La vista ya estÃ¡ protegida por login_required. La creaciÃ³n manual de
    # Operaciones admite a cualquier usuario autenticado, por lo que la
    # conversiÃ³n mantiene la misma regla para administradores y ejecutivos.
    if getattr(referencia, "operacion_generada", None):
        messages.info(request, "Esta referencia ya fue enviada a Operaciones.")
        return redirect("operaciones:panel_operaciones")

    if request.method == "POST":
        form = OperacionForm(request.POST)
        archivos_form = OperacionArchivosForm(request.POST, request.FILES)
        enlace_form = OperacionEnlaceForm(request.POST, prefix="enlace")
        if form.is_valid():
            try:
                with transaction.atomic():
                    operacion = form.save(commit=False)
                    operacion.creado_por = request.user
                    operacion.referencia_origen = referencia
                    operacion.columna = columna_pickup
                    # El estado se impone en el servidor para que un POST
                    # manipulado no pueda sacar la conversiÃ³n de Pick up.
                    operacion.estado = Operacion.Estado.COORDINAR_PICKUP
                    operacion.save()
                    form.save_m2m()
                    if archivos_form.is_valid() and enlace_form.is_valid():
                        _guardar_adjuntos_enlaces(request, operacion, enlace_form)
                    try:
                        crear_copia_flete_desde_operacion(
                            operacion, creado_por=request.user
                        )
                    except CuentaGastosFleteTransferError as exc:
                        transaction.set_rollback(True)
                        messages.error(request, str(exc))
                        return redirect("operaciones:panel_operaciones")
            except IntegrityError:
                messages.error(request, "Esta referencia ya fue enviada a Operaciones.")
                return redirect("operaciones:panel_operaciones")
            messages.success(request, "La referencia se enviÃ³ correctamente a Operaciones en la columna Pick up.")
            return redirect("operaciones:panel_operaciones")
    else:
        form = OperacionForm(initial=obtener_initial_operacion_desde_referencia(referencia))
        archivos_form = OperacionArchivosForm()
        enlace_form = OperacionEnlaceForm(prefix="enlace")

    return render(request, "operaciones/crear_operacion.html", {
        "form": form, "archivos_form": archivos_form, "enlace_form": enlace_form,
        "current": "crear_operacion", "referencia_origen": referencia,
    })


@login_required
@require_GET
def formulario_operacion_inline(request):
    columna = _estado_inicial_operacion()
    if columna is None:
        return JsonResponse(
            {"ok": False, "error": "No hay columnas disponibles."},
            status=400,
        )
    if not _puede_ver_columna(request.user, columna):
        raise PermissionDenied("No tienes acceso a la columna inicial.")
    return render(
        request,
        "operaciones/_inline_create_form.html",
        {
            "form": OperacionInlineCreateForm(),
            "estado": columna.codigo,
            "estado_label": columna.nombre,
            "columna": columna,
        },
    )


@login_required
@require_POST
def crear_operacion_inline(request):
    estados_recibidos = request.POST.getlist("estado")
    estado = (estados_recibidos[0] if len(estados_recibidos) == 1 else "").strip()
    if len(estados_recibidos) != 1:
        return _json_error(
            "INVALID_STATE",
            message="Estado invalido.",
            errors={"estado": [{"message": "Estado invalido.", "code": "invalid"}]},
            status=400,
        )
    columna = _buscar_columna_activa_por_codigo(estado)
    if columna is None:
        return _json_error(
            "INVALID_STATE",
            message="Estado invalido.",
            errors={"estado": [{"message": "Estado invalido.", "code": "invalid"}]},
            status=400,
        )
    if not _puede_ver_columna(request.user, columna):
        rechazo(request, "columna", columna.pk, "permiso_crear_operacion")
        return _json_error("FORBIDDEN_COLUMN", message="No tienes acceso a esta columna.", status=403)
    columna_permitida = _columna_manual_permitida()
    if (
        columna_permitida is None
        or columna.pk != columna_permitida.pk
    ):
        return _json_error(
            "INVALID_STATE",
            message="Solo se pueden crear tarjetas desde la primera columna activa.",
            errors={
                "estado": [
                    {
                        "message": "Solo se pueden crear tarjetas desde la primera columna activa.",
                        "code": "invalid",
                    }
                ]
            },
            status=400,
        )

    form = OperacionInlineCreateForm(request.POST, request.FILES)
    if not form.is_valid():
        return _json_error(
            "FORM_INVALID",
            message="No se pudo crear la operacion.",
            errors=form.errors.get_json_data(escape_html=True),
            html_form=_render_inline_create_form(request, form, columna),
            html=_render_inline_create_form(request, form, columna),
            status=400,
        )

    with transaction.atomic():
        operacion = form.save(commit=False)
        operacion.columna = columna
        operacion.estado = columna.codigo
        operacion.creado_por = request.user
        operacion.save()
        form.save_m2m()
        _guardar_archivos_y_enlaces_inline(request, operacion, form)
        try:
            cuenta_gastos, cuenta_gastos_creada = crear_cuenta_gastos_desde_operacion_si_corresponde(
                operacion, creado_por=request.user
            )
            crear_copia_flete_desde_operacion(operacion, creado_por=request.user)
        except (CuentaGastosTransferError, CuentaGastosFleteTransferError) as exc:
            transaction.set_rollback(True)
            return JsonResponse({"ok": False, "error": str(exc)}, status=400)

    return JsonResponse(
        {
            "ok": True,
            "html": _render_card_html(request, operacion),
            "operacion_id": operacion.id,
            "id": operacion.id,
            "estado": operacion.estado,
            "columna_id": columna.pk,
            "message": "Operacion creada correctamente.",
            "cuenta_gastos_creada": cuenta_gastos_creada,
            "cuenta_gastos_id": cuenta_gastos.pk if cuenta_gastos else None,
        },
        status=201,
    )


@login_required
@require_http_methods(["GET", "POST"])
def editar_operacion_rapida(request, operacion_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    puede_editar_completo = _puede_modificar_operacion(request.user, operacion)
    puede_editar_fechas = (
        not puede_editar_completo
        and _operacion_visible_para_edicion_de_fechas(request.user, operacion)
    )

    if not puede_editar_completo and not puede_editar_fechas:
        raise PermissionDenied("No tienes permisos para modificar esta operacion.")

    if request.method == "GET":
        return JsonResponse(
            {
                "ok": True,
                "html": _render_quick_edit_form(
                    request,
                    operacion,
                    solo_fechas=puede_editar_fechas,
                ),
            }
        )

    post_data = request.POST.copy()
    if puede_editar_fechas:
        campos_permitidos = {"csrfmiddlewaretoken", "edicion_version", "fecha_vencimiento", "eta"}
        campos_no_permitidos = set(post_data) - campos_permitidos
        if campos_no_permitidos:
            return _json_error(
                "FIELDS_NOT_ALLOWED",
                message="Solo puedes modificar ETD y ETA.",
                status=403,
            )
    form = OperacionQuickEditForm(post_data, instance=operacion)
    if puede_editar_fechas:
        for field_name in ("titulo", "cliente", "prioridad", "asignados"):
            form.fields.pop(field_name, None)
    else:
        _preservar_campos_no_enviados(form, post_data, "titulo", "cliente", "prioridad", "fecha_vencimiento", "eta", "asignados")

    if not form.is_valid():
        return _json_error(
            "FORM_INVALID",
            message="No se pudo guardar la edicion rapida.",
            errors=form.errors.get_json_data(escape_html=True),
            html_form=_render_quick_edit_form(
                request, operacion, form, solo_fechas=puede_editar_fechas
            ),
            html=_render_quick_edit_form(
                request, operacion, form, solo_fechas=puede_editar_fechas
            ),
            status=400,
        )

    with transaction.atomic():
        vigente = Operacion.objects.select_for_update().get(pk=operacion_id)
        if _edicion_obsoleta(vigente, request.POST.get("edicion_version")):
            rechazo(request, "operacion", operacion_id, "conflicto_editar")
            return _json_error("CONFLICT", message="La tarjeta cambió; recarga antes de editar.", status=409)
        operacion = _guardar_form_operacion(form)
    return JsonResponse(
        {
            "ok": True,
            "id": operacion.id,
            "html": _render_card_html(request, operacion),
        }
    )


@login_required
def detalle_operacion(request, operacion_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    if not _puede_ver_operacion(request.user, operacion):
        raise PermissionDenied("No tienes acceso a esta operación.")
    return JsonResponse({"html": _render_detail_html(request, operacion)})


@login_required
def detalle_operacion_modal(request, operacion_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    if not _puede_ver_operacion(request.user, operacion):
        raise PermissionDenied("No tienes acceso a esta operación.")
    if request.method == "POST":
        if not _puede_modificar_operacion(request.user, operacion):
            rechazo(request, "operacion", operacion_id, "permiso_editar_modal")
            raise PermissionDenied("No tienes permisos para modificar esta operación.")
        form = OperacionEditarForm(request.POST, request.FILES, instance=operacion)
        _preservar_campos_no_enviados(
            form,
            request.POST,
            "titulo",
            "cliente",
            "prioridad",
            "fecha_vencimiento",
            "eta",
            "asignados",
            "etiquetas",
            "opciones",
        )
        if form.is_valid():
            with transaction.atomic():
                vigente = Operacion.objects.select_for_update().get(pk=operacion_id)
                if _edicion_obsoleta(vigente, request.POST.get("edicion_version")):
                    rechazo(request, "operacion", operacion_id, "conflicto_editar")
                    return JsonResponse({"success": False, "error": "La tarjeta cambió; recarga antes de editar."}, status=409)
                _guardar_form_operacion(form)

            if _es_ajax(request):
                return JsonResponse({
                    "success": True,
                    "html": _render_card_html(request, operacion),
                })
            messages.success(request, "OperaciÃ³n actualizada exitosamente.")
            return redirect("operaciones:panel_operaciones")
    else:
        form = OperacionEditarForm(instance=operacion)

    contexto = _contexto_modal_operacion(operacion, form=form)
    if _es_ajax(request):
        html = render_to_string("operaciones/_detalle_modal_content.html", contexto, request=request)
        if request.method == "POST":
            return JsonResponse({"success": False, "html": html}, status=400)
        return JsonResponse({"html": html})
    return render(request, "operaciones/_detalle_modal_content.html", contexto)


@login_required
@require_http_methods(["POST"])
def editar_operacion(request, operacion_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        raise PermissionDenied("No tienes permisos para modificar esta operaciÃ³n.")
    form = OperacionEditarForm(request.POST, request.FILES, instance=operacion)
    _preservar_campos_no_enviados(
        form,
        request.POST,
        "titulo",
        "cliente",
        "prioridad",
        "fecha_vencimiento",
        "eta",
        "asignados",
        "etiquetas",
        "opciones",
    )

    if form.is_valid():
        with transaction.atomic():
            vigente = Operacion.objects.select_for_update().get(pk=operacion_id)
            if _edicion_obsoleta(vigente, request.POST.get("edicion_version")):
                rechazo(request, "operacion", operacion_id, "conflicto_editar")
                return JsonResponse({"success": False, "error": "La tarjeta cambió; recarga antes de editar."}, status=409)
            _guardar_form_operacion(form)

        operacion.refresh_from_db()

        if _es_ajax(request):
            card_html = _render_card_html(request, operacion)
            return JsonResponse({
                "success": True,
                "html": card_html,
                "card_html": card_html,
                "detail_html": _render_detail_html(request, operacion),
            })

        messages.success(request, "OperaciÃ³n actualizada exitosamente.")
        return redirect("operaciones:panel_operaciones")

    contexto = _contexto_modal_operacion(operacion, form=form)
    if _es_ajax(request):
        html = render_to_string("operaciones/_detalle_modal_content.html", contexto, request=request)
        return JsonResponse({"success": False, "html": html}, status=400)
    return render(request, "operaciones/_detalle_modal_content.html", contexto)


@login_required
@require_POST
def agregar_comentario(request, operacion_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        raise PermissionDenied("No tienes permisos para comentar esta operaciÃ³n.")
    if not _es_ajax(request):
        return JsonResponse({"success": False, "error": "Solicitud AJAX requerida."}, status=400)

    form = OperacionComentarioForm(request.POST)
    if form.is_valid():
        OperacionComentario.objects.create(
            operacion=operacion,
            usuario=request.user,
            comentario=form.cleaned_data["comentario"],
        )
        return JsonResponse(
            {
                "success": True,
                "id": operacion.id,
                "comments_html": _render_comentarios_section(request, operacion),
                "comments_count": operacion.comentarios.count(),
            }
        )

    return JsonResponse(
        {
            "success": False,
            "id": operacion.id,
            "comments_html": _render_comentarios_section(request, operacion, form),
            "comments_count": operacion.comentarios.count(),
        },
        status=400,
    )


@login_required
@require_POST
def editar_comentario(request, operacion_id, comentario_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        raise PermissionDenied
    comentario = get_object_or_404(OperacionComentario, id=comentario_id, operacion=operacion)
    form = OperacionComentarioForm(request.POST)
    if not form.is_valid():
        return JsonResponse({"success": False, "error": "El comentario no puede estar vacio."}, status=400)
    comentario.comentario = form.cleaned_data["comentario"]
    comentario.save(update_fields=["comentario"])
    return JsonResponse({"success": True, "comments_html": _render_comentarios_section(request, operacion), "comments_count": operacion.comentarios.count()})


@login_required
@require_POST
def eliminar_comentario(request, operacion_id, comentario_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        raise PermissionDenied
    comentario = get_object_or_404(OperacionComentario, id=comentario_id, operacion=operacion)
    comentario.delete()
    return JsonResponse({"success": True, "comments_html": _render_comentarios_section(request, operacion), "comments_count": operacion.comentarios.count()})


@login_required
@require_POST
def agregar_archivo(request, operacion_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        raise PermissionDenied("No tienes permisos para modificar esta operaciÃ³n.")
    if not _es_ajax(request):
        return JsonResponse({"success": False, "error": "Solicitud AJAX requerida."}, status=400)

    form = OperacionArchivoUploadForm(request.POST, request.FILES)
    if form.is_valid():
        for archivo in form.cleaned_data["archivos"]:
            OperacionArchivo.objects.create(
                operacion=operacion,
                archivo=archivo,
                subido_por=request.user,
            )
        return JsonResponse(
            {
                "success": True,
                "id": operacion.id,
                "files_html": _render_archivos_section(request, operacion),
                "files_count": operacion.archivos.count(),
            }
        )

    return JsonResponse(
        {
            "success": False,
            "id": operacion.id,
            "files_html": _render_archivos_section(request, operacion, form),
            "files_count": operacion.archivos.count(),
        },
        status=400,
    )


@login_required
@require_POST
def eliminar_archivo(request, operacion_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        raise PermissionDenied("No tienes permisos para eliminar archivos de esta operaciÃ³n.")
    if not _es_ajax(request):
        return JsonResponse({"success": False, "error": "Solicitud AJAX requerida."}, status=400)

    archivo_id = request.POST.get("archivo_id")
    archivo = get_object_or_404(OperacionArchivo, id=archivo_id, operacion=operacion)
    archivo.delete()
    return JsonResponse(
        {
            "success": True,
            "id": operacion.id,
            "files_html": _render_archivos_section(request, operacion),
            "files_count": operacion.archivos.count(),
        }
    )


@login_required
@require_POST
def agregar_enlace(request, operacion_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        raise PermissionDenied("No tienes permisos para modificar esta operacion.")
    if not _es_ajax(request):
        return JsonResponse({"success": False, "error": "Solicitud AJAX requerida."}, status=400)

    form = OperacionEnlaceCreateForm(request.POST)
    if form.is_valid():
        enlace = form.save(commit=False)
        enlace.operacion = operacion
        enlace.creado_por = request.user
        enlace.save()
        links_html, links_count = _render_enlaces_section(request, operacion, return_count=True)
        return JsonResponse(
            {
                "success": True,
                "id": operacion.id,
                "links_html": links_html,
                "links_count": links_count,
            }
        )

    links_html, links_count = _render_enlaces_section(
        request, operacion, form, return_count=True
    )
    return JsonResponse(
        {
            "success": False,
            "id": operacion.id,
            "links_html": links_html,
            "links_count": links_count,
        },
        status=400,
    )


@login_required
@require_POST
def eliminar_enlace(request, operacion_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        raise PermissionDenied("No tienes permisos para eliminar enlaces de esta operaciÃ³n.")
    if not _es_ajax(request):
        return JsonResponse({"success": False, "error": "Solicitud AJAX requerida."}, status=400)

    enlace_id = request.POST.get("enlace_id")
    enlace = get_object_or_404(OperacionEnlace, id=enlace_id, operacion=operacion)
    enlace.delete()
    links_html, links_count = _render_enlaces_section(request, operacion, return_count=True)
    return JsonResponse(
        {
            "success": True,
            "id": operacion.id,
            "links_html": links_html,
            "links_count": links_count,
        }
    )


def _etiquetas_response(request, operacion, *, etiquetas_form=None, etiqueta_create_form=None, success=True, status=200):
    tags_html, tags = _render_etiquetas_section(
        request,
        operacion,
        etiquetas_form=etiquetas_form,
        etiqueta_create_form=etiqueta_create_form,
        return_data=True,
    )
    return JsonResponse(
        {
            "success": success,
            "id": operacion.id,
            "tags_html": tags_html,
            "tags": tags,
            "tags_count": len(tags),
        },
        status=status,
    )


@login_required
@require_POST
def agregar_etiqueta_operacion(request, operacion_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        raise PermissionDenied("No tienes permisos para modificar las etiquetas de esta operacion.")
    if not _es_ajax(request):
        return JsonResponse({"success": False, "error": "Solicitud AJAX requerida."}, status=400)

    form = OperacionEtiquetaAssignForm(request.POST)
    if not form.is_valid():
        return _etiquetas_response(request, operacion, etiquetas_form=form, success=False, status=400)

    operacion.etiquetas.add(form.cleaned_data["etiqueta"])
    return _etiquetas_response(request, operacion)


@login_required
@require_POST
def crear_etiqueta_operacion(request, operacion_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        raise PermissionDenied("No tienes permisos para modificar las etiquetas de esta operacion.")
    if not _es_ajax(request):
        return JsonResponse({"success": False, "error": "Solicitud AJAX requerida."}, status=400)

    form = OperacionEtiquetaCreateForm(request.POST)
    if not form.is_valid():
        return _etiquetas_response(request, operacion, etiqueta_create_form=form, success=False, status=400)

    nombre = form.cleaned_data["nombre"]
    etiqueta = OperacionEtiqueta.objects.filter(nombre__iexact=nombre).first()
    if etiqueta is None:
        etiqueta = OperacionEtiqueta.objects.create(nombre=nombre, color=form.cleaned_data["color"])
    operacion.etiquetas.add(etiqueta)
    return _etiquetas_response(request, operacion)


@login_required
@require_POST
def quitar_etiqueta_operacion(request, operacion_id, etiqueta_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        raise PermissionDenied("No tienes permisos para modificar las etiquetas de esta operacion.")
    if not _es_ajax(request):
        return JsonResponse({"success": False, "error": "Solicitud AJAX requerida."}, status=400)

    etiqueta = get_object_or_404(OperacionEtiqueta, id=etiqueta_id)
    operacion.etiquetas.remove(etiqueta)
    return _etiquetas_response(request, operacion)


def _opciones_response(request, operacion, *, opciones_form=None, opcion_create_form=None, success=True, status=200):
    options_html, options = _render_opciones_section(
        request,
        operacion,
        opciones_form=opciones_form,
        opcion_create_form=opcion_create_form,
        return_data=True,
    )
    return JsonResponse(
        {
            "success": success,
            "id": operacion.id,
            "options_html": options_html,
            "options": options,
            "options_count": len(options),
        },
        status=status,
    )


def _elementos_accion_response_payload(request, operacion):
    operacion.refresh_from_db()
    elementos = _elementos_accion_queryset(operacion)
    return {
        "id": operacion.id,
        "section_html": _render_elementos_accion_section(request, operacion),
        "resumen": _elementos_accion_resumen(elementos),
    }


@login_required
@require_POST
def crear_elemento_accion(request, operacion_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        raise PermissionDenied("No tienes permisos para modificar esta operacion.")
    if not _es_ajax(request):
        return JsonResponse({"success": False, "error": "Solicitud AJAX requerida."}, status=400)

    form = OperacionElementoAccionCreateForm(request.POST)
    if not form.is_valid():
        return JsonResponse(
            {
                "success": False,
                "id": operacion.id,
                "errors": form.errors.get_json_data(escape_html=True),
            },
            status=400,
        )

    ultimo_orden = (
        operacion.elementos_accion.order_by("-orden", "-id")
        .values_list("orden", flat=True)
        .first()
    )
    elemento = form.save(commit=False)
    elemento.operacion = operacion
    elemento.orden = (ultimo_orden or 0) + 1
    elemento.save()

    payload = _elementos_accion_response_payload(request, operacion)
    payload.update(
        {
            "success": True,
            "elemento": {
                "id": elemento.id,
                "texto": elemento.texto,
                "completado": elemento.completado,
                "orden": elemento.orden,
            },
            "item_html": _render_elemento_accion_item(request, elemento),
        }
    )
    return JsonResponse(payload)


@login_required
@require_POST
def toggle_elemento_accion(request, elemento_id):
    elemento = get_object_or_404(
        OperacionElementoAccion.objects.select_related("operacion"),
        id=elemento_id,
        operacion__eliminado_en__isnull=True,
    )
    operacion = get_object_or_404(_operacion_queryset(), id=elemento.operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        raise PermissionDenied("No tienes permisos para modificar esta operacion.")
    if not _es_ajax(request):
        return JsonResponse({"success": False, "error": "Solicitud AJAX requerida."}, status=400)

    completado_raw = (request.POST.get("completado") or "").strip().lower()
    if completado_raw not in {"true", "false", "1", "0"}:
        return JsonResponse({"success": False, "error": "Valor de completado invalido."}, status=400)

    elemento.completado = completado_raw in {"true", "1"}
    elemento.save(update_fields=["completado", "fecha_actualizacion"])

    payload = _elementos_accion_response_payload(request, operacion)
    payload.update(
        {
            "success": True,
            "elemento": {
                "id": elemento.id,
                "texto": elemento.texto,
                "completado": elemento.completado,
                "orden": elemento.orden,
            },
        }
    )
    return JsonResponse(payload)


@login_required
@require_POST
def editar_elemento_accion(request, elemento_id):
    elemento = get_object_or_404(
        OperacionElementoAccion.objects.select_related("operacion"),
        id=elemento_id,
        operacion__eliminado_en__isnull=True,
    )
    operacion = get_object_or_404(_operacion_queryset(), id=elemento.operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        raise PermissionDenied("No tienes permisos para modificar esta operacion.")
    if not _es_ajax(request):
        return JsonResponse({"success": False, "error": "Solicitud AJAX requerida."}, status=400)

    form = OperacionElementoAccionUpdateForm(request.POST, instance=elemento)
    if not form.is_valid():
        payload = _elementos_accion_response_payload(request, operacion)
        payload.update(
            {
                "success": False,
                "elemento_id": elemento.id,
                "errors": form.errors.get_json_data(escape_html=True),
            }
        )
        return JsonResponse(payload, status=400)

    elemento = form.save()
    payload = _elementos_accion_response_payload(request, operacion)
    payload.update(
        {
            "success": True,
            "elemento": {
                "id": elemento.id,
                "texto": elemento.texto,
                "completado": elemento.completado,
                "orden": elemento.orden,
            },
            "item_html": _render_elemento_accion_item(request, elemento),
        }
    )
    return JsonResponse(payload)


@login_required
@require_POST
def eliminar_elemento_accion(request, elemento_id):
    elemento = get_object_or_404(
        OperacionElementoAccion.objects.select_related("operacion"),
        id=elemento_id,
        operacion__eliminado_en__isnull=True,
    )
    operacion = get_object_or_404(_operacion_queryset(), id=elemento.operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        raise PermissionDenied("No tienes permisos para modificar esta operacion.")
    if not _es_ajax(request):
        return JsonResponse({"success": False, "error": "Solicitud AJAX requerida."}, status=400)

    elemento_id = elemento.id
    elemento.delete()
    payload = _elementos_accion_response_payload(request, operacion)
    payload.update(
        {
            "success": True,
            "elemento_id": elemento_id,
        }
    )
    return JsonResponse(payload)


@login_required
@require_POST
def actualizar_opciones_operacion(request, operacion_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        raise PermissionDenied("No tienes permisos para modificar las opciones de esta operacion.")
    if not _es_ajax(request):
        return JsonResponse({"success": False, "error": "Solicitud AJAX requerida."}, status=400)

    form = OperacionOpcionesSectionForm(request.POST, instance=operacion)
    if not form.is_valid():
        return _opciones_response(request, operacion, opciones_form=form, success=False, status=400)

    operacion.opciones.set(form.cleaned_data["opciones"])
    return _opciones_response(request, operacion)


@login_required
@require_POST
def crear_opcion_operacion(request, operacion_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        raise PermissionDenied("No tienes permisos para modificar las opciones de esta operacion.")
    if not _es_ajax(request):
        return JsonResponse({"success": False, "error": "Solicitud AJAX requerida."}, status=400)

    form = OperacionOpcionCreateForm(request.POST)
    if not form.is_valid():
        return _opciones_response(request, operacion, opcion_create_form=form, success=False, status=400)

    opcion, _created = OperacionOpcion.objects.get_or_create(nombre=form.cleaned_data["nombre"])
    operacion.opciones.add(opcion)
    return _opciones_response(request, operacion)


@login_required
@require_POST
def quitar_opcion_operacion(request, operacion_id, opcion_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        raise PermissionDenied("No tienes permisos para modificar las opciones de esta operacion.")
    if not _es_ajax(request):
        return JsonResponse({"success": False, "error": "Solicitud AJAX requerida."}, status=400)

    opcion = get_object_or_404(OperacionOpcion, id=opcion_id)
    operacion.opciones.remove(opcion)
    return _opciones_response(request, operacion)


@login_required
@require_POST
def columna_crear(request):
    if not _puede_administrar_columna(request.user):
        raise PermissionDenied("No tienes permisos para crear columnas.")
    if not _es_ajax(request):
        return JsonResponse(
            {"ok": False, "errors": {"__all__": ["Solicitud invalida."]}},
            status=400,
        )
    form = OperacionColumnaCreateForm(request.POST)
    if not form.is_valid():
        return JsonResponse(
            {"ok": False, "errors": form.errors.get_json_data(escape_html=True)},
            status=400,
        )
    with transaction.atomic():
        _bloquear_catalogo_columnas()
        columna = form.save(commit=False)
        columna.codigo = _generar_codigo_columna(columna.nombre)
        columna.orden = _siguiente_orden_columna()
        columna.creada_por = request.user
        columna.save()
        form.save_m2m()
    html = render_to_string(
        "operaciones/_columna.html",
        {
            "columna": _column_context(columna=columna, items=[], count=0, loaded=0),
            "estados": _columnas_estado_choices(),
            "es_primera_columna": False,
            "today": timezone.localdate(),
        },
        request=request,
    )
    return JsonResponse(
        {
            "ok": True,
            "columna_id": columna.pk,
            "columna_codigo": columna.codigo,
            "nombre": columna.nombre,
            "html": html,
        },
        status=201,
    )


@login_required
@require_POST
def columna_editar(request, pk):
    columna = get_object_or_404(OperacionColumna, pk=pk, activa=True)
    if not _puede_administrar_columna(request.user, columna):
        raise PermissionDenied("No tienes permisos para modificar esta columna.")
    if not _es_ajax(request):
        return JsonResponse(
            {"ok": False, "errors": {"__all__": ["Solicitud invalida."]}},
            status=400,
        )
    form = OperacionColumnaUpdateForm(request.POST, instance=columna)
    if not form.is_valid():
        return JsonResponse(
            {"ok": False, "errors": form.errors.get_json_data(escape_html=True)},
            status=400,
        )
    with transaction.atomic():
        form.save()
    return JsonResponse(
        {
            "ok": True,
            "columna_id": columna.pk,
            "columna_codigo": columna.codigo,
            "nombre": columna.nombre,
            "visible_para_todos": columna.visible_para_todos,
            "usuarios_visibles_ids": list(columna.usuarios_visibles.values_list("id", flat=True)),
        }
    )


@login_required
@require_POST
def columna_reordenar(request):
    if not _puede_ordenar_columnas_globalmente(request.user):
        rechazo(request, "columna", 0, "permiso_reordenar")
        return JsonResponse({"ok": False, "error": "No tienes permisos."}, status=403)
    if not _es_ajax(request):
        return JsonResponse({"ok": False, "error": "Solicitud invalida."}, status=400)
    raw_ids = request.POST.getlist("columnas[]") or request.POST.getlist("columnas")
    if not raw_ids:
        return JsonResponse({"ok": False, "error": "Debes enviar columnas."}, status=400)
    if any(not value.isdigit() or int(value) <= 0 for value in raw_ids):
        return JsonResponse({"ok": False, "error": "IDs invalidos."}, status=400)
    ids = [int(value) for value in raw_ids]
    if len(ids) != len(set(ids)):
        return JsonResponse({"ok": False, "error": "IDs duplicados."}, status=400)
    with transaction.atomic():
        _bloquear_catalogo_columnas()
        columnas = list(OperacionColumna.objects.select_for_update().filter(activa=True).order_by("id"))
        actual = sorted(columnas, key=lambda c: (c.orden, c.pk))
        visibles = {c.pk for c in actual if _puede_ver_columna(request.user, c)}
        if set(ids) != visibles:
            return JsonResponse({"ok": False, "error": "Se requiere el orden visible completo."}, status=400)
        nuevos_visibles = iter(ids)
        orden_completo = [next(nuevos_visibles) if c.pk in visibles else c.pk for c in actual]
        version = _version_columnas(actual)
        if request.POST.get("version") != version:
            transaction.set_rollback(True)
            # El rechazo se registra después de salir de la transacción.
            conflict = True
        else:
            conflict = False
            # El mismo orden no provoca escrituras, incluso si hay huecos.
            if orden_completo != [c.pk for c in actual] or [c.orden for c in actual] != list(range(1, len(actual) + 1)):
                por_id = {c.pk: c for c in columnas}
                for orden, columna_id in enumerate(orden_completo, start=1):
                    columna = por_id[columna_id]
                    if columna.orden != orden:
                        columna.orden = orden
                        columna._audit_tipo = "reordenar"
                        columna.save(update_fields=["orden"])
            version = _version_columnas(sorted(columnas, key=lambda c: (c.orden, c.pk)))
    if conflict:
        rechazo(request, "columna", 0, "conflicto_reordenar")
        return JsonResponse({"ok": False, "error": "El tablero cambió; recárgalo."}, status=409)
    return JsonResponse({"ok": True, "version": version})


@login_required
@require_POST
def columna_eliminar(request, pk):
    if not _es_ajax(request):
        return JsonResponse({"ok": False, "error": "Solicitud invalida."}, status=400)
    columna = get_object_or_404(OperacionColumna, pk=pk, activa=True)
    if not _puede_administrar_columna(request.user, columna):
        rechazo(request, "columna", pk, "permiso_eliminar")
        raise PermissionDenied("No tienes permisos para eliminar esta columna.")
    if _es_columna_base(columna):
        return JsonResponse(
            {
                "ok": False,
                "error": "Esta columna base no puede eliminarse porque tiene dependencias criticas.",
            },
            status=400,
        )
    activas = _columnas_activas()
    if len(activas) <= 1:
        return JsonResponse(
            {"ok": False, "error": "No puedes eliminar la ultima columna activa."},
            status=400,
        )
    operaciones_qs = Operacion.objects.filter(
        Q(columna=columna) | Q(columna__isnull=True, estado=columna.codigo),
        eliminado_en__isnull=True,
    )
    destino_id = (request.POST.get("columna_destino_id") or "").strip()
    operaciones_qs = Operacion.objects.filter(
        Q(columna=columna) | Q(columna__isnull=True, estado=columna.codigo),
        eliminado_en__isnull=True,
    )
    total_operaciones = operaciones_qs.count()
    if total_operaciones > 0:
        if not destino_id.isdigit():
            return JsonResponse(
                {"ok": False, "error": "Debes seleccionar una columna destino."},
                status=400,
            )
        if int(destino_id) == columna.pk:
            return JsonResponse(
                {"ok": False, "error": "La columna destino debe ser distinta."},
                status=400,
            )
        destino = get_object_or_404(OperacionColumna, pk=int(destino_id), activa=True)
        if not _puede_ver_columna(request.user, destino):
            rechazo(request, "columna", pk, "permiso_columna_destino")
            return JsonResponse({"ok": False, "error": "No tienes acceso a la columna destino."}, status=403)
    else:
        destino = None
    try:
        with transaction.atomic():
            _bloquear_catalogo_columnas()
            if destino is not None:
                for operacion in operaciones_qs:
                    operacion.columna = destino
                    operacion.estado = destino.codigo
                    operacion.save(update_fields=["columna", "estado"])
                    try:
                        crear_copia_flete_desde_operacion(
                            operacion, creado_por=request.user
                        )
                    except CuentaGastosFleteTransferError as exc:
                        transaction.set_rollback(True)
                        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
                    if operacion.estado == Operacion.Estado.SOLICITUD_CUENTA_GASTOS:
                        try:
                            crear_cuenta_gastos_desde_operacion_si_corresponde(
                                operacion,
                                creado_por=request.user,
                            )
                        except CuentaGastosTransferError as exc:
                            transaction.set_rollback(True)
                            return JsonResponse({"ok": False, "error": str(exc)}, status=400)
            columna.activa = False
            columna.save(update_fields=["activa", "fecha_actualizacion"])
            for orden, otra in enumerate(OperacionColumna.objects.filter(activa=True).order_by("orden", "id"), start=1):
                if otra.orden != orden:
                    otra.orden = orden
                    otra._audit_tipo = "reordenar_indirecto"
                    otra.save(update_fields=["orden"])
    except ValueError as exc:
        logger.warning(
            "No se pudo reasignar operaciones al eliminar columna %s: %s",
            columna.pk,
            exc,
        )
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    response_data = {"ok": True, "columna_id": columna.pk}
    if destino is not None:
        response_data.update(
            {
                "moved_count": total_operaciones,
                "columna_destino_id": destino.pk,
                "columna_destino_codigo": destino.codigo,
            }
        )
    return JsonResponse(response_data)

@login_required
@require_POST
def eliminar_operacion(request, operacion_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        raise PermissionDenied("No tienes permisos para eliminar esta operación.")
    with transaction.atomic():
        enviar_a_papelera(operacion, request.user)

    if _es_ajax(request):
        return JsonResponse({
            "success": True,
            "ok": True,
            "redirect": True,
            "id": operacion_id,
            "message": "La tarjeta se envió a la papelera correctamente.",
        })

    messages.success(request, "La tarjeta se envió a la papelera correctamente.")
    return redirect("operaciones:panel_operaciones")


@login_required
@require_POST
def tarjeta_pegar(request, columna_id):
    if not _es_ajax(request):
        return JsonResponse({"ok": False, "error": "Solicitud invalida."}, status=400)
    
    import json
    if request.content_type == "application/json":
        try:
            data = json.loads(request.body)
            raw_tarjeta_id = str(data.get("tarjeta_id", "")).strip()
            modulo = str(data.get("modulo", "")).strip()
        except json.JSONDecodeError:
            raw_tarjeta_id = ""
            modulo = ""
    else:
        raw_tarjeta_id = (request.POST.get("tarjeta_id") or "").strip()
        modulo = (request.POST.get("modulo") or "").strip()

    if modulo and modulo != "operaciones":
        return JsonResponse(
            {"ok": False, "error": "Solo se permite copiar tarjetas de operaciones."},
            status=400,
        )
        
    if not raw_tarjeta_id.isdigit() or int(raw_tarjeta_id) <= 0:
        return JsonResponse({"ok": False, "error": "Tarjeta invalida."}, status=400)

    columna_destino = get_object_or_404(OperacionColumna, pk=columna_id, activa=True)
    if not _puede_ver_columna(request.user, columna_destino):
        return JsonResponse({"ok": False, "error": "No tienes acceso a la columna destino."}, status=403)
    operacion_original = get_object_or_404(_operacion_queryset(), pk=int(raw_tarjeta_id))

    if not _puede_modificar_operacion(request.user, operacion_original):
        return JsonResponse({"ok": False, "error": "No autorizado."}, status=403)

    with transaction.atomic():
        # Clonar la instancia principal sin prefetch para no arrastrar la caché de M2M
        nueva_operacion = get_object_or_404(Operacion, pk=int(raw_tarjeta_id))
        nueva_operacion.pk = None
        
        # Modificar campos identificativos
        nueva_operacion.titulo = f"{operacion_original.titulo} - Copia"[:255]
        nueva_operacion.columna = columna_destino
        nueva_operacion.estado = columna_destino.codigo
        nueva_operacion.creado_por = request.user
        nueva_operacion.fecha_creacion = timezone.now()
        
        # Setear a None relaciones OneToOne
        nueva_operacion.referencia_origen = None
        
        # Guardar la nueva instancia principal
        nueva_operacion.save()

        # Copiar relaciones ManyToMany
        nueva_operacion.asignados.set(operacion_original.asignados.all())
        nueva_operacion.etiquetas.set(operacion_original.etiquetas.all())
        nueva_operacion.opciones.set(operacion_original.opciones.all())
        cuenta_gastos_obj = None
        cuenta_gastos_creada = False
        if nueva_operacion.estado == Operacion.Estado.SOLICITUD_CUENTA_GASTOS:
            try:
                cuenta_gastos_obj, cuenta_gastos_creada = crear_cuenta_gastos_desde_operacion_si_corresponde(
                    nueva_operacion, creado_por=request.user
                )
            except CuentaGastosTransferError as exc:
                transaction.set_rollback(True)
                return JsonResponse({"ok": False, "error": str(exc)}, status=400)
        try:
            crear_copia_flete_desde_operacion(
                nueva_operacion, creado_por=request.user
            )
        except CuentaGastosFleteTransferError as exc:
            transaction.set_rollback(True)
            return JsonResponse({"ok": False, "error": str(exc)}, status=400)
        garantia_obj = None
        garantia_creada = False

    return JsonResponse(
        {
            "ok": True,
            "tarjeta_id": nueva_operacion.pk,
            "columna_id": columna_destino.pk,
            "html": _render_card_html(request, nueva_operacion),
            "estado": nueva_operacion.estado,
            "column_count": _column_count(columna_destino),
            "garantia_creada": garantia_creada,
            "garantia_id": garantia_obj.pk if garantia_obj else None,
            "cuenta_gastos_creada": cuenta_gastos_creada,
            "cuenta_gastos_id": cuenta_gastos_obj.pk if cuenta_gastos_obj else None,
        },
        status=201,
    )


def crear_opcion(*args, **kwargs): pass

@login_required
@require_POST
def crear_etiqueta(request):
    form = OperacionEtiquetaCreateForm(request.POST)
    if not form.is_valid(): return JsonResponse({"ok": False, "errors": form.errors}, status=400)
    etiqueta = OperacionEtiqueta.objects.create(**form.cleaned_data)
    return JsonResponse({"ok": True, "id": etiqueta.pk, "nombre": etiqueta.nombre, "color": etiqueta.color})

@login_required
@require_POST
def editar_etiqueta(request, etiqueta_id):
    if not request.user.is_staff: raise PermissionDenied("No tienes permisos para administrar etiquetas.")
    etiqueta = get_object_or_404(OperacionEtiqueta, pk=etiqueta_id, eliminado_en__isnull=True)
    form = OperacionEtiquetaCreateForm(request.POST)
    if not form.is_valid(): return JsonResponse({"ok": False, "errors": form.errors}, status=400)
    for field, value in form.cleaned_data.items(): setattr(etiqueta, field, value)
    etiqueta.save(update_fields=["nombre", "color"])
    return JsonResponse({"ok": True, "id": etiqueta.pk, "nombre": etiqueta.nombre, "color": etiqueta.color})

@login_required
@require_POST
def eliminar_etiqueta(request, etiqueta_id):
    if not request.user.is_staff: raise PermissionDenied("No tienes permisos para administrar etiquetas.")
    etiqueta = get_object_or_404(OperacionEtiqueta, pk=etiqueta_id, eliminado_en__isnull=True)
    enviar_a_papelera(etiqueta, request.user)
    return JsonResponse({"ok": True, "id": etiqueta.pk})

@login_required
@require_POST
def solicitar_factura_anticipo(request, operacion_id):
    operacion = get_object_or_404(_operacion_queryset(), pk=operacion_id)
    if es_solo_lectura(request.user) or not _puede_modificar_operacion(request.user, operacion):
        return JsonResponse({"ok": False, "error": "No tienes permisos."}, status=403)
    if not operacion_elegible_para_anticipo(operacion):
        return JsonResponse(
            {"ok": False, "error": "La operación no tiene una referencia válida de tipo 5 o 6."},
            status=400,
        )
    try:
        cuenta, creada = crear_copia_anticipo_desde_operacion(
            operacion, creado_por=request.user,
        )
    except CuentaGastosTransferError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    return JsonResponse({
        "ok": True, "creada": creada, "cuenta_gastos_id": cuenta.pk,
        "message": ("Solicitud enviada a Cuenta de Gastos." if creada
                    else "La factura por anticipo ya fue solicitada."),
    })


@login_required
@require_POST
def mover_operacion(request, operacion_id):
    operacion = get_object_or_404(_operacion_queryset(), id=operacion_id)
    if not _puede_modificar_operacion(request.user, operacion):
        rechazo(request, "operacion", operacion_id, "permiso_mover")
        return JsonResponse({"ok": False, "status": "error", "error": "No tienes permisos."}, status=403)
    estado = request.POST.get("estado")
    destino = _buscar_columna_activa_por_codigo(estado) if estado else None
    if not destino:
        return JsonResponse({"ok": False, "status": "error", "error": "Estado inválido."}, status=400)
    if request.POST.get("columna_id") and request.POST["columna_id"] != str(destino.pk):
        return JsonResponse({"ok": False, "status": "error", "error": "Columna y estado no coinciden."}, status=400)
    if not _puede_ver_columna(request.user, destino):
        rechazo(request, "operacion", operacion_id, "permiso_columna_destino")
        return JsonResponse({"ok": False, "status": "error", "error": "No tienes acceso a la columna destino."}, status=403)
    if operacion.columna and not _puede_ver_columna(request.user, operacion.columna):
        rechazo(request, "operacion", operacion_id, "permiso_columna_origen")
        return JsonResponse({"ok": False, "status": "error", "error": "No tienes acceso a la columna origen."}, status=403)

    # El índice visual del navegador nunca se acepta como posición global.
    if "posicion" in request.POST:
        return JsonResponse({"ok": False, "error": "Usa identificadores de tarjetas vecinas."}, status=400)
    def id_opcional(nombre):
        valor = request.POST.get(nombre, "")
        if not valor:
            return None
        if not valor.isdigit() or int(valor) <= 0:
            raise ValueError(nombre)
        return int(valor)
    try:
        anterior_id = id_opcional("anterior_id")
        siguiente_id = id_opcional("siguiente_id")
    except ValueError:
        return JsonResponse({"ok": False, "error": "Vecino inválido."}, status=400)
    if operacion_id in (anterior_id, siguiente_id) or (anterior_id and anterior_id == siguiente_id):
        return JsonResponse({"ok": False, "error": "Vecinos inválidos."}, status=400)
    # El orden de estas columnas lo determina la fecha, no la posición.
    # Los vecinos visibles (y filtrados) no representan el orden posicional global.
    if destino.codigo in SPECIAL_COLUMN_DATE_ORDERING:
        if operacion.columna_id == destino.pk:
            return JsonResponse({"ok": False, "error": "Esta columna se ordena por fecha; edita ETD o ETA."}, status=409)
        anterior_id = siguiente_id = None
    if (not anterior_id and not siguiente_id and not request.POST.get("origen_version")
            and operacion.columna_id == destino.pk):
        return JsonResponse({"ok": True, "status": "ok", "id": operacion_id,
                             "estado": destino.codigo, "estado_label": destino.nombre,
                             "columna_id": destino.pk, "columna_codigo": destino.codigo,
                             "cuenta_gastos_creada": False, "cuenta_gastos_id": None,
                             "cuenta_gastos_flete_creada": False, "cuenta_gastos_flete_id": None,
                             "garantia_creada": False, "garantia_id": None})

    conflicto = False
    with transaction.atomic():
        ids_columna = sorted({pk for pk in (operacion.columna_id, destino.pk) if pk})
        columnas = {c.pk: c for c in OperacionColumna.objects.select_for_update().filter(pk__in=ids_columna).order_by("pk")}
        bloqueadas = {o.pk: o for o in Operacion.objects.select_for_update().filter(
            eliminado_en__isnull=True).filter(Q(columna_id__in=ids_columna) |
            Q(columna__isnull=True, estado__in=[c.codigo for c in columnas.values()])).order_by("pk")}
        actual = bloqueadas.get(operacion_id)
        origen = columnas.get(actual.columna_id) if actual else None
        if not actual or not _puede_modificar_operacion(request.user, actual):
            conflicto = True
        elif request.POST.get("origen_estado") and request.POST["origen_estado"] != actual.estado:
            conflicto = True
        elif request.POST.get("origen_columna_id") and request.POST["origen_columna_id"] != str(actual.columna_id or ""):
            conflicto = True
        elif request.POST.get("origen_version") and origen and request.POST["origen_version"] != str(origen.movimientos_version):
            conflicto = True
        elif request.POST.get("destino_version") and request.POST["destino_version"] != str(columnas[destino.pk].movimientos_version):
            conflicto = True
        if conflicto:
            transaction.set_rollback(True)
        else:
            destino = columnas[destino.pk]
            lista = sorted((o for o in bloqueadas.values() if o.columna_id == destino.pk or
                           (o.columna_id is None and o.estado == destino.codigo)),
                          key=lambda o: (o.posicion, -o.fecha_creacion.timestamp(), -o.pk))
            orden_original = [o.pk for o in lista]
            lista = [o for o in lista if o.pk != operacion_id]
            ids = [o.pk for o in lista]
            if (anterior_id and anterior_id not in ids) or (siguiente_id and siguiente_id not in ids):
                conflicto = True
            elif anterior_id and siguiente_id and ids.index(anterior_id) >= ids.index(siguiente_id):
                conflicto = True
            if conflicto:
                transaction.set_rollback(True)
            else:
                indice = ids.index(anterior_id) + 1 if anterior_id else (ids.index(siguiente_id) if siguiente_id else (ids.index(operacion_id) if operacion_id in ids else len(ids)))
                lista.insert(indice, actual)
                cambio_real = actual.columna_id != destino.pk or [o.pk for o in lista] != orden_original
                if cambio_real:
                    from cuenta_gastos.models import CuentaGastos
                    antes_existia = CuentaGastos.objects.filter(operacion_origen=actual).exists()
                    cambia_columna = actual.columna_id != destino.pk
                    cuenta_flete_obj = None
                    cuenta_flete_creada = False
                    posiciones_nuevas = {}
                    if not cambia_columna and len({o.posicion for o in lista}) == len(lista):
                        posiciones_previas = [bloqueadas[pk].posicion for pk in orden_original]
                        posiciones_nuevas = {op.pk: posiciones_previas[i] for i, op in enumerate(lista)}
                    else:
                        existentes = [op for op in lista if op.pk != actual.pk]
                        if len({op.posicion for op in existentes}) == len(existentes):
                            if indice == len(existentes):
                                posiciones_nuevas[actual.pk] = existentes[-1].posicion + 1 if existentes else 0
                            elif indice == 0 and existentes[0].posicion > 0:
                                posiciones_nuevas[actual.pk] = existentes[0].posicion - 1
                            elif indice > 0 and existentes[indice].posicion - existentes[indice - 1].posicion > 1:
                                posiciones_nuevas[actual.pk] = existentes[indice - 1].posicion + 1
                            else:
                                posiciones_nuevas[actual.pk] = existentes[indice].posicion
                                for op in existentes[indice:]:
                                    posiciones_nuevas[op.pk] = op.posicion + 1
                        else:
                            # Datos heredados ambiguos: conservar el orden estable y normalizar.
                            posiciones_nuevas = {op.pk: i for i, op in enumerate(lista)}
                    for op in lista:
                        nueva_posicion = posiciones_nuevas.get(op.pk, op.posicion)
                        if op.posicion != nueva_posicion or (op.pk == actual.pk and cambia_columna):
                            op.posicion = nueva_posicion
                            op._audit_tipo = "mover" if op.pk == actual.pk else "desplazamiento"
                            if op.pk == actual.pk:
                                op.estado, op.columna = destino.codigo, destino
                                op.save(update_fields=["estado", "columna", "posicion"])
                            else:
                                op.save(update_fields=["posicion"])
                    try:
                        crear_cuenta_gastos_desde_operacion_si_corresponde(actual, creado_por=request.user)
                        if cambia_columna:
                            cuenta_flete_obj, cuenta_flete_creada = crear_copia_flete_desde_operacion(actual, creado_por=request.user)
                    except (CuentaGastosTransferError, CuentaGastosFleteTransferError) as exc:
                        transaction.set_rollback(True)
                        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
                    for columna in columnas.values():
                        columna.movimientos_version += 1
                        columna.save(update_fields=["movimientos_version"])
                    cuenta_gastos_obj = CuentaGastos.objects.filter(operacion_origen=actual).first()
                    cuenta_gastos_creada = bool(cuenta_gastos_obj and not antes_existia)
                    if cuenta_gastos_creada and cuenta_gastos_obj.creado_por_id != request.user.pk:
                        cuenta_gastos_obj.creado_por = request.user
                        cuenta_gastos_obj.save(update_fields=["creado_por"])
                else:
                    cuenta_gastos_obj = None
                    cuenta_gastos_creada = False
                    cuenta_flete_obj = None
                    cuenta_flete_creada = False
    if conflicto:
        rechazo(request, "operacion", operacion_id, "conflicto_mover")
        return JsonResponse({"ok": False, "error": "El tablero cambió; recárgalo."}, status=409)
    return JsonResponse({"ok": True, "status": "ok", "id": operacion_id,
                         "estado": destino.codigo, "estado_label": destino.nombre,
                         "columna_id": destino.pk, "columna_codigo": destino.codigo,
                         "cuenta_gastos_creada": cuenta_gastos_creada,
                         "cuenta_gastos_id": cuenta_gastos_obj.pk if cuenta_gastos_obj else None,
                         "cuenta_gastos_flete_creada": cuenta_flete_creada,
                         "cuenta_gastos_flete_id": cuenta_flete_obj.pk if cuenta_flete_obj else None,
                         "garantia_creada": False, "garantia_id": None})

