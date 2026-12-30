# Integración y despliegue propuestos — requieren autorización definitiva

## Estado comprobado

- `origin/main` y Railway web: `309d269735005bb9c00157b1e9c00064bd059ae1` al preparar este plan.
- Railway `serviceInstanceAutoDeployStatus.enabled=true` y un único disparador de GitHub para `sistemaszaha-lab/PaginaBC`, rama `main`. Un push o merge que actualice `main` puede iniciar el despliegue automáticamente. No se cambió esa configuración.
- `railway.toml` ejecuta `python manage.py migrate --noinput` en predeploy y Gunicorn en web. El hotfix no añade ni modifica migraciones; la copia restaurada mostró cero pendientes y `makemigrations --check --dry-run` informó «No changes detected».

## Secuencia exacta cuando se autorice

1. Confirmar otra vez SHA de `origin/main`, SHA desplegado y checksum del respaldo archivado cifrado. Detener si cambió alguno o si falla la restauración de prueba.
2. Integrar el commit del hotfix mediante PR revisada hacia `main` **solo tras autorización definitiva**. Dado el autodespliegue, la acción de merge es también el disparador de publicación; no hacer un push de prueba a `main`.
3. Verificar en Railway que el deployment nuevo refiere al SHA integrado, que `migrate --noinput` no aplica operaciones de esquema, que Gunicorn arranca y que web usa la base esperada. Registrar hora UTC y deployment ID.
4. Probar con cuentas autorizadas: Pick Up por ETD, Tránsito por ETA, fechas vacías e iguales, bloqueo de reorden en ambas, movimiento entre columnas, edición rápida y completa, 409 por versión obsoleta, copia de ETD/ETA y evento de auditoría. Verificar 60 divergencias y 10 estados heredados sin variación. Comparar conteos básicos y adjuntos con línea base.
5. Vigilar HTTP 403/409/499/500, errores PostgreSQL, latencia, bitácora y cambios de estado. Un 409 puede ser un conflicto legítimo, pero aumentos sostenidos o errores de guardado requieren detener la publicación.

## Rollback de código

Conservar el respaldo y la auditoría. Si aparece una regresión, detener nuevas acciones de arrastre y restaurar el árbol de código de `309d269735005bb9c00157b1e9c00064bd059ae1`: revertir en `main` el commit o merge del hotfix y publicar ese revert mediante el disparador existente, una vez autorizado. Comprobar que el nuevo deployment sirve el código anterior y que no se ejecutaron migraciones de esquema. No hacer `git reset` forzado en `main`, migraciones inversas ni restauración automática de datos. Si se necesita restaurar datos, elaborar plan separado con punto de recuperación y pérdida aceptable.
