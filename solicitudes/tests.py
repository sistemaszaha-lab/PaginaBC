from datetime import date

import re
from io import StringIO

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from clientes.models import Cliente
from operaciones.models import Operacion
from panel_cotizaciones.models import PanelCotizacion, PanelCotizacionColumna
from .forms import CLIENTE_NUEVO_LABEL, CLIENTE_NUEVO_VALUE, CotizacionForm, ReferenciaForm, SolicitudForm
from .models import Cotizacion, Referencia, Solicitud, UserProfile, MovimientoReferencia, FacturaReferencia


class ReferenciaFacturaYMonedaTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(username="facturas-admin", password="pass")
        self.otro = User.objects.create_user(username="facturas-otro", password="pass")
        self.ref = Referencia.objects.create(referencia="REF-FACT", consecutivo=991, factura="BC-HIST")

    def test_facturas_multiples_normalizacion_edicion_y_aislamiento(self):
        self.client.force_login(self.admin)
        url = reverse("agregar_factura_referencia", args=[self.ref.pk])
        response = self.client.post(url, {"factura": "12345"})
        self.assertEqual(response.status_code, 200)
        factura = FacturaReferencia.objects.get(referencia=self.ref, factura="BC-12345")
        self.assertEqual(self.client.post(url, {"factura": "BC-12345"}).status_code, 400)
        edit = reverse("editar_factura_referencia", args=[self.ref.pk, factura.pk])
        self.assertEqual(self.client.post(edit, {"factura": "67890"}).json()["factura"], "BC-67890")
        self.assertEqual(FacturaReferencia.objects.filter(referencia=self.ref).count(), 1)

    def test_facturas_rechazan_usuario_sin_permiso(self):
        self.client.force_login(self.otro)
        response = self.client.post(reverse("agregar_factura_referencia", args=[self.ref.pk]), {"factura": "22"})
        self.assertEqual(response.status_code, 403)

    def test_movimientos_validan_moneda_y_no_mezclan_totales(self):
        self.client.force_login(self.admin)
        url = reverse("agregar_movimientos_referencia", args=[self.ref.pk])
        response = self.client.post(url, {"ingreso": "100", "ingreso_moneda": "MXN", "gasto": "10", "gasto_moneda": "USD"})
        self.assertEqual(response.status_code, 200)
        data = response.json()["totales"]
        self.assertEqual(data["MXN"]["ingresos"], "100.00")
        self.assertEqual(data["USD"]["gastos"], "10.00")
        self.assertNotIn("utilidad", response.json())
        invalid = self.client.post(url, {"ingreso": "1", "ingreso_moneda": "EUR"})
        self.assertEqual(invalid.status_code, 400)

    def test_modal_entrega_tarjetas_y_no_resumen_corrido(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("lista_referencias"))
        self.assertContains(response, 'id="mov-resumen" class="utilidad-cards mb-3"')
        self.assertContains(response, "Utilidad MXN")
        self.assertContains(response, "Utilidad USD")
        self.assertNotContains(response, "MXN — Ingresos:")
        self.assertNotContains(response, "USD — Ingresos:")
        self.assertContains(response, "toLocaleString('en-US'")


class MovimientosConsultoriaCeroTests(TestCase):
    def setUp(self):
        self.usuario = User.objects.create_superuser(username="consultoria-admin", password="pass")
        self.client.force_login(self.usuario)
        self.consultoria = Referencia.objects.create(referencia="BC264", consecutivo=264, servicio="servicios_consultoria")
        self.otra = Referencia.objects.create(referencia="BC261", consecutivo=261, servicio="importacion")

    def test_registro_y_totales_consultoria(self):
        url = reverse("agregar_movimientos_referencia", args=[self.consultoria.pk])
        for numero, (ingreso, gasto) in enumerate((("10", "0"), ("0", "20"), ("0", "0"), ("30", "40")), 1):
            with self.subTest(ingreso=ingreso, gasto=gasto):
                respuesta = self.client.post(url, {"ingreso": ingreso, "gasto": gasto,
                                                  "ingreso_moneda": "MXN", "gasto_moneda": "MXN"})
                self.assertEqual(respuesta.status_code, 200)
                self.assertEqual(MovimientoReferencia.objects.filter(referencia=self.consultoria).count(), 2 * numero)
        self.assertEqual(respuesta.json()["totales"]["MXN"], {"ingresos": "40.00", "gastos": "60.00"})

    def test_edicion_cero_y_negativos(self):
        url = reverse("agregar_movimientos_referencia", args=[self.consultoria.pk])
        movimiento = MovimientoReferencia.objects.create(referencia=self.consultoria, tipo=MovimientoReferencia.INGRESO,
                                                           monto=10, moneda="MXN", registrado_por=self.usuario)
        self.assertEqual(self.client.post(url, {"movimiento_id": movimiento.pk, "monto": "0"}).status_code, 200)
        movimiento.refresh_from_db()
        self.assertEqual(movimiento.monto, 0)
        for datos in ({"ingreso": "-1", "ingreso_moneda": "MXN"},
                      {"movimiento_id": movimiento.pk, "monto": "-1"}):
            respuesta = self.client.post(url, datos)
            self.assertEqual(respuesta.status_code, 400)
            self.assertEqual(respuesta.json()["error"], "Los montos deben ser mayores o iguales a cero")

    def test_otros_servicios_conservan_restriccion(self):
        url = reverse("agregar_movimientos_referencia", args=[self.otra.pk])
        for campo in ("ingreso", "gasto"):
            respuesta = self.client.post(url, {campo: "0", f"{campo}_moneda": "MXN"})
            self.assertEqual(respuesta.status_code, 400)
            self.assertEqual(respuesta.json()["error"], "Los montos deben ser mayores que cero.")
        movimiento = MovimientoReferencia.objects.create(referencia=self.otra, tipo=MovimientoReferencia.GASTO,
                                                           monto=10, moneda="MXN", registrado_por=self.usuario)
        respuesta = self.client.post(url, {"movimiento_id": movimiento.pk, "monto": "0"})
        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(respuesta.json()["error"], "El importe no es válido.")

    def test_codigo_historico_actual_y_servicio_inconsistente(self):
        casos = (
            ("BC274", "", True),
            ("BC264001", "", True),
            ("BC261004", "", False),
            ("BC284", "importacion", False),
            ("BC261001", "servicios_consultoria", True),
            ("REF-4", "", False),
        )
        for numero, (codigo, servicio, permitido) in enumerate(casos, 1000):
            with self.subTest(codigo=codigo, servicio=servicio):
                referencia = Referencia.objects.create(
                    referencia=codigo, consecutivo=numero, servicio=servicio,
                )
                self.assertEqual(referencia.es_consultoria, permitido)
                respuesta = self.client.post(reverse("agregar_movimientos_referencia", args=[referencia.pk]),
                                            {"ingreso": "0", "ingreso_moneda": "MXN"})
                self.assertEqual(respuesta.status_code, 200 if permitido else 400)
from .services import actualizar_estados_cotizaciones
from .views import _importar_referencias_desde_filas


class SolicitudAReferenciaTests(TestCase):
    def setUp(self):
        self.usuario = User.objects.create_user(username="convertidor", password="pass")
        self.solicitud = Solicitud.objects.create(
            anio=2026, sg="SG26001", cliente="cliente origen",
            fecha_recepcion=date(2026, 7, 1), tipo="Importación aérea",
            aerea=True, ejecutivo=self.usuario,
        )

    def test_envia_solicitud_a_panel_requerimiento_y_no_duplica(self):
        self.client.force_login(self.usuario)
        url = reverse("enviar_solicitud_a_referencias", args=[self.solicitud.pk])
        self.assertEqual(self.client.get(url).status_code, 302)
        response = self.client.post(url)
        self.assertRedirects(response, reverse("panel_cotizaciones:panel_cotizaciones"))
        tarjeta = PanelCotizacion.objects.get(solicitud_origen=self.solicitud)
        requerimiento = PanelCotizacionColumna.objects.get(codigo=PanelCotizacion.Estado.REQUERIMIENTO)
        self.assertEqual(tarjeta.estado, PanelCotizacion.Estado.REQUERIMIENTO)
        self.assertEqual(tarjeta.columna_id, requerimiento.pk)
        self.assertEqual(tarjeta.titulo, self.solicitud.sg)
        self.assertEqual(tarjeta.cliente, "CLIENTE ORIGEN")
        self.assertIn("Solicitud: SG26001", tarjeta.descripcion)
        self.assertIn("Tipo: Importaci", tarjeta.descripcion)
        self.assertEqual(list(tarjeta.asignados.values_list("pk", flat=True)), [self.usuario.pk])
        self.assertEqual(Solicitud.objects.count(), 1)
        self.client.post(url)
        self.assertEqual(PanelCotizacion.objects.filter(solicitud_origen=self.solicitud).count(), 1)
        self.assertEqual(Referencia.objects.count(), 0)

    def test_administrador_y_otro_ejecutivo_pueden_abrir_solicitud_ajena(self):
        admin = User.objects.create_user(username="admin-conv", password="pass", is_superuser=True)
        otro = User.objects.create_user(username="otro-conv", password="pass")
        url = reverse("enviar_solicitud_a_referencias", args=[self.solicitud.pk])
        self.client.force_login(admin)
        self.assertEqual(self.client.post(url).status_code, 302)
        self.client.force_login(otro)
        response = self.client.post(url)
        self.assertEqual(response.status_code, 302)

    def test_conversion_requiere_autenticacion(self):
        self.client.logout()
        response = self.client.get(reverse("enviar_solicitud_a_referencias", args=[self.solicitud.pk]))
        self.assertEqual(response.status_code, 302)

    def test_boton_aparece_para_ejecutivo_no_asignado(self):
        otro = User.objects.create_user(username="otro-boton", password="pass")
        self.client.force_login(otro)
        response = self.client.get(reverse("lista_solicitudes"))
        self.assertContains(response, "Enviar a Panel")

    def test_solicitud_historica_con_referencia_sigue_valida(self):
        Referencia.objects.create(
            referencia="BC261001",
            consecutivo=1,
            ejecutivo=self.usuario,
            cliente=self.solicitud.cliente,
            servicio="importacion",
            medio_operacion="aerea",
            fecha=date(2026, 7, 1),
            solicitud_origen=self.solicitud,
        )
        self.client.force_login(self.usuario)
        response = self.client.get(reverse("lista_solicitudes"))
        self.assertContains(response, "Enviada a Referencias")
        self.assertFalse(PanelCotizacion.objects.filter(solicitud_origen=self.solicitud).exists())

    def test_nuevo_flujo_completo_llega_a_operaciones_pickup(self):
        self.client.force_login(self.usuario)
        response = self.client.post(
            reverse("enviar_solicitud_a_referencias", args=[self.solicitud.pk])
        )
        self.assertRedirects(response, reverse("panel_cotizaciones:panel_cotizaciones"))
        tarjeta = PanelCotizacion.objects.get(solicitud_origen=self.solicitud)
        enviada = PanelCotizacionColumna.objects.get(codigo=PanelCotizacion.Estado.ENVIADA)
        tarjeta.estado = enviada.codigo
        tarjeta.columna = enviada
        tarjeta.save(update_fields=["estado", "columna"])

        response = self.client.post(
            reverse("panel_cotizaciones:enviar_a_referencias", args=[tarjeta.pk]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 201)
        referencia = Referencia.objects.get(panel_cotizacion_origen=tarjeta)

        response = self.client.post(
            reverse("operaciones:enviar_referencia_a_operaciones", args=[referencia.pk]),
            {
                "titulo": f"Referencia {referencia.referencia}",
                "descripcion": "Operacion desde nuevo flujo",
                "estado": Operacion.Estado.PENDIENTE,
            },
        )

        self.assertRedirects(response, reverse("operaciones:panel_operaciones"))
        operacion = Operacion.objects.get(referencia_origen=referencia)
        self.assertEqual(operacion.estado, Operacion.Estado.COORDINAR_PICKUP)
        self.assertIsNotNone(operacion.columna)
        self.assertEqual(operacion.columna.codigo, Operacion.Estado.COORDINAR_PICKUP)


class SeguridadPermisosTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="admin", password="admin123", is_superuser=True, is_staff=True
        )
        self.ejecutivo = User.objects.create_user(username="ejec", password="ejec123")
        self.otro = User.objects.create_user(username="otro", password="otro123")

        self.solicitud = Solicitud.objects.create(
            anio=2026,
            sg="SG-001",
            cliente="Cliente Demo",
            fecha_recepcion=date(2026, 1, 10),
            tipo="Operacion",
            aerea=True,
            estado_aereo="Pendiente",
            ejecutivo=self.ejecutivo,
        )
        self.cotizacion = Cotizacion.objects.create(
            anio=2026,
            consecutivo="COT-001",
            cliente="Prospecto Demo",
            fecha_solicitud=date(2026, 1, 12),
            tipo="Servicio Demo",
            ejecutivo=self.ejecutivo,
            tiempo_entrega="5 dias",
            aerea="Si",
            maritima="",
            terrestre="",
        )
        self.referencia = Referencia.objects.create(
            referencia="REF-INI",
            consecutivo=1,
            ejecutivo=self.ejecutivo,
            cliente="Cliente Ref",
            servicio="Servicio Ref",
            agencia_aduanal="Agencia Ref",
            fecha=date(2026, 1, 14),
        )

    def test_vista_protegida_redirige_sin_login(self):
        response = self.client.get(reverse("lista_solicitudes"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response.url)

    def test_lista_usuarios_solo_admin(self):
        self.client.login(username="ejec", password="ejec123")
        response = self.client.get(reverse("lista_usuarios"))
        self.assertEqual(response.status_code, 403)

        self.client.login(username="admin", password="admin123")
        response = self.client.get(reverse("lista_usuarios"))
        self.assertEqual(response.status_code, 200)

    def test_crear_solicitud_incluye_todos_los_clientes(self):
        Cliente.objects.create(nombre="Cliente Uno", telefono="111111111")
        Cliente.objects.create(nombre="Cliente Dos", telefono="222222222", estado=Cliente.ESTADO_INACTIVO)

        self.client.login(username="admin", password="admin123")
        response = self.client.get(reverse("crear_solicitud"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "CLIENTE UNO")
        self.assertContains(response, "CLIENTE DOS")

    def test_autocomplete_cliente_nuevo_aparece_primero_y_con_url_interna_en_solicitudes(self):
        Cliente.objects.create(nombre="Cliente Uno")

        self.client.login(username="admin", password="admin123")
        response = self.client.get(reverse("crear_solicitud"))

        self.assertEqual(response.status_code, 200)
        contenido = response.content.decode("utf-8")
        self.assertLess(
            contenido.find(f'value="{CLIENTE_NUEVO_VALUE}"'),
            contenido.find('value="CLIENTE UNO"'),
        )
        self.assertIn(
            f'{reverse("cliente_crear")}?next\\u003D%2Fsolicitudes%2Fnueva%2F',
            contenido,
        )

    def test_autocomplete_cliente_nuevo_aparece_primero_y_conserva_funcionamiento_en_cotizaciones(self):
        Cliente.objects.create(nombre="Cliente Uno")

        self.client.login(username="admin", password="admin123")
        response = self.client.get(reverse("crear_cotizacion"))

        self.assertEqual(response.status_code, 200)
        contenido = response.content.decode("utf-8")
        self.assertLess(
            contenido.find(f'value="{CLIENTE_NUEVO_VALUE}"'),
            contenido.find('value="CLIENTE UNO"'),
        )
        self.assertIn(
            f'{reverse("cliente_crear")}?next\\u003D%2Fcotizaciones%2Fnueva%2F',
            contenido,
        )

    def test_autocomplete_cliente_nuevo_aparece_primero_en_referencias(self):
        Cliente.objects.create(nombre="Cliente Uno")

        self.client.login(username="admin", password="admin123")
        response = self.client.get(reverse("crear_referencia"))

        self.assertEqual(response.status_code, 200)
        contenido = response.content.decode("utf-8")
        self.assertLess(
            contenido.find(f'value="{CLIENTE_NUEVO_VALUE}"'),
            contenido.find('value="CLIENTE UNO"'),
        )

    def test_editar_formulario_muestra_fechas_actuales(self):
        self.client.login(username="admin", password="admin123")

        solicitud = Solicitud.objects.create(
            anio=2026,
            sg="SG26010",
            cliente="Cliente Fecha",
            fecha_recepcion=date(2026, 3, 1),
            fecha_entrega=date(2026, 3, 10),
            tipo="Importación aérea",
            ejecutivo=self.ejecutivo,
            aerea=True,
            estado_aereo="Pendiente",
        )
        response = self.client.get(reverse("editar_solicitud", args=[solicitud.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="2026-03-01"')
        self.assertContains(response, 'value="2026-03-10"')

        cotizacion = Cotizacion.objects.create(
            anio=2026,
            consecutivo="C26010",
            cliente="Cliente Fecha",
            fecha_solicitud=date(2026, 3, 2),
            fecha_envio=date(2026, 3, 12),
            tipo="Importación aérea",
            ejecutivo=self.ejecutivo,
            tiempo_entrega="10",
            aerea="Aérea",
        )
        response = self.client.get(reverse("editar_cotizacion", args=[cotizacion.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="2026-03-02"')
        self.assertContains(response, 'value="2026-03-12"')

        referencia = Referencia.objects.create(
            referencia="BC26010",
            consecutivo=10,
            ejecutivo=self.ejecutivo,
            cliente="Cliente Fecha",
            servicio="importacion",
            agencia_aduanal="Agencia Fecha",
            fecha=date(2026, 3, 3),
        )
        response = self.client.get(reverse("editar_referencia", args=[referencia.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="2026-03-03"')

    def test_editar_usuario_permisos(self):
        self.client.login(username="ejec", password="ejec123")
        response = self.client.get(reverse("editar_usuario", args=[self.otro.pk]))
        self.assertEqual(response.status_code, 403)

        response = self.client.post(
            reverse("editar_usuario", args=[self.ejecutivo.pk]),
            {
                "username": "ejec",
                "primer_nombre": "Ejecutivo",
                "segundo_nombre": "",
                "apellidos": "Editado",
                "email": "ejec_editado@example.com",
                "password1": "",
                "password2": "",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.ejecutivo.refresh_from_db()
        self.assertEqual(self.ejecutivo.first_name, "Ejecutivo")
        self.assertEqual(self.ejecutivo.last_name, "Editado")
        self.assertEqual(self.ejecutivo.email, "ejec_editado@example.com")

        self.client.login(username="admin", password="admin123")
        response = self.client.post(
            reverse("editar_usuario", args=[self.otro.pk]),
            {
                "username": "otro",
                "primer_nombre": "Otro",
                "segundo_nombre": "",
                "apellidos": "Editado",
                "email": "otro_editado@example.com",
                "rol": "usuario",
                "password1": "",
                "password2": "",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.otro.refresh_from_db()
        self.assertEqual(self.otro.first_name, "Otro")
        self.assertEqual(self.otro.last_name, "Editado")
        self.assertEqual(self.otro.email, "otro_editado@example.com")

    def test_cambiar_estado_permisos(self):
        url = reverse("cambiar_estado", args=[self.solicitud.pk, "aereo"])

        self.client.login(username="otro", password="otro123")
        response = self.client.post(url)
        self.assertEqual(response.status_code, 403)

        self.client.login(username="ejec", password="ejec123")
        response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        self.solicitud.refresh_from_db()
        self.assertEqual(self.solicitud.estado_aereo, "Cumplido")

    def test_cambiar_ejecutivo_solo_admin(self):
        url = reverse("cambiar_ejecutivo", args=[self.solicitud.pk])

        self.client.login(username="ejec", password="ejec123")
        response = self.client.post(url, {"ejecutivo": self.otro.pk})
        self.assertEqual(response.status_code, 403)

        self.client.login(username="admin", password="admin123")
        response = self.client.post(url, {"ejecutivo": self.otro.pk})
        self.assertEqual(response.status_code, 302)
        self.solicitud.refresh_from_db()
        self.assertEqual(self.solicitud.ejecutivo_id, self.otro.pk)

    def test_acciones_preservan_next_en_listados(self):
        self.client.login(username="admin", password="admin123")
        next_url = "/solicitudes/?anio=2026&q=cliente&page=2"

        response = self.client.post(
            reverse("cambiar_ejecutivo", args=[self.solicitud.pk]),
            {"ejecutivo": self.otro.pk, "next": next_url},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, next_url)

        response = self.client.post(
            reverse("cambiar_ejecutivo_cotizacion", args=[self.cotizacion.pk]),
            {"ejecutivo": self.otro.pk, "next": "/cotizaciones/?anio=2026&q=demo"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/cotizaciones/?anio=2026&q=demo")

    def test_acciones_rechazan_next_externo(self):
        self.client.login(username="admin", password="admin123")

        response = self.client.post(
            reverse("cambiar_ejecutivo", args=[self.solicitud.pk]),
            {"ejecutivo": self.otro.pk, "next": "//evil.test/phishing"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("lista_solicitudes"))

        response = self.client.post(
            reverse("cambiar_ejecutivo_cotizacion", args=[self.cotizacion.pk]),
            {"ejecutivo": self.otro.pk, "next": "https://evil.test/phishing"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("lista_cotizaciones"))

    def test_cambiar_ejecutivo_cotizacion_y_referencia_solo_admin(self):
        url_cot = reverse("cambiar_ejecutivo_cotizacion", args=[self.cotizacion.pk])
        url_ref = reverse("cambiar_ejecutivo_referencia", args=[self.referencia.pk])

        self.client.login(username="ejec", password="ejec123")
        response = self.client.post(url_cot, {"ejecutivo": self.otro.pk})
        self.assertEqual(response.status_code, 403)
        response = self.client.post(url_ref, {"ejecutivo": self.otro.pk})
        self.assertEqual(response.status_code, 403)

        self.client.login(username="admin", password="admin123")
        response = self.client.post(url_cot, {"ejecutivo": self.otro.pk})
        self.assertEqual(response.status_code, 302)
        response = self.client.post(url_ref, {"ejecutivo": self.otro.pk})
        self.assertEqual(response.status_code, 302)

        self.cotizacion.refresh_from_db()
        self.referencia.refresh_from_db()
        self.assertEqual(self.cotizacion.ejecutivo_id, self.otro.pk)
        self.assertEqual(self.referencia.ejecutivo_id, self.otro.pk)

    def _crear_admins_adicionales(self, total_admins):
        actuales = User.objects.filter(is_superuser=True).count()
        for indice in range(actuales + 1, total_admins + 1):
            User.objects.create_user(
                username=f"admin{indice}",
                password="admin123",
                is_superuser=True,
                is_staff=True,
            )

    def _payload_usuario(self, username, rol="usuario"):
        return {
            "username": username,
            "primer_nombre": "Nombre",
            "segundo_nombre": "",
            "apellidos": "Apellido",
            "email": f"{username}@example.com",
            "password1": "Admin12345!!",
            "password2": "Admin12345!!",
            "rol": rol,
        }

    def test_con_cuatro_admins_se_puede_crear_el_quinto(self):
        self._crear_admins_adicionales(4)
        self.client.login(username="admin", password="admin123")

        response = self.client.post(
            reverse("crear_usuario"),
            self._payload_usuario("admin5", rol="admin"),
        )

        self.assertRedirects(response, reverse("lista_usuarios"), fetch_redirect_response=False)
        admin5 = User.objects.get(username="admin5")
        self.assertTrue(admin5.is_superuser)
        self.assertTrue(admin5.is_staff)
        self.assertEqual(User.objects.filter(is_superuser=True).count(), 5)

    def test_con_cinco_admins_se_puede_crear_el_sexto(self):
        self._crear_admins_adicionales(5)
        self.client.login(username="admin", password="admin123")

        response = self.client.post(
            reverse("crear_usuario"),
            self._payload_usuario("admin6", rol="admin"),
        )

        self.assertRedirects(response, reverse("lista_usuarios"), fetch_redirect_response=False)
        admin6 = User.objects.get(username="admin6")
        self.assertTrue(admin6.is_superuser)
        self.assertTrue(admin6.is_staff)
        self.assertEqual(User.objects.filter(is_superuser=True).count(), 6)

    def test_con_seis_admins_se_rechaza_el_septimo(self):
        self._crear_admins_adicionales(6)
        self.client.login(username="admin", password="admin123")

        response = self.client.post(
            reverse("crear_usuario"),
            self._payload_usuario("admin7", rol="admin"),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Solo se permiten 6 usuarios con rol Administrador.")
        self.assertFalse(User.objects.filter(username="admin7").exists())
        self.assertEqual(User.objects.filter(is_superuser=True).count(), 6)

    def test_convertir_usuario_existente_en_admin_respeta_el_limite(self):
        self._crear_admins_adicionales(6)
        usuario = User.objects.create_user(
            username="convertible",
            password="pass12345",
            first_name="Usuario",
            last_name="Convertible",
            email="convertible@example.com",
        )
        self.client.login(username="admin", password="admin123")

        response = self.client.post(
            reverse("editar_usuario", args=[usuario.pk]),
            {
                "username": "convertible",
                "primer_nombre": "Usuario",
                "segundo_nombre": "",
                "apellidos": "Convertible",
                "email": "convertible@example.com",
                "rol": "admin",
                "password1": "",
                "password2": "",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Solo se permiten 6 usuarios con rol Administrador.")
        usuario.refresh_from_db()
        self.assertFalse(usuario.is_superuser)
        self.assertFalse(usuario.is_staff)

    def test_quitar_rol_admin_libera_cupo_para_agregar_otro(self):
        self._crear_admins_adicionales(6)
        admin6 = User.objects.get(username="admin6")
        self.client.login(username="admin", password="admin123")

        demote_response = self.client.post(
            reverse("editar_usuario", args=[admin6.pk]),
            {
                "username": "admin6",
                "primer_nombre": "Admin",
                "segundo_nombre": "",
                "apellidos": "Seis",
                "email": "admin6@example.com",
                "rol": "usuario",
                "password1": "",
                "password2": "",
            },
        )

        self.assertRedirects(demote_response, reverse("lista_usuarios"), fetch_redirect_response=False)
        admin6.refresh_from_db()
        self.assertFalse(admin6.is_superuser)
        self.assertFalse(admin6.is_staff)
        self.assertEqual(User.objects.filter(is_superuser=True).count(), 5)

        create_response = self.client.post(
            reverse("crear_usuario"),
            self._payload_usuario("admin_nuevo", rol="admin"),
        )

        self.assertRedirects(create_response, reverse("lista_usuarios"), fetch_redirect_response=False)
        nuevo_admin = User.objects.get(username="admin_nuevo")
        self.assertTrue(nuevo_admin.is_superuser)
        self.assertTrue(nuevo_admin.is_staff)
        self.assertEqual(User.objects.filter(is_superuser=True).count(), 6)

    def test_usuarios_normales_no_cuentan_contra_el_limite(self):
        self._crear_admins_adicionales(5)
        for indice in range(1, 4):
            User.objects.create_user(username=f"ejec_limite_{indice}", password="pass12345")
        self.client.login(username="admin", password="admin123")

        response = self.client.post(
            reverse("crear_usuario"),
            self._payload_usuario("admin6", rol="admin"),
        )

        self.assertRedirects(response, reverse("lista_usuarios"), fetch_redirect_response=False)
        self.assertEqual(User.objects.filter(is_superuser=True).count(), 6)
        self.assertEqual(User.objects.filter(is_superuser=False).count(), 5)

    def test_permisos_existentes_permanecen_al_crear_admin(self):
        self._crear_admins_adicionales(5)
        self.client.login(username="admin", password="admin123")

        response = self.client.post(
            reverse("crear_usuario"),
            self._payload_usuario("admin_permiso", rol="admin"),
        )

        self.assertRedirects(response, reverse("lista_usuarios"), fetch_redirect_response=False)
        user = User.objects.get(username="admin_permiso")
        self.assertTrue(user.is_superuser)
        self.assertTrue(user.is_staff)

    def test_crud_referencias_solo_admin_en_escritura(self):
        self.client.login(username="ejec", password="ejec123")
        response = self.client.get(reverse("crear_referencia"))
        self.assertEqual(response.status_code, 200)

        response = self.client.post(
            reverse("crear_referencia"),
            {
                "ejecutivo": self.ejecutivo.pk,
                "cliente": "Cliente R Ejec",
                "servicio": "importacion",
                "agencia_aduanal": "Agencia R",
                "fecha": "2026-01-15",
            },
        )
        self.assertEqual(response.status_code, 302)
        referencia_ejec = Referencia.objects.get(cliente="CLIENTE R EJEC")
        self.assertEqual(referencia_ejec.referencia, "BC261002")

        self.client.login(username="admin", password="admin123")
        response = self.client.post(
            reverse("crear_referencia"),
            {
                "ejecutivo": self.ejecutivo.pk,
                "cliente": "Cliente R",
                "servicio": "importacion",
                "agencia_aduanal": "Agencia R",
                "fecha": "2026-01-15",
            },
        )
        self.assertEqual(response.status_code, 302)

        referencia = Referencia.objects.get(cliente="CLIENTE R")
        self.assertEqual(referencia.referencia, "BC261003")

        response = self.client.post(
            reverse("editar_referencia", args=[referencia.pk]),
            {
                "ejecutivo": self.ejecutivo.pk,
                "cliente": "Cliente R",
                "servicio": "exportacion",
                "agencia_aduanal": "Agencia R",
                "fecha": "2026-01-15",
            },
        )
        self.assertEqual(response.status_code, 302)
        referencia.refresh_from_db()
        self.assertEqual(referencia.referencia, "BC262003")

        self.client.login(username="ejec", password="ejec123")
        response = self.client.post(reverse("eliminar_referencia", args=[referencia.pk]))
        self.assertEqual(response.status_code, 403)

        self.client.login(username="admin", password="admin123")
        response = self.client.post(reverse("eliminar_referencia", args=[referencia.pk]))
        self.assertEqual(response.status_code, 302)
        referencia.refresh_from_db()
        self.assertIsNotNone(referencia.eliminado_en)

    def test_lista_referencias_ordenamiento_por_consecutivo_segun_parametro(self):
        self.client.login(username="admin", password="admin123")
        Referencia.objects.create(referencia="BC261010", consecutivo=10, ejecutivo=self.ejecutivo)
        Referencia.objects.create(referencia="BC261001", consecutivo=1, ejecutivo=self.ejecutivo)
        Referencia.objects.create(referencia="BC261002", consecutivo=2, ejecutivo=self.ejecutivo)

        response = self.client.get(reverse("lista_referencias"))
        self.assertEqual(response.status_code, 200)
        contenido = response.content.decode("utf-8")
        self.assertLess(contenido.find("BC261010"), contenido.find("BC261002"))
        self.assertLess(contenido.find("BC261002"), contenido.find("BC261001"))

        response = self.client.get(reverse("lista_referencias"), {"orden": "asc"})
        self.assertEqual(response.status_code, 200)
        contenido = response.content.decode("utf-8")
        self.assertLess(contenido.find("BC261001"), contenido.find("BC261002"))
        self.assertLess(contenido.find("BC261002"), contenido.find("BC261010"))

        response = self.client.get(reverse("lista_referencias"), {"orden": "desc"})
        self.assertEqual(response.status_code, 200)
        contenido = response.content.decode("utf-8")
        self.assertLess(contenido.find("BC261010"), contenido.find("BC261002"))
        self.assertLess(contenido.find("BC261002"), contenido.find("BC261001"))

    def test_descarga_excel_requiere_login_y_devuelve_archivo(self):
        export_urls = [
            reverse("exportar_solicitudes_excel") + "?anio=2026",
            reverse("exportar_cotizaciones_excel") + "?anio=2026",
            reverse("exportar_referencias_excel"),
        ]

        for url in export_urls:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 302)
            self.assertIn("/login/", response.url)

        self.client.login(username="ejec", password="ejec123")
        for url in export_urls:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertIn("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", response["Content-Type"])
            self.assertIn(".xlsx", response["Content-Disposition"])


class CotizacionFormTests(TestCase):
    def setUp(self):
        self.ejecutivo = User.objects.create_user(username="ejec_form", password="ejec123")
        self.estado_pendiente = "Pendiente"

    def test_genera_consecutivo_automatico(self):
        form_1 = CotizacionForm(
            data={
                "anio": 2026,
                "consecutivo": "",
                "cliente": "Prospecto 1",
                "fecha_solicitud": "2026-02-01",
                "fecha_envio": "",
                "tipo": "Importación aérea",
                "ejecutivo": self.ejecutivo.pk,
                "estado": self.estado_pendiente,
                "tiempo_entrega": "5 dias",
                "aerea": "Si",
                "maritima": "",
                "terrestre": "",
            }
        )
        self.assertTrue(form_1.is_valid(), form_1.errors)
        cotizacion_1 = form_1.save()
        self.assertEqual(cotizacion_1.consecutivo, "C26001")

        form_2 = CotizacionForm(
            data={
                "anio": 2026,
                "consecutivo": "",
                "cliente": "Prospecto 2",
                "fecha_solicitud": "2026-02-02",
                "fecha_envio": "",
                "tipo": "Exportación aérea",
                "ejecutivo": self.ejecutivo.pk,
                "estado": self.estado_pendiente,
                "tiempo_entrega": "7 dias",
                "aerea": "",
                "maritima": "Si",
                "terrestre": "",
            }
        )
        self.assertTrue(form_2.is_valid(), form_2.errors)
        cotizacion_2 = form_2.save()
        self.assertEqual(cotizacion_2.consecutivo, "C26002")

    def test_ignora_consecutivos_invalidos_al_generar_nuevo(self):
        Cotizacion.objects.create(
            anio=2026,
            consecutivo="C26262014",
            cliente="Dato invalido",
            fecha_solicitud=date(2026, 1, 10),
            tipo="Importación aérea",
            ejecutivo=self.ejecutivo,
            tiempo_entrega="",
            aerea="",
            maritima="",
            terrestre="",
        )
        Cotizacion.objects.create(
            anio=2026,
            consecutivo="C26014",
            cliente="Dato valido",
            fecha_solicitud=date(2026, 1, 11),
            tipo="Importación aérea",
            ejecutivo=self.ejecutivo,
            tiempo_entrega="",
            aerea="",
            maritima="",
            terrestre="",
        )

        form = CotizacionForm(
            data={
                "anio": 2026,
                "consecutivo": "",
                "cliente": "Prospecto nuevo",
                "fecha_solicitud": "2026-02-03",
                "fecha_envio": "",
                "tipo": "Exportación aérea",
                "ejecutivo": self.ejecutivo.pk,
                "estado": self.estado_pendiente,
                "tiempo_entrega": "",
                "aerea": "on",
                "maritima": "",
                "terrestre": "",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        cotizacion = form.save()
        self.assertEqual(cotizacion.consecutivo, "C26015")

    def test_tipo_debe_ser_una_opcion_valida(self):
        form = CotizacionForm(
            data={
                "anio": 2026,
                "consecutivo": "",
                "cliente": "Prospecto X",
                "fecha_solicitud": "2026-02-03",
                "fecha_envio": "",
                "tipo": "Tipo no valido",
                "ejecutivo": self.ejecutivo.pk,
                "tiempo_entrega": "4 dias",
                "aerea": "",
                "maritima": "",
                "terrestre": "Si",
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("tipo", form.errors)

    def test_rechaza_opcion_especial_como_cliente(self):
        form = CotizacionForm(
            data={
                "anio": 2026,
                "consecutivo": "",
                "cliente": CLIENTE_NUEVO_LABEL,
                "fecha_solicitud": "2026-02-03",
                "fecha_envio": "",
                "tipo": "Importación aérea",
                "ejecutivo": self.ejecutivo.pk,
                "tiempo_entrega": "4 dias",
                "aerea": "on",
                "maritima": "",
                "terrestre": "",
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("cliente", form.errors)


class CotizacionClienteNormalizacionTests(TestCase):
    def setUp(self):
        self.ejecutivo = User.objects.create_user(username="ejec_norm", password="ejec123")

    def _crear_cotizacion(self, consecutivo, cliente):
        return Cotizacion.objects.create(
            anio=2026,
            consecutivo=consecutivo,
            cliente=cliente,
            fecha_solicitud=date(2026, 2, 10),
            tipo="Importación aérea",
            ejecutivo=self.ejecutivo,
            tiempo_entrega="",
            aerea="Aérea",
            maritima="",
            terrestre="",
        )

    def test_crear_cotizacion_normaliza_y_crea_cliente_en_mayusculas(self):
        cotizacion = self._crear_cotizacion("C26901", "empresa vargas")

        cliente = Cliente.objects.get()
        self.assertEqual(cliente.nombre, "EMPRESA VARGAS")
        self.assertEqual(cotizacion.cliente, "EMPRESA VARGAS")
        self.assertEqual(cliente.tipo_cliente, Cliente.TIPO_NUEVO)
        self.assertEqual(cotizacion.tipo, "Importación aérea")
        self.assertEqual(cotizacion.ejecutivo, self.ejecutivo)

    def test_no_crea_cliente_duplicado_por_espacios_o_mayusculas(self):
        cotizacion_1 = self._crear_cotizacion("C26902", "empresa vargas")
        cotizacion_2 = self._crear_cotizacion("C26903", " Empresa   Vargas")
        cotizacion_3 = self._crear_cotizacion("C26904", "EMPRESA VARGAS")

        self.assertEqual(Cliente.objects.count(), 1)
        cliente = Cliente.objects.get()
        self.assertEqual(cliente.nombre, "EMPRESA VARGAS")
        self.assertEqual(cotizacion_1.cliente, "EMPRESA VARGAS")
        self.assertEqual(cotizacion_2.cliente, "EMPRESA VARGAS")
        self.assertEqual(cotizacion_3.cliente, "EMPRESA VARGAS")

    def test_editar_cotizacion_existente_no_crea_clientes_adicionales(self):
        cotizacion = self._crear_cotizacion("C26905", "empresa vargas")

        self.assertEqual(Cliente.objects.count(), 1)

        cotizacion.cliente = " Empresa   Vargas "
        cotizacion.save()
        cotizacion.refresh_from_db()

        self.assertEqual(Cliente.objects.count(), 1)
        self.assertEqual(cotizacion.cliente, "EMPRESA VARGAS")


class ReferenciaImportacionTests(TestCase):
    def setUp(self):
        self.ejecutivo = User.objects.create_user(username="ejec_form", password="ejec123")

    def test_importar_referencias_normaliza_al_formato_de_pagina(self):
        filas = [
            ["Referencia", "Ejecutivo", "Cliente", "Servicio", "Agencia", "Fecha"],
            ["ABC-1", "ejec_form", "Cliente 1", "Servicio y transporte", "Agencia 1", "15/01/2026"],
            ["ABC-2", "", "Cliente 2", "Comercializadora exportación", "Agencia 2", "2026-01-16"],
        ]

        creados, actualizados, omitidos = _importar_referencias_desde_filas(filas)
        self.assertEqual((creados, actualizados, omitidos), (2, 0, 0))

        referencias = list(
            Referencia.objects.filter(cliente__in=["CLIENTE 1", "CLIENTE 2"]).order_by("cliente")
        )
        self.assertEqual(len(referencias), 2)
        self.assertRegex(referencias[0].referencia, r"^BC26[1-6]\d{3}$")
        self.assertRegex(referencias[1].referencia, r"^BC26[1-6]\d{3}$")
        self.assertEqual(referencias[0].cliente, "CLIENTE 1")
        self.assertEqual(referencias[1].cliente, "CLIENTE 2")
        self.assertEqual(referencias[0].servicio, "servicios_transporte")
        self.assertEqual(referencias[1].servicio, "comercializador_exportacion")


class SolicitudFormTests(TestCase):
    def setUp(self):
        self.ejecutivo = User.objects.create_user(username="ejec_sg", password="ejec123")

    def test_genera_sg_automatico_consecutivo(self):
        form_1 = SolicitudForm(
            data={
                "anio": 2026,
                "sg": "",
                "cliente": "Cliente 1",
                "fecha_recepcion": "2026-01-10",
                "fecha_entrega": "",
                "tipo": "Importación aérea",
                "ejecutivo": self.ejecutivo.pk,
                "aerea": True,
                "maritima": False,
                "terrestre": False,
            }
        )
        self.assertTrue(form_1.is_valid(), form_1.errors)
        solicitud_1 = form_1.save()
        self.assertEqual(solicitud_1.sg, "SG26001")

        form_2 = SolicitudForm(
            data={
                "anio": 2026,
                "sg": "",
                "cliente": "Cliente 2",
                "fecha_recepcion": "2026-01-11",
                "fecha_entrega": "",
                "tipo": "Importación aérea",
                "ejecutivo": self.ejecutivo.pk,
                "aerea": False,
                "maritima": True,
                "terrestre": False,
            }
        )
        self.assertTrue(form_2.is_valid(), form_2.errors)
        solicitud_2 = form_2.save()
        self.assertEqual(solicitud_2.sg, "SG26002")

    def test_sg_no_se_puede_manipular_en_edicion(self):
        solicitud = Solicitud.objects.create(
            anio=2026,
            sg="SG26001",
            cliente="Cliente Base",
            fecha_recepcion=date(2026, 1, 10),
            tipo="Operacion",
            aerea=True,
            estado_aereo="Pendiente",
            ejecutivo=self.ejecutivo,
        )

        form = SolicitudForm(
            data={
                "anio": 2026,
                "sg": "SG99999",
                "cliente": "Cliente Editado",
                "fecha_recepcion": "2026-01-10",
                "fecha_entrega": "",
                "tipo": "Operacion",
                "ejecutivo": self.ejecutivo.pk,
                "aerea": True,
                "maritima": False,
                "terrestre": False,
            },
            instance=solicitud,
        )
        self.assertTrue(form.is_valid(), form.errors)
        actualizado = form.save()
        self.assertEqual(actualizado.sg, "SG26001")

    def test_rechaza_registrar_cliente_nuevo_como_cliente(self):
        form = SolicitudForm(
            data={
                "anio": 2026,
                "sg": "",
                "cliente": CLIENTE_NUEVO_LABEL,
                "fecha_recepcion": "2026-01-10",
                "fecha_entrega": "",
                "tipo": "Importación aérea",
                "ejecutivo": self.ejecutivo.pk,
                "aerea": True,
                "maritima": False,
                "terrestre": False,
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("cliente", form.errors)

    def test_acepta_cliente_real_en_solicitud(self):
        form = SolicitudForm(
            data={
                "anio": 2026,
                "sg": "",
                "cliente": "Cliente Real",
                "fecha_recepcion": "2026-01-10",
                "fecha_entrega": "",
                "tipo": "Importación aérea",
                "ejecutivo": self.ejecutivo.pk,
                "aerea": True,
                "maritima": False,
                "terrestre": False,
            }
        )
        self.assertTrue(form.is_valid(), form.errors)

    def test_post_solicitud_no_crea_cliente_reservado(self):
        self.client.login(username="ejec_sg", password="ejec123")
        response = self.client.post(
            reverse("crear_solicitud"),
            {
                "anio": 2026,
                "sg": "",
                "cliente": CLIENTE_NUEVO_LABEL,
                "fecha_recepcion": "2026-01-10",
                "fecha_entrega": "",
                "tipo": "Importación aérea",
                "ejecutivo": self.ejecutivo.pk,
                "aerea": True,
                "maritima": False,
                "terrestre": False,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Selecciona un cliente valido o registra uno nuevo.")
        self.assertFalse(Cliente.objects.filter(nombre=CLIENTE_NUEVO_LABEL.upper()).exists())
        self.assertFalse(Solicitud.objects.exists())


class ReferenciaFormTests(TestCase):
    def setUp(self):
        self.ejecutivo = User.objects.create_user(username="ejec_ref_form", password="ejec123")

    def test_rechaza_registrar_cliente_nuevo_como_cliente(self):
        form = ReferenciaForm(
            data={
                "ejecutivo": self.ejecutivo.pk,
                "cliente": CLIENTE_NUEVO_LABEL,
                "servicio": "importacion",
                "medio_operacion": "",
                "agencia_aduanal": "Agencia",
                "fecha": "2026-01-15",
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("cliente", form.errors)

    def test_acepta_cliente_real_en_referencia(self):
        form = ReferenciaForm(
            data={
                "ejecutivo": self.ejecutivo.pk,
                "cliente": "Cliente Real",
                "servicio": "importacion",
                "medio_operacion": "",
                "agencia_aduanal": "Agencia",
                "fecha": "2026-01-15",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)

    def test_post_referencia_no_crea_cliente_reservado(self):
        self.client.login(username="ejec_ref_form", password="ejec123")
        response = self.client.post(
            reverse("crear_referencia"),
            {
                "ejecutivo": self.ejecutivo.pk,
                "cliente": CLIENTE_NUEVO_LABEL,
                "servicio": "importacion",
                "medio_operacion": "",
                "agencia_aduanal": "Agencia",
                "fecha": "2026-01-15",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Selecciona un cliente valido o registra uno nuevo.")
        self.assertFalse(Cliente.objects.filter(nombre=CLIENTE_NUEVO_LABEL.upper()).exists())
        self.assertFalse(Referencia.objects.exists())


class SolicitudClienteNormalizacionTests(TestCase):
    def setUp(self):
        self.ejecutivo = User.objects.create_user(username="ejec_sol_norm", password="ejec123")

    def test_creacion_normaliza_cliente(self):
        solicitud = Solicitud.objects.create(
            anio=2026,
            sg="SG26901",
            cliente=" empresa vargas ",
            fecha_recepcion=date(2026, 2, 1),
            tipo="Operacion",
            ejecutivo=self.ejecutivo,
            aerea=True,
            estado_aereo="Pendiente",
        )
        self.assertEqual(solicitud.cliente, "EMPRESA VARGAS")

    def test_edicion_normaliza_cliente_y_conserva_caracteres(self):
        solicitud = Solicitud.objects.create(
            anio=2026,
            sg="SG26902",
            cliente="MÉXICO & CIA.",
            fecha_recepcion=date(2026, 2, 1),
            tipo="Operacion",
            ejecutivo=self.ejecutivo,
            aerea=True,
            estado_aereo="Pendiente",
        )
        solicitud.cliente = " méxico  & cia. - log / sur "
        solicitud.save()
        solicitud.refresh_from_db()
        self.assertEqual(solicitud.cliente, "MÉXICO & CIA. - LOG / SUR")


class ReferenciaClienteNormalizacionTests(TestCase):
    def setUp(self):
        self.ejecutivo = User.objects.create_user(username="ejec_ref_norm", password="ejec123")

    def test_creacion_normaliza_cliente(self):
        referencia = Referencia.objects.create(
            referencia="BC26901",
            consecutivo=901,
            ejecutivo=self.ejecutivo,
            cliente=" empresa vargas ",
            servicio="importacion",
            agencia_aduanal="Agencia",
            fecha=date(2026, 2, 1),
        )
        self.assertEqual(referencia.cliente, "EMPRESA VARGAS")

    def test_edicion_normaliza_cliente_y_admite_none(self):
        referencia = Referencia.objects.create(
            referencia="BC26902",
            consecutivo=902,
            ejecutivo=self.ejecutivo,
            cliente=None,
            servicio="importacion",
            agencia_aduanal="Agencia",
            fecha=date(2026, 2, 1),
        )
        self.assertEqual(referencia.cliente, "")
        referencia.cliente = " méxico  & cia. - log / sur "
        referencia.save()
        referencia.refresh_from_db()
        self.assertEqual(referencia.cliente, "MÉXICO & CIA. - LOG / SUR")


class UsuariosPaginationFase9BTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="admin_fase9b",
            password="admin123",
            first_name="Admin",
            last_name="Principal",
            email="admin@example.com",
            is_superuser=True,
            is_staff=True,
        )
        self.client.force_login(self.admin)

    def _completar_total(self, total, *, superusers=False, active=True):
        current = User.objects.count()
        User.objects.bulk_create(
            [
                User(
                    username=f"fase9b_{index:04d}",
                    first_name=f"Nombre {index:04d}",
                    last_name=f"Apellido {index:04d}",
                    email=f"fase9b_{index:04d}@example.com",
                    is_superuser=superusers,
                    is_staff=superusers,
                    is_active=active,
                )
                for index in range(current, total)
            ]
        )

    def test_listado_conserva_permisos_reales(self):
        response = self.client.get(reverse("lista_usuarios"))
        self.assertEqual(response.status_code, 200)

        self.client.logout()
        anonymous = self.client.get(reverse("lista_usuarios"))
        self.assertEqual(anonymous.status_code, 302)
        self.assertIn("/login/", anonymous.url)

        executive = User.objects.create_user(
            username="ejecutivo_sin_permiso",
            password="pass12345",
        )
        self.client.force_login(executive)
        forbidden = self.client.get(reverse("lista_usuarios"))
        self.assertEqual(forbidden.status_code, 403)

    def test_limites_renderizan_como_maximo_25_usuarios(self):
        for total in (1, 25, 26, 50, 51, 100, 250, 500):
            with self.subTest(total=total):
                User.objects.exclude(pk=self.admin.pk).delete()
                self._completar_total(total)

                response = self.client.get(reverse("lista_usuarios"))

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    len(response.context["usuarios"]),
                    min(total, 25),
                )
                self.assertEqual(
                    response.context["page_obj"].paginator.count,
                    total,
                )

    def test_25_no_muestra_siguiente_y_26_si(self):
        self._completar_total(25)
        exact = self.client.get(reverse("lista_usuarios"))
        self.assertNotContains(exact, 'rel="next"')

        self._completar_total(26)
        overflow = self.client.get(reverse("lista_usuarios"))
        self.assertContains(overflow, 'rel="next"')
        self.assertContains(overflow, "?page=2")

    def test_orden_y_ausencia_de_duplicados_entre_paginas(self):
        self._completar_total(51)

        rendered_ids = []
        for page in (1, 2, 3):
            response = self.client.get(
                reverse("lista_usuarios"),
                {"page": page},
            )
            rendered_ids.extend(
                user.pk for user in response.context["usuarios"]
            )

        expected = list(
            User.objects.order_by("first_name", "username").values_list(
                "pk", flat=True
            )
        )
        self.assertEqual(rendered_ids, expected)
        self.assertEqual(len(set(rendered_ids)), 51)

    def test_paginas_invalidas_no_producen_500(self):
        self._completar_total(51)
        expected = {"texto": 1, "0": 3, "-2": 3, "999": 3}

        for value, page_number in expected.items():
            with self.subTest(page=value):
                response = self.client.get(
                    reverse("lista_usuarios"),
                    {"page": value},
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.context["page_obj"].number,
                    page_number,
                )

    def test_preserva_parametros_duplicados_y_caracteres_especiales(self):
        self._completar_total(26)

        response = self.client.get(
            f"{reverse('lista_usuarios')}?tag=uno&tag=dos&valor=%26+especial",
        )

        self.assertContains(
            response,
            "?tag=uno&amp;tag=dos&amp;valor=%26+especial&amp;page=2",
        )

    def test_navegacion_compacta_y_accesible(self):
        self._completar_total(250)

        response = self.client.get(
            reverse("lista_usuarios"),
            {"page": 5},
        )

        self.assertContains(
            response,
            'aria-label="Paginacion de usuarios"',
        )
        self.assertContains(response, 'aria-current="page"')
        self.assertContains(response, "Anterior")
        self.assertContains(response, "Siguiente")
        self.assertContains(response, "&hellip;", html=True)
        self.assertNotContains(response, "?page=8")

    def test_consultas_son_constantes_y_sin_n_mas_uno(self):
        self._completar_total(25)
        with CaptureQueriesContext(connection) as queries_25:
            response_25 = self.client.get(reverse("lista_usuarios"))
        self._completar_total(250)
        with CaptureQueriesContext(connection) as queries_250:
            response_250 = self.client.get(reverse("lista_usuarios"))

        self.assertEqual(response_25.status_code, 200)
        self.assertEqual(response_250.status_code, 200)
        self.assertEqual(len(queries_25), len(queries_250))
        # El encabezado comprueba el permiso explícito de auditoría una vez por solicitud.
        self.assertEqual(len(queries_250), 5)
        profile_queries = [
            query["sql"]
            for query in queries_250
            if 'FROM "solicitudes_userprofile"' in query["sql"]
        ]
        self.assertEqual(profile_queries, [])

    def test_get_no_realiza_escrituras(self):
        self._completar_total(51)
        before = list(
            User.objects.order_by("pk").values_list(
                "pk", "is_active", "is_superuser", "last_login"
            )
        )

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(
                reverse("lista_usuarios"),
                {"page": 2},
            )

        writes = [
            query["sql"]
            for query in queries
            if re.match(r"^\s*(UPDATE|INSERT|DELETE)\b", query["sql"], re.I)
        ]
        after = list(
            User.objects.order_by("pk").values_list(
                "pk", "is_active", "is_superuser", "last_login"
            )
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(writes, [])
        self.assertEqual(after, before)

    def test_fila_conserva_nombre_rol_y_formulario_post(self):
        user = User.objects.create_user(
            username="nombre_completo_9b",
            password="pass12345",
            first_name="Maria",
            last_name="Lopez",
            email="maria@example.com",
        )
        UserProfile.objects.create(user=user, segundo_nombre="Elena")

        response = self.client.get(reverse("lista_usuarios"))

        self.assertContains(response, "Maria Elena Lopez")
        self.assertContains(response, "Ejecutivo")
        self.assertContains(
            response,
            reverse("eliminar_usuario", args=[user.pk]),
        )
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        self.assertContains(response, 'name="next"')

    def test_sesion_actual_conserva_proteccion_de_eliminacion(self):
        response = self.client.get(reverse("lista_usuarios"))
        self.assertContains(response, "Sesion actual")

        delete = self.client.post(
            reverse("eliminar_usuario", args=[self.admin.pk]),
        )

        self.assertRedirects(
            delete,
            reverse("lista_usuarios"),
            fetch_redirect_response=False,
        )
        self.assertTrue(User.objects.filter(pk=self.admin.pk).exists())

    def test_crear_conserva_retorno_y_error_de_validacion(self):
        return_url = "/usuarios/?page=2&tag=equipo"
        invalid = self.client.post(
            reverse("crear_usuario"),
            {
                "username": "nuevo_9b",
                "primer_nombre": "Nuevo",
                "segundo_nombre": "",
                "apellidos": "Usuario",
                "email": "nuevo@example.com",
                "password1": "distintas123",
                "password2": "distintas456",
                "rol": "usuario",
                "next": return_url,
            },
        )
        self.assertEqual(invalid.status_code, 200)
        self.assertContains(
            invalid,
            'value="/usuarios/?page=2&amp;tag=equipo"',
        )
        self.assertContains(
            invalid,
            'href="/usuarios/?page=2&amp;tag=equipo"',
        )

        valid = self.client.post(
            reverse("crear_usuario"),
            {
                "username": "nuevo_9b",
                "primer_nombre": "Nuevo",
                "segundo_nombre": "",
                "apellidos": "Usuario",
                "email": "nuevo@example.com",
                "password1": "Segura12345!!",
                "password2": "Segura12345!!",
                "rol": "usuario",
                "next": return_url,
            },
        )
        self.assertRedirects(
            valid,
            return_url,
            fetch_redirect_response=False,
        )

    def test_editar_y_cambiar_rol_conserva_retorno(self):
        user = User.objects.create_user(
            username="editar_9b",
            password="pass12345",
        )
        return_url = "/usuarios/?page=2&vista=actual"

        response = self.client.post(
            reverse("editar_usuario", args=[user.pk]),
            {
                "username": "editar_9b",
                "primer_nombre": "Editado",
                "segundo_nombre": "",
                "apellidos": "Fase",
                "email": "editado@example.com",
                "rol": "admin",
                "password1": "",
                "password2": "",
                "next": return_url,
            },
        )

        self.assertRedirects(
            response,
            return_url,
            fetch_redirect_response=False,
        )
        user.refresh_from_db()
        self.assertTrue(user.is_superuser)
        self.assertEqual(user.first_name, "Editado")

    def test_eliminar_conserva_retorno_y_metodo_http(self):
        user = User.objects.create_user(
            username="eliminar_9b",
            password="pass12345",
        )
        return_url = "/usuarios/?page=2&vista=actual"

        get_response = self.client.get(
            reverse("eliminar_usuario", args=[user.pk])
        )
        post_response = self.client.post(
            reverse("eliminar_usuario", args=[user.pk]),
            {"next": return_url},
        )

        self.assertEqual(get_response.status_code, 405)
        self.assertRedirects(
            post_response,
            return_url,
            fetch_redirect_response=False,
        )
        self.assertFalse(User.objects.filter(pk=user.pk).exists())

    def test_eliminar_ultimo_elemento_ajusta_ultima_pagina(self):
        self._completar_total(26)
        last_page = self.client.get(
            reverse("lista_usuarios"),
            {"page": 2},
        )
        user = last_page.context["usuarios"][0]

        deleted = self.client.post(
            reverse("eliminar_usuario", args=[user.pk]),
            {"next": "/usuarios/?page=2"},
            follow=True,
        )

        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.context["page_obj"].number, 1)
        self.assertFalse(User.objects.filter(pk=user.pk).exists())

    def test_next_externo_es_rechazado(self):
        user = User.objects.create_user(
            username="next_externo_9b",
            password="pass12345",
        )

        response = self.client.post(
            reverse("eliminar_usuario", args=[user.pk]),
            {"next": "//evil.test/phishing"},
        )

        self.assertRedirects(
            response,
            reverse("lista_usuarios"),
            fetch_redirect_response=False,
        )

    def test_solo_administradores_solo_ejecutivos_y_mezcla(self):
        User.objects.exclude(pk=self.admin.pk).delete()
        self._completar_total(25, superusers=True)
        only_admins = self.client.get(reverse("lista_usuarios"))
        self.assertTrue(
            all(user.is_superuser for user in only_admins.context["usuarios"])
        )

        User.objects.exclude(pk=self.admin.pk).delete()
        self._completar_total(25, superusers=False)
        mixed = self.client.get(reverse("lista_usuarios"))
        self.assertEqual(
            sum(
                user.is_superuser
                for user in mixed.context["usuarios"]
            ),
            1,
        )

        self.admin.is_superuser = False
        self.admin.is_staff = False
        self.admin.save(update_fields=["is_superuser", "is_staff"])
        self.assertEqual(
            User.objects.filter(is_superuser=False).count(),
            25,
        )


class ListadosRendimientoFase3Tests(TestCase):
    def setUp(self):
        self.ejecutivo = User.objects.create_user(
            username="ejecutivo_fase3",
            password="pass",
            first_name="Elena",
            last_name="Rendimiento",
        )
        self.client.force_login(self.ejecutivo)

    def _crear_solicitud(self, indice, con_referencia=False):
        solicitud = Solicitud.objects.create(
            anio=2026,
            sg=f"SG-F3-{indice:03d}",
            cliente=f"Cliente solicitud {indice}",
            fecha_recepcion=date(2026, 1, 1),
            tipo="Importación",
            ejecutivo=self.ejecutivo,
            aerea=True,
            estado_aereo="Pendiente",
        )
        if con_referencia:
            Referencia.objects.create(
                referencia=f"REF-F3-S-{indice:03d}",
                consecutivo=1000 + indice,
                ejecutivo=self.ejecutivo,
                cliente=solicitud.cliente,
                servicio="importacion",
                fecha=date(2026, 1, 2),
                solicitud_origen=solicitud,
            )
        return solicitud

    def _crear_referencia(self, indice, con_operacion=False):
        referencia = Referencia.objects.create(
            referencia=f"REF-F3-{indice:03d}",
            consecutivo=2000 + indice,
            ejecutivo=self.ejecutivo,
            cliente=f"Cliente referencia {indice}",
            servicio="importacion",
            fecha=date(2026, 1, 2),
        )
        if con_operacion:
            Operacion.objects.create(
                titulo=f"Operacion fase 3 {indice}",
                creado_por=self.ejecutivo,
                referencia_origen=referencia,
            )
        return referencia

    def _crear_cotizacion(self, indice, **overrides):
        datos = {
            "anio": 2026,
            "consecutivo": f"COT-F3-{indice:03d}",
            "cliente": f"Prospecto fase 3 {indice}",
            "fecha_solicitud": date(2026, 1, 1),
            "fecha_envio": date(2099, 1, 1),
            "tipo": "Servicio",
            "ejecutivo": self.ejecutivo,
            "estado": "Pendiente",
        }
        datos.update(overrides)
        return Cotizacion.objects.create(**datos)

    def _consultas_get(self, nombre_url, params=None):
        with CaptureQueriesContext(connection) as consultas:
            response = self.client.get(reverse(nombre_url), params or {})
        self.assertEqual(response.status_code, 200)
        return len(consultas), response

    def test_solicitudes_conserva_relaciones_ausentes_filtros_y_paginacion(self):
        con_referencia = self._crear_solicitud(1, con_referencia=True)
        self._crear_solicitud(2, con_referencia=False)

        response = self.client.get(
            reverse("lista_solicitudes"),
            {"anio": 2026, "q": con_referencia.sg},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Elena")
        self.assertContains(response, "Enviada a Referencias")
        self.assertNotContains(response, "SG-F3-002")

        response = self.client.get(
            reverse("lista_solicitudes"),
            {"anio": 2026, "q": "SG-F3-002"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enviar a Panel")

        for indice in range(3, 27):
            self._crear_solicitud(indice)
        response = self.client.get(
            reverse("lista_solicitudes"),
            {"anio": 2026, "page": 2},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_obj"].number, 2)
        self.assertEqual(len(response.context["solicitudes"]), 1)

    def test_solicitudes_mantiene_constante_el_numero_de_consultas(self):
        self._crear_solicitud(1, con_referencia=True)
        consultas_una, _ = self._consultas_get(
            "lista_solicitudes",
            {"anio": 2026},
        )
        for indice in range(2, 10):
            self._crear_solicitud(indice, con_referencia=indice % 2 == 0)
        consultas_varias, response = self._consultas_get(
            "lista_solicitudes",
            {"anio": 2026},
        )

        self.assertEqual(consultas_varias, consultas_una)
        self.assertEqual(len(response.context["solicitudes"]), 9)

    def test_referencias_conserva_relaciones_ausentes_orden_y_paginacion(self):
        con_operacion = self._crear_referencia(1, con_operacion=True)
        sin_operacion = self._crear_referencia(2, con_operacion=False)

        response = self.client.get(reverse("lista_referencias"), {"orden": "asc"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Elena")
        self.assertContains(response, "Enviada a Operaciones")
        self.assertContains(response, "Enviar a Operaciones")
        contenido = response.content.decode()
        self.assertLess(
            contenido.find(con_operacion.referencia),
            contenido.find(sin_operacion.referencia),
        )

        response = self.client.get(reverse("lista_referencias"), {"orden": "desc"})
        contenido = response.content.decode()
        self.assertLess(
            contenido.find(sin_operacion.referencia),
            contenido.find(con_operacion.referencia),
        )

        for indice in range(3, 27):
            self._crear_referencia(indice)
        response = self.client.get(
            reverse("lista_referencias"),
            {"orden": "asc", "page": 2},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_obj"].number, 2)
        self.assertEqual(len(response.context["referencias"]), 1)

    def test_referencias_mantiene_constante_el_numero_de_consultas(self):
        self._crear_referencia(1, con_operacion=True)
        consultas_una, _ = self._consultas_get("lista_referencias")
        for indice in range(2, 10):
            self._crear_referencia(indice, con_operacion=indice % 2 == 0)
        consultas_varias, response = self._consultas_get("lista_referencias")

        self.assertEqual(consultas_varias, consultas_una)
        self.assertEqual(len(response.context["referencias"]), 9)

    def test_cotizaciones_muestra_ejecutivo_y_consultas_constantes(self):
        self._crear_cotizacion(1)
        consultas_una, response = self._consultas_get(
            "lista_solicitudes",
            {"cot_anio": 2026},
        )
        self.assertContains(response, "Elena")

        for indice in range(2, 10):
            self._crear_cotizacion(indice)
        consultas_varias, response = self._consultas_get(
            "lista_solicitudes",
            {"cot_anio": 2026},
        )

        self.assertEqual(consultas_varias, consultas_una)
        self.assertEqual(len(response.context["cot"]["cotizaciones"]), 9)

    def test_get_cotizaciones_no_escribe_y_muestra_estado_vigente(self):
        cotizacion = self._crear_cotizacion(
            1,
            fecha_envio=date(2020, 1, 1),
            estado="Pendiente",
        )
        creado_original = cotizacion.creado

        with CaptureQueriesContext(connection) as consultas:
            response = self.client.get(
                reverse("lista_solicitudes"),
                {"cot_anio": 2026},
            )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Fuera de plazo")
        escrituras = [
            consulta["sql"]
            for consulta in consultas
            if re.match(r"^\s*(UPDATE|INSERT|DELETE)\b", consulta["sql"], re.I)
        ]
        self.assertEqual(escrituras, [])
        cotizacion.refresh_from_db()
        self.assertEqual(cotizacion.estado, "Pendiente")
        self.assertEqual(cotizacion.creado, creado_original)

    def test_listados_conservan_login_required(self):
        self.client.logout()
        for nombre_url in (
            "lista_solicitudes",
            "lista_referencias",
            "lista_cotizaciones",
        ):
            response = self.client.get(reverse(nombre_url))
            self.assertEqual(response.status_code, 302)
            self.assertIn("/login/", response.url)

    def test_servicio_actualiza_solo_regla_original_y_es_idempotente(self):
        fecha_referencia = date(2026, 7, 28)
        vencida = self._crear_cotizacion(
            1,
            fecha_envio=date(2026, 7, 27),
            estado="Pendiente",
        )
        hoy = self._crear_cotizacion(
            2,
            fecha_envio=fecha_referencia,
            estado="Pendiente",
        )
        futura = self._crear_cotizacion(
            3,
            fecha_envio=date(2026, 7, 29),
            estado="Pendiente",
        )
        sin_fecha = self._crear_cotizacion(
            4,
            fecha_envio=None,
            estado="Pendiente",
        )
        cumplida = self._crear_cotizacion(
            5,
            fecha_envio=date(2026, 7, 20),
            estado="Cumplido",
        )
        fuera_previa = self._crear_cotizacion(
            6,
            fecha_envio=date(2026, 7, 20),
            estado="Fuera de plazo",
        )

        resultado = actualizar_estados_cotizaciones(fecha_referencia)

        self.assertEqual(resultado.examinados, 4)
        self.assertEqual(resultado.necesitaban_actualizacion, 1)
        self.assertEqual(resultado.actualizados, 1)
        vencida.refresh_from_db()
        hoy.refresh_from_db()
        futura.refresh_from_db()
        sin_fecha.refresh_from_db()
        cumplida.refresh_from_db()
        fuera_previa.refresh_from_db()
        self.assertEqual(vencida.estado, "Fuera de plazo")
        self.assertEqual(hoy.estado, "Pendiente")
        self.assertEqual(futura.estado, "Pendiente")
        self.assertEqual(sin_fecha.estado, "Pendiente")
        self.assertEqual(cumplida.estado, "Cumplido")
        self.assertEqual(fuera_previa.estado, "Fuera de plazo")

        repeticion = actualizar_estados_cotizaciones(fecha_referencia)
        self.assertEqual(repeticion.necesitaban_actualizacion, 0)
        self.assertEqual(repeticion.actualizados, 0)

    def test_management_command_reporta_cambios_y_cero_cambios(self):
        vencida = self._crear_cotizacion(
            1,
            fecha_envio=date(2020, 1, 1),
            estado="Pendiente",
        )
        cumplida = self._crear_cotizacion(
            2,
            fecha_envio=date(2020, 1, 1),
            estado="Cumplido",
        )
        salida = StringIO()

        call_command("actualizar_estados_cotizaciones", stdout=salida)

        texto = salida.getvalue()
        self.assertIn("Cotizaciones pendientes examinadas: 1", texto)
        self.assertIn("Cotizaciones que necesitaban actualizacion: 1", texto)
        self.assertIn("Cotizaciones actualizadas: 1", texto)
        vencida.refresh_from_db()
        cumplida.refresh_from_db()
        self.assertEqual(vencida.estado, "Fuera de plazo")
        self.assertEqual(cumplida.estado, "Cumplido")

        salida = StringIO()
        call_command("actualizar_estados_cotizaciones", stdout=salida)
        texto = salida.getvalue()
        self.assertIn("Cotizaciones que necesitaban actualizacion: 0", texto)
        self.assertIn("Cotizaciones actualizadas: 0", texto)
        self.assertIn("No habia estados pendientes de actualizacion.", texto)
