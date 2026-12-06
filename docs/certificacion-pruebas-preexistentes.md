# Correcciones de pruebas preexistentes

Durante la certificación en PostgreSQL 17 se reprodujeron en el commit base cinco fallos y un error de importación, anteriores a la corrección de Operaciones. Se resolvieron por separado:

- El listado de usuarios hacía una consulta de grupo por cada fila al renderizar la etiqueta de rol. Se anota la pertenencia a `SOLO_LECTURA` mediante `Exists` en la consulta paginada y la plantilla usa ese valor. Se conserva el límite exacto de cuatro consultas y el comportamiento de los roles.
- Las cifras monetarias proceden de campos `Decimal` con dos decimales. Tres expectativas antiguas exigían cadenas sin centavos, mientras el código entrega correctamente cadenas con `.00`. Las pruebas ahora comprueban exactamente esos dos decimales, sin alterar cálculos ni respuestas.
- La tabla de clientes muestra correo y teléfono dentro de `Contacto`, y `Cuentas por cobrar` en la columna siguiente. La prueba ahora verifica esa estructura, el valor y el orden visible real, sin cambiar la interfaz.
- Las pruebas de diagnóstico de rendimiento importaban un módulo ausente. Se incorporó una implementación de solo lectura que agrupa formularios sin conservar valores de entrada, calcula métricas de marcado y resume tiempos. Las pruebas que estaban bloqueadas por la importación vuelven a ejecutarse.
- `/cotizaciones/` redirige deliberadamente a la sección de cotizaciones dentro de `/solicitudes/`. Las pruebas de assets comprueban la redirección exacta y la página final. El JavaScript usa el nombre literal `csrfmiddlewaretoken` para localizar el token CSRF; la prueba mantiene la prohibición de plantillas dinámicas en assets y exige ese selector legítimo.

No se deshabilitó ninguna prueba ni se modificó la lógica monetaria o el flujo de cotizaciones.
