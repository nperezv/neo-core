# NEO Mark II · Conversación y voz

## Prueba en casa

En el panel, selecciona **Altavoz** si solo quieres oír el dispositivo de casa. **Navegador + Altavoz** reproduce en ambos y puede haber una pequeña diferencia entre ellos.

| Dile a NEO | Qué comprobar |
| --- | --- |
| «Buenos días, Neo» | Contesta al saludo sin anunciar que está pensando. |
| «Buenos días, Neo. ¿Cómo hemos pasado la noche? ¿Qué me espera hoy? Háblame por el altavoz» | Una reproducción en el altavoz. Distingue los avisos registrados durante la noche del estado actual. Si hay una cita y un aviso asociado, cuenta una sola vez el compromiso. |
| «Neo, ponme al día sobre el proyecto que tengo abierto» | Habla del proyecto sin pasar al parte meteorológico. |
| «Neo, ¿qué hacemos ahora?» a última hora | Puede sugerir irse a dormir. Si hay una cita próxima en la agenda interna, puede usar la hora para explicar por qué conviene descansar. |
| «Esta noche no insistas, quiero seguir trabajando» y después «Una cosa más» | Sigue atendiendo tus peticiones sin insistir en la misma sesión. |
| «Buenos días, Neo» a la mañana siguiente | Si el historial del proyecto muestra algo pendiente, puede ofrecer retomarlo. |

Las frases son ejemplos. Claude redacta la respuesta con el contexto disponible. Para probar el audio, escucha el principio y el final. Que Home Assistant acepte la solicitud no confirma que se haya oído.

## Cómo decide intervenir

NEO usa la hora local configurada. Los consejos de descanso se dan al responder en el modo estándar. No generan avisos en segundo plano, cambios de protocolo ni alarmas.

- **Por la noche**, desde las 23:30 hasta las 05:00, puede sugerir dormir al trabajar o preguntar si seguimos. Una vez por noche, sesión y canal. Pasar de medianoche no reinicia ese límite. Evita la sugerencia si hay una cita interna en los próximos 90 minutos.
- **De día**, espera al menos 90 minutos desde la primera tarea, tres peticiones de trabajo previas y dos ámbitos de actividad o un cambio de proyecto detectado en la conversación. Deja pasar cuatro horas entre propuestas de pausa. Tras más de 45 minutos de inactividad se empieza a contar de nuevo.
- **Durante una incidencia** da prioridad a resolverla. Si detecta una petición urgente o el protocolo de incidencias, reserva los 20 minutos siguientes para seguir con el problema. También evita añadir consejos a confirmaciones, alarmas y resúmenes.
- **Al volver por la mañana** tiene en cuenta la primera interacción entre las 05:00 y las 12:00 si han pasado de 3 a 18 horas desde la sesión de trabajo. Solo propone continuar si el historial actual da contexto suficiente.

Los mensajes son indicios de actividad. NEO no mide el tiempo que pasas ante el ordenador ni determina si estás cansado. La tabla `neo_v3.conversation_activity` se crea al iniciar y guarda por canal y sesión las horas de actividad, contadores, categorías y marcas de pausa. No copia los mensajes ni nombres de proyectos. Ignora registros con más de dos días. El historial de cada proyecto sigue separado. El protocolo de servidor privado y las tareas en segundo plano quedan fuera de este seguimiento.

## Qué se oye

Un saludo breve espera la respuesta directa. Si el saludo incluye una consulta que tarda más de 3,2 segundos, NEO puede empezar por devolverte el saludo. En una operación larga puede decir qué está comprobando. La apertura y el resultado comparten una reproducción continua por dispositivo. Si el canal ya reproduce la respuesta en el altavoz, la herramienta de anuncio queda deshabilitada para ese turno. Desde Telegram sigue siendo posible pedir un anuncio explícito.

El resumen y la consulta del tiempo comparten una lectura meteorológica por turno. A partir de las 20:00, el resumen puede adelantar la previsión de mañana. Si preguntas por hoy, la previsión conserva la fecha de hoy. Para consultar calendarios externos y rutas está disponible la planificación del día.

## Comprobar el cambio de día

NEO fecha ambos lados del historial al presentarlos al modelo. Al consultar planes usa la zona horaria configurada y calcula la siguiente hora de cada alarma activa. Las marcas de descanso pueden durar toda la noche, pero **el día de la agenda cambia a las 00:00**.

Prueba con una alarma que ya esté programada. Pregunta «¿Qué día y a qué hora tengo la próxima alarma?» antes y después de medianoche. Para una alarma del domingo a las 08:30, el sábado a las 23:50 debería decir «mañana, domingo» y el domingo a las 00:01, «hoy, domingo». La prueba solo necesita consultas.

Una cita y su recordatorio pueden compartir hora. La cita guarda el compromiso y el recordatorio gestiona el aviso. Una alarma programada tampoco certifica que el altavoz vaya a sonar.

El agente retiene el borrador hasta saber si el modelo propone una herramienta. Así evita pronunciar un «hecho» que el servidor podría bloquear. Esto puede aumentar el tiempo hasta la primera respuesta. Las aperturas breves pueden seguir adelantándose. Las respuestas de hasta 1100 caracteres se sintetizan juntas. Los textos largos se dividen por frases. Comprueba si «Por mi parte, no hay nada urgente en curso, señor» suena unido.

Para preguntas ordinarias se piden dos frases breves. Las fechas, los riesgos y las peticiones de permiso deben escucharse completos. Los detalles opcionales que siguen al encabezado `### Detalles técnicos` quedan en la pantalla. Las [confirmaciones](AUTORIZACIONES.md) las gestiona el servidor.

## Micrófono y latencia

El panel conserva Web Speech API y muestra el texto provisional por separado. Espera al final del dictado y solo envía resultados definitivos. Si hay un borrador, un adjunto o una petición en curso, requiere revisión. Pulsar el micrófono corta la reproducción del navegador y descarta audio pendiente del turno anterior. Una orden ya enviada sigue su curso. Cast tiene su propio reproductor.

Con «Voz en navegador» y micrófono, compara diez veces la misma pregunta. El panel mide desde el evento [speechend](https://developer.mozilla.org/en-US/docs/Web/API/SpeechRecognition/speechend_event) hasta el primer [playing](https://developer.mozilla.org/en-US/docs/Web/API/HTMLMediaElement/playing_event) y hasta recibir texto de respuesta. Si falta el primer evento usa el final del dictado y lo indica. Cuando el clip comienza con un saludo lo etiqueta aparte. El tiempo del texto no mide cuándo empieza a oírse la respuesta dentro del clip. Estas cifras se muestran en ese navegador y no miden el altavoz físico.

El navegador puede utilizar un servicio externo de dictado. Para procesar sonido dentro de casa existe un [canal familiar de prueba](VOZ_FAMILIAR.md). El panel y Assist siguen enviando texto y no identifican a la persona.

## Síntesis opcional

La configuración existente conserva Edge y la selección de modelos de Claude. Para probar [Azure Speech](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/rest-text-to-speech) establece `NEO_TTS_PROVIDER=azure`, `NEO_AZURE_SPEECH_REGION` y `NEO_AZURE_SPEECH_KEY` en el servidor. La [lista de voces](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/language-support?tabs=tts) incluye `es-ES-AlvaroNeural`. Las claves se guardan fuera del repositorio. El proveedor recibe el texto y puede facturar por su uso. Si Azure falla no se envía el texto a otro proveedor a escondidas.

`NEO_TTS_PREWARM=true` prepara cuatro frases que NEO usa al consultar el tiempo, el resumen, las luces o la web. El arranque normal lo omite. Al activarlo se usa el proveedor de síntesis sin reproducir audio. La caché está en memoria y se vacía en cada reinicio.

## Ajustes opcionales

Se pueden cambiar en `.env` y recrear el servicio `neo-core`. El valor `false` en la primera variable desactiva los consejos de descanso.

```dotenv
NEO_REST_SUGGESTIONS=true
NEO_REST_AFTER=23:30
NEO_BREAK_AFTER_MINUTES=90
```

El intervalo de pausa admite de 30 a 480 minutos. Las horas de silencio de la casa se configuran por separado.
