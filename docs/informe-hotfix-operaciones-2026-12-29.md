# Hotfix local de Operaciones — incidente 28–29 diciembre 2026

## Base y aislamiento

- Worktree `/tmp/zaha-hotfix-operaciones-20261229`, rama `hotfix/operaciones-incidente-2026-12-29`, base exacta `309d269735005bb9c00157b1e9c00064bd059ae1`.
- Los cinco archivos modificados sin confirmar en el checkout original permanecen intactos. No hubo commit, push, despliegue ni escritura de datos en Railway.
- Railway tiene PITR desactivado y un volumen desprendido del 12 de diciembre. El 30 de diciembre se creó y restauró un respaldo lógico nuevo en PostgreSQL local aislado; véase `respaldo-restauracion-incidente.md`. El archivo está en `/tmp` y requiere archivo duradero cifrado antes de desplegar.

## Causas corregidas

1. Pick Up y Tránsito Internacional se mostraban por fecha, pero SortableJS enviaba vecinos de ese orden visual a un servidor que persistía `posicion`. El empate usaba `posicion`, por lo que una edición o movimiento podía cambiar el orden visible. Ahora el empate usa ID estable, el cliente bloquea arrastres dentro de esas dos columnas y el servidor los rechaza. Los movimientos hacia ellas ignoran vecinos visuales y recargan el orden calculado por fecha. Las demás columnas conservan orden por posición.
2. Los 409 observados corresponden a validaciones de versión/estado/vecinos. El cliente informa explícitamente que el movimiento no se confirmó, restaura la tarjeta y consulta el tablero. Una respuesta de movimiento confirmada que no logra recargar el tablero se informa como guardada con visualización pendiente, sin etiquetarla como fallo de persistencia. No hay reintento automático.
3. `fecha_vencimiento` es el ETD canónico de la interfaz y del orden de Pick Up. La migración `0011` copió allí el legado `etd`; los formularios, tarjeta y conversión desde Solicitudes usan el campo visible. La copia desde Operaciones omitía ese campo: ahora conserva `fecha_vencimiento`, `etd` y `eta`. Ninguna de las 60 divergencias existentes fue sobrescrita.
4. La edición parcial guardaba la instancia completa, con riesgo de reescribir estado, posición u otros campos leídos antes de otro cambio. Ahora guarda solo campos escalares presentes y las relaciones del formulario. Los formularios de la interfaz llevan una versión firmada; bajo bloqueo de fila, una edición obsoleta devuelve 409 y queda auditada como rechazo. Los clientes antiguos sin versión conservan compatibilidad, pero no reciben esa protección.
5. El POST inválido del endpoint modal podía responder HTTP 200 con errores de formulario. Ahora devuelve 400. Las ediciones exitosas siguen devolviendo 200 y la UI recarga el tablero para reflejar cambios de fecha.
6. La auditoría registra ahora el delta de título, cliente ID, prioridad, ETD visible, ETD legado, ETA, estado, columna y posición junto con actor, fecha, operación, origen y tipo de resultado. No registra descripción, cuerpos de petición, credenciales ni IP. Se mantienen los permisos existentes de consulta de la bitácora.

## Datos que requieren decisión humana

- `conciliacion-etd-incidente-2026-12-29.md`: 60 operaciones activas con ETD visible y legado divergentes, con ID, estado, columna y ambas fechas. No hay migración de esquema ni migración de datos en este hotfix. La reconciliación futura debe revisarse fila por fila y tener dry-run y reversión documentada; **no** debe sincronizar ciegamente los dos campos.
- `estados-heredados-incidente-2026-12-29.md`: diez operaciones activas sin columna enlazada y con texto de estado antiguo. La migración `0005` solo enlazó coincidencias exactas de código. La correspondencia propuesta se basa en etiquetas de `0001` y nombres de columna de `0005`; requiere validación operativa individual. No se reasignaron registros.

## Validación local

- SQLite: 253 pruebas de Operaciones y automatizaciones relacionadas, `OK`, cinco omitidas (entre ellas pruebas exclusivas de PostgreSQL). Tras los últimos cambios, 23 pruebas focalizadas adicionales, `OK`.
- PostgreSQL 18.7 aislado en `/tmp`, solo localhost: 25 pruebas focalizadas, `OK`, incluidas dos pruebas reales de concurrencia. En una primera suite amplia, 255 pruebas dieron `OK` pero el proceso falló al destruir la base temporal por conexiones de pruebas con hilos. Se corrigió el cierre final de conexiones en esas pruebas. La repetición completa dio **255 pruebas `OK`, destrucción de base de pruebas correcta y código de salida 0**.
- `node --check` para JavaScript y `git diff --check` sin errores.

## Plan de despliegue y rollback, sujeto a autorización futura

1. Obtener y restaurar un respaldo nuevo en PostgreSQL aislado; verificar conteos, migraciones, adjuntos y los dos inventarios. Sin esa verificación, no desplegar.
2. Revisar el diff del worktree, ejecutar las suites y probar con usuarios autorizados el orden, la edición rápida y completa, un 409 de arrastre y uno de edición, copia y bitácora en un entorno de ensayo equivalente a producción.
3. Publicar el commit aprobado en una ventana supervisada; registrar SHA y hora. No se requiere migración de esquema ni conciliación ETD en este hotfix. Vigilar 403, 409, 499, 500, latencia y cambios de estado.
4. Si se detecta regresión, volver al SHA previo de código. Mantener datos y bitácora; no revertir migraciones ni restaurar producción automáticamente. Una restauración de datos exigiría aprobación y procedimiento separados.

## Riesgos pendientes

- La intención del movimiento manual de la tarjeta 393 no se puede inferir de la bitácora. No se atribuyó a automatización.
- Los clientes antiguos que omiten `edicion_version` pueden seguir enviando ediciones simultáneas; la protección de edición funciona en los formularios actualizados.
- Cambios SQL directos o `QuerySet.update()` externos no disparan las señales de auditoría.
- El respaldo reciente fue restaurado y verificado, pero su archivo en `/tmp` no es duradero; debe archivarse cifrado en almacenamiento aprobado antes de desplegar.
