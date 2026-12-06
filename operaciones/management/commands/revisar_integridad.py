"""Inspección y reparación explícita de la integridad del tablero de Operaciones."""
import json
from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db import transaction

from operaciones.models import Operacion, OperacionColumna


class Command(BaseCommand):
    help = "Informa inconsistencias; --dry-run simula; --apply repara casos no ambiguos."

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group()
        group.add_argument("--dry-run", action="store_true")
        group.add_argument("--apply", action="store_true")

    def handle(self, *args, **options):
        aplicar = options["apply"]
        with transaction.atomic():
            columnas = list(OperacionColumna.objects.select_for_update().order_by("pk") if aplicar
                            else OperacionColumna.objects.order_by("pk"))
            operaciones = list(Operacion.objects.select_for_update().filter(eliminado_en__isnull=True).order_by("pk")
                               if aplicar else Operacion.objects.filter(eliminado_en__isnull=True).order_by("pk"))
            por_codigo = {c.codigo: c for c in columnas if c.activa}
            por_id = {c.pk: c for c in columnas}
            informe = {"modo": "aplicar" if aplicar else "solo_lectura", "columnas_duplicadas": [],
                       "posiciones_duplicadas": [], "sin_columna": [], "estado_columna_inconsistente": [],
                       "pendientes_revision": [], "cambios": 0}
            activas = sorted((c for c in columnas if c.activa), key=lambda c: (c.orden, c.pk))
            por_orden = defaultdict(list)
            for c in activas:
                por_orden[c.orden].append(c.pk)
            informe["columnas_duplicadas"] = [v for v in por_orden.values() if len(v) > 1]
            if informe["columnas_duplicadas"] and aplicar:
                for orden, c in enumerate(activas, 1):
                    if c.orden != orden:
                        c.orden = orden
                        c.save(update_fields=["orden"])
                        informe["cambios"] += 1
            for op in operaciones:
                if op.columna_id is None:
                    informe["sin_columna"].append(op.pk)
                    destino = por_codigo.get(op.estado)
                    if destino and aplicar:
                        op.columna = destino
                        op.save(update_fields=["columna"])
                        informe["cambios"] += 1
                    elif not destino:
                        informe["pendientes_revision"].append(op.pk)
                elif op.estado != por_id[op.columna_id].codigo:
                    informe["estado_columna_inconsistente"].append(op.pk)
                    informe["pendientes_revision"].append(op.pk)
            grupos = defaultdict(list)
            for op in operaciones:
                grupos[op.columna_id or f"sin_columna:{op.estado}"].append(op)
            for clave, grupo in grupos.items():
                grupo.sort(key=lambda op: (op.posicion, -op.fecha_creacion.timestamp(), -op.pk))
                por_posicion = defaultdict(list)
                for op in grupo:
                    por_posicion[op.posicion].append(op.pk)
                if any(len(v) > 1 for v in por_posicion.values()):
                    informe["posiciones_duplicadas"].append({"columna": clave,
                        "grupos": [v for v in por_posicion.values() if len(v) > 1]})
                    if aplicar and isinstance(clave, int):
                        for indice, op in enumerate(grupo):
                            if op.posicion != indice:
                                op.posicion = indice
                                op.save(update_fields=["posicion"])
                                informe["cambios"] += 1
            self.stdout.write(json.dumps(informe, ensure_ascii=False, sort_keys=True))
