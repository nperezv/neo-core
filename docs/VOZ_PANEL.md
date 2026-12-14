# NEO Mark II · autorizaciones con el micrófono del panel

En una conversación normal, el botón de micrófono dicta texto. Cuando hay una autorización de propietario pendiente, el mismo botón cambia de función. El panel muestra la operación y una frase con cuatro palabras aleatorias. Después de pulsar, la captura se limita a esa lectura. NEO comprueba la frase con Vosk en español y la identidad con WeSpeaker en el servidor doméstico. La huella y la voz de Android siguen disponibles en paralelo. Se admite una sola decisión por solicitud.

Un «sí, adelante» escrito o dictado carece de prueba vocal y deja pendiente la operación. La frase de verificación no se envía al chat. El panel consulta el recibo para mostrar qué canal resolvió la operación.

## Primera configuración del PC

1. Actualice el servidor desde su consola privada.

```sh
cd /opt/neo-core &&
git pull --ff-only &&
sh deploy/activar-voz.sh
```

El programa construye la imagen de NEO con las dependencias opcionales y dos modelos públicos cuyas huellas SHA-256 están fijadas. Si la compilación termina correctamente, añade `NEO_OWNER_AUDIO=1` a `.env` cuando faltaba, actualiza solamente el contenedor `neo-core`, espera su comprobación de salud y genera un código de alta de diez minutos. Requiere que sus servicios auxiliares ya estén en marcha. El reinicio descarta las peticiones pendientes. El móvil sigue vinculado.

2. Abra el panel en un origen seguro, por ejemplo HTTPS de confianza o el lanzador de bucle local descrito abajo. Si no ve **Vincular mi voz**, cierre cualquier autorización anterior y compruebe que esté usando la versión actual del panel. Desde la aplicación de Android compruebe que NEO sigue conectado.
3. Pulse **Vincular mi voz** e introduzca el código en el campo privado. Mantenga la misma pestaña abierta y use el mismo navegador y perfil. Lea tres frases y una cuarta de comprobación. Espere a ver **Escuchando** antes de cada lectura. Si caduca el código, repita únicamente `docker compose exec -T neo-core python -m neo_core.voice.owner_audio` desde la consola del servidor.
4. Si va a usar las notificaciones, actualice el APK de Android a 2.0.1 conservando los datos. Abra la app y pulse **Activar avisos** si aparece. El estado debe indicar **Avisos activos**. [Guía del móvil](VOZ_MOVIL.md).

## Lanzador local para Windows

El lanzador personal incluye `NEO.pyw`, `server.txt`, `index.html` y `owner-mic.js` en la misma carpeta. Se inicia con doble clic en `NEO.pyw` o con Python 3.12 o posterior. Minimice la ventana mientras usa el panel y ciérrela para detenerlo. Solo escucha en `127.0.0.1:18437` y no necesita abrir puertos en Windows. Para preparar otra copia, guarde `desktop/neo_panel.pyw` junto a los dos archivos de `src/neo_core/ui` y escriba en `server.txt` la dirección privada de NEO con su puerto.

El panel local sirve su propia copia de la interfaz. Actualice los dos archivos de interfaz cuando cambien en Git. La conexión con el servidor usa la dirección de `server.txt`. El cifrado específico del canal de voz protege las lecturas, pero el resto de peticiones HTTP del panel requiere una red doméstica de confianza o HTTPS. No exponga el servicio a Internet.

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
