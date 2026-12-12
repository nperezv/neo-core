# Rutinas por voz y Telegram

## Conversación de ejemplo

> Neo, el sábado a las ocho y media recuérdame salir a la reunión.

> Añade todas las luces al 60 % con una transición de cinco segundos.

> Solo ese sábado. Incluye el resumen matinal y avísame también por Telegram.

El recordatorio conserva sus acciones. El último cambio mantiene el brillo y la zona. Se puede pedir «mejor a las nueve», «ponlo en pausa», «reanúdalo», «haz lo mismo mañana» o «cancela el aviso». La copia crea una rutina independiente. Una alarma semanal se puede convertir en una alarma de fecha única.

Para revisar las rutinas, pregunta «¿Qué tengo preparado para mañana?». Para conocer la última ejecución, pregunta «¿Qué pasó con mi aviso de salida?». El asistente puede consultar hasta 15 resultados recientes desde el arranque. La aceptación de un mensaje por Telegram o de un audio por Home Assistant no demuestra que alguien lo haya leído u oído.

## Instalaciones existentes

El esquema se actualiza al arrancar. La columna `neo_v3.agenda.actions` es opcional para los registros anteriores, que reciben un objeto vacío. Las fechas únicas prevalecen sobre los días de la semana heredados. No se cancelan ni unifican alarmas automáticamente.

Si una reunión ya tiene un recordatorio y dos alarmas para el mismo día y hora, pide primero «Revisa los avisos de salida y propón una sola rutina». Tras revisar el plan, indica «Confirmo. Une las dos alarmas al aviso de salida, todas las luces al 60 %, un resumen matinal y sin música». NEO desactiva únicamente las alarmas seleccionadas, conserva el recordatorio y guarda las acciones en la misma transacción. Si las fechas u horas difieren, rechaza la operación.

## Ajustes opcionales

La agenda de NEO, el tiempo y los sucesos nocturnos funcionan independientemente de las dos integraciones siguientes. Para añadirlas, usa entidades existentes de Home Assistant en el archivo `.env`. Sustituye los nombres del ejemplo por los tuyos. Si no existen, deja las variables sin configurar.

```dotenv
NEO_HA_CALENDARS='["calendar.personal"]'
NEO_TRAVEL_ROUTES='{"trabajo":"sensor.tiempo_al_trabajo"}'
NEO_ROUTINE_LIGHT_TARGET=living_room
NEO_ROUTINE_BRIGHTNESS=40
NEO_ROUTINE_TRANSITION_SECONDS=5
```

- **Calendario.** NEO consulta el día en la zona horaria configurada. El resumen puede incluir la hora y el título de las citas. Si usas un modelo remoto, esos datos forman parte de la solicitud. Puedes pedir «sin calendario» o «sin parte meteorológico». La vista previa del panel conserva los sucesos nocturnos para la mañana.
- **Tráfico.** El sensor debe reflejar el tiempo de viaje de esa ruta en minutos, segundos u horas. Se descartan estimaciones con más de 30 minutos de antigüedad. Con una ruta configurada, pide «Para el aviso de salida, consulta la ruta trabajo. Tengo que llegar a las diez y quiero diez minutos de margen. Avísame si debo adelantar la salida». Durante las tres horas anteriores al aviso NEO comprueba la ruta cada cinco minutos y avisa una sola vez cuando faltan como máximo 15 minutos para una salida recomendada anterior al aviso. Conserva el aviso original.
- **Luces.** La transición depende del dispositivo. La iluminación adaptativa se activa a petición. Usa luz neutra entre las 08:00 y las 19:00, cálida el resto del día y limita el brillo al 20 % entre las 22:00 y las 07:00.
- **Canales.** Telegram envía los avisos a los usuarios autorizados. El altavoz respeta el horario de silencio salvo en el despertador con resumen. Cada canal se puede desactivar en el recordatorio. El campo `delivery` de `/v1/notifications` distingue entre envío aceptado, reproducción observada y fallos.

## Despertador y entrega en Mark II

Cuando dices «Neo, despiértame el domingo a las ocho y media», NEO confirma los valores guardados. Si te propone recuperar la iluminación y el resumen del último fin de semana, un «sí» los aplica solo a esa alarma. Para conservarlos, confirma la segunda pregunta o pide «guarda estos ajustes para los fines de semana». Los ajustes de los días laborables se guardan por separado y las instrucciones de cada alarma tienen prioridad.

Las luces se comprueban en paralelo. El despertador espera hasta 2,5 segundos para integrar el saludo y el resumen en una sola locución. Un recordatorio de salida espera como máximo 150 milisegundos por el resumen. Si el resto llega después, el altavoz reserva tiempo para la frase anterior y consulta su estado en Home Assistant antes de sustituirla. Un fallo tardío de las luces se muestra por escrito, sin interrumpir la voz.

Si el audio de una alarma o un recordatorio no está listo en cinco segundos, NEO intenta reproducir un tono local por el altavoz autorizado. Necesita que NEO, Home Assistant y el altavoz puedan comunicarse por la red de casa y que el reproductor admita WAV. La pérdida de la red local puede dejar sin servicio todos los canales. No se modifican interfaces ni se reinicia la red.

- Telegram y el altavoz reintentan una conexión fallida con esperas de 1, 3, 6, 10, 20 y 30 segundos. Las luces de la rutina usan 1, 3 y 6 segundos. Un rechazo HTTP o la pérdida de respuesta tras un envío no provocan un segundo envío automático.
- El panel muestra la hora local y el resultado por canal. En `delivery`, `accepted` indica aceptación, `playing` indica inicio de reproducción y `audio: chime` identifica el tono. Ninguno demuestra que alguien escuchara el aviso completo. La tarjeta persistente de Home Assistant tiene un resultado independiente.
- Las incidencias nocturnas siguen pendientes si solo queda la tarjeta, suena el tono o fallan ambos canales. Salen de la cola cuando Telegram acepta el resumen para al menos un destinatario o se observa el inicio de la locución.
- Puedes preguntar «Neo, ¿qué ocurrió con el aviso de las ocho y media?». La herramienta de entregas incluye la última pérdida y recuperación de conexión observada por el bot desde el arranque. Un fallo al contactar con Telegram por sí solo no identifica una avería de la tarjeta de red.

## Comportamiento y pruebas

El contexto de edición reciente dura 30 minutos por sesión y proyecto. Las rutinas persisten en PostgreSQL. Tras un reinicio o al cambiar de canal, el asistente puede listarlas para identificar la correcta. La agenda sigue siendo compartida en la instalación doméstica.

El planificador reserva cada ejecución antes de enviar órdenes a los dispositivos. Si el proceso cae después de reservarla, no la repite automáticamente. Los recordatorios vencidos pendientes se recuperan al arrancar. Las alarmas se disparan durante el minuto programado. Mantén NEO en marcha.

Ejecuta `python -m pytest -q`. Para probar la migración y concurrencia con PostgreSQL, define `NEO_TEST_PG_DSN` apuntando a un clúster local de pruebas con permiso para crear bases. La prueba crea y elimina su propia base temporal. Las pruebas utilizan respuestas simuladas de Claude, Telegram y Home Assistant.
