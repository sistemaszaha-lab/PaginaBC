from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from io import StringIO
from unittest.mock import patch
from cuenta_gastos.services import CuentaGastosTransferError

from .models import Operacion, OperacionAuditoria, OperacionColumna
from .views import _version_columnas


@override_settings(PERFORMANCE_DEBUG=False)
class IntegridadAuditoriaTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_superuser("admin-integridad", "admin@example.invalid", "pass")
        self.ejecutivo = User.objects.create_user("ejecutivo-integridad", password="pass")
        self.col1 = OperacionColumna.objects.get(codigo=Operacion.Estado.PENDIENTE)
        self.col2 = OperacionColumna.objects.get(codigo=Operacion.Estado.SEGUROS)
        self.client = Client()

    def columnas(self):
        return list(OperacionColumna.objects.filter(activa=True).order_by("orden", "pk"))

    def test_reordenar_requiere_permiso_y_lista_global(self):
        columnas = self.columnas()
        ids = [c.pk for c in columnas]
        url = reverse("operaciones:columna_reordenar")
        self.client.force_login(self.ejecutivo)
        response = self.client.post(url, {"columnas[]": ids, "version": _version_columnas(columnas)},
                                    HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 403)
        self.client.force_login(self.admin)
        response = self.client.post(url, {"columnas[]": ids[:2], "version": _version_columnas(columnas)},
                                    HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 400)
        self.assertEqual([c.pk for c in self.columnas()], ids)

    def test_reordenar_con_columna_privada_mantiene_el_orden_global_completo(self):
        privada = OperacionColumna.objects.create(nombre="Privada", codigo="PRIVADA_AJENA",
                                                  orden=100, visible_para_todos=False,
                                                  creada_por=self.ejecutivo)
        columnas = self.columnas()
        self.client.force_login(self.admin)
        panel = self.client.get(reverse("operaciones:panel_operaciones"))
        self.assertContains(panel, '"canReorderColumns": true')
        self.assertNotContains(panel, f'data-columna-id="{privada.pk}"')
        self.assertNotContains(panel, f'"globalColumnIds"')
        self.assertNotContains(panel, "PRIVADA_AJENA")
        self.assertNotContains(panel, "Privada")
        # La columna privada permanece en su lugar; solo cambian las visibles.
        nuevo_orden = [c.pk for c in reversed(columnas[:-1])]
        response = self.client.post(reverse("operaciones:columna_reordenar"), {
            "columnas[]": nuevo_orden,
            "version": _version_columnas(columnas),
        }, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 200)
        privada.refresh_from_db()
        self.assertEqual(privada.orden, len(columnas))

    def test_frontend_no_ofrece_reorden_global_a_ejecutivo(self):
        self.client.force_login(self.ejecutivo)
        response = self.client.get(reverse("operaciones:panel_operaciones"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '"canReorderColumns": false')

    def test_solo_lectura_no_ve_columna_privada_ajena(self):
        lectura = get_user_model().objects.create_user("lectura-integridad", password="pass")
        lectura.groups.add(Group.objects.get_or_create(name="SOLO_LECTURA")[0])
        privada = OperacionColumna.objects.create(nombre="Secreta", codigo="SECRETA_AJENA",
                                                  orden=100, visible_para_todos=False,
                                                  creada_por=self.admin)
        self.client.force_login(lectura)
        response = self.client.get(reverse("operaciones:panel_operaciones"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, f'data-columna-id="{privada.pk}"')

    def test_reordenar_obsoleto_y_sin_cambio(self):
        self.client.force_login(self.admin)
        columnas = self.columnas()
        ids = [c.pk for c in columnas]
        url = reverse("operaciones:columna_reordenar")
        datos = {"columnas[]": ids, "version": _version_columnas(columnas)}
        antes = OperacionAuditoria.objects.count()
        self.assertEqual(self.client.post(url, datos, HTTP_X_REQUESTED_WITH="XMLHttpRequest").status_code, 200)
        self.assertEqual(OperacionAuditoria.objects.count(), antes)
        datos["columnas[]"] = list(reversed(ids))
        self.assertEqual(self.client.post(url, datos, HTTP_X_REQUESTED_WITH="XMLHttpRequest").status_code, 200)
        self.assertEqual([c.pk for c in self.columnas()], list(reversed(ids)))
        self.assertEqual(self.client.post(url, datos, HTTP_X_REQUESTED_WITH="XMLHttpRequest").status_code, 409)

    def test_movimiento_filtrado_usa_vecinos_y_audita_desplazados(self):
        a = Operacion.objects.create(titulo="A", estado=self.col1.codigo, columna=self.col1,
                                     posicion=0, creado_por=self.admin)
        oculto = Operacion.objects.create(titulo="Oculto", estado=self.col1.codigo, columna=self.col1,
                                          posicion=1, creado_por=self.admin)
        b = Operacion.objects.create(titulo="B", estado=self.col1.codigo, columna=self.col1,
                                     posicion=2, creado_por=self.admin)
        a.asignados.add(self.ejecutivo)
        b.asignados.add(self.ejecutivo)
        self.client.force_login(self.admin)
        self.col1.refresh_from_db()
        response = self.client.post(reverse("operaciones:mover_operacion", args=[b.pk]), {
            "estado": self.col1.codigo, "columna_id": self.col1.pk,
            "origen_estado": self.col1.codigo, "origen_columna_id": self.col1.pk,
            "origen_version": self.col1.movimientos_version,
            "destino_version": self.col1.movimientos_version, "siguiente_id": a.pk,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(Operacion.objects.filter(pk__in=[a.pk, b.pk, oculto.pk])
                              .order_by("posicion").values_list("pk", flat=True)), [b.pk, a.pk, oculto.pk])
        self.assertTrue(OperacionAuditoria.objects.filter(entidad_id=oculto.pk, tipo="desplazamiento").exists())
        self.assertTrue(b.asignados.filter(pk=self.ejecutivo.pk).exists())

    def test_movimiento_obsoleto_y_payload_manipulado(self):
        op = Operacion.objects.create(titulo="X", estado=self.col1.codigo, columna=self.col1,
                                     creado_por=self.admin)
        url = reverse("operaciones:mover_operacion", args=[op.pk])
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(url, {"estado": self.col2.codigo,
                                               "columna_id": self.col1.pk}).status_code, 400)
        self.assertEqual(self.client.post(url, {"estado": self.col2.codigo,
                                               "posicion": 0}).status_code, 400)
        self.assertEqual(self.client.post(url, {"estado": self.col2.codigo,
                                               "origen_estado": "OBSOLETO"}).status_code, 409)
        op.refresh_from_db()
        self.assertEqual(op.estado, self.col1.codigo)

    def test_movimiento_a_hueco_no_reescribe_tarjetas_ajenas(self):
        origen = Operacion.objects.create(titulo="Mover", estado=self.col1.codigo,
                                          columna=self.col1, creado_por=self.admin)
        uno = Operacion.objects.create(titulo="Uno", estado=self.col2.codigo,
                                       columna=self.col2, posicion=100, creado_por=self.admin)
        dos = Operacion.objects.create(titulo="Dos", estado=self.col2.codigo,
                                       columna=self.col2, posicion=200, creado_por=self.admin)
        self.col1.refresh_from_db()
        self.col2.refresh_from_db()
        self.client.force_login(self.admin)
        auditorias_ajenas = OperacionAuditoria.objects.filter(entidad="operacion",
                                                               entidad_id__in=[uno.pk, dos.pk]).count()
        response = self.client.post(reverse("operaciones:mover_operacion", args=[origen.pk]), {
            "estado": self.col2.codigo, "columna_id": self.col2.pk,
            "origen_estado": self.col1.codigo, "origen_columna_id": self.col1.pk,
            "origen_version": self.col1.movimientos_version,
            "destino_version": self.col2.movimientos_version,
            "anterior_id": uno.pk, "siguiente_id": dos.pk,
        })
        self.assertEqual(response.status_code, 200)
        origen.refresh_from_db()
        uno.refresh_from_db()
        dos.refresh_from_db()
        self.assertEqual((uno.posicion, origen.posicion, dos.posicion), (100, 101, 200))
        self.assertEqual(OperacionAuditoria.objects.filter(entidad="operacion",
                         entidad_id__in=[uno.pk, dos.pk]).count(), auditorias_ajenas)

    def test_arrastre_sin_cambio_no_normaliza_posiciones_duplicadas(self):
        a = Operacion.objects.create(titulo="A", estado=self.col1.codigo, columna=self.col1,
                                     posicion=0, creado_por=self.admin)
        b = Operacion.objects.create(titulo="B", estado=self.col1.codigo, columna=self.col1,
                                     posicion=0, creado_por=self.admin)
        Operacion.objects.filter(pk=b.pk).update(posicion=0)
        self.col1.refresh_from_db()
        version = self.col1.movimientos_version
        orden = list(Operacion.objects.filter(pk__in=[a.pk, b.pk]).order_by(
            "posicion", "-fecha_creacion", "-pk"))
        self.client.force_login(self.admin)
        antes = OperacionAuditoria.objects.count()
        response = self.client.post(reverse("operaciones:mover_operacion", args=[orden[0].pk]), {
            "estado": self.col1.codigo, "columna_id": self.col1.pk,
            "origen_estado": self.col1.codigo, "origen_columna_id": self.col1.pk,
            "origen_version": version, "destino_version": version,
            "siguiente_id": orden[1].pk,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(OperacionAuditoria.objects.count(), antes)
        self.assertEqual(list(Operacion.objects.filter(pk__in=[a.pk, b.pk]).values_list(
            "posicion", flat=True)), [0, 0])

    def test_modal_no_permite_edicion_ajena_ni_lectura_de_columna_oculta(self):
        op = Operacion.objects.create(titulo="Privada", estado=self.col1.codigo,
                                     columna=self.col1, creado_por=self.admin)
        url = reverse("operaciones:detalle_operacion_modal", args=[op.pk])
        self.client.force_login(self.ejecutivo)
        self.assertEqual(self.client.post(url, {"titulo": "Manipulada"}).status_code, 403)
        op.refresh_from_db()
        self.assertEqual(op.titulo, "Privada")
        self.col1.visible_para_todos = False
        self.col1.save(update_fields=["visible_para_todos"])
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_staff_y_grupo_de_nombre_parecido_no_dan_acceso_de_objeto(self):
        op = Operacion.objects.create(titulo="Privada", estado=self.col1.codigo,
                                     columna=self.col1, creado_por=self.admin)
        usuario = get_user_model().objects.create_user("staff-sin-permiso", password="pass", is_staff=True)
        usuario.groups.add(Group.objects.create(name="no_admin"))
        self.client.force_login(usuario)
        response = self.client.post(reverse("operaciones:mover_operacion", args=[op.pk]), {
            "estado": self.col2.codigo,
        })
        self.assertEqual(response.status_code, 403)

    def test_reparacion_es_explicita_e_idempotente(self):
        otro = OperacionColumna.objects.create(nombre="Temporal", codigo="TEMPORAL_REPARACION",
                                                orden=self.col1.orden)
        a = Operacion.objects.create(titulo="A", estado=self.col1.codigo, columna=self.col1,
                                     posicion=0, creado_por=self.admin)
        b = Operacion.objects.create(titulo="B", estado=self.col1.codigo, columna=self.col1,
                                     posicion=0, creado_por=self.admin)
        Operacion.objects.filter(pk=b.pk).update(posicion=0)
        ambiguo = Operacion.objects.create(titulo="Legado", estado=self.col1.codigo,
                                           creado_por=self.admin)
        Operacion.objects.filter(pk=ambiguo.pk).update(estado="ESTADO_LEGADO", columna_id=None)
        output = StringIO()
        call_command("revisar_integridad", stdout=output)
        self.assertIn("columnas_duplicadas", output.getvalue())
        otro.refresh_from_db()
        self.assertEqual(otro.orden, self.col1.orden)
        output = StringIO()
        call_command("revisar_integridad", "--apply", stdout=output)
        self.assertIn(str(ambiguo.pk), output.getvalue())
        self.assertNotEqual(Operacion.objects.get(pk=a.pk).posicion,
                            Operacion.objects.get(pk=b.pk).posicion)
        output = StringIO()
        call_command("revisar_integridad", "--apply", stdout=output)
        self.assertIn('"cambios": 0', output.getvalue())

    def test_rollback_no_deja_movimiento_ni_auditoria_exitosa(self):
        op = Operacion.objects.create(titulo="Rollback", estado=self.col1.codigo,
                                     columna=self.col1, creado_por=self.admin)
        self.client.force_login(self.admin)
        antes = OperacionAuditoria.objects.count()
        with patch("operaciones.views.crear_cuenta_gastos_desde_operacion_si_corresponde",
                   side_effect=CuentaGastosTransferError("fallo de prueba")):
            response = self.client.post(reverse("operaciones:mover_operacion", args=[op.pk]), {
                "estado": self.col2.codigo, "columna_id": self.col2.pk,
            })
        self.assertEqual(response.status_code, 400)
        op.refresh_from_db()
        self.assertEqual(op.columna_id, self.col1.pk)
        self.assertEqual(OperacionAuditoria.objects.count(), antes)

    def test_bitacora_no_admite_edicion_ni_borrado_por_modelo(self):
        op = Operacion.objects.create(titulo="Auditable", estado=self.col1.codigo,
                                     columna=self.col1, creado_por=self.admin)
        evento = OperacionAuditoria.objects.filter(entidad="operacion", entidad_id=op.pk).first()
        self.assertIsNotNone(evento)
        with self.assertRaises(ValueError):
            evento.save()
        with self.assertRaises(ValueError):
            evento.delete()
        with self.assertRaises(ValueError):
            OperacionAuditoria.objects.filter(pk=evento.pk).update(tipo="alterado")
        with self.assertRaises(ValueError):
            OperacionAuditoria.objects.filter(pk=evento.pk).delete()
