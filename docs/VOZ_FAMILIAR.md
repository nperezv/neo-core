# NEO Mark II · Satélite familiar experimental

Esta vía de entrada opcional recibe audio de un dispositivo de confianza. El panel personal y Home Assistant Assist conservan su funcionamiento y sus modelos habituales. Al actualizar, el satélite queda desactivado. No se enciende ningún micrófono.

| Situación | Respuesta posible |
|---|---|
| Invitado, menor sin perfil, voz breve, desconocida o ambigua | Puede pedir la hora. |
| Adulto participante con muestras locales | Puede recibir un tratamiento personalizado y pedir luces de zonas permitidas tanto en su perfil como en el dispositivo. |
| Cualquier voz que diga «soy el propietario», «sí», «borra Atlas» o pida la agenda | El satélite no tiene acceso al agente personal, sus datos ni las aprobaciones. |

Las voces pueden confundirse y una grabación puede reproducirse. El satélite no detecta suplantaciones ni acredita presencia. El criterio de diseño es reservar el canal familiar a acciones domésticas de poco riesgo, con una lista vacía al instalar. Las [aprobaciones de operaciones sensibles](AUTORIZACIONES.md) se tramitan por separado. Como referencia, [NIST SP 800-63B](https://pages.nist.gov/800-63-4/sp800-63b.html#biometrics) descarta las comparaciones de voz para la autenticación cubierta por su norma.

## Prueba de dictado sin perfiles

1. En un entorno de pruebas instala `pip install '.[family]'` o reconstruye la imagen con `docker compose build --build-arg NEO_FAMILY_VOICE=1 neo-core`. Para mantenerlo entre reconstrucciones, configura ese argumento en tu archivo local de Compose.
2. Descarga y extrae el [modelo local español de Vosk](https://alphacephei.com/vosk/models) `vosk-model-small-es-0.42`. Monta su carpeta en modo de solo lectura y define `NEO_FAMILY_STT_MODEL` con la ruta interna. No se descargan modelos durante una conversación.
3. Usa una credencial propia y aleatoria de al menos 32 caracteres en `NEO_FAMILY_DEVICE_TOKEN`. Limita la conexión del dispositivo a esta ruta mediante un proxy con TLS y filtrado de red. Mantén fuera de su alcance el puerto directo de NEO, el panel personal y las demás rutas de la API. El token familiar solo protege este WebSocket.
4. Un cliente de pulsar para hablar abre `wss://<servidor>/v1/voice/family` con `Authorization: Bearer <credencial_del_dispositivo>`. Envía audio mono PCM de 16 bits con signo, little-endian a 16 kHz, sin cabecera WAV. Usa bloques de 100 ms (3200 bytes) y, al soltar, un mensaje de texto `end`. El servidor admite un turno simultáneo, hasta 12 segundos de audio y 25 segundos de espera.
5. El cliente recibe eventos JSON `partial` y `pause` con `text` y un único `final` con `reply`. Solo el final puede ejecutar una orden. El cliente se encarga de reproducir la respuesta. Cerrar la conexión antes de `end` descarta el dictado. Prueba «Dime la hora por favor».

El modelo pequeño usa un vocabulario acotado y la detección de pausas de Vosk. «Neo» puede ocupar un tramo separado. Dos órdenes en tramos diferentes se descartan. Falta integrar un cliente físico, la activación continua por palabra y la interrupción automática con cancelación de eco. Esta ruta no se conecta automáticamente al Voice PE.

## Perfiles opcionales de adultos

Para comparar voces se necesita también el modelo `vosk-model-spk-0.4`. El [ejemplo del proyecto Vosk](https://github.com/alphacep/vosk-api/blob/master/python/example/test_speaker.py) explica la comparación por coseno y la limitación de las frases cortas. NEO exige al menos 400 tramas de voz y tres muestras de referencia. Por eso una orden breve puede quedar en modo invitado. La similitud y la diferencia frente al segundo perfil se deben calibrar en cada casa.

El alta se realiza fuera de la conversación, con la participación voluntaria de cada adulto. Prepara tres o más frases distintas y claras por persona, en WAV mono PCM de 16 bits a 16 kHz, de 4 a 12 segundos. Usa una carpeta privada fuera del repositorio y del espacio de trabajo del agente. Este manifiesto muestra valores de ejemplo para pruebas, sin permisos de luces.

```json
{
  "min_similarity": 0.80,
  "min_margin": 0.12,
  "members": [
    {
      "adult_opt_in": true,
      "greeting": "Alex",
      "lights": [],
      "clips": ["uno.wav", "dos.wav", "tres.wav"]
    }
  ]
}
```

```sh
python -m neo_core.voice.enroll --stt /modelos/es --speaker /modelos/spk \
  --manifest /privado/manifest.json --output /privado/perfiles
```

El asistente de alta lee archivos existentes. Genera `household.json` con los vectores, los tratamientos y los permisos. No sobrescribe el archivo. Protege también los originales, el manifiesto y las copias de seguridad. Monta únicamente los modelos y la carpeta de perfiles en el servidor en modo de solo lectura. Define `NEO_FAMILY_SPEAKER_MODEL` y `NEO_FAMILY_PROFILES` con las rutas internas de las carpetas correspondientes. El servicio relee los perfiles al final de cada turno y no guarda los audios entrantes ni los incorpora al historial de Claude.

Para retirar un permiso, elimina la zona o el perfil del archivo y sustitúyelo de forma atómica. Para desactivar la comparación, elimina la configuración de perfiles y recrea el contenedor. Suprime las muestras y vectores que dejen de ser necesarios.

## Validación antes de usar luces

- Prueba otras frases, otras personas y sonidos de fondo. Verifica qué ocurre con dos voces, una grabación y «no enciendas las luces». Una prueba con muestras sintéticas no valida una familia real.
- Las zonas implementadas son `kitchen`, `living_room` y `entrance`. Revisa las entidades físicas de cada zona. Si decides habilitar una zona de prueba, inclúyela en `lights` y en `NEO_FAMILY_LIGHT_TARGETS`, por ejemplo `["living_room"]`. El satélite exige una orden completa y una confianza mínima por palabra. La confirmación describe el estado comunicado por Home Assistant.
- Los perfiles infantiles individuales, la detección de edad, la identificación en el panel y la autorización por voz de operaciones administrativas quedan fuera de esta prueba. No registres voces de menores con este asistente de alta.
