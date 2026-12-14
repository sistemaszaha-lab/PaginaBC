from django.contrib import admin
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.template.response import TemplateResponse
from django.utils.cache import add_never_cache_headers
import secrets

from .models import (
    AuditoriaAccesoIntento,
    AuditoriaCredencial,
    Operacion,
    OperacionArchivo,
    OperacionColumna,
    OperacionComentario,
    OperacionEnlace,
    OperacionEtiqueta,
    OperacionOpcion,
)

from .audit_codes import generar_o_renovar, revocar


class AuditoriaAdminSite(admin.AdminSite):
    site_header = "Administración de auditoría"
    site_title = "Auditoría | Zaha OPS"
    index_title = "Credenciales e intentos"


auditoria_admin = AuditoriaAdminSite(name="auditoria_admin")


def _puede_administrar_auditoria(user):
    if not user or not user.is_authenticated or not user.is_active or not user.is_staff:
        return False
    permiso = dict(codename="manage_auditoriacredencial",
                   content_type__app_label="operaciones",
                   content_type__model="auditoriacredencial")
    return (user.user_permissions.filter(**permiso).exists() or
            user.groups.filter(permissions__codename=permiso["codename"],
                               permissions__content_type__app_label="operaciones",
                               permissions__content_type__model="auditoriacredencial").exists())


def _respuesta_codigo_unico(request, codigo):
    respuesta = TemplateResponse(request, "admin/operaciones/codigo_auditoria_unico.html", {
        **auditoria_admin.each_context(request), "codigo": codigo,
        "titulo": "Código de auditoría generado",
    })
    add_never_cache_headers(respuesta)
    return respuesta


class _AdminAuditoriaRestringido:
    change_list_template = "admin/operaciones/auditoria_change_list.html"

    def has_module_permission(self, request):
        return _puede_administrar_auditoria(request.user)

    def has_view_permission(self, request, obj=None):
        return _puede_administrar_auditoria(request.user)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AuditoriaCredencial, site=auditoria_admin)
class AuditoriaCredencialAdmin(_AdminAuditoriaRestringido, admin.ModelAdmin):
    list_display = ("usuario", "estado", "creada_en", "renovada_en")
    list_select_related = ("usuario",)
    search_fields = ("usuario__username",)
    fields = ("usuario", "activa", "version", "creada_en", "renovada_en")
    actions = ("renovar_codigo", "revocar_codigo")

    def has_add_permission(self, request):
        return _puede_administrar_auditoria(request.user)

    def has_change_permission(self, request, obj=None):
        return _puede_administrar_auditoria(request.user)

    def has_manage_permission(self, request):
        return _puede_administrar_auditoria(request.user)

    def get_fields(self, request, obj=None):
        return self.fields if obj else ("usuario",)

    def get_readonly_fields(self, request, obj=None):
        return self.fields if obj else ()

    def estado(self, obj):
        return "Activa" if obj.activa else "Revocada"

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "usuario":
            kwargs["queryset"] = get_user_model().objects.exclude(credencial_auditoria__isnull=False)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        if change:
            return
        codigo = secrets.token_urlsafe(24)
        obj.codigo_hash = make_password(codigo)
        obj._codigo_unico = codigo
        super().save_model(request, obj, form, change)

    def response_add(self, request, obj, post_url_continue=None):
        return _respuesta_codigo_unico(request, obj._codigo_unico)

    @admin.action(description="Renovar código seleccionado", permissions=["manage"])
    def renovar_codigo(self, request, queryset):
        if queryset.count() != 1:
            self.message_user(request, "Selecciona exactamente una credencial.", level=messages.ERROR)
            return None
        codigo = generar_o_renovar(queryset.first().usuario)
        return _respuesta_codigo_unico(request, codigo)

    @admin.action(description="Revocar credenciales seleccionadas", permissions=["manage"])
    def revocar_codigo(self, request, queryset):
        for credencial in queryset.select_related("usuario"):
            revocar(credencial.usuario)
        self.message_user(request, "Credenciales revocadas.")


@admin.register(AuditoriaAccesoIntento, site=auditoria_admin)
class AuditoriaAccesoIntentoAdmin(_AdminAuditoriaRestringido, admin.ModelAdmin):
    list_display = ("fecha", "usuario", "resultado", "ip")
    list_filter = ("resultado", "fecha")
    search_fields = ("usuario__username",)
    list_select_related = ("usuario",)


@admin.register(OperacionColumna)
class OperacionColumnaAdmin(admin.ModelAdmin):
    list_display = ("nombre", "codigo", "orden", "activa", "creada_por")
    list_filter = ("activa",)
    search_fields = ("nombre", "codigo")
    readonly_fields = ("fecha_creacion", "fecha_actualizacion")

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj and obj.codigo == "FACTURA_FLETES_1":
            return (*fields, "codigo")
        return fields


@admin.register(Operacion)
class OperacionAdmin(admin.ModelAdmin):
    list_display = ("titulo", "cliente", "estado", "columna", "prioridad", "creado_por", "fecha_creacion")
    list_filter = ("estado", "columna", "prioridad", "fecha_creacion")
    search_fields = ("titulo", "descripcion", "cliente__nombre")
    readonly_fields = ("fecha_creacion", "estado")
    filter_horizontal = ("asignados", "etiquetas", "opciones")

    def save_model(self, request, obj, form, change):
        anterior = (Operacion.objects.filter(pk=obj.pk)
                    .values_list("columna_id", flat=True).first()) if change else None
        obj._entrada_automatizacion = not change or anterior != obj.columna_id
        if obj.columna_id:
            obj.estado = obj.columna.codigo
        super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        from cuenta_gastos.services import crear_copia_flete_desde_operacion

        super().save_related(request, form, formsets, change)
        if getattr(form.instance, "_entrada_automatizacion", False):
            crear_copia_flete_desde_operacion(form.instance, creado_por=request.user)


@admin.register(OperacionEtiqueta)
class OperacionEtiquetaAdmin(admin.ModelAdmin):
    list_display = ("nombre", "color", "fecha_creacion")
    search_fields = ("nombre",)
    readonly_fields = ("fecha_creacion",)


@admin.register(OperacionOpcion)
class OperacionOpcionAdmin(admin.ModelAdmin):
    list_display = ("nombre", "fecha_creacion")
    search_fields = ("nombre",)
    readonly_fields = ("fecha_creacion",)


@admin.register(OperacionComentario)
class OperacionComentarioAdmin(admin.ModelAdmin):
    list_display = ("operacion", "usuario", "fecha")
    list_filter = ("fecha",)
    search_fields = ("comentario",)
    readonly_fields = ("fecha",)


@admin.register(OperacionArchivo)
class OperacionArchivoAdmin(admin.ModelAdmin):
    list_display = ("operacion", "archivo", "subido_por", "fecha")
    list_filter = ("fecha",)
    readonly_fields = ("fecha",)


@admin.register(OperacionEnlace)
class OperacionEnlaceAdmin(admin.ModelAdmin):
    list_display = ("operacion", "titulo", "url", "creado_por", "fecha")
    list_filter = ("fecha",)
    readonly_fields = ("fecha",)
