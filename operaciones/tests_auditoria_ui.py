from datetime import datetime, timezone as dt_timezone
from io import BytesIO

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from .models import OperacionAuditoria


@override_settings(SECURE_SSL_REDIRECT=False)
class AuditoriaUITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.lector = User.objects.create_user("auditor", password="clave-prueba")
        cls.lector.user_permissions.add(Permission.objects.get(codename="view_operacionauditoria"))
        cls.sin_permiso = User.objects.create_user("ejecutivo_prueba", password="clave-prueba")
        cls.otro = User.objects.create_user("otro", password="clave-prueba")
        cls.evento = OperacionAuditoria.objects.create(
            fecha=datetime(2026, 12, 5, 23, 30, tzinfo=dt_timezone.utc),
            actor=cls.lector, entidad="operacion", entidad_id=42, tipo="mover",
            anterior={"estado": "PENDIENTE"}, nuevo={"estado": "LISTO"},
            origen="manual", solicitud_id="req-42",
        )
        cls.rechazo = OperacionAuditoria.objects.create(
            fecha=datetime(2026, 12, 6, 8, 0, tzinfo=dt_timezone.utc),
            actor=cls.otro, entidad="operacion", entidad_id=43, tipo="mover",
            anterior={}, nuevo={}, origen="rechazo", solicitud_id="req-43",
        )
        cls.columna = OperacionAuditoria.objects.create(
            fecha=datetime(2026, 12, 6, 9, 0, tzinfo=dt_timezone.utc),
            actor=None, entidad="columna", entidad_id=42, tipo="ordenar",
            anterior={"orden": 1}, nuevo={"orden": 2}, origen="automatico",
        )

    def test_permisos_en_lista_detalle_exportacion_y_menu(self):
        rutas = [reverse("operaciones:auditoria_lista"),
                 reverse("operaciones:auditoria_detalle", args=[self.evento.pk]),
                 reverse("operaciones:auditoria_exportar")]
        for ruta in rutas:
            self.assertEqual(self.client.get(ruta).status_code, 302)
        self.client.force_login(self.sin_permiso)
        for ruta in rutas:
            self.assertEqual(self.client.get(ruta).status_code, 403)
        panel = self.client.get(reverse("operaciones:panel_operaciones"))
        self.assertNotContains(panel, "Bitácora de auditoría")
        self.client.force_login(self.lector)
        for ruta in rutas:
            self.assertEqual(self.client.get(ruta).status_code, 200)
            self.assertEqual(self.client.post(ruta).status_code, 405)
        self.assertContains(self.client.get(rutas[0]), "Bitácora de auditoría")

    def test_filtros_fecha_local_usuario_operacion_tipo_y_busqueda(self):
        self.client.force_login(self.lector)
        ruta = reverse("operaciones:auditoria_lista")
        filtros = {"usuario": str(self.lector.pk), "desde": "2026-12-05", "hasta": "2026-12-05",
                   "operacion": "42", "tipo": "mover", "buscar": "req-42"}
        respuesta = self.client.get(ruta, filtros)
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.context["pagina"].paginator.count, 1)
        self.assertContains(respuesta, "05/12/2026 17:30:00")
        self.assertNotContains(respuesta, "req-43")
        self.assertEqual(self.client.get(ruta, {"operacion": "42"}).context["pagina"].paginator.count, 1)
        self.assertEqual(self.client.get(ruta, {"desde": "2026-12-06"}).context["pagina"].paginator.count, 2)
        self.assertEqual(self.client.get(ruta, {"desde": "2026-12-07", "hasta": "2026-12-05"}).context["pagina"].paginator.count, 0)

    def test_detalle_escapa_html_y_consultas_no_escriben(self):
        self.client.force_login(self.lector)
        evento = OperacionAuditoria.objects.create(
            actor=self.lector, entidad="operacion", entidad_id=44, tipo="actualizar",
            anterior={"texto": "<script>alert(1)</script>"}, nuevo={}, origen="manual",
        )
        antes = OperacionAuditoria.objects.count()
        respuesta = self.client.get(reverse("operaciones:auditoria_detalle", args=[evento.pk]))
        self.assertContains(respuesta, "&lt;script&gt;")
        self.assertNotContains(respuesta, "<script>alert(1)</script>")
        self.client.get(reverse("operaciones:auditoria_lista"))
        self.client.get(reverse("operaciones:auditoria_exportar"))
        self.assertEqual(OperacionAuditoria.objects.count(), antes)

    def test_exportacion_respeta_filtros_y_neutraliza_formulas(self):
        self.client.force_login(self.lector)
        evento = OperacionAuditoria.objects.create(
            actor=self.lector, entidad="operacion", entidad_id=99, tipo="actualizar",
            anterior={}, nuevo={"formula": "=1+1"}, origen="manual", solicitud_id="=HYPERLINK(1)",
        )
        ruta = reverse("operaciones:auditoria_exportar")
        respuesta = self.client.get(ruta, {"operacion": "99"})
        self.assertEqual(respuesta.status_code, 200)
        libro = load_workbook(BytesIO(respuesta.content), read_only=True)
        filas = list(libro.active.values)
        self.assertEqual(len(filas), 2)
        self.assertEqual(filas[1][4], 99)
        self.assertEqual(filas[1][9], "'=HYPERLINK(1)")
        fecha = self.client.get(ruta, {"operacion": "42"})
        filas_fecha = list(load_workbook(BytesIO(fecha.content), read_only=True).active.values)
        self.assertEqual(filas_fecha[1][0], datetime(2026, 12, 5, 17, 30))
        self.assertEqual(self.client.get(ruta, {"operacion": "no-numero"}).status_code, 400)

    def test_paginacion_y_resultado_rechazado(self):
        self.client.force_login(self.lector)
        OperacionAuditoria.objects.bulk_create([
            OperacionAuditoria(entidad="operacion", entidad_id=100 + i, tipo="actualizar")
            for i in range(30)
        ])
        ruta = reverse("operaciones:auditoria_lista")
        primera = self.client.get(ruta)
        segunda = self.client.get(ruta, {"pagina": "2"})
        self.assertEqual(len(primera.context["pagina"].object_list), 30)
        self.assertEqual(len(segunda.context["pagina"].object_list), 3)
        self.assertContains(self.client.get(ruta, {"usuario": str(self.otro.pk)}), "Rechazado")
