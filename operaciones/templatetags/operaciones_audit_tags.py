from django import template

from operaciones.audit_access import puede_ver_auditoria


register = template.Library()


@register.filter
def acceso_auditoria_explicito(user):
    return puede_ver_auditoria(user)
