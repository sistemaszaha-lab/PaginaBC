import re
import secrets
import logging
from io import StringIO
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.sessions.backends.db import SessionStore
from django.db import close_old_connections, connection
from django.test import Client, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from .audit_access import SESION_AUDITORIA
from .audit_codes import generar_o_renovar, revocar, verificar_codigo
from .models import AuditoriaAccesoIntento, AuditoriaCredencial, OperacionAuditoria


@override_settings(SECURE_SSL_REDIRECT=False)
class AuditoriaSegundaCapaTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.usuario = User.objects.create_user("lector_seguro")
        self.usuario.user_permissions.add(Permission.objects.get(codename="view_operacionauditoria"))
        self.otro = User.objects.create_user("otro_lector")
        self.otro.user_permissions.add(Permission.objects.get(codename="view_operacionauditoria"))
        self.codigo = secrets.token_urlsafe(24)
        self.credencial = AuditoriaCredencial.objects.create(usuario=self.usuario, codigo_hash=make_password(self.codigo))
        self.evento = OperacionAuditoria.objects.create(entidad="operacion", entidad_id=42, tipo="mover", nuevo={"estado": "LISTO"})
        self.rutas = [reverse("operaciones:auditoria_lista"),
                      reverse("operaciones:auditoria_detalle", args=[self.evento.pk]),
                      reverse("operaciones:auditoria_exportar")]
        self.verificar = reverse("operaciones:auditoria_verificar_acceso")
        self.client.force_login(self.usuario)

    def desbloquear(self, codigo=None):
        return self.client.post(self.verificar, {"codigo": self.codigo if codigo is None else codigo})

    def test_urls_directas_y_excel_sin_codigo(self):
        for ruta in self.rutas:
            respuesta = self.client.get(ruta)
            self.assertEqual(respuesta.status_code, 403)
            self.assertNotIn(b"LISTO", respuesta.content)
            self.assertIn("no-store", respuesta["Cache-Control"])
        respuesta = self.desbloquear()
        self.assertEqual(respuesta.status_code, 200)
        self.assertIn("no-store", respuesta["Cache-Control"])
        self.assertNotIn(self.codigo, self.client.cookies["sessionid"].value)
        for ruta in self.rutas:
            respuesta = self.client.get(ruta)
            self.assertEqual(respuesta.status_code, 200)
            self.assertIn("no-store", respuesta["Cache-Control"])

    def test_expiracion_absoluta_y_aislamiento_entre_sesiones_y_usuarios(self):
        self.assertEqual(self.desbloquear().status_code, 200)
        vence = self.client.session[SESION_AUDITORIA]["vence"]
        self.assertEqual(self.client.get(self.rutas[0]).status_code, 200)
        self.assertEqual(self.client.session[SESION_AUDITORIA]["vence"], vence)
        otra_sesion = Client()
        otra_sesion.force_login(self.usuario)
        self.assertEqual(otra_sesion.get(self.rutas[0]).status_code, 403)
        otra_sesion.force_login(self.otro)
        self.assertEqual(otra_sesion.get(self.rutas[0]).status_code, 403)
        sesion = self.client.session
        acceso = sesion[SESION_AUDITORIA]
        acceso["vence"] = (timezone.now() - timedelta(seconds=1)).timestamp()
        sesion[SESION_AUDITORIA] = acceso
        sesion.save()
        self.assertEqual(self.client.get(self.rutas[0]).status_code, 403)

    def test_logout_perdida_de_permiso_renovacion_y_revocacion(self):
        self.assertEqual(self.desbloquear().status_code, 200)
        self.usuario.user_permissions.clear()
        self.assertEqual(self.client.get(self.rutas[0]).status_code, 403)
        self.usuario.user_permissions.add(Permission.objects.get(codename="view_operacionauditoria"))
        self.assertEqual(self.client.get(self.rutas[0]).status_code, 403)
        self.assertEqual(self.desbloquear().status_code, 200)
        nuevo = generar_o_renovar(self.usuario)
        self.assertNotEqual(nuevo, self.codigo)
        self.assertEqual(self.client.get(self.rutas[0]).status_code, 403)
        self.assertEqual(self.desbloquear().status_code, 400)
        self.assertEqual(self.desbloquear(nuevo).status_code, 200)
        revocar(self.usuario)
        self.assertEqual(self.client.get(self.rutas[0]).status_code, 403)
        self.assertEqual(self.desbloquear(nuevo).status_code, 400)
        renovado = generar_o_renovar(self.usuario)
        self.assertEqual(self.desbloquear(renovado).status_code, 200)
        self.client.logout()
        self.client.force_login(self.usuario)
        self.assertEqual(self.client.get(self.rutas[0]).status_code, 403)

    def test_limite_de_intentos_registro_y_ausencia_de_codigos(self):
        falso = secrets.token_urlsafe(24)
        salida = StringIO()
        handler = logging.StreamHandler(salida)
        logging.getLogger().addHandler(handler)
        try:
            for _ in range(5):
                respuesta = self.desbloquear(falso)
                self.assertEqual(respuesta.status_code, 400)
                self.assertNotIn(falso, respuesta.content.decode())
        finally:
            logging.getLogger().removeHandler(handler)
        self.assertEqual(self.desbloquear(self.codigo).status_code, 429)
        self.assertEqual(list(AuditoriaAccesoIntento.objects.values_list("resultado", flat=True)),
                         ["bloqueado", "fallido", "fallido", "fallido", "fallido", "fallido"])
        self.assertFalse(AuditoriaCredencial.objects.filter(codigo_hash__contains=falso).exists())
        self.assertNotIn(falso, str(list(AuditoriaAccesoIntento.objects.values())))
        self.assertNotIn(self.codigo, str(list(AuditoriaAccesoIntento.objects.values())))
        self.assertNotIn(falso, salida.getvalue())
        self.assertNotIn(self.codigo, salida.getvalue())

    def test_renovacion_reinicia_bloqueo_y_cinco_fallos_antiguos_no_bloquean(self):
        for _ in range(5):
            self.assertEqual(self.desbloquear("erroneo").status_code, 400)
        self.assertEqual(self.desbloquear(self.codigo).status_code, 429)
        AuditoriaAccesoIntento.objects.filter(resultado="fallido").update(fecha=timezone.now() - timedelta(minutes=16))
        self.assertEqual(self.desbloquear().status_code, 200)
        self.client.logout()
        self.client.force_login(self.usuario)
        for _ in range(5):
            self.assertEqual(self.desbloquear("erroneo").status_code, 400)
        self.assertEqual(self.desbloquear(self.codigo).status_code, 429)
        nuevo = generar_o_renovar(self.usuario)
        self.assertEqual(self.desbloquear(nuevo).status_code, 200)

    def test_sin_credencial_sin_permiso_superusuario_y_solicitudes_manipuladas(self):
        self.client.force_login(self.otro)
        self.assertEqual(self.client.post(self.verificar, {"codigo": self.codigo}).status_code, 400)
        self.assertEqual(self.client.get(self.verificar).status_code, 405)
        self.assertEqual(self.client.post(self.verificar, {"codigo": "x" * 129}).status_code, 400)
        admin = get_user_model().objects.create_superuser("super_sin_permiso")
        self.client.force_login(admin)
        self.assertEqual(self.client.post(self.verificar, {"codigo": self.codigo}).status_code, 403)
        for ruta in self.rutas:
            self.assertEqual(self.client.get(ruta).status_code, 403)
        self.assertEqual(AuditoriaAccesoIntento.objects.filter(resultado="denegado").count(), 1)

    def test_csrf_obligatorio(self):
        cliente = Client(enforce_csrf_checks=True)
        cliente.force_login(self.usuario)
        self.assertEqual(cliente.post(self.verificar, {"codigo": self.codigo}).status_code, 403)
        cliente.get(reverse("operaciones:panel_operaciones"))
        token = cliente.cookies["csrftoken"].value
        self.assertEqual(cliente.post(self.verificar, {"codigo": self.codigo}, HTTP_X_CSRFTOKEN=token).status_code, 200)

    def test_sesion_manipulada_no_sustituye_credencial(self):
        sesion = self.client.session
        sesion[SESION_AUDITORIA] = {"usuario": self.otro.pk, "version": 1,
                                    "vence": (timezone.now() + timedelta(minutes=15)).timestamp()}
        sesion.save()
        self.assertEqual(self.client.get(self.rutas[0]).status_code, 403)
        sesion = self.client.session
        sesion[SESION_AUDITORIA] = {"usuario": self.usuario.pk, "version": 999,
                                    "vence": (timezone.now() + timedelta(minutes=15)).timestamp()}
        sesion.save()
        self.assertEqual(self.client.get(self.rutas[0]).status_code, 403)


@override_settings(SECURE_SSL_REDIRECT=False)
class AuditoriaCredencialAdminTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("admin_codigos")
        self.destinatario = get_user_model().objects.create_user("destinatario")
        self.url_lista = reverse("auditoria_admin:operaciones_auditoriacredencial_changelist")
        self.url_alta = reverse("auditoria_admin:operaciones_auditoriacredencial_add")
        self.client.force_login(self.admin)

    def test_admin_requiere_permiso_independiente_y_no_expone_hash(self):
        self.assertEqual(self.client.get(self.url_lista).status_code, 403)
        self.assertEqual(self.client.get(self.url_alta).status_code, 403)
        self.assertEqual(self.client.post(self.url_alta, {"usuario": self.destinatario.pk}).status_code, 403)
        self.assertEqual(self.client.get(reverse("auditoria_admin:operaciones_auditoriaaccesointento_changelist")).status_code, 403)
        permiso = Permission.objects.get(codename="manage_auditoriacredencial")
        self.admin.user_permissions.add(permiso)
        self.assertEqual(self.client.get(self.url_lista).status_code, 200)
        respuesta = self.client.post(self.url_alta, {"usuario": self.destinatario.pk, "_save": "Guardar"})
        self.assertEqual(respuesta.status_code, 200)
        codigo = re.search(r'<code id="codigo-auditoria">([^<]+)</code>', respuesta.content.decode()).group(1)
        self.assertGreaterEqual(len(codigo), 32)
        self.assertIn("no-store", respuesta["Cache-Control"])
        credencial = AuditoriaCredencial.objects.get(usuario=self.destinatario)
        self.assertTrue(check_password(codigo, credencial.codigo_hash))
        self.assertNotEqual(codigo, credencial.codigo_hash)
        lista = self.client.get(self.url_lista)
        self.assertNotIn(codigo, lista.content.decode())
        self.assertNotIn("codigo_hash", lista.content.decode())
        self.assertIn("no-store", lista["Cache-Control"])
        detalle = self.client.get(reverse("auditoria_admin:operaciones_auditoriacredencial_change", args=[credencial.pk]))
        self.assertNotIn(codigo, detalle.content.decode())
        self.assertNotIn("codigo_hash", detalle.content.decode())
        self.client.post(reverse("auditoria_admin:operaciones_auditoriacredencial_change", args=[credencial.pk]),
                         {"codigo_hash": "hash-manipulado", "activa": "0", "_save": "Guardar"})
        credencial.refresh_from_db()
        self.assertTrue(credencial.activa)
        self.assertTrue(check_password(codigo, credencial.codigo_hash))
        renovacion = self.client.post(self.url_lista, {"action": "renovar_codigo", "_selected_action": credencial.pk})
        self.assertEqual(renovacion.status_code, 200)
        nuevo = re.search(r'<code id="codigo-auditoria">([^<]+)</code>', renovacion.content.decode()).group(1)
        self.assertNotEqual(codigo, nuevo)
        credencial.refresh_from_db()
        self.assertTrue(check_password(nuevo, credencial.codigo_hash))
        self.client.post(self.url_lista, {"action": "revocar_codigo", "_selected_action": credencial.pk})
        credencial.refresh_from_db()
        self.assertFalse(credencial.activa)
        self.assertEqual(credencial.version, 3)
        self.assertEqual(self.client.get(reverse("auditoria_admin:operaciones_auditoriaaccesointento_changelist")).status_code, 200)

    def test_gestor_por_grupo_no_recibe_permiso_de_lectura(self):
        gestor = get_user_model().objects.create_user("gestor", is_staff=True)
        grupo = Group.objects.create(name="Gestores de códigos")
        grupo.permissions.add(Permission.objects.get(codename="manage_auditoriacredencial"))
        gestor.groups.add(grupo)
        self.client.force_login(gestor)
        self.assertEqual(self.client.get(self.url_lista).status_code, 200)
        self.assertEqual(self.client.get(reverse("operaciones:auditoria_lista")).status_code, 403)


@skipUnlessDBFeature("has_select_for_update")
@override_settings(SECURE_SSL_REDIRECT=False)
class AuditoriaIntentosConcurrentesTests(TransactionTestCase):
    def test_seis_intentos_simultaneos_producen_cinco_fallos_y_un_bloqueo(self):
        usuario = get_user_model().objects.create_user("lector_concurrente")
        AuditoriaCredencial.objects.create(usuario=usuario, codigo_hash=make_password(secrets.token_urlsafe(24)))

        def intento(_):
            close_old_connections()
            try:
                usuario_local = get_user_model().objects.get(pk=usuario.pk)
                solicitud = SimpleNamespace(user=usuario_local, META={"REMOTE_ADDR": "127.0.0.1"}, session=SessionStore())
                return verificar_codigo(solicitud, secrets.token_urlsafe(24))[2]
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=6) as executor:
            estados = list(executor.map(intento, range(6)))
        self.assertEqual(sorted(estados), [400] * 5 + [429])
        self.assertEqual(AuditoriaAccesoIntento.objects.filter(resultado="fallido").count(), 5)
        self.assertEqual(AuditoriaAccesoIntento.objects.filter(resultado="bloqueado").count(), 1)
