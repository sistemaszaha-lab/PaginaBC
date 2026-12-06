from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, connections
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse

from .models import Operacion, OperacionColumna
from .views import _version_columnas


@skipUnless(connection.vendor == "postgresql", "Requiere PostgreSQL aislado")
@override_settings(PERFORMANCE_DEBUG=False)
class MovimientoConcurrenciaPostgresTests(TransactionTestCase):
    def test_dos_reordenamientos_globales_misma_version(self):
        admin = get_user_model().objects.create_superuser("pg-columnas", "cols@example.invalid", "pass")
        columnas = [OperacionColumna.objects.create(nombre=f"C{i}", codigo=f"PG_C{i}", orden=i)
                    for i in range(1, 4)]
        todas = list(OperacionColumna.objects.filter(activa=True).order_by("orden", "pk"))
        version = _version_columnas(todas)
        barrera = Barrier(2)

        def reordenar(ids):
            close_old_connections()
            client = Client()
            client.force_login(admin)
            barrera.wait(timeout=10)
            response = client.post(reverse("operaciones:columna_reordenar"), {
                "columnas[]": ids, "version": version,
            }, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
            connections.close_all()
            return response.status_code

        ids = [c.pk for c in todas]
        with ThreadPoolExecutor(max_workers=2) as executor:
            resultados = list(executor.map(reordenar, (list(reversed(ids)), ids[1:] + ids[:1])))
        self.assertEqual(sorted(resultados), [200, 409])
        self.assertEqual(sorted(OperacionColumna.objects.filter(activa=True).values_list("orden", flat=True)),
                         list(range(1, len(ids) + 1)))

    def test_dos_solicitudes_misma_version_se_serializan(self):
        admin = get_user_model().objects.create_superuser("pg-concurrente", "pg@example.invalid", "pass")
        origen, _ = OperacionColumna.objects.get_or_create(
            codigo=Operacion.Estado.PENDIENTE, defaults={"nombre": "Pendientes", "orden": 1})
        destino, _ = OperacionColumna.objects.get_or_create(
            codigo=Operacion.Estado.SEGUROS, defaults={"nombre": "Seguros", "orden": 2})
        operaciones = [Operacion.objects.create(titulo=f"Simultánea {i}", creado_por=admin,
                                              estado=origen.codigo, columna=origen, posicion=i)
                       for i in range(2)]
        origen.refresh_from_db()
        destino.refresh_from_db()
        barrera = Barrier(2)

        def mover(op):
            close_old_connections()
            client = Client()
            client.force_login(admin)
            barrera.wait(timeout=10)
            response = client.post(reverse("operaciones:mover_operacion", args=[op.pk]), {
                "estado": destino.codigo, "columna_id": destino.pk,
                "origen_estado": origen.codigo, "origen_columna_id": origen.pk,
                "origen_version": str(origen.movimientos_version),
                "destino_version": str(destino.movimientos_version),
            })
            connections.close_all()
            return response.status_code

        with ThreadPoolExecutor(max_workers=2) as executor:
            resultados = list(executor.map(mover, operaciones))
        self.assertEqual(sorted(resultados), [200, 409])
        self.assertEqual(Operacion.objects.filter(columna=destino, pk__in=[o.pk for o in operaciones]).count(), 1)
