# Estados heredados — consulta de producción (solo lectura)

La bitácora fue introducida después de estos registros; no se encontró evento para ellos. No se reasignó ningún registro.

| ID | Estado actual | Columna ID | Último evento disponible | Fecha | Estado anterior | Estado nuevo |
| ---: | --- | ---: | --- | --- | --- | --- |
| 2 | Tránsito nacional | ∅ | ∅ | ∅ | ∅ | ∅ |
| 3 | Pendientes | ∅ | ∅ | ∅ | ∅ | ∅ |
| 4 | Pendientes | ∅ | ∅ | ∅ | ∅ | ∅ |
| 5 | En aduana | ∅ | ∅ | ∅ | ∅ | ∅ |
| 6 | Expediente CG | ∅ | ∅ | ∅ | ∅ | ∅ |
| 7 | Tránsito nacional | ∅ | ∅ | ∅ | ∅ | ∅ |
| 8 | Por coordinar pickup | ∅ | ∅ | ∅ | ∅ | ∅ |
| 9 | En aduana | ∅ | ∅ | ∅ | ∅ | ∅ |
| 10 | En aduana | ∅ | ∅ | ∅ | ∅ | ∅ |
| 11 | Pendientes | ∅ | ∅ | ∅ | ∅ | ∅ |

Total: 10

## Correspondencia propuesta, pendiente de revisión humana

| Texto heredado | Código propuesto | Evidencia |
| --- | --- | --- |
| Pendientes | `PENDIENTE` | Nombre de columna en migración `operaciones.0005` |
| En aduana | `EN_ADUANA` | Nombre de columna en migración `operaciones.0005` |
| Tránsito nacional | `TRANSITO_NACIONAL` | Nombre de columna en migración `operaciones.0005` |
| Expediente CG | `EXPEDIENTE_CG` | Nombre de columna en migración `operaciones.0005` |
| Por coordinar pickup | `COORDINAR_PICKUP` | Etiqueta exacta de ese código en migración `operaciones.0001`; revisar tarjeta 8 antes de decidir |

La correspondencia textual no demuestra que el estado actual refleje la intención operativa. La migración `0005` solo enlazaba coincidencias exactas con códigos; por eso estos registros quedaron sin columna.
