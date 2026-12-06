"""Autorización explícita de la consulta de auditoría.

``has_perm`` concede todos los permisos a superusuarios; aquí se requiere una
asignación real al usuario o a uno de sus grupos.
"""

from functools import wraps

from django.core.exceptions import PermissionDenied


def puede_ver_auditoria(user):
    if not user or not user.is_authenticated or not user.is_active:
        return False
    if hasattr(user, "_acceso_auditoria_explicito"):
        return user._acceso_auditoria_explicito
    permiso = {
        "codename": "view_operacionauditoria",
        "content_type__app_label": "operaciones",
        "content_type__model": "operacionauditoria",
    }
    autorizado = (user.user_permissions.filter(**permiso).exists() or
                  user.groups.filter(permissions__codename=permiso["codename"],
                                     permissions__content_type__app_label="operaciones",
                                     permissions__content_type__model="operacionauditoria").exists())
    user._acceso_auditoria_explicito = autorizado
    return autorizado


def requiere_auditoria_explicita(vista):
    @wraps(vista)
    def protegida(request, *args, **kwargs):
        if not puede_ver_auditoria(request.user):
            raise PermissionDenied
        return vista(request, *args, **kwargs)
    return protegida
