"""Regresiones del incidente de orden, edición y copia de Operaciones."""
from datetime import date

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from .models import Operacion, OperacionAuditoria, OperacionColumna
from .services import copiar_operacion_a_columna
from .views import _columnas_kanban


@override_settings(PERFORMANCE_DEBUG=False)
class HotfixOperacionesTests(TestCase):
    def setUp(self):
        self.usuario = get_user_model().objects.create_user("hotfix-owner", password="pass")
        self.otro = get_user_model().objects.create_user("hotfix-other", password="pass")
        self.pickup = OperacionColumna.objects.get(codigo=Operacion.Estado.COORDINAR_PICKUP)
        self.transito = OperacionColumna.objects.get(codigo=Operacion.Estado.TRANSITO_INTERNACIONAL)
        self.pendiente = OperacionColumna.objects.get(codigo=Operacion.Estado.PENDIENTE)
        self.client = Client()
        self.client.force_login(self.usuario)

    def crear(self, columna, *, etd=None, eta=None, posicion=0):
        return Operacion.objects.create(
            titulo="Tarjeta", estado=columna.codigo, columna=columna,
            fecha_vencimiento=etd, eta=eta, posicion=posicion, creado_por=self.usuario,
        )

    def ids_visibles(self, codigo):
        columnas = _columnas_kanban(None, usuario_autenticado=self.usuario)
        return [op.pk for col in columnas if col["codigo"] == codigo for op in col["items"]]

    def mover(self, op, columna, **kwargs):
        payload = {"estado": columna.codigo, "columna_id": columna.pk,
                   "origen_estado": op.estado, "origen_columna_id": op.columna_id,
                   "origen_version": str(OperacionColumna.objects.get(pk=op.columna_id).movimientos_version),
                   "destino_version": str(OperacionColumna.objects.get(pk=columna.pk).movimientos_version)}
        payload.update(kwargs)
        return self.client.post(reverse("operaciones:mover_operacion", args=[op.pk]), payload)

    def test_fechas_iguales_y_vacias_usan_id_estable(self):
        a = self.crear(self.pickup, etd=date(2027, 1, 3), posicion=50)
        b = self.crear(self.pickup, etd=date(2027, 1, 3), posicion=1)
        c = self.crear(self.pickup)
        self.assertEqual(self.ids_visibles(self.pickup.codigo), [a.pk, b.pk, c.pk])
        x = self.crear(self.transito, eta=date(2027, 1, 4), posicion=50)
        y = self.crear(self.transito, eta=date(2027, 1, 4), posicion=1)
        z = self.crear(self.transito)
        self.assertEqual(self.ids_visibles(self.transito.codigo), [x.pk, y.pk, z.pk])

    def test_entrada_a_cronologica_ignora_vecinos_visuales(self):
        previo = self.crear(self.transito, eta=date(2027, 1, 2))
        op = self.crear(self.pendiente, eta=date(2027, 1, 1))
        respuesta = self.mover(op, self.transito, anterior_id=str(previo.pk))
        self.assertEqual(respuesta.status_code, 200)
        op.refresh_from_db()
        self.assertEqual(op.estado, self.transito.codigo)
        self.assertEqual(self.ids_visibles(self.transito.codigo), [op.pk, previo.pk])

    def test_reorden_cronologico_rechazado_sin_escritura(self):
        op = self.crear(self.pickup, etd=date(2027, 1, 1), posicion=8)
        respuesta = self.mover(op, self.pickup)
        self.assertEqual(respuesta.status_code, 409)
        op.refresh_from_db()
        self.assertEqual(op.posicion, 8)

    def test_version_obsoleta_rechaza_movimiento(self):
        op = self.crear(self.pendiente)
        respuesta = self.mover(op, self.transito, origen_version="999999")
        self.assertEqual(respuesta.status_code, 409)
        op.refresh_from_db()
        self.assertEqual(op.estado, self.pendiente.codigo)

    def test_edicion_concurrente_rechaza_segundo_usuario_y_audita(self):
        op = self.crear(self.pickup, etd=date(2027, 1, 1))
        url = reverse("operaciones:editar_operacion_rapida", args=[op.pk])
        import re
        token = re.search(r'name="edicion_version" value="([^"]+)"', self.client.get(url).json()["html"]).group(1)
        primera = self.client.post(url, {"titulo": "Primera", "fecha_vencimiento": "2027-01-02", "edicion_version": token})
        self.assertEqual(primera.status_code, 200)
        segundo = Client()
        segundo.force_login(self.otro)
        respuesta = segundo.post(url, {"fecha_vencimiento": "2027-01-03", "edicion_version": token})
        self.assertEqual(respuesta.status_code, 409)
        op.refresh_from_db()
        self.assertEqual(op.fecha_vencimiento, date(2027, 1, 2))
        evento = OperacionAuditoria.objects.filter(entidad="operacion", entidad_id=op.pk, tipo="actualizar").last()
        self.assertEqual(evento.actor_id, self.usuario.pk)
        self.assertEqual(evento.anterior["fecha_vencimiento"], "2027-01-01")
        self.assertEqual(evento.nuevo["fecha_vencimiento"], "2027-01-02")
        self.assertTrue(OperacionAuditoria.objects.filter(entidad_id=op.pk, tipo="conflicto_editar", origen="rechazo").exists())

    def test_edicion_parcial_no_pisa_estado_y_reordena_fecha(self):
        op = self.crear(self.pickup, etd=date(2027, 1, 2))
        anterior = self.crear(self.pickup, etd=date(2027, 1, 1))
        respuesta = self.client.post(reverse("operaciones:editar_operacion_rapida", args=[op.pk]),
                                     {"fecha_vencimiento": "2026-12-31"})
        self.assertEqual(respuesta.status_code, 200)
        op.refresh_from_db()
        self.assertEqual(op.estado, self.pickup.codigo)
        self.assertEqual(self.ids_visibles(self.pickup.codigo), [op.pk, anterior.pk])

    def test_copia_conserva_etd_visible_y_legacy(self):
        op = self.crear(self.pendiente, etd=date(2027, 1, 2), eta=date(2027, 1, 4))
        op.etd = date(2026, 10, 1)
        op.save(update_fields=["etd"])
        copia = copiar_operacion_a_columna(op, self.pickup, self.usuario)
        copia.refresh_from_db()
        self.assertEqual(copia.fecha_vencimiento, op.fecha_vencimiento)
        self.assertEqual(copia.etd, op.etd)
        self.assertEqual(copia.eta, op.eta)

    def test_edicion_completa_persiste_fechas_y_detalles(self):
        op = self.crear(self.pickup, etd=date(2027, 1, 2))
        url = reverse("operaciones:editar_operacion", args=[op.pk])
        respuesta = self.client.post(url, {
            "titulo": "Detalle guardado", "prioridad": Operacion.Prioridad.ALTA,
            "fecha_vencimiento": "2027-01-04", "eta": "2027-01-07",
        }, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(respuesta.status_code, 200)
        op.refresh_from_db()
        self.assertEqual((op.titulo, op.prioridad, op.fecha_vencimiento, op.eta),
                         ("Detalle guardado", Operacion.Prioridad.ALTA, date(2027, 1, 4), date(2027, 1, 7)))
        evento = OperacionAuditoria.objects.filter(entidad="operacion", entidad_id=op.pk, tipo="actualizar").last()
        self.assertEqual(set(evento.nuevo), {"titulo", "prioridad", "fecha_vencimiento", "eta"})

    def test_modal_invalido_no_devuelve_200(self):
        op = self.crear(self.pickup)
        respuesta = self.client.post(reverse("operaciones:detalle_operacion_modal", args=[op.pk]),
                                     {"fecha_vencimiento": "fecha inválida"},
                                     HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(respuesta.status_code, 400)
        self.assertFalse(respuesta.json()["success"])
        op.refresh_from_db()
        self.assertIsNone(op.fecha_vencimiento)
