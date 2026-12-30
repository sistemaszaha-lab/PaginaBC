# Respaldo y restauración antes de intervenir en producción

## Disponibilidad comprobada antes de la preparación

Consulta Railway: `postgres pitr status --service Postgres` informa `enabled=false` y `bucketWired=false`. Hay un volumen PostgreSQL desprendido llamado `postgres-2026-12-12 16:35 UTC` (aprox. 126 MB) y un volumen activo `postgres-volume` (aprox. 127 MB). El volumen desprendido es anterior al incidente y **no demuestra una restauración válida ni constituye un respaldo reciente**. No se modificó ni se adjuntó ningún volumen.

## Procedimiento propuesto para una intervención futura, con autorización separada

1. Detener la intervención si no se dispone de una copia lógica nueva y verificable, junto con un inventario de `/app/uploads`. Registrar commit, hora UTC, versión de PostgreSQL y responsable.
2. Obtener `pg_dump` en formato custom desde una conexión de lectura o réplica autorizada. Almacenar el archivo cifrado fuera del repositorio; calcular SHA-256 y registrar tamaño, hora y código de salida. No imprimir URL de base ni credenciales en logs. Conservar también logs web, HTTP y PostgreSQL del intervalo.
3. Crear una instancia PostgreSQL **aislada y vacía** de la misma versión. Ejecutar `pg_restore --list` y restaurar allí el archivo. Validar código de salida, esquema, migraciones, conteos por tabla, claves foráneas y muestras de operaciones, columnas, asignaciones y auditoría. Comparar el manifiesto de adjuntos con las referencias de base.
4. Repetir la consulta de conciliación ETD y de estados heredados sobre la copia restaurada. Documentar cualquier diferencia antes de aprobar despliegue o reparación de datos.
5. Para rollback de código, volver al commit anterior manteniendo las tablas y columnas nuevas, sin borrar auditoría. Restaurar datos de producción únicamente ante una autorización específica, con plan de ventana, punto de recuperación y pérdida de datos aceptada.

## Respaldo nuevo verificado el 30 de diciembre

Se creó `/tmp/zaha-backups/zaha-production-2026-12-30.dump` mediante `pg_dump --format=custom --serializable-deferrable --no-owner --no-acl` sobre un túnel SSH temporal. Fecha UTC: `2026-12-30T17:59:17.728989+00:00`; tamaño: **401140 bytes**; SHA-256: `6e19c54431427975ecb150a5a80efb1c16fc952573b99cd1a02a6cf8977a6116`. `sha256sum --check`, `pg_restore --list`, restauración con `--exit-on-error` y `pg_amcheck --heapallindexed --parent-check` dieron código 0. El manifiesto local con checksum y resultados está en `/tmp/zaha-backups/zaha-production-2026-12-30-manifest.json`.

La restauración se hizo en un clúster PostgreSQL 18.7 nuevo bajo `/tmp/zaha-hotfix-restore-pgdata`, separado de producción. Coincidieron 64 tablas, 4497 filas, 101 migraciones y los conteos de todas las tablas; 105 claves foráneas y demás restricciones comparables quedaron validadas. PostgreSQL 18 muestra además 336 restricciones `NOT NULL` como entradas separadas del catálogo, a diferencia de PostgreSQL 17 en producción. `pg_amcheck` no informó corrupción. La copia preserva 60 ETD divergentes y 10 estados heredados; sus ID coinciden con los informes. La copia quedó disponible para revisión local.

**Persistencia del respaldo:** `/tmp` es almacenamiento temporal. Antes de intervenir en producción, mover una copia cifrada y verificar el mismo checksum en un almacenamiento duradero aprobado, sin eliminar el archivo actual ni respaldos anteriores. El hotfix no necesita migración de esquema y no modifica las divergencias. Un dry-run futuro de conciliación deberá producir exactamente la lista de `conciliacion-etd-incidente-2026-12-29.md`, sin `UPDATE`.
