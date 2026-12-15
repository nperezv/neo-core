# NEO Mark II · autorizaciones con el micrófono del panel

En una conversación normal, el botón de micrófono dicta texto. Cuando hay una autorización de propietario pendiente, el mismo botón cambia de función. El panel muestra la operación y una frase con cuatro palabras aleatorias. Después de pulsar, la captura se limita a esa lectura. NEO comprueba la frase con Vosk en español y la identidad con WeSpeaker en el servidor doméstico. La huella y la voz de Android siguen disponibles en paralelo. Se admite una sola decisión por solicitud.

Un «sí, adelante» escrito o dictado carece de prueba vocal y deja pendiente la operación. La frase de verificación no se envía al chat. El panel consulta el recibo para mostrar qué canal resolvió la operación.

## Activar la voz en el HUD del servidor

Use el mismo HUD de NEO desde el navegador. No hace falta ejecutar ningún programa de NEO en Windows. El servidor mantiene una sola aplicación, una cola de autorizaciones y una sola instancia de Telegram y del programador. El acceso HTTPS del HUD escucha en el puerto 8443 de la dirección privada indicada. El puerto 8080 se conserva para los clientes existentes, incluidos Android y Cast.

Desde la consola privada del servidor, sustituya `IP_PRIVADA_DEL_SERVIDOR` por la IPv4 privada estable que ya usa para acceder a NEO. Espere a que terminen las tareas activas. Al reiniciar se pierden las solicitudes pendientes.

```sh
cd /opt/neo-core &&
git pull --ff-only &&
sh deploy/activar-hud.sh IP_PRIVADA_DEL_SERVIDOR
```

El asistente de instalación usa la configuración habitual de Docker Compose de este repositorio. Descarga y comprueba los modelos públicos al construir la imagen. Solo actualiza el contenedor `neo-core`, conservando el volumen privado y el emparejamiento de Android. Verifica los dos puertos antes de mostrar la dirección HTTPS, la huella SHA-256 del certificado y el código privado de diez minutos para registrar la voz. El código solo se genera si todavía no hay un perfil del HUD.

### Confiar en este HUD en Windows

El navegador necesita un [contexto seguro para usar el micrófono](https://developer.mozilla.org/en-US/docs/Web/API/MediaDevices/getUserMedia). Si la red ya dispone de un proxy HTTPS de confianza que dirige el HUD completo a NEO, puede seguir usando ese origen y `sh deploy/activar-voz.sh` en lugar de crear una segunda dirección. Elija una sola dirección antes de vincular el navegador.

1. Si activa el HTTPS integrado, copie a PowerShell las tres líneas que muestra la consola privada del servidor, empezando por `$f =`. Descargan solo el certificado público, comprueban su huella contra la procedente de la consola y abren el visor de certificados de Windows. No lo instalan. Si no coincide, deténgase. No copie instrucciones de confianza desde la página HTTP.
2. Solo si reconoce su servidor y decide confiar en el emisor local, en el visor pulse **Instalar certificado → Usuario actual → Colocar todos los certificados en el siguiente almacén → Entidades de certificación raíz de confianza**. Verifique que el nombre corresponde a NEO y a la IP del servidor. Este cambio afecta a la confianza de ese usuario de Windows. [Información de Chromium sobre confianza local](https://chromium.googlesource.com/chromium/src/+/main/net/data/ssl/chrome_root_store/faq.md).
3. Abra la URL HTTPS mostrada en la consola. Si aparece una advertencia, no la omita. Revise la IP, la fecha y el certificado. Guarde la página HTTPS como favorita. El acceso HTTP ofrece el enlace **Voz · Abrir HTTPS**. Las solicitudes iniciadas en una pestaña HTTP no se trasladan a la sesión HTTPS.
4. Pulse **Vincular mi voz** e introduzca el código privado en su campo. No lo pegue en el chat. Pulse **Leer la frase** y espere a que aparezca **Escuchando**. Lea cada frase completa en unos cinco a siete segundos. Mantenga la distancia al micrófono. Las tres primeras lecturas forman el perfil y la cuarta lo comprueba.
5. Conserve el navegador y el perfil utilizados. Si ya había registrado su voz desde otro origen, debe revocar el vínculo anterior antes de registrar otro. Para avisos en Android consulte la [guía del móvil](VOZ_MOVIL.md).

### Si se interrumpe el registro

- Si NEO identifica una muestra inicial que difiere claramente de las otras, pedirá repetir solo esa muestra. Comprobará la repetición con las dos que conservó antes de pedir otra frase final. La lectura rechazada nunca se incorpora al perfil.
- Si las tres muestras son coherentes y falla la comprobación, puede repetir solo la cuarta frase. Si las tres primeras son incompatibles y NEO no puede aislar una sola, pulse **Reiniciar las cuatro lecturas**. El plazo original de diez minutos sigue corriendo.
- Si pierde la conexión, deje abierta esa pestaña. NEO intenta recuperar el paso pendiente. Si aparece **Recuperar registro**, púlselo al volver la red. Esta consulta mantiene el micrófono cerrado y no reenvía grabaciones. Si el servidor ya guardó el perfil, el HUD comprueba el vínculo con la clave del navegador.
- Reiniciar el servidor, cerrar la pestaña o cambiar de sesión puede interrumpir un registro incompleto. Si el código caducó, pulse **Cancelar** y genere otro desde la consola del servidor con `docker compose exec -T neo-core python -m neo_core.voice.owner_audio --if-needed`. El comando conserva los perfiles ya registrados.
- Tras completar el registro, pulse **Mi voz** para comprobar el vínculo de ese navegador. La prueba de una autorización real se hace por separado.

### Cómo se compara la voz

Las altas nuevas del HUD guardan el identificador `centroid-v2` en el perfil cifrado. NEO comprueba la frase completa y compara la voz de la cuarta lectura con el centro de las tres muestras normalizadas. La misma regla se aplica al autorizar desde el HUD. La cuarta lectura nunca pasa a formar parte del perfil. Las autorizaciones tampoco lo modifican.

- Entre las tres referencias, cada par necesita una similitud coseno de al menos 0,60. La media de cada referencia frente a las otras dos debe alcanzar 0,70.
- La lectura nueva debe alcanzar 0,80 frente al centro, 0,70 frente a dos muestras como mínimo y 0,60 frente a cada una. Estos valores son umbrales experimentales, no probabilidades.
- Los perfiles sin identificador conservan la regla original de mínimo 0,75 y media 0,85. Un identificador desconocido bloquea la autorización. Android conserva su propio perfil y el adaptador de Assist mantiene su criterio anterior.

Se evaluó solo la comparación de voz con el modelo WeSpeaker del servidor, sin transcribir las frases de los corpus. Se usaron las tres primeras grabaciones de cada grupo como referencias y el resto como consultas, con 0,35 s de silencio previo y 1,25 s posterior. Los recuentos se refieren a comparaciones, sin reintentos ni reparación.

| Prueba local | Misma voz aceptada antes | Misma voz aceptada ahora | Otra voz aceptada antes y ahora |
|---|---:|---:|---:|
| [Mini LibriSpeech, SLR31](https://www.openslr.org/31/), 26 voces, 8 fragmentos de 5 s por voz | 15/130 | 108/130 | 0/3250 |
| [Español de Argentina, SLR61](https://www.openslr.org/61/), 23 grupos de voz, 6 grabaciones por grupo | 8/69 | 54/69 | 0/1518 |

SLR31 se utilizó para explorar los umbrales. El contraste con SLR61 de Google (Guevara-Rukoz y colaboradores, 2020) usó audios de 48 kHz convertidos a 16 kHz como en el HUD. Los dos conjuntos contienen lecturas de textos distintos. Las pruebas no miden el rendimiento con el micrófono del propietario, con las frases exactas del HUD ni frente a imitaciones. No se distribuyen audios ni perfiles de los corpus.

### Mantenimiento

- La clave de firma del emisor se genera en memoria para emitir un único certificado y no se guarda. El volumen `neo_secrets` conserva el certificado público, el del servidor y su clave privada en `hud-https`. No los comparta. El certificado del servidor dura 365 días. Para consultar la fecha de caducidad y repetir la comprobación de la huella use `docker compose exec -T neo-core python -m neo_core.hud_tls --info`.
- Antes de que caduque el certificado, o si cambia la IP, retire la configuración HTTPS generada, conserve una copia privada del directorio `hud-https` fuera de la ruta activa y repita la activación. Compruebe la huella nueva y retire el emisor anterior de la confianza local. Mantenga privados los puertos de NEO. HTTPS protege el transporte y no sustituye al control de acceso de la red.
- El instalador conserva su configuración en `docker-compose.override.yml`. Si tiene una configuración Compose propia, no la sobrescribe. Integre en `neo-core` el argumento de compilación `NEO_OWNER_AUDIO=1`, la variable `NEO_HUD_HTTPS_IP` con su IP privada, el puerto `IP_PRIVADA_DEL_SERVIDOR:8443:8443` y el comando `python -m neo_core.hud_tls`. Antes del primer inicio ejecute `docker compose build neo-core` y `docker compose run --rm --no-deps -T neo-core python -m neo_core.hud_tls --prepare` con esa configuración.
- Para regresar al modo anterior, aparte únicamente el archivo de Compose creado por el instalador y ejecute `docker compose up -d --no-deps neo-core`. El perfil del HUD sigue asociado al origen HTTPS. Android conserva sus claves.

## Pruebas que no modifican la casa

Pida «Neo, ejecuta en el entorno aislado una prueba de Python que imprima 275 multiplicado por 48». Revise los argumentos que aparecen en la tarjeta, pulse el micrófono y lea la frase mostrada. Debe ver 13200 y **Panel PC · voz**. Repita con otra operación y decida mediante la huella. Debe aparecer **Android · biometría**. Si la huella llega durante una lectura, la solicitud desaparece y no vuelve a ejecutarse.

Una lectura errónea debe dejar disponible la huella. Tras tres intentos se bloquea la verificación de audio del servidor para esa petición. Un «no» o «cancelar» escrito desde el panel original retira la solicitud. Una red interrumpida puede ocultar un resultado válido. Consulte el recibo antes de repetir la operación.

**Solicitud recibida por Android** indica que la app comunicó que recibió la petición. El aviso visual o sonoro depende de los canales de Android, del ahorro de batería y de las restricciones de red en reposo. El servicio de avisos nunca enciende el micrófono.

## Privacidad y revocación

La clave del navegador se guarda como CryptoKey no exportable en IndexedDB, vinculada al origen y al perfil del navegador. La invitación inicial y los intercambios posteriores usan AES-256-GCM. La voz de autorización se captura en mono, se convierte a PCM16 a 16 kHz y se transmite cifrada al propio NEO. El verificador no guarda la grabación. El perfil numérico del panel se cifra con una clave local en el volumen privado. Un administrador del servidor con acceso al volumen puede leerlo. El perfil de la app Android no se copia al servidor. El dictado de consultas normales conserva el reconocimiento del navegador.

La comparación vocal es experimental. No incluye detección especializada de imitaciones sintéticas. Para operaciones críticas use biometría fuerte y mantenga desactivados los perfiles de voz si requiere que sea la única vía. Para retirar el perfil del navegador y la clave del adaptador de Assist, ejecute `docker compose exec -T neo-core python -m neo_core.voice.owner_audio --revoke`. Este comando no elimina el vínculo de Android ni el antiguo cliente de Windows. Borrar IndexedDB o cambiar de navegador requiere una nueva vinculación.

## Preparación de Home Assistant Voice Preview Edition

La [canalización Assist](https://developers.home-assistant.io/docs/voice/pipelines/) entrega audio antes de la transcripción. La conversación OpenAI compatible que recibe NEO solo recibe texto. El nuevo adaptador `neo_core.voice.assist_bridge.AssistAudioBridge` está diseñado para integrarse en esa etapa de audio. Hace falta instalar y configurar la integración en Home Assistant cuando esté el dispositivo. Esta versión no instala un componente de HA ni modifica el firmware.

- Mantenga un token privado `NEO_ASSIST_API_TOKEN` y un identificador de usuario estable para el satélite. El adaptador necesita además su propia clave, generada en consola con `docker compose exec -T neo-core python -m neo_core.voice.owner_audio --assist`. Guárdela solo en el componente de confianza, fuera del modelo y de los registros.
- Un cliente `httpx.AsyncClient` con `base_url` de NEO y una conexión protegida proporciona el transporte. El adaptador recibe el cliente, el token, la clave y el mismo `user` usado en `/v1/chat/completions`. Llame a `await adapter.inspect()`. Si hay una propuesta, presente la operación y las cuatro palabras. No reproduzca la frase completa para evitar que el altavoz conteste por el usuario.
- Capture solo el siguiente turno explícito. Llame a `await adapter.verify(proposal, chunks, rate=16000, width=2, channels=1)` con fragmentos asíncronos de PCM16LE mono. El adaptador usa `/v1/approvals/assist-audio`. No reenvíe ese turno al modelo. El identificador de sesión y el resumen de la operación deben coincidir. El satélite no puede aprobar una petición del PC.
- Para desvincular solo el adaptador use `docker compose exec -T neo-core python -m neo_core.voice.owner_audio --assist --revoke`. El micrófono de campo lejano requiere pruebas reales de distancia, eco, ruido y rechazo de otras voces antes de habilitarlo en casa.
