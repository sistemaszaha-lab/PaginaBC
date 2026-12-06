# Integridad y auditoría de Operaciones

## Autorización

| Acción | ADMIN | EJECUTIVO | SOLO_LECTURA |
| --- | --- | --- | --- |
| Ver tarjetas | Todas las columnas visibles para la cuenta | Tarjetas asignadas en columnas visibles | Lectura según reglas existentes |
| Crear columna personalizada | Permitido por la política existente | Permitido por la política existente | Denegado |
| Editar o retirar columna personalizada | Administrador o creador | Solo creador | Denegado |
| Reordenar columnas visibles dentro del orden global | Permiso Django `operaciones.change_operacioncolumna`; las columnas privadas conservan sus posiciones durante el arrastre | Solo con permiso explícito | Denegado |
| Mover tarjeta | Autorización de objeto y acceso a origen y destino | Creador o asignado, con acceso a ambas columnas | Denegado |

`is_staff` da acceso al admin de Django; `is_superuser` concede todos los permisos. En la copia examinada de producción, Alan y Raúl tienen ambos flags. El código de `solicitudes.permissions.aplicar_rol` activa ambos para ADMIN. La razón de negocio de esas asignaciones no puede inferirse del código; requiere revisión humana. No se modificaron cuentas reales.

## Contrato de concurrencia

El reordenamiento envía solo los IDs de columnas visibles y un hash de la secuencia global actual. El servidor bloquea las columnas, valida permisos y versión, intercala las privadas en sus posiciones previas y devuelve 409 ante una versión obsoleta. El frontend solo muestra y arrastra las columnas que el usuario puede ver; no recibe IDs, nombres ni códigos de columnas privadas.

El movimiento envía estado, columna, IDs vecinos y las versiones de origen y destino. El servidor bloquea columnas en orden de ID y operaciones en orden de ID. El índice visual ya no se acepta. Después de un movimiento exitoso se recarga el tablero. Un 403 o 409 restaura la tarjeta y recarga la vista. Los movimientos programáticos sin índice visual siguen admitidos para los flujos existentes.

Las nuevas operaciones que llegan con la posición predeterminada 0 se agregan al final de su columna bajo bloqueo. Las posiciones heredadas duplicadas requieren el comando de reparación. Las escrituras SQL directas y las transacciones de servicios ajenos que bloqueen primero una operación y luego una columna deben revisarse antes de ampliar el uso de este protocolo; PostgreSQL puede detectar un interbloqueo y abortar una de esas transacciones.

Las columnas Pick up y Tránsito internacional conservan su orden visible por ETD y ETA. En esas columnas la posición persistida puede diferir del orden mostrado por fecha.

## Bitácora

`OperacionAuditoria` guarda IDs, valores de estado, columna, posición, visibilidad y asignaciones, además de actor, UTC, origen e ID de solicitud. No almacena cuerpos de petición, cookies ni secretos. La IP queda vacía porque el despliegue no ofrece aún una cadena de proxy verificada. Los intentos de permiso y conflicto se registran como `rechazo`, fuera de la transacción de negocio. El modelo no está en Django admin, no concede permisos de cambio o eliminación, y rechaza `save()` de registros existentes y `delete()` de instancia. Los cambios exitosos por `save()` y relaciones M2M se registran dentro de la transacción que los escribe. El acceso de consulta debe limitarse al equipo de seguridad mediante el permiso `view_operacionauditoria` o consultas controladas. No hay purga automática: retener 365 días en línea y archivar posteriormente bajo política aprobada, sin eliminar evidencia del incidente.

Los `QuerySet.update()`, `bulk_update()` y SQL externo no emiten señales Django. Antes de desplegar, cualquier nuevo flujo que use esas operaciones debe registrar explícitamente cada cambio en la misma transacción o sustituirlas por `save()`; el comando de reparación usa `save()`.

## Despliegue propuesto, sujeto a autorización posterior

1. Respaldar y verificar la base de producción; preservar logs de la ventana de mantenimiento.
2. Revisar la migración `0015` (bitácora) y `0016` (versión de columnas) en una base PostgreSQL aislada. Desactivar automatizaciones externas durante el ensayo.
3. Desplegar código y migraciones en un entorno de ensayo, ejecutar `check`, pruebas y `revisar_integridad` en modo predeterminado.
4. Aprobar y desplegar a producción en una ventana de mantenimiento. Ejecutar solo el informe de integridad; reparar datos mediante `--apply` únicamente con aprobación específica y revisión del informe.
5. Monitorizar 403, 409, duplicados, transferencias hacia Cuenta de Gastos y bitácora.

## Reversión

Ante fallo, detener nuevas solicitudes de arrastre y volver al commit anterior. No revertir automáticamente las migraciones ni borrar registros de auditoría. La columna de versión y la tabla de auditoría son compatibles con el código anterior. Si se requiere volver los datos a un punto anterior, planificarlo por separado con respaldo y aprobación explícita; nunca restaurar una copia sobre producción como paso automático.

El código anterior no registra nuevos eventos en esta bitácora; si se vuelve a él, conservar los logs HTTP y documentar el intervalo sin auditoría completa.

## Reparación

`python manage.py revisar_integridad` genera un JSON sin escribir. `--dry-run` hace lo mismo. `--apply` bloquea filas y repara orden duplicado de columnas, posiciones duplicadas por columna y vínculos nulos cuyo estado coincide exactamente con una columna activa. Estados heredados ambiguos y discrepancias entre estado y columna quedan pendientes de revisión. Una segunda ejecución debe informar `cambios: 0` para los casos reparables. No ejecutar `--apply` en producción sin autorización separada.
