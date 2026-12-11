import csv
import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from unicodedata import normalize

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, transaction
from django.db.models import Count, DecimalField, Exists, ExpressionWrapper, F, IntegerField, OuterRef, Q, Subquery, Value, Case, When, Sum
from django.db.models.functions import Cast, Coalesce, Concat, Length, Substr
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from openpyxl import Workbook
from openpyxl.styles import Font
from urllib.parse import urlencode

from clientes.models import Cliente
from solicitudes_app.trash import enviar_a_papelera

from .forms import (
    CLIENTE_NUEVO_LABEL,
    CLIENTE_NUEVO_VALUE,
    CotizacionForm,
    CrearUsuarioForm,
    EditarUsuarioForm,
    ReferenciaForm,
    SolicitudForm,
)
from .models import Cotizacion, Referencia, Solicitud, MovimientoReferencia, FacturaReferencia
from .services import (
    aplicar_estados_vigentes_cotizaciones,
    obtener_datos_panel_desde_solicitud,
    obtener_initial_referencia_desde_solicitud,
)
from .permissions import ROL_ADMIN, aplicar_rol, es_solo_lectura, rol_de_usuario

ESTADOS_SIGUIENTES = {
    "Pendiente": "Cumplido",
    "Cumplido": "Pendiente",
    "No cumplido": "Fuera de plazo",
    "Fuera de plazo": "No cumplido",
}

TIPOS_TRANSPORTE = {"aereo", "maritimo", "terrestre"}
MAX_ADMIN_USERS = 6
USUARIOS_PAGE_SIZE = 25
RECENT_DUPLICATE_WINDOW_SECONDS = 30

# (ID del catálogo, nombre verificado, nombres alternativos confirmados).
# El nombre protege contra IDs que correspondan a otro cliente en una base local.
ALIASES_CLIENTES_CONFIRMADOS = (
    (65, "AP MASCARILLAS", ("AP MASCARILLAS SA DE CV",)),
)


def _es_admin(user):
    return user.is_superuser


def _requiere_admin(user):
    if not _es_admin(user):
        raise PermissionDenied("No tienes permisos para esta acción.")


def _rol_usuario(user):
    if not user or not user.is_authenticated:
        return ""
    return "admin" if user.is_superuser else "ejecutivo"


def puede_crear(user):
    if not user or not user.is_authenticated:
        return False
    rol = _rol_usuario(user)
    if rol:
        setattr(user, "rol", rol)
    if user.has_perm("solicitudes.add_referencia"):
        return True
    return rol in {"admin", "ejecutivo"}


def _puede_convertir_solicitud(user, solicitud):
    # ``puede_crear`` es la regla ya usada por Referencias: permite a los
    # administradores y ejecutivos autenticados, sin depender del asignado.
    return puede_crear(user)


def _solicitudes_activas():
    return Solicitud.objects.filter(eliminado_en__isnull=True)


def _clave_insignia_cliente(nombre):
    # La puntuación y los acentos son parte del nombre; solo se eliminan
    # separadores invisibles y se uniforman los espacios y el caso.
    texto = normalize("NFC", nombre or "")
    texto = texto.translate({ord(caracter): None for caracter in "\u200b\u2060\ufeff"})
    return " ".join(texto.split()).casefold()


def _clasificar_clientes_solicitudes(solicitudes):
    pendientes = [solicitud for solicitud in solicitudes if solicitud.cliente_catalogo_id is None]
    if pendientes:
        ids_por_nombre = {}
        for cliente_id, nombre, empresa in Cliente.objects.values_list("pk", "nombre", "empresa"):
            for valor in (nombre, empresa, f"{nombre} ({empresa})" if empresa else ""):
                clave = _clave_insignia_cliente(valor)
                if clave:
                    ids_por_nombre.setdefault(clave, set()).add(cliente_id)
            for id_confirmado, nombre_confirmado, aliases in ALIASES_CLIENTES_CONFIRMADOS:
                if cliente_id == id_confirmado and _clave_insignia_cliente(nombre) == _clave_insignia_cliente(nombre_confirmado):
                    for alias in aliases:
                        ids_por_nombre.setdefault(_clave_insignia_cliente(alias), set()).add(cliente_id)
    else:
        ids_por_nombre = {}
    for solicitud in solicitudes:
        solicitud.es_cliente_recurrente = bool(
            solicitud.cliente_catalogo_id
            or ids_por_nombre.get(_clave_insignia_cliente(solicitud.cliente))
        )


def _cotizaciones_activas():
    return Cotizacion.objects.filter(eliminado_en__isnull=True)


def _referencias_activas():
    return Referencia.objects.filter(eliminado_en__isnull=True)


def _puede_restaurar_solicitud(user, solicitud):
    return bool(user.is_authenticated and (_es_admin(user) or solicitud.ejecutivo_id == user.id))


def _puede_restaurar_cotizacion(user, cotizacion):
    return bool(user.is_authenticated and (_es_admin(user) or cotizacion.ejecutivo_id == user.id))


def _puede_restaurar_referencia(user, referencia):
    return bool(user.is_authenticated and (_es_admin(user) or referencia.ejecutivo_id == user.id or puede_crear(user)))


def _asignar_estados_por_transporte(solicitud):
    solicitud.estado_aereo = "Pendiente" if solicitud.aerea else None
    solicitud.estado_maritimo = "Pendiente" if solicitud.maritima else None
    solicitud.estado_terrestre = "Pendiente" if solicitud.terrestre else None


def _solicitud_duplicada_reciente(solicitud):
    if solicitud.pk:
        return False
    limite = timezone.now() - timedelta(seconds=RECENT_DUPLICATE_WINDOW_SECONDS)
    return _solicitudes_activas().filter(
        anio=solicitud.anio,
        cliente=solicitud.cliente,
        fecha_recepcion=solicitud.fecha_recepcion,
        fecha_entrega=solicitud.fecha_entrega,
        tipo=solicitud.tipo,
        ejecutivo_id=solicitud.ejecutivo_id,
        aerea=solicitud.aerea,
        maritima=solicitud.maritima,
        terrestre=solicitud.terrestre,
        creado__gte=limite,
    ).exists()


def _cotizacion_duplicada_reciente(cotizacion):
    if cotizacion.pk:
        return False
    limite = timezone.now() - timedelta(seconds=RECENT_DUPLICATE_WINDOW_SECONDS)
    return _cotizaciones_activas().filter(
        anio=cotizacion.anio,
        cliente=cotizacion.cliente,
        fecha_solicitud=cotizacion.fecha_solicitud,
        fecha_envio=cotizacion.fecha_envio,
        tipo=cotizacion.tipo,
        ejecutivo_id=cotizacion.ejecutivo_id,
        tiempo_entrega=cotizacion.tiempo_entrega,
        aerea=cotizacion.aerea,
        maritima=cotizacion.maritima,
        terrestre=cotizacion.terrestre,
        creado__gte=limite,
    ).exists()


def _valor_excel(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Sí" if value else "No"
    return str(value)


def _primer_nombre_ejecutivo(user):
    if not user:
        return ""
    first_name = (user.first_name or "").strip()
    if first_name:
        return first_name.split()[0]
    return (user.username or "").strip()


def _respuesta_excel(nombre_archivo, headers, rows):
    timestamp = timezone.now().strftime("%Y%m%d_%H%M")

    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Resumen"

    worksheet.append(headers)
    for cell in worksheet[1]:
        cell.font = Font(bold=True)

    for row in rows:
        worksheet.append([_valor_excel(value) for value in row])

    for column_cells in worksheet.columns:
        max_length = max(len(str(cell.value or "")) for cell in column_cells)
        worksheet.column_dimensions[column_cells[0].column_letter].width = min(max_length + 2, 60)

    output = BytesIO()
    workbook.save(output)
    output.seek(0)

    response = HttpResponse(
        output.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="{nombre_archivo}_{timestamp}.xlsx"'
    return response


def _contexto_clientes(request):
    # Cargar todos los clientes sin filtros adicionales para el selector.
    clientes = Cliente.objects.all().order_by("nombre", "empresa")
    cliente_nuevo_url = f"{reverse('cliente_crear')}?{urlencode({'next': request.get_full_path()})}"
    return {
        "clientes": clientes,
        "cliente_nuevo_label": CLIENTE_NUEVO_LABEL,
        "cliente_nuevo_url": cliente_nuevo_url,
        "cliente_nuevo_value": CLIENTE_NUEVO_VALUE,
    }


def _safe_next_url(request, default_name):
    next_url = (request.POST.get("next") or request.GET.get("next") or "").strip()
    if next_url and url_has_allowed_host_and_scheme(
        url=next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return next_url
    return reverse(default_name)


def _pagination_items(page_obj, radius=2):
    total_pages = page_obj.paginator.num_pages
    visible_pages = {
        1,
        total_pages,
        *range(
            max(1, page_obj.number - radius),
            min(total_pages, page_obj.number + radius) + 1,
        ),
    }
    items = []
    previous = None
    for page_number in sorted(visible_pages):
        if previous is not None and page_number - previous > 1:
            items.append(None)
        items.append(page_number)
        previous = page_number
    return items


def _normalizar_texto(valor):
    texto = normalize("NFKD", str(valor or "")).encode("ascii", "ignore").decode("ascii")
    return " ".join(texto.strip().lower().split())


def _detectar_delimitador(contenido):
    muestra = contenido[:4096]
    try:
        return csv.Sniffer().sniff(muestra, delimiters=",;|	").delimiter
    except csv.Error:
        return ";"


def _leer_csv_subido(archivo):
    bruto = archivo.read()
    for encoding in ("utf-8-sig", "latin-1"):
        try:
            contenido = bruto.decode(encoding)
            break
        except UnicodeDecodeError:
            contenido = None
    if contenido is None:
        raise ValueError("No se pudo leer el archivo CSV con codificaciones soportadas.")

    delimitador = _detectar_delimitador(contenido)
    filas = list(csv.reader(contenido.splitlines(), delimiter=delimitador))
    if not filas:
        raise ValueError("El CSV está vacío.")
    return filas


def _fila_parece_encabezado(row, claves):
    if not row:
        return False
    celdas = [_normalizar_texto(celda) for celda in row if str(celda).strip()]
    if not celdas:
        return False
    coincidencias = 0
    for celda in celdas:
        for clave in claves:
            if celda == clave or celda.startswith(clave):
                coincidencias += 1
                break
    return coincidencias >= 2


def _obtener_filas_datos(filas, claves_encabezado):
    if not filas:
        return []
    return filas[1:] if _fila_parece_encabezado(filas[0], claves_encabezado) else filas


def _extraer_consecutivo(texto):
    match = re.search(r"(\d+)$", str(texto or "").strip())
    return int(match.group(1)) if match else 0


def _normalizar_consecutivo(texto):
    return re.sub(r"[^A-Za-z0-9]", "", str(texto or "").upper())


def _buscar_indice(headers, aliases, default=None):
    encabezados = [_normalizar_texto(h) for h in headers]
    aliases_norm = [_normalizar_texto(alias) for alias in aliases]
    for idx, encabezado in enumerate(encabezados):
        if any(alias in encabezado for alias in aliases_norm):
            return idx
    return default


def _valor_columna(row, index):
    if index is None:
        return ""
    return row[index].strip() if index < len(row) else ""


def _parse_fecha(valor):
    texto = str(valor or "").strip()
    if not texto:
        return None
    for formato in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%m-%y", "%d/%m/%y"):
        try:
            return datetime.strptime(texto, formato).date()
        except ValueError:
            continue
    return None


def _parse_anio(valor):
    texto = str(valor or "").strip()
    if texto.isdigit() and len(texto) == 4:
        return int(texto)
    return None


def _parse_estado_transporte(valor):
    texto = _normalizar_texto(valor)
    if not texto:
        return False, None
    estados = {
        "pendiente": "Pendiente",
        "cumplido": "Cumplido",
        "no cumplido": "No cumplido",
        "fuera de plazo": "Fuera de plazo",
    }
    return True, estados.get(texto, "Pendiente")


def _resolver_usuario(valor):
    texto = str(valor or "").strip()
    if not texto:
        return None
    return (
        User.objects.filter(username__iexact=texto).first()
        or User.objects.filter(email__iexact=texto).first()
        or User.objects.filter(first_name__iexact=texto).first()
    )


def _anio_desde_codigo(codigo, prefijo):
    texto = _normalizar_texto(codigo).replace(" ", "")
    if not texto.startswith(prefijo):
        return None
    sufijo = texto[len(prefijo): len(prefijo) + 2]
    if sufijo.isdigit():
        return 2000 + int(sufijo)
    return None


def _normalizar_servicio(valor):
    limpio = _normalizar_texto(valor).replace("-", " ").replace("_", " ")
    limpio = " ".join(limpio.split())
    candidatos = {
        "importacion": "importacion",
        "exportacion": "exportacion",
        "servicios transporte": "servicios_transporte",
        "servicios y transporte": "servicios_transporte",
        "servicios consultoria": "servicios_consultoria",
        "comercializador importacion": "comercializador_importacion",
        "comercializadora importacion": "comercializador_importacion",
        "comercializador exportacion": "comercializador_exportacion",
        "comercializadora exportacion": "comercializador_exportacion",
    }
    return candidatos.get(limpio, limpio.replace(" ", "_"))


def _servicio_formulario_desde_csv(valor):
    texto = _normalizar_texto(valor)
    if "export" in texto:
        return "exportacion"
    if "consult" in texto:
        return "servicios_consultoria"
    if "transporte" in texto or "servicio" in texto:
        return "servicios_transporte"
    if "comercializador" in texto or "comercializadora" in texto:
        if "export" in texto:
            return "comercializador_exportacion"
        return "comercializador_importacion"
    return "importacion"


def _servicio_referencia_normalizado(valor):
    servicio = _normalizar_servicio(valor)
    if servicio in ReferenciaForm.CODIGOS_OPERACION:
        return servicio
    return _servicio_formulario_desde_csv(valor)


def _generar_referencia(fecha, servicio):
    codigo = ReferenciaForm.CODIGOS_OPERACION.get(servicio)
    if not codigo:
        return None
    anio_corto = fecha.strftime("%y")
    prefijo_anio = f"{ReferenciaForm.PREFIJO_EMPRESA}{anio_corto}"
    prefijo = f"{prefijo_anio}{codigo}"
    referencias = Referencia.objects.filter(referencia__startswith=prefijo_anio).values_list("referencia", flat=True)
    ultimo = 0
    patron = re.compile(rf"^{re.escape(prefijo_anio)}\d(\d{{3}})$")
    for referencia in referencias:
        match = patron.match(str(referencia).strip().upper())
        if match:
            ultimo = max(ultimo, int(match.group(1)))
    return f"{prefijo}{ultimo + 1:03d}"


def _importar_solicitudes_desde_filas(filas):
    headers = filas[0] if filas else []
    data_rows = _obtener_filas_datos(
        filas,
        ["sg", "cliente", "fecha", "tipo", "ejecutivo", "solicitud"],
    )
    sg_idx = _buscar_indice(headers, ["sg", "numero de solicitud", "solicitud"], default=0)
    cliente_idx = _buscar_indice(headers, ["cliente", "empresa"], default=1)
    fecha_idx = _buscar_indice(headers, ["fecha recepcion", "fecha inicio", "fecha"], default=2)
    anio_idx = _buscar_indice(headers, ["anio", "año"])
    tipo_idx = _buscar_indice(headers, ["tipo"], default=4)
    ejecutivo_idx = _buscar_indice(headers, ["ejecutivo", "usuario"], default=5)
    aerea_idx = _buscar_indice(headers, ["aerea"], default=7)
    maritima_idx = _buscar_indice(headers, ["maritima"], default=8)
    terrestre_idx = _buscar_indice(headers, ["terrestre"], default=9)

    creados = 0
    actualizados = 0
    omitidos = 0
    anios_tocados = set()
    errores = []

    for row_num, row in enumerate(data_rows, start=1):
        try:
            sg = _normalizar_consecutivo(_valor_columna(row, sg_idx))
            if not sg or "indicar" in _normalizar_texto(sg):
                omitidos += 1
                continue

            fecha_recepcion = _parse_fecha(_valor_columna(row, fecha_idx))
            anio = (
                _parse_anio(_valor_columna(row, anio_idx))
                or _anio_desde_codigo(sg, "sg")
                or (fecha_recepcion.year if fecha_recepcion else None)
                or date.today().year
            )

            aerea, estado_aereo = _parse_estado_transporte(_valor_columna(row, aerea_idx))
            maritima, estado_maritimo = _parse_estado_transporte(_valor_columna(row, maritima_idx))
            terrestre, estado_terrestre = _parse_estado_transporte(_valor_columna(row, terrestre_idx))

            cliente_nombre = _valor_columna(row, cliente_idx) or "Sin cliente"
            nombre_normalizado = " ".join(cliente_nombre.split()).upper()
            cliente_ids = list(Cliente.objects.filter(nombre=nombre_normalizado).values_list("pk", flat=True)[:2])
            _, creado = Solicitud.objects.update_or_create(
                sg=sg,
                anio=anio,
                defaults={
                    "cliente": cliente_nombre,
                    "cliente_catalogo_id": cliente_ids[0] if len(cliente_ids) == 1 and nombre_normalizado != "SIN CLIENTE" else None,
                    "fecha_recepcion": fecha_recepcion or date(anio, 1, 1),
                    "tipo": _valor_columna(row, tipo_idx) or "Sin tipo",
                    "ejecutivo": _resolver_usuario(_valor_columna(row, ejecutivo_idx)),
                    "aerea": aerea,
                    "maritima": maritima,
                    "terrestre": terrestre,
                    "estado_aereo": estado_aereo,
                    "estado_maritimo": estado_maritimo,
                    "estado_terrestre": estado_terrestre,
                },
            )
            anios_tocados.add(anio)
            if creado:
                creados += 1
            else:
                actualizados += 1
        except Exception as exc:
            omitidos += 1
            errores.append(f"fila {row_num}: {exc}")
    return creados, actualizados, omitidos, anios_tocados, errores


def _importar_cotizaciones_desde_filas(filas):
    headers = filas[0] if filas else []
    data_rows = _obtener_filas_datos(
        filas,
        ["cotizacion", "cotización", "consecutivo", "prospecto", "fecha", "tipo"],
    )
    anio_idx = _buscar_indice(headers, ["anio", "año"])
    consecutivo_idx = _buscar_indice(headers, ["consecutivo", "cotizacion", "cotización"], default=0)
    cliente_idx = _buscar_indice(headers, ["cliente", "prospecto"], default=1)
    fecha_solicitud_idx = _buscar_indice(headers, ["fecha solicitud"], default=2)
    fecha_envio_idx = _buscar_indice(headers, ["fecha envio", "fecha envío"], default=3)
    tipo_idx = _buscar_indice(headers, ["tipo"], default=4)
    ejecutivo_idx = _buscar_indice(headers, ["ejecutivo", "usuario"], default=5)
    tiempo_idx = _buscar_indice(headers, ["tiempo entrega"], default=6)
    aerea_idx = _buscar_indice(headers, ["aerea"], default=7)
    maritima_idx = _buscar_indice(headers, ["maritima"], default=8)
    terrestre_idx = _buscar_indice(headers, ["terrestre"], default=9)

    creados = 0
    actualizados = 0
    omitidos = 0
    anios_tocados = set()

    for row in data_rows:
        try:
            consecutivo = _normalizar_consecutivo(_valor_columna(row, consecutivo_idx))
            if not consecutivo:
                omitidos += 1
                continue

            fecha_solicitud = _parse_fecha(_valor_columna(row, fecha_solicitud_idx))
            anio = (
                _parse_anio(_valor_columna(row, anio_idx))
                or _anio_desde_codigo(consecutivo, "c")
                or (fecha_solicitud.year if fecha_solicitud else None)
                or date.today().year
            )

            _, creado = Cotizacion.objects.update_or_create(
                anio=anio,
                consecutivo=consecutivo,
                defaults={
                    "cliente": _valor_columna(row, cliente_idx) or "Sin prospecto",
                    "fecha_solicitud": fecha_solicitud or date(anio, 1, 1),
                    "fecha_envio": _parse_fecha(_valor_columna(row, fecha_envio_idx)),
                    "tipo": _valor_columna(row, tipo_idx) or "Sin tipo",
                    "ejecutivo": _resolver_usuario(_valor_columna(row, ejecutivo_idx)),
                    "tiempo_entrega": _valor_columna(row, tiempo_idx),
                    "aerea": _valor_columna(row, aerea_idx),
                    "maritima": _valor_columna(row, maritima_idx),
                    "terrestre": _valor_columna(row, terrestre_idx),
                },
            )
            anios_tocados.add(anio)
            if creado:
                creados += 1
            else:
                actualizados += 1
        except Exception:
            omitidos += 1
    return creados, actualizados, omitidos, anios_tocados


def _importar_referencias_desde_filas(filas):
    headers = filas[0] if filas else []
    data_rows = _obtener_filas_datos(
        filas,
        ["referencia", "ejecutivo", "cliente", "servicio", "agencia", "fecha"],
    )
    ejecutivo_idx = _buscar_indice(headers, ["ejecutivo", "usuario"], default=1)
    cliente_idx = _buscar_indice(headers, ["cliente"], default=2)
    servicio_idx = _buscar_indice(headers, ["servicio", "tipo operacion", "tipo operación"], default=3)
    agencia_idx = _buscar_indice(headers, ["agencia aduanal", "agencia"], default=4)
    fecha_idx = _buscar_indice(headers, ["fecha"], default=5)

    creados = 0
    actualizados = 0
    omitidos = 0

    for row in data_rows:
        try:
            if not any(str(celda or "").strip() for celda in row):
                continue
            fecha = _parse_fecha(_valor_columna(row, fecha_idx)) or date.today()
            servicio = _servicio_referencia_normalizado(_valor_columna(row, servicio_idx))
            ejecutivo = _resolver_usuario(_valor_columna(row, ejecutivo_idx))
            cliente = _valor_columna(row, cliente_idx) or "Sin cliente"
            agencia = _valor_columna(row, agencia_idx) or "Sin agencia"

            servicio_final = servicio if servicio in ReferenciaForm.CODIGOS_OPERACION else "importacion"
            form = ReferenciaForm(
                data={
                    "ejecutivo": ejecutivo.pk if ejecutivo else "",
                    "cliente": cliente,
                    "servicio": servicio_final,
                    "agencia_aduanal": agencia,
                    "fecha": fecha.isoformat(),
                }
            )
            if form.is_valid():
                form.save()
                creados += 1
            else:
                omitidos += 1
        except Exception:
            omitidos += 1

    return creados, actualizados, omitidos


@login_required
def inicio(request):
    pendientes_q = (
        Q(estado_aereo="Pendiente")
        | Q(estado_maritimo="Pendiente")
        | Q(estado_terrestre="Pendiente")
    )
    cumplidas_q = (
        Q(estado_aereo="Cumplido")
        | Q(estado_maritimo="Cumplido")
        | Q(estado_terrestre="Cumplido")
    )

    pendientes = _solicitudes_activas().filter(pendientes_q).distinct().count()
    cumplidas = _solicitudes_activas().filter(cumplidas_q).distinct().count()

    hoy = timezone.localdate()
    fuera_de_plazo = (
        _solicitudes_activas().filter(fecha_entrega__lt=hoy)
        .filter(pendientes_q)
        .distinct()
        .count()
    )

    total_solicitudes = _solicitudes_activas().count()
    
    # Auto-update de cotizaciones fuera de plazo
    _cotizaciones_activas().filter(estado="Pendiente", fecha_envio__lt=hoy).update(estado="Fuera de plazo")
    
    cot_pendientes = _cotizaciones_activas().filter(estado="Pendiente").count()
    cot_cumplidas = _cotizaciones_activas().filter(estado="Cumplido").count()
    cot_fuera = _cotizaciones_activas().filter(estado="Fuera de plazo").count()
    cot_total = _cotizaciones_activas().count()
    
    total_cotizaciones = cot_total
    total_referencias = _referencias_activas().count()

    ultimo_solicitud = (
        _solicitudes_activas().order_by("-id")
        .values(codigo=F("sg"))
        .first()
    )
    ultimo_consecutivo_cotizacion = (
        _cotizaciones_activas().order_by("-id")
        .values_list("consecutivo", flat=True)
        .first()
    )
    ultimo_consecutivo_referencia = (
        _referencias_activas().order_by("-consecutivo", "-id")
        .values_list("referencia", flat=True)
        .first()
    )

    # TOP 5 clientes por número de referencias (solo Referencia, sin Cliente ni solicitudes)
    top_clientes = (
        _referencias_activas()
        .exclude(cliente__isnull=True)
        .exclude(cliente__exact='')
        .values('cliente')
        .annotate(total=Count('id'))
        .order_by('-total', 'cliente')
    )

    labels = [c['cliente'] for c in top_clientes]
    data = [c['total'] for c in top_clientes]
    utilidad_cliente_base = Referencia.objects.filter(
        eliminado_en__isnull=True, cliente=OuterRef("nombre")
    ).values("cliente").annotate(total=Sum(Case(
        When(movimientos__tipo=MovimientoReferencia.INGRESO, then=F("movimientos__monto")),
        When(movimientos__tipo=MovimientoReferencia.GASTO, then=-F("movimientos__monto")),
        output_field=DecimalField(max_digits=14, decimal_places=2),
    ))).values("total")[:1]
    utilidad_cliente_compuesta = Referencia.objects.filter(
        eliminado_en__isnull=True,
        cliente=Concat(OuterRef("nombre"), Value(" ("), OuterRef("empresa"), Value(")")),
    ).values("cliente").annotate(total=Sum(Case(
        When(movimientos__tipo=MovimientoReferencia.INGRESO, then=F("movimientos__monto")),
        When(movimientos__tipo=MovimientoReferencia.GASTO, then=-F("movimientos__monto")),
        output_field=DecimalField(max_digits=14, decimal_places=2),
    ))).values("total")[:1]
    top_clientes_utilidades = (
        Cliente.objects.annotate(
            utilidad_calculada=Coalesce(
                Subquery(utilidad_cliente_base, output_field=DecimalField(max_digits=14, decimal_places=2)),
                Value(Decimal("0.00"), output_field=DecimalField(max_digits=14, decimal_places=2)),
            )
            + Case(
                When(empresa__gt="", then=Coalesce(
                    Subquery(utilidad_cliente_compuesta, output_field=DecimalField(max_digits=14, decimal_places=2)),
                    Value(Decimal("0.00"), output_field=DecimalField(max_digits=14, decimal_places=2)),
                )),
                default=Value(Decimal("0.00"), output_field=DecimalField(max_digits=14, decimal_places=2)),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            )
        )
        .order_by("-utilidad_calculada", "nombre", "pk")
        .values("nombre", "utilidad_calculada")
    )
    utilidades_labels = [cliente["nombre"] for cliente in top_clientes_utilidades]
    utilidades_data = [cliente["utilidad_calculada"] or Decimal("0.00") for cliente in top_clientes_utilidades]

    return render(
        request,
        "inicio.html",
        {
            "total_solicitudes": total_solicitudes,
            "total_cotizaciones": total_cotizaciones,
            "total_referencias": total_referencias,
            "cumplidas": cumplidas,
            "pendientes": pendientes,
            "fuera_de_plazo": fuera_de_plazo,
            "cot_pendientes": cot_pendientes,
            "cot_cumplidas": cot_cumplidas,
            "cot_fuera": cot_fuera,
            "cot_total": cot_total,
            "ultimo_solicitud": ultimo_solicitud,
            "ultimo_consecutivo_cotizacion": ultimo_consecutivo_cotizacion,
            "ultimo_consecutivo_referencia": ultimo_consecutivo_referencia,
            "clientes_labels": json.dumps(labels),
            "clientes_data": json.dumps(data),
            "clientes_utilidades_labels": json.dumps(utilidades_labels),
            "clientes_utilidades_data": json.dumps(utilidades_data, cls=DjangoJSONEncoder),
        },
    )


@login_required
def lista_solicitudes(request):
    if request.GET.get("partial") == "cot":
        cot_partial = _contexto_cotizaciones(request, prefijo="cot_")
        query = request.GET.copy()
        query.pop("partial", None)
        clean_url = reverse("lista_solicitudes") + ("?" + query.urlencode() if query else "")
        query.pop("cot_page", None)
        cot_partial.update({
            "unificado": True,
            "cot_page_base": query.urlencode(),
            "listado_next_url": clean_url,
        })
        return render(request, "cotizaciones/_cotizaciones_listado.html", cot_partial)

    anios = list(
        _solicitudes_activas().values_list("anio", flat=True).distinct().order_by("anio")
    )
    anio_param = request.GET.get("anio")
    anio = (
        int(anio_param)
        if anio_param and anio_param.isdigit()
        else (anios[-1] if anios else None)
    )
    solicitudes_qs = (
        _solicitudes_activas().filter(anio=anio).select_related(
            "ejecutivo",
            "referencia_generada",
            "panel_cotizacion_generada",
        )
        if anio
        else Solicitud.objects.none()
    )
    q = request.GET.get("q", "").strip()
    orden = (request.GET.get("orden") or "").strip().lower()
    orden = "asc" if orden == "asc" else "desc"

    if q:
        solicitudes_qs = solicitudes_qs.filter(
            Q(sg__icontains=q)
            | Q(cliente__icontains=q)
            | Q(tipo__icontains=q)
            | Q(fecha_recepcion__icontains=q)
            | Q(fecha_entrega__icontains=q)
            | Q(ejecutivo__username__icontains=q)
            | Q(ejecutivo__first_name__icontains=q)
            | Q(ejecutivo__last_name__icontains=q)
        )

    if orden == "asc":
        solicitudes_qs = solicitudes_qs.order_by("id")
    else:
        solicitudes_qs = solicitudes_qs.order_by("-id")

    paginator = Paginator(solicitudes_qs, 25)
    page_obj = paginator.get_page(request.GET.get("page"))
    solicitudes = page_obj.object_list
    _clasificar_clientes_solicitudes(solicitudes)
    ejecutivos = User.objects.all().order_by("first_name", "username")

    if request.GET.get("partial") == "1" or request.headers.get("X-Requested-With") == "XMLHttpRequest":
        query = request.GET.copy()
        query.pop("partial", None)
        query.pop("page", None)
        clean_query = request.GET.copy()
        clean_query.pop("partial", None)
        return render(
            request,
            "solicitudes/_solicitudes_listado.html",
            {
                "solicitudes": solicitudes,
                "usuarios": ejecutivos,
                "orden": orden,
                "page_obj": page_obj,
                "paginator": paginator,
                "anio_seleccionado": anio,
                "q": q,
                "today": timezone.localdate(),
                "unificado": True,
                "sol_page_base": query.urlencode(),
                "listado_next_url": reverse("lista_solicitudes") + ("?" + clean_query.urlencode() if clean_query else ""),
            },
        )

    cot_context = _contexto_cotizaciones(request, prefijo="cot_")
    sol_page_query = request.GET.copy()
    sol_page_query.pop("page", None)
    cot_page_query = request.GET.copy()
    cot_page_query.pop("cot_page", None)
    return render(
        request,
        "solicitudes/lista_solicitudes.html",
        {
            "solicitudes": solicitudes,
            "anios": anios,
            "anio_seleccionado": anio,
            "usuarios": ejecutivos,
            "q": q,
            "orden": orden,
            "page_obj": page_obj,
            "paginator": paginator,
            "today": timezone.localdate(),
            "cot": cot_context,
            "sol_page_base": sol_page_query.urlencode(),
            "cot_page_base": cot_page_query.urlencode(),
            "unificado": True,
            "listado_next_url": request.get_full_path(),
        },
    )


@login_required
def importar_solicitudes_csv(request):
    if request.method != "POST":
        return redirect("lista_solicitudes")
    _requiere_admin(request.user)
    archivo = request.FILES.get("archivo_csv")
    if not archivo:
        messages.error(request, "Selecciona un archivo CSV para importar solicitudes.")
        return redirect("lista_solicitudes")

    try:
        filas = _leer_csv_subido(archivo)
        creados, actualizados, omitidos, anios_tocados, errores = _importar_solicitudes_desde_filas(filas)
        messages.success(
            request,
            f"Solicitudes importadas. Creadas: {creados}, actualizadas: {actualizados}, omitidas: {omitidos}.",
        )
        if errores:
            muestra = " | ".join(errores[:3])
            messages.warning(request, f"Se omitieron filas con error. Ejemplos: {muestra}")
        if anios_tocados:
            return redirect(f"{reverse('lista_solicitudes')}?anio={max(anios_tocados)}")
    except Exception as exc:
        messages.error(request, f"No se pudo importar solicitudes: {exc}")
    return redirect("lista_solicitudes")


@login_required
def exportar_solicitudes_excel(request):
    anios = list(
        _solicitudes_activas().values_list("anio", flat=True).distinct().order_by("anio")
    )
    anio_param = request.GET.get("anio")
    anio = (
        int(anio_param)
        if anio_param and anio_param.isdigit()
        else (anios[-1] if anios else None)
    )
    solicitudes = (
        _solicitudes_activas().filter(anio=anio).order_by("-fecha_recepcion")
        if anio
        else Solicitud.objects.none()
    )
    headers = [
        "Año",
        "SG",
        "Cliente",
        "Fecha recepción",
        "Fecha entrega",
        "Tipo",
        "Ejecutivo",
        "Aérea",
        "Estado aéreo",
        "Marítima",
        "Estado marítimo",
        "Terrestre",
        "Estado terrestre",
        "Días restantes",
    ]
    rows = [
        [
            s.anio,
            s.sg,
            s.cliente,
            s.fecha_recepcion,
            s.fecha_entrega,
            s.tipo,
            _primer_nombre_ejecutivo(s.ejecutivo),
            s.aerea,
            s.estado_aereo,
            s.maritima,
            s.estado_maritimo,
            s.terrestre,
            s.estado_terrestre,
            s.dias_restantes,
        ]
        for s in solicitudes
    ]
    return _respuesta_excel("resumen_solicitudes", headers, rows)


@login_required
def crear_solicitud(request):
    next_url = _safe_next_url(request, "lista_solicitudes")
    if request.method == "POST":
        form = SolicitudForm(request.POST)
        if form.is_valid():
            solicitud = form.save(commit=False)
            _asignar_estados_por_transporte(solicitud)
            idempotency_key = getattr(solicitud, "idempotency_key", None)

            for intento in range(3):
                try:
                    with transaction.atomic():
                        if idempotency_key:
                            existente = _solicitudes_activas().filter(
                                idempotency_key=idempotency_key
                            ).first()
                            if existente:
                                messages.info(
                                    request,
                                    f"Esta solicitud ya fue registrada ({existente.sg}).",
                                )
                                return redirect(f"{reverse('editar_solicitud', args=[existente.pk])}?next={next_url}")
                        elif _solicitud_duplicada_reciente(solicitud):
                            messages.warning(
                                request,
                                "Se detectó un envío duplicado reciente. No se creó un nuevo registro.",
                            )
                            return redirect(next_url)

                        if not solicitud.pk:
                            solicitud.sg = form._generar_sg(solicitud.anio)
                        solicitud.save()

                    messages.success(request, f"Solicitud {solicitud.sg} registrada.")
                    return redirect(next_url)
                except IntegrityError:
                    if idempotency_key:
                        existente = _solicitudes_activas().filter(
                            idempotency_key=idempotency_key
                        ).first()
                        if existente:
                            messages.info(
                                request,
                                f"Esta solicitud ya fue registrada ({existente.sg}).",
                            )
                            return redirect(f"{reverse('editar_solicitud', args=[existente.pk])}?next={next_url}")
                    if intento == 2:
                        messages.error(
                            request,
                            "No se pudo registrar la solicitud de forma segura. Intenta nuevamente.",
                        )
    else:
        form = SolicitudForm()
        cliente_param = request.GET.get("cliente")
        if cliente_param:
            form.fields["cliente"].initial = cliente_param

    context = {"form": form, "next_url": next_url}
    context.update(_contexto_clientes(request))
    return render(request, "solicitudes/crear_solicitud.html", context)


@login_required
def editar_solicitud(request, pk):
    next_url = _safe_next_url(request, "lista_solicitudes")
    solicitud = get_object_or_404(_solicitudes_activas(), pk=pk)
    form = SolicitudForm(request.POST or None, instance=solicitud)

    if request.method == "POST":
        if form.is_valid():
            solicitud = form.save(commit=False)
            _asignar_estados_por_transporte(solicitud)
            solicitud.save()
            return redirect(next_url)
    else:
        cliente_param = request.GET.get("cliente")
        if cliente_param:
            form.fields["cliente"].initial = cliente_param

    context = {"form": form, "modo_edicion": True, "next_url": next_url}
    context.update(_contexto_clientes(request))
    return render(request, "solicitudes/crear_solicitud.html", context)


@login_required
def eliminar_solicitud(request, pk):
    next_url = _safe_next_url(request, "lista_solicitudes")
    solicitud = get_object_or_404(_solicitudes_activas(), pk=pk)
    _requiere_admin(request.user)

    if request.method == "POST":
        with transaction.atomic():
            enviar_a_papelera(solicitud, request.user)
        message = "La solicitud se envió a la papelera correctamente."
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JsonResponse(
                {
                    "ok": True,
                    "status": "ok",
                    "id": solicitud.pk,
                    "message": message,
                }
            )
        messages.success(request, message)
        return redirect(next_url)

    return render(
        request,
        "solicitudes/eliminar_solicitud.html",
        {"solicitud": solicitud, "next_url": next_url},
    )


@login_required
@require_POST
def cambiar_estado(request, pk, tipo):
    next_url = _safe_next_url(request, "lista_solicitudes")
    if tipo not in TIPOS_TRANSPORTE:
        raise PermissionDenied("Tipo de transporte no permitido.")

    solicitud = get_object_or_404(_solicitudes_activas(), pk=pk)
    if not (_es_admin(request.user) or solicitud.ejecutivo_id == request.user.id):
        raise PermissionDenied("No tienes permisos para cambiar este estado.")

    campo = f"estado_{tipo}"
    nuevo_estado = ESTADOS_SIGUIENTES.get(getattr(solicitud, campo), "Pendiente")
    setattr(solicitud, campo, nuevo_estado)

    if tipo != "aereo":
        solicitud.estado_aereo = None
    if tipo != "maritimo":
        solicitud.estado_maritimo = None
    if tipo != "terrestre":
        solicitud.estado_terrestre = None

    if nuevo_estado == "Cumplido":
        solicitud.fecha_cumplido = timezone.now()

    solicitud.save()
    return redirect(next_url)


@login_required
@require_POST
def marcar_cumplido(request, pk, tipo):
    next_url = _safe_next_url(request, "lista_solicitudes")
    if tipo not in TIPOS_TRANSPORTE:
        raise PermissionDenied("Tipo de transporte no permitido.")

    solicitud = get_object_or_404(_solicitudes_activas(), pk=pk)
    if not (_es_admin(request.user) or solicitud.ejecutivo_id == request.user.id):
        raise PermissionDenied("No tienes permisos para cambiar este estado.")

    campo = f"estado_{tipo}"
    estado_actual = getattr(solicitud, campo) or "Pendiente"

    if estado_actual != "Cumplido":
        setattr(solicitud, campo, "Cumplido")
        if tipo != "aereo":
            solicitud.estado_aereo = None
        if tipo != "maritimo":
            solicitud.estado_maritimo = None
        if tipo != "terrestre":
            solicitud.estado_terrestre = None

        solicitud.fecha_cumplido = timezone.now()
        solicitud.save()

    return redirect(next_url)


@login_required
@require_POST
def cambiar_ejecutivo(request, pk):
    next_url = _safe_next_url(request, "lista_solicitudes")
    _requiere_admin(request.user)
    solicitud = get_object_or_404(_solicitudes_activas(), pk=pk)

    user_id = request.POST.get("ejecutivo")
    solicitud.ejecutivo = get_object_or_404(User, id=user_id) if user_id else None
    solicitud.save()

    return redirect(next_url)


@login_required
def lista_usuarios(request):
    if not (_es_admin(request.user) or es_solo_lectura(request.user)):
        _requiere_admin(request.user)
    usuarios_qs = (
        User.objects.select_related("perfil")
        .annotate(_solo_lectura_anotado=Exists(
            User.groups.through.objects.filter(
                user_id=OuterRef("pk"), group__name="SOLO_LECTURA"
            )
        ))
        .all()
        .order_by("first_name", "username")
    )
    paginator = Paginator(usuarios_qs, USUARIOS_PAGE_SIZE)
    page_obj = paginator.get_page(request.GET.get("page"))
    query_params = request.GET.copy()
    query_params.pop("page", None)
    return render(
        request,
        "usuarios/lista_usuarios.html",
        {
            "usuarios": page_obj.object_list,
            "page_obj": page_obj,
            "pagination_items": _pagination_items(page_obj),
            "pagination_query": query_params.urlencode(),
            "return_url": request.get_full_path(),
        },
    )


@login_required
def crear_usuario(request):
    if not (request.method == "GET" and es_solo_lectura(request.user)):
        _requiere_admin(request.user)
    next_url = _safe_next_url(request, "lista_usuarios")
    admin_count = User.objects.filter(is_superuser=True).count()

    if request.method == "POST":
        form = CrearUsuarioForm(request.POST)
        if form.is_valid():
            rol = form.cleaned_data["rol"]

            if rol == "admin" and User.objects.filter(is_superuser=True).count() >= MAX_ADMIN_USERS:
                form.add_error("rol", f"Solo se permiten {MAX_ADMIN_USERS} usuarios con rol Administrador.")
            else:
                user = form.save(commit=False)
                user.save()
                aplicar_rol(user, rol)
                form.save_profile(user)
                return redirect(next_url)
    else:
        form = CrearUsuarioForm()

    return render(
        request,
        "usuarios/crear_usuario.html",
        {
            "form": form,
            "cancel_url": next_url,
            "cancel_url_is_name": False,
            "next_url": next_url,
            "admin_count": admin_count,
            "max_admin_users": MAX_ADMIN_USERS,
        },
    )


@login_required
def editar_usuario(request, pk):
    es_admin = _es_admin(request.user)
    if not es_admin and request.user.pk != pk:
        raise PermissionDenied("No tienes permisos para esta acción.")
    usuario = get_object_or_404(User, pk=pk)
    puede_editar_rol = es_admin
    destino = "lista_usuarios" if es_admin else "inicio"
    next_url = _safe_next_url(request, destino)

    if request.method == "POST":
        form = EditarUsuarioForm(request.POST, instance=usuario, can_edit_role=puede_editar_rol)
        if form.is_valid():
            if puede_editar_rol:
                rol = form.cleaned_data["rol"]
                promoviendo_a_admin = rol == ROL_ADMIN and not usuario.is_superuser
                if promoviendo_a_admin and User.objects.filter(is_superuser=True).count() >= MAX_ADMIN_USERS:
                    form.add_error("rol", f"Solo se permiten {MAX_ADMIN_USERS} usuarios con rol Administrador.")
                else:
                    form.save()
                    return redirect(next_url)
            else:
                form.save()
                return redirect(next_url)
    else:
        form = EditarUsuarioForm(instance=usuario, can_edit_role=puede_editar_rol)

    return render(
        request,
        "usuarios/crear_usuario.html",
        {
            "form": form,
            "modo_edicion": True,
            "cancel_url": next_url,
            "cancel_url_is_name": False,
            "next_url": next_url,
        },
    )


@login_required
@require_POST
def eliminar_usuario(request, pk):
    _requiere_admin(request.user)
    next_url = _safe_next_url(request, "lista_usuarios")
    usuario = get_object_or_404(User, pk=pk)

    if usuario != request.user:
        usuario.delete()
    return redirect(next_url)


@login_required
@require_POST
def cambiar_estado_cotizacion(request, id):
    cot = get_object_or_404(_cotizaciones_activas(), id=id)
    cot.estado = "Cumplido"
    cot.save()
    return JsonResponse({"status": "ok"})


def _contexto_cotizaciones(request, prefijo=""):
    hoy = timezone.localdate()

    anios = list(
        _cotizaciones_activas().values_list("anio", flat=True).distinct().order_by("anio")
    )
    anio_param = request.GET.get(f"{prefijo}anio")
    anio = (
        int(anio_param)
        if anio_param and anio_param.isdigit()
        else (anios[-1] if anios else None)
    )
    cotizaciones_qs = (
        _cotizaciones_activas().filter(anio=anio).select_related("ejecutivo")
        if anio
        else Cotizacion.objects.none()
    )
    q = request.GET.get(f"{prefijo}q", "").strip()
    orden = (request.GET.get(f"{prefijo}orden") or "").strip().lower()
    orden = "asc" if orden == "asc" else "desc"

    if q:
        cotizaciones_qs = cotizaciones_qs.filter(
            Q(consecutivo__icontains=q)
            | Q(cliente__icontains=q)
            | Q(tipo__icontains=q)
            | Q(fecha_solicitud__icontains=q)
            | Q(fecha_envio__icontains=q)
            | Q(ejecutivo__username__icontains=q)
            | Q(ejecutivo__first_name__icontains=q)
            | Q(ejecutivo__last_name__icontains=q)
        )

    if orden == "asc":
        cotizaciones_qs = cotizaciones_qs.order_by("id")
    else:
        cotizaciones_qs = cotizaciones_qs.order_by("-id")

    paginator = Paginator(cotizaciones_qs, 25)
    page_obj = paginator.get_page(request.GET.get(f"{prefijo}page"))
    cotizaciones = page_obj.object_list
    aplicar_estados_vigentes_cotizaciones(cotizaciones, fecha_referencia=hoy)
    ejecutivos = User.objects.all().order_by("first_name", "username")

    return {
        "cotizaciones": cotizaciones,
        "anios": anios,
        "anio_seleccionado": anio,
        "usuarios": ejecutivos,
        "q": q,
        "orden": orden,
        "page_obj": page_obj,
        "paginator": paginator,
    }


@login_required
def lista_cotizaciones(request):
    if request.GET.get("partial") == "1" or request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return render(
            request,
            "cotizaciones/_cotizaciones_listado.html",
            _contexto_cotizaciones(request),
        )
    query = request.GET.copy()
    query.pop("partial", None)
    translated = {}
    for key in ("anio", "q", "orden", "page"):
        if query.get(key):
            translated[f"cot_{key}"] = query[key]
    target = reverse("lista_solicitudes")
    if translated:
        target += "?" + urlencode(translated)
    return redirect(target + "#cotizaciones-ref")


@login_required
def importar_cotizaciones_csv(request):
    if request.method != "POST":
        return redirect("lista_cotizaciones")
    _requiere_admin(request.user)
    archivo = request.FILES.get("archivo_csv")
    if not archivo:
        messages.error(request, "Selecciona un archivo CSV para importar cotizaciones.")
        return redirect("lista_cotizaciones")

    try:
        filas = _leer_csv_subido(archivo)
        creados, actualizados, omitidos, anios_tocados = _importar_cotizaciones_desde_filas(filas)
        messages.success(
            request,
            f"Cotizaciones importadas. Creadas: {creados}, actualizadas: {actualizados}, omitidas: {omitidos}.",
        )
        if anios_tocados:
            return redirect(f"{reverse('lista_cotizaciones')}?anio={max(anios_tocados)}")
    except Exception as exc:
        messages.error(request, f"No se pudo importar cotizaciones: {exc}")
    return redirect("lista_cotizaciones")


@login_required
def exportar_cotizaciones_excel(request):
    anios = list(
        _cotizaciones_activas().values_list("anio", flat=True).distinct().order_by("anio")
    )
    anio_param = request.GET.get("anio")
    anio = (
        int(anio_param)
        if anio_param and anio_param.isdigit()
        else (anios[-1] if anios else None)
    )
    cotizaciones = (
        _cotizaciones_activas().filter(anio=anio).order_by("-fecha_solicitud")
        if anio
        else Cotizacion.objects.none()
    )
    headers = [
        "Año",
        "Consecutivo",
        "Prospecto",
        "Fecha solicitud",
        "Fecha envío",
        "Tipo",
        "Ejecutivo",
        "Tiempo entrega",
        "Aérea",
        "Marítima",
        "Terrestre",
    ]
    rows = [
        [
            c.anio,
            c.consecutivo,
            c.cliente,
            c.fecha_solicitud,
            c.fecha_envio,
            c.tipo,
            _primer_nombre_ejecutivo(c.ejecutivo),
            c.tiempo_entrega,
            c.aerea,
            c.maritima,
            c.terrestre,
        ]
        for c in cotizaciones
    ]
    return _respuesta_excel("resumen_cotizaciones", headers, rows)


@login_required
def crear_cotizacion(request):
    next_url = _safe_next_url(request, "lista_cotizaciones")
    if request.method == "POST":
        form = CotizacionForm(request.POST)
        if form.is_valid():
            cotizacion = form.save(commit=False)
            idempotency_key = getattr(cotizacion, "idempotency_key", None)

            for intento in range(3):
                try:
                    with transaction.atomic():
                        if idempotency_key:
                            existente = Cotizacion.objects.filter(
                                idempotency_key=idempotency_key
                            ).first()
                            if existente:
                                messages.info(
                                    request,
                                    f"Esta cotización ya fue registrada ({existente.consecutivo}).",
                                )
                                return redirect(f"{reverse('editar_cotizacion', args=[existente.pk])}?next={next_url}")
                        elif _cotizacion_duplicada_reciente(cotizacion):
                            messages.warning(
                                request,
                                "Se detectó un envío duplicado reciente. No se creó un nuevo registro.",
                            )
                            return redirect(next_url)

                        if not cotizacion.pk:
                            cotizacion.consecutivo = form._generar_consecutivo(cotizacion.anio)
                        cotizacion.save()

                    messages.success(
                        request,
                        f"Cotización {cotizacion.consecutivo} registrada.",
                    )
                    return redirect(next_url)
                except IntegrityError:
                    if idempotency_key:
                        existente = Cotizacion.objects.filter(
                            idempotency_key=idempotency_key
                        ).first()
                        if existente:
                            messages.info(
                                request,
                                f"Esta cotización ya fue registrada ({existente.consecutivo}).",
                            )
                            return redirect(f"{reverse('editar_cotizacion', args=[existente.pk])}?next={next_url}")
                    if intento == 2:
                        messages.error(
                            request,
                            "No se pudo registrar la cotización de forma segura. Intenta nuevamente.",
                        )
    else:
        form = CotizacionForm()
        cliente_param = request.GET.get("cliente")
        if cliente_param:
            form.fields["cliente"].initial = cliente_param

    context = {"form": form, "next_url": next_url}
    context.update(_contexto_clientes(request))
    return render(request, "cotizaciones/crear_cotizacion.html", context)


@login_required
def editar_cotizacion(request, pk):
    next_url = _safe_next_url(request, "lista_cotizaciones")
    cotizacion = get_object_or_404(_cotizaciones_activas(), pk=pk)
    form = CotizacionForm(request.POST or None, instance=cotizacion)

    if request.method == "POST":
        if form.is_valid():
            form.save()
            return redirect(next_url)
    else:
        cliente_param = request.GET.get("cliente")
        if cliente_param:
            form.fields["cliente"].initial = cliente_param

    context = {"form": form, "next_url": next_url}
    context.update(_contexto_clientes(request))
    return render(request, "cotizaciones/crear_cotizacion.html", context)


@login_required
@require_POST
def eliminar_cotizacion(request, pk):
    next_url = _safe_next_url(request, "lista_cotizaciones")
    _requiere_admin(request.user)
    cotizacion = get_object_or_404(_cotizaciones_activas(), pk=pk)
    with transaction.atomic():
        enviar_a_papelera(cotizacion, request.user)
    message = "La cotización se envió a la papelera correctamente."
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return JsonResponse(
            {
                "ok": True,
                "status": "ok",
                "id": cotizacion.pk,
                "message": message,
            }
        )
    messages.success(request, message)
    return redirect(next_url)


@login_required
@require_POST
def cambiar_ejecutivo_cotizacion(request, pk):
    next_url = _safe_next_url(request, "lista_cotizaciones")
    _requiere_admin(request.user)
    cotizacion = get_object_or_404(_cotizaciones_activas(), pk=pk)
    user_id = request.POST.get("ejecutivo")
    cotizacion.ejecutivo = get_object_or_404(User, id=user_id) if user_id else None
    cotizacion.save()

    return redirect(next_url)


@login_required
def lista_referencias(request):
    referencias_qs = _referencias_activas().select_related(
        "ejecutivo",
        "operacion_generada",
        "garantia_generada",
    ).prefetch_related("facturas").annotate(
        utilidad_mxn=Sum(Case(When(movimientos__moneda="MXN", movimientos__tipo=MovimientoReferencia.INGRESO, then=F("movimientos__monto")), When(movimientos__moneda="MXN", movimientos__tipo=MovimientoReferencia.GASTO, then=-F("movimientos__monto")), default=Value(0), output_field=DecimalField(max_digits=14, decimal_places=2))),
        utilidad_usd=Sum(Case(When(movimientos__moneda="USD", movimientos__tipo=MovimientoReferencia.INGRESO, then=F("movimientos__monto")), When(movimientos__moneda="USD", movimientos__tipo=MovimientoReferencia.GASTO, then=-F("movimientos__monto")), default=Value(0), output_field=DecimalField(max_digits=14, decimal_places=2))),
    )
    q = request.GET.get("q", "").strip()
    orden = (request.GET.get("orden") or "").strip().lower()
    orden = "asc" if orden == "asc" else "desc"

    if q:
        referencias_qs = referencias_qs.filter(
            Q(referencia__icontains=q)
            | Q(cliente__icontains=q)
            | Q(servicio__icontains=q)
            | Q(agencia_aduanal__icontains=q)
            | Q(fecha__icontains=q)
            | Q(ejecutivo__username__icontains=q)
            | Q(ejecutivo__first_name__icontains=q)
            | Q(ejecutivo__last_name__icontains=q)
        )

    if orden == "asc":
        referencias_qs = referencias_qs.order_by("consecutivo", "id")
    else:
        referencias_qs = referencias_qs.order_by("-consecutivo", "-id")
    paginator = Paginator(referencias_qs, 25)
    page_obj = paginator.get_page(request.GET.get("page"))
    referencias = page_obj.object_list
    ejecutivos = User.objects.all().order_by("first_name", "username")

    if request.GET.get("partial") == "1" or request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return render(
            request,
            "referencias/_referencias_listado.html",
            {
                "referencias": referencias,
                "usuarios": ejecutivos,
                "orden": orden,
                "page_obj": page_obj,
                "paginator": paginator,
                "q": q,
            },
        )
    return render(
        request,
        "referencias/lista_referencias.html",
        {
            "referencias": referencias,
            "usuarios": ejecutivos,
            "q": q,
            "orden": orden,
            "page_obj": page_obj,
            "paginator": paginator,
            "puede_crear_referencia": puede_crear(request.user),
        },
    )


@login_required
def agregar_movimientos_referencia(request, pk):
    referencia = get_object_or_404(_referencias_activas(), pk=pk)
    es_consultoria = referencia.es_consultoria
    if not (request.user.is_superuser or getattr(request.user, "rol", "") == "ejecutivo"):
        raise PermissionDenied("No tienes permisos para registrar movimientos.")
    movimientos = referencia.movimientos.select_related("registrado_por").all()
    def resumen():
        totales = {moneda: {"ingresos": Decimal("0"), "gastos": Decimal("0")} for moneda, _ in MovimientoReferencia.MONEDA_CHOICES}
        for m in movimientos:
            totales[m.moneda]["ingresos" if m.tipo == MovimientoReferencia.INGRESO else "gastos"] += m.monto
        historial = [{"id": m.pk, "tipo": m.get_tipo_display(), "tipo_codigo": m.tipo, "monto": str(m.monto), "moneda": m.moneda, "usuario": m.registrado_por.get_full_name() or m.registrado_por.username, "fecha": timezone.localtime(m.creado_en).strftime("%d/%m/%Y %H:%M")} for m in movimientos[:50]]
        return totales, historial
    if request.method == "GET":
        totales, historial = resumen()
        return JsonResponse({"ok": True, "totales": {k: {x: str(v[x]) for x in v} for k, v in totales.items()}, "movimientos": historial})
    movimiento_id = request.POST.get("movimiento_id", "").strip()
    if movimiento_id:
        try:
            movimiento = referencia.movimientos.get(pk=movimiento_id)
            monto = Decimal(request.POST.get("monto", ""))
            if es_consultoria and monto < 0:
                return JsonResponse({"ok": False, "error": "Los montos deben ser mayores o iguales a cero"}, status=400)
            if monto < 0 or (monto == 0 and not es_consultoria):
                raise ValidationError("El monto debe ser mayor que cero.")
        except (MovimientoReferencia.DoesNotExist, ValueError, ArithmeticError, ValidationError):
            return JsonResponse({"ok": False, "error": "El importe no es válido."}, status=400)
        moneda = request.POST.get("moneda", movimiento.moneda).upper()
        if moneda not in dict(MovimientoReferencia.MONEDA_CHOICES):
            return JsonResponse({"ok": False, "error": "La moneda no es válida."}, status=400)
        movimiento.monto, movimiento.moneda = monto, moneda
        movimiento.full_clean()
        movimiento.save(update_fields=["monto"])
        movimientos = referencia.movimientos.select_related("registrado_por").all()
        totales, historial = resumen()
        return JsonResponse({"ok": True, "totales": {k: {x: str(v[x]) for x in v} for k, v in totales.items()}, "movimientos": historial, "referencia": referencia.referencia})
    creados = []
    for campo, tipo in (("ingreso", MovimientoReferencia.INGRESO), ("gasto", MovimientoReferencia.GASTO)):
        valor = request.POST.get(campo, "").strip()
        if valor:
            try:
                monto = Decimal(valor)
            except Exception:
                return JsonResponse({"ok": False, "error": f"{campo.title()} inválido."}, status=400)
            if monto < 0 or (monto == 0 and not es_consultoria):
                mensaje = "Los montos deben ser mayores o iguales a cero" if es_consultoria else "Los montos deben ser mayores que cero."
                return JsonResponse({"ok": False, "error": mensaje}, status=400)
            moneda = request.POST.get(f"{campo}_moneda", "").upper()
            if moneda not in dict(MovimientoReferencia.MONEDA_CHOICES):
                return JsonResponse({"ok": False, "error": "Selecciona MXN o USD para cada movimiento."}, status=400)
            creados.append(MovimientoReferencia(referencia=referencia, tipo=tipo, monto=monto, moneda=moneda, registrado_por=request.user))
    if not creados:
        return JsonResponse({"ok": False, "error": "Captura al menos un ingreso o gasto."}, status=400)
    with transaction.atomic():
        MovimientoReferencia.objects.bulk_create(creados)
    movimientos = referencia.movimientos.select_related("registrado_por").all()
    totales, historial = resumen()
    return JsonResponse({"ok": True, "totales": {k: {x: str(v[x]) for x in v} for k, v in totales.items()}, "movimientos": historial, "referencia": referencia.referencia})


def _puede_editar_referencia(request):
    return request.user.is_superuser or getattr(request.user, "rol", "") == "ejecutivo"


@login_required
@require_POST
def agregar_factura_referencia(request, pk):
    referencia = get_object_or_404(_referencias_activas(), pk=pk)
    if not _puede_editar_referencia(request):
        raise PermissionDenied("No tienes permisos para editar referencias.")
    factura = (request.POST.get("factura") or "").strip().upper()
    factura = factura if factura.startswith("BC-") else f"BC-{factura}"
    obj = FacturaReferencia(referencia=referencia, factura=factura)
    try:
        obj.full_clean(); obj.save()
    except (ValidationError, IntegrityError):
        return JsonResponse({"ok": False, "error": "La factura es inválida o ya existe."}, status=400)
    return JsonResponse({"ok": True, "id": obj.pk, "factura": obj.factura})


@login_required
@require_POST
def editar_factura_referencia(request, pk, factura_id):
    referencia = get_object_or_404(_referencias_activas(), pk=pk)
    if not _puede_editar_referencia(request):
        raise PermissionDenied("No tienes permisos para editar referencias.")
    obj = get_object_or_404(FacturaReferencia, pk=factura_id, referencia=referencia)
    value = (request.POST.get("factura") or "").strip().upper()
    obj.factura = value if value.startswith("BC-") else f"BC-{value}"
    try:
        obj.full_clean(); obj.save(update_fields=["factura"])
    except (ValidationError, IntegrityError):
        return JsonResponse({"ok": False, "error": "La factura es inválida o ya existe."}, status=400)
    return JsonResponse({"ok": True, "factura": obj.factura})


@login_required
@require_POST
def eliminar_movimiento_referencia(request, pk, movimiento_id):
    referencia = get_object_or_404(_referencias_activas(), pk=pk)
    if not (request.user.is_superuser or getattr(request.user, "rol", "") == "ejecutivo"):
        raise PermissionDenied("No tienes permisos para eliminar movimientos.")
    movimiento = get_object_or_404(referencia.movimientos, pk=movimiento_id)
    movimiento.delete()
    movimientos = referencia.movimientos.select_related("registrado_por").all()
    totales = {moneda: {"ingresos": Decimal("0"), "gastos": Decimal("0")} for moneda, _ in MovimientoReferencia.MONEDA_CHOICES}
    for m in movimientos:
        totales[m.moneda]["ingresos" if m.tipo == MovimientoReferencia.INGRESO else "gastos"] += m.monto
    historial = [{"id": m.pk, "tipo": m.get_tipo_display(), "tipo_codigo": m.tipo, "monto": str(m.monto), "moneda": m.moneda, "usuario": m.registrado_por.get_full_name() or m.registrado_por.username, "fecha": timezone.localtime(m.creado_en).strftime("%d/%m/%Y %H:%M")} for m in movimientos[:50]]
    return JsonResponse({"ok": True, "totales": {k: {x: str(v[x]) for x in v} for k, v in totales.items()}, "movimientos": historial})


@login_required
def importar_referencias_csv(request):
    if request.method != "POST":
        return redirect("lista_referencias")
    _requiere_admin(request.user)
    archivo = request.FILES.get("archivo_csv")
    if not archivo:
        messages.error(request, "Selecciona un archivo CSV para importar referencias.")
        return redirect("lista_referencias")

    try:
        filas = _leer_csv_subido(archivo)
        creados, actualizados, omitidos = _importar_referencias_desde_filas(filas)
        messages.success(
            request,
            f"Referencias importadas. Creadas: {creados}, actualizadas: {actualizados}, omitidas: {omitidos}.",
        )
    except Exception as exc:
        messages.error(request, f"No se pudo importar referencias: {exc}")
    return redirect("lista_referencias")


@login_required
def exportar_referencias_excel(request):
    referencias = _referencias_activas().select_related("ejecutivo").order_by("consecutivo", "id")
    headers = [
        "Referencia",
        "Ejecutivo",
        "Cliente",
        "Servicio",
        "Agencia aduanal",
        "Fecha",
    ]
    rows = [
        [
            r.referencia,
            _primer_nombre_ejecutivo(r.ejecutivo),
            r.cliente,
            r.servicio,
            r.agencia_aduanal,
            r.fecha,
        ]
        for r in referencias
    ]
    return _respuesta_excel("resumen_referencias", headers, rows)


@login_required
def crear_referencia(request):
    next_url = _safe_next_url(request, "lista_referencias")
    if not puede_crear(request.user):
        raise PermissionDenied("No tienes permisos para crear referencias.")

    if request.method == "POST":
        form = ReferenciaForm(request.POST)
        if form.is_valid():
            form.save()
            return redirect(next_url)
    else:
        form = ReferenciaForm()
        cliente_param = request.GET.get("cliente")
        if cliente_param:
            form.fields["cliente"].initial = cliente_param

    context = {"form": form, "next_url": next_url}
    context.update(_contexto_clientes(request))
    return render(request, "referencias/crear_referencia.html", context)


@login_required
def enviar_solicitud_a_referencias(request, pk):
    from panel_cotizaciones.models import PanelCotizacion, PanelCotizacionColumna

    solicitud = get_object_or_404(_solicitudes_activas(), pk=pk)
    if not _puede_convertir_solicitud(request.user, solicitud):
        raise PermissionDenied("No tienes permisos para enviar esta solicitud al Panel de cotizaciones.")
    if getattr(solicitud, "referencia_generada", None):
        messages.info(request, "Esta solicitud ya tiene una Referencia historica.")
        return redirect("lista_referencias")
    if getattr(solicitud, "panel_cotizacion_generada", None):
        messages.info(request, "Esta solicitud ya fue enviada al Panel de cotizaciones.")
        return redirect("panel_cotizaciones:panel_cotizaciones")
    if request.method != "POST":
        return redirect("lista_solicitudes")

    columna = PanelCotizacionColumna.objects.filter(
        codigo=PanelCotizacion.Estado.REQUERIMIENTO,
        activa=True,
    ).first()
    if columna is None:
        raise PermissionDenied("No existe la columna Requerimiento en el Panel de cotizaciones.")

    try:
        with transaction.atomic():
            existente = PanelCotizacion.objects.filter(solicitud_origen=solicitud).first()
            if existente:
                messages.info(request, "Esta solicitud ya fue enviada al Panel de cotizaciones.")
                return redirect("panel_cotizaciones:panel_cotizaciones")
            datos = obtener_datos_panel_desde_solicitud(solicitud)
            asignados = datos.pop("asignados")
            tarjeta = PanelCotizacion.objects.create(
                **datos,
                prioridad=PanelCotizacion.Prioridad.MEDIA,
                estado=columna.codigo,
                columna=columna,
                creado_por=request.user,
                solicitud_origen=solicitud,
            )
            if asignados:
                tarjeta.asignados.set(asignados)
    except IntegrityError:
        messages.error(request, "Esta solicitud ya fue enviada al Panel de cotizaciones.")
        return redirect("panel_cotizaciones:panel_cotizaciones")

    messages.success(request, "Solicitud enviada al Panel de cotizaciones en Requerimiento.")
    return redirect("panel_cotizaciones:panel_cotizaciones")


@login_required
def editar_referencia(request, pk):
    next_url = _safe_next_url(request, "lista_referencias")
    if not puede_crear(request.user):
        raise PermissionDenied("No tienes permisos para editar referencias.")
    referencia = get_object_or_404(_referencias_activas(), pk=pk)
    form = ReferenciaForm(request.POST or None, instance=referencia)

    if request.method == "POST":
        if form.is_valid():
            form.save()
            return redirect(next_url)
    else:
        cliente_param = request.GET.get("cliente")
        if cliente_param:
            form.fields["cliente"].initial = cliente_param

    context = {"form": form, "next_url": next_url}
    context.update(_contexto_clientes(request))
    return render(request, "referencias/crear_referencia.html", context)


@login_required
@require_POST
def eliminar_referencia(request, pk):
    next_url = _safe_next_url(request, "lista_referencias")
    _requiere_admin(request.user)
    referencia = get_object_or_404(_referencias_activas(), pk=pk)
    with transaction.atomic():
        enviar_a_papelera(referencia, request.user)
    message = "La referencia se envió a la papelera correctamente."
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return JsonResponse(
            {
                "ok": True,
                "status": "ok",
                "id": referencia.pk,
                "message": message,
            }
        )
    messages.success(request, message)
    return redirect(next_url)


@login_required
@require_POST
def cambiar_ejecutivo_referencia(request, pk):
    next_url = _safe_next_url(request, "lista_referencias")
    _requiere_admin(request.user)
    referencia = get_object_or_404(_referencias_activas(), pk=pk)
    user_id = request.POST.get("ejecutivo")
    referencia.ejecutivo = get_object_or_404(User, id=user_id) if user_id else None
    referencia.save()
    return redirect(next_url)
