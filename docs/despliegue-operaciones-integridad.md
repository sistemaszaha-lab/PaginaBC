# Despliegue y recuperación de integridad de Operaciones

Este procedimiento requiere autorización separada para publicar o desplegar. Las migraciones definitivas son `operaciones.0015_operacionauditoria` y `operaciones.0016_operacioncolumna_movimientos_version`. No se debe ejecutar `revisar_integridad --apply` sobre producción sin revisar y aprobar su plan actualizado.

## Antes de publicar

1. Verificar que la suite completa pase en PostgreSQL 17, sin pruebas omitidas, y que `python manage.py check --deploy` no reporte problemas con configuración equivalente a producción.
2. Confirmar que el artefacto a publicar contiene `railway.toml` con `preDeployCommand = "python manage.py migrate --noinput"`, sin `ensure_superuser`, y que el proceso web usa Gunicorn. Comprobar la configuración efectiva del despliegue en Railway tras publicarlo.
3. Confirmar el volumen persistente montado en `/app/uploads`, obtener inventario y copia verificable de todos los adjuntos, y comparar las referencias de la base con el manifiesto de archivos.
4. En una ventana controlada, generar un respaldo lógico nuevo de PostgreSQL y verificar que se pueda restaurar en una instancia aislada. Preservar también logs HTTP, aplicación y PostgreSQL. Guardar respaldos fuera del repositorio con acceso restringido.
5. Revisar el resultado de `python manage.py revisar_integridad` y la lista de operaciones ambiguas. No inventar estados históricos ni mover esas operaciones automáticamente.

## Publicación autorizada

1. Pausar nuevas acciones de arrastre durante la transición y registrar hora UTC, commit y responsable.
2. Publicar el commit aprobado. Railway ejecutará `migrate --noinput` antes de iniciar el nuevo código. Confirmar en los logs que 0015 y 0016 terminaron correctamente y que `ensure_superuser` no se ejecutó.
3. Antes de permitir el uso normal, comprobar HTTPS, redirección HTTP, HSTS, CSRF, cookies seguras y ausencia de bucles. Confirmar que el servicio web apunta solo a la base de producción prevista.
4. Ejecutar `python manage.py revisar_integridad` sin `--apply`. La reparación es opcional y requiere un plan revisado y una autorización específica. Las operaciones con destino ambiguo permanecen intactas.
5. Probar con cuentas autorizadas un arrastre real y uno sin cambio, un reordenamiento global, un 403 y un 409. Confirmar que las columnas privadas no aparecen en el tablero ni en su configuración, que las asignaciones persisten y que la bitácora registra actor, UTC, valores anteriores y nuevos, origen e ID de solicitud.
6. Verificar creación y enlaces de Referencias, Garantías y Cuenta de Gastos; comparar conteos de operaciones, asignaciones y adjuntos con la línea base. Vigilar bloqueos, errores 5xx y latencia.

## Criterios para detener o revertir

Detener la publicación si falla el respaldo o su restauración, si falta algún archivo referenciado, si una migración espera un bloqueo prolongado o falla, si cambia inesperadamente el número de cuentas o relaciones, o si el despliegue efectivo invoca `ensure_superuser`. Después de publicar, detener nuevos movimientos y revertir el código si aparecen pérdidas de asignaciones, cambios de tablero ajeno, exposición de columnas privadas, errores 5xx sostenidos, bucles HTTPS, fallos de CSRF legítimo o ausencia de bitácora en movimientos exitosos.

## Recuperación

Volver al commit anterior manteniendo las migraciones 0015 y 0016 y todos los registros de auditoría. El campo `movimientos_version` tiene valor predeterminado físico `0`, de modo que el código anterior puede insertar columnas. No ejecutar migraciones reversas ni restaurar una base automáticamente. Preservar logs del intervalo con código anterior, pues sus escrituras no generan la bitácora nueva. Cualquier restauración de datos requiere diagnóstico y autorización aparte.
