# NEO Mark II · Aprobaciones de acciones

En el [HUD por HTTPS](VOZ_PANEL.md), NEO guarda el perfil de voz por separado del navegador. La respuesta conversacional está limitada a una prueba simple de Python en el entorno aislado. La verificación de otras peticiones protegidas mantiene la frase variable o la autorización desde Android. La aplicación móvil puede resolver la petición mientras se comprueba la voz. La primera decisión válida cierra la solicitud.

Si has vinculado [NEO Voz para Windows](VOZ_PERSONAL.md), las acciones que requieren confirmación se revisan en ese PC. El cliente compara tu voz y una frase aleatoria antes de enviar la decisión. Telegram deja de recibir peticiones de aprobación. Las órdenes directas mantienen su política habitual. Si cierras la ventana, las autorizaciones pendientes caducan. No se cambia automáticamente a otro canal.

El panel recibe el estado y el resultado en el navegador que hizo la petición. El comprobante se conserva cinco minutos en memoria. Si la prueba del sandbox produce un número, incluye el resultado y el código de salida. El texto arbitrario se omite para reducir la exposición de datos. Una consulta sobre la aprobación pendiente no crea otra petición.

## Comportamiento sin dispositivos de autorización vinculados

Una orden hablada inicia la petición. El servidor decide si hace falta una confirmación. Claude puede proponer una acción y sus parámetros. El servidor retira el campo `confirmed` del esquema del modelo, descarta cualquier valor que llegue en la llamada y evalúa cada herramienta ofrecida. Si una tanda contiene operaciones protegidas se detiene antes de ejecutarla. Las herramientas nuevas requieren al propietario hasta que se clasifiquen.

| Petición de ejemplo | Qué sucede |
|---|---|
| «¿Qué tengo hoy?» o «Enciende la cocina» en el panel personal | Consulta o control directo. |
| «Quita el recordatorio de la reunión» | NEO lee la entrada, presenta el título y la hora y pide una respuesta en esa conversación. |
| «Sí, solo el aviso» | Si hay un único aviso propuesto, vuelve a comprobarlo, lo cancela y consulta el resultado. Solo menciona que la cita se conserva cuando encuentra una cita pendiente con el mismo título y hora. |
| «Borra el proyecto de prueba», «Reinicia el laboratorio» o una escritura en AWX | Se necesita el botón privado del propietario en Telegram. Decir «sí» por voz no sustituye al botón. |
| Tarea en segundo plano que intenta una operación protegida | Se detiene y pide que se solicite el cambio directamente. |

El detalle de qué operaciones se permiten directamente figura en [protection](../src/neo_core/core/approvals.py). Entre ellas están leer documentos, crear archivos nuevos sin sobrescribir, guardar recuerdos, abrir proyectos y crear recordatorios simples. Cambiar una rutina existente o programar una repetición requiere confirmación. Los permisos propios de cada integración siguen vigentes.

## Qué conecta cada conversación

- El panel vincula la confirmación al canal, la sesión y una cookie firmada. Una persona que use el mismo navegador puede confirmar un cambio de agenda pendiente. No prueba quién habla.
- Assist con `NEO_ASSIST_API_TOKEN` tiene continuidad por sesión. El satélite debe enviar un identificador de conversación estable y separado en `user`. Si lo omite comparte la sesión de Assist. Sin token la autorización de cambios protegidos pasa al propietario. No expongas el panel personal ni Assist a dispositivos familiares sin control de acceso.
- Telegram utiliza el chat privado y el identificador de quien pulsa. La lista `NEO_TELEGRAM_ALLOWED_USER_IDS` controla el acceso habitual al bot. Si tiene un único ID positivo, ese usuario recibe las aprobaciones. Con varios hay que definir `NEO_APPROVAL_TELEGRAM_USER_ID` con uno de ellos. El resto de usuarios permitidos sigue teniendo las funciones habituales del bot, así que no lo uses como acceso infantil.
- El [canal familiar experimental](VOZ_FAMILIAR.md) está aislado de estas sesiones. Un perfil acústico jamás aprueba un cambio en el sistema personal.

## Caducidad y comprobación

Las propuestas guardan la operación y sus argumentos en memoria durante `NEO_APPROVAL_TTL_SECONDS` (120 segundos de forma predeterminada, entre 30 y 600). Se consumen una sola vez. Reiniciar invalida las propuestas. Esta versión presupone un proceso de NEO, como el Dockerfile actual.

Un «no» retira las propuestas de ese origen. Cambiar de tema descarta las confirmaciones de conversación. Los botones privados siguen válidos hasta que se usan, se rechazan, se retiran o caducan. Si hay varias opciones se puede decir «confirmo la segunda». Cada cambio requiere su propia decisión.

El servidor comprueba el proyecto activo, vuelve a resolver el destino y compara las entradas de agenda y las rutinas existentes. En PostgreSQL el cierre de una cita se contrasta con la fila bloqueada. Para servicios externos la aprobación vincula la petición concreta, sin garantizar que un recurso remoto no cambie entre la consulta y la ejecución. Comprueba el resultado del servicio antes de repetir una operación que haya fallado.

Los botones transmiten a Telegram una descripción que puede incluir argumentos técnicos, nombres, rutas y comandos. NEO bloquea descripciones excesivas y algunos indicios de secretos. No introduzcas credenciales en las peticiones. El protocolo `private_server` impide generar aprobaciones externas. Sin propietario disponible las operaciones que lo requieren quedan bloqueadas.

## Prueba sin tocar recursos reales

1. Crea una cita y un aviso de prueba con el mismo título y fecha futura en una sesión personal. Pide cancelar solo el aviso. Responde «no» y comprueba que siguen los dos.
2. Vuelve a pedirlo. Di «sí, solo el aviso». Comprueba que queda la cita.
3. En una instancia de pruebas con un proyecto desechable, solicita su borrado y pulsa **Rechazar**. Comprueba que el proyecto se conserva.
4. Si necesitas repetir las pruebas sin servicios externos, ejecuta `python -m pytest tests/test_approvals.py` con las dependencias de desarrollo.

Este control cubre las herramientas que solicita el modelo. El panel, las rutas HTTP administrativas y la red doméstica siguen necesitando control de acceso propio. Una sesión compartida, una cuenta tomada o una acción permitida por error siguen suponiendo riesgos. Véanse las recomendaciones de [OWASP sobre autorización de transacciones](https://cheatsheetseries.owasp.org/cheatsheets/Transaction_Authorization_Cheat_Sheet.html) y la documentación de [botones de Telegram](https://core.telegram.org/bots/api#callbackquery).
