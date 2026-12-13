# NEO Mark II · Autorización en el PC del propietario

NEO Voz es una aplicación de Windows para autorizar cambios desde el equipo habitual. El agente recibe la petición desde el panel. La aplicación muestra el canal, el proyecto, la operación exacta y una frase de cuatro palabras aleatorias. Revisa todo, pulsa **Grabar autorización** y lee la frase completa. Puedes rechazar la petición sin abrir el micrófono.

Solo se aplica a las [acciones protegidas](AUTORIZACIONES.md). Consultas, controles directos de luces y otras funciones de uso cotidiano conservan sus permisos. Al vincular el PC, incluso la confirmación de una cancelación de agenda pasa por él. No basta con escribir «soy el propietario». El canal familiar limitado es independiente.

## Primera configuración

1. Abre `neo_voice_pc.pyw` en el PC personal. Si ya tienes la carpeta preparada, pasa al siguiente paso.
2. Pulsa **Grabar mi voz** y espera a que se indique que está grabando. Lee la frase una vez, con naturalidad, durante al menos cuatro segundos. El micrófono se cierra a los diez segundos. Repite con las tres muestras y la cuarta prueba. Si alguna lectura falla, el asistente ofrece una nueva frase. No se conserva el audio.
3. Cuando veas **Vincule este PC**, ejecuta el siguiente bloque en la consola del servidor con el repositorio actualizado.

```sh
cd /opt/neo-core &&
git pull --ff-only &&
docker compose up -d --build neo-core &&
docker compose exec -T neo-core python -m neo_core.voice.pair
```

4. Copia únicamente la línea de 44 caracteres que genera el último comando. Pégala en el campo de la aplicación de Windows y pulsa **Vincular equipo**. Es privada y de un solo uso, con diez minutos de validez. No la envíes por chat ni la guardes en el repositorio. Generar otra invalida la anterior.
5. Recarga el panel con **Ctrl + F5**. El campo `integrations.owner_voice_paired` de `/v1/status` debe indicar `true`. El servidor reconoce el vínculo de inmediato. Deja NEO Voz abierto cuando necesites autorizar cambios.

## Validación

- Pide «Neo, ejecuta en el sandbox una prueba de Python que imprima dos más dos». Comprueba que se muestra una sola propuesta en el PC. Revisa el comando antes de autorizar.
- Di «ya» en el panel. El cambio debe seguir pendiente sin generar otra petición. Rechaza la propuesta en NEO Voz y observa el comprobante en el panel.
- Repite la petición. Pulsa **Grabar autorización** y lee la frase que aparece. Espera un código de salida 0 y el resultado 4 en el PC y en el panel. La confirmación verbal se recoge exclusivamente en NEO Voz.
- Si no se reconoce la voz o la frase, la aplicación no envía la aprobación. Tras tres intentos fallidos en esa instancia del cliente se rechaza la petición. El servidor también caduca los permisos pendientes. No pruebes la identificación con borrados, reinicios ni equipos reales de terceros.

## Funcionamiento y límites de confianza

La comparación ocurre en el PC. El cliente usa [Vosk](https://alphacephei.com/vosk/models) y verifica la frase completa, la confianza de todas las palabras, la duración de la voz y la similitud con tres muestras. Los umbrales son experimentales. Falta medir errores con distintos micrófonos, ruido y personas. Una grabación preparada o una imitación sintética podrían engañar al reconocimiento. El sistema no tiene prueba de presencia física. Como referencia, [NIST SP 800-63B](https://pages.nist.gov/800-63-4/sp800-63b.html#biometrics) descarta el uso de voz para la autenticación cubierta por su norma.

La aplicación protege los vectores y la clave del PC mediante [DPAPI de Windows](https://learn.microsoft.com/en-us/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata) en `private/owner.dat`. Utiliza una cuenta de Windows exclusiva, bloquea la sesión cuando te ausentes y protege esa carpeta. El servidor confía en la decisión del dispositivo vinculado. Alguien con acceso a la clave o capacidad de modificar el cliente podría autorizar sin hablar. Esta herramienta experimental no es un sistema de alta garantía.

El equipo y NEO intercambian mensajes con [Fernet](https://cryptography.io/en/latest/fernet/), un identificador de solicitud aleatorio y un permiso de un solo uso. Solo la consola local del servidor puede iniciar la vinculación. Los perfiles y el audio de autorización no se mandan al servidor, a Telegram ni al proveedor del modelo. El dictado ordinario del panel conserva su propio funcionamiento. Mantén la red restringida y utiliza HTTPS para proteger también el panel y el resto de rutas.

El servidor usa el volumen de secretos ya existente fuera del espacio del agente. Si no usas el Compose del proyecto, configura un directorio persistente mediante `NEO_OWNER_VOICE_DIR`, exclusivo del servicio. No lo compartas con el sandbox. Si el cliente se desconecta durante una operación, comprueba el panel antes de repetirla. Con un PC vinculado no hay aprobación alternativa por Telegram.

## Revocar y recuperar

En la consola del servidor, ejecuta `docker compose exec -T neo-core python -m neo_core.voice.pair --revoke` para invalidar el vínculo y cualquier invitación. Las nuevas solicitudes volverán a la política previa, que incluye Telegram. Para registrar otra voz, cierra la aplicación y retira el archivo `private/owner.dat` del equipo después de revocar. La recuperación de una clave perdida requiere acceso administrativo al servidor.

## Preparar el cliente desde el código

En Windows con Python de 64 bits y Tkinter, copia los dos archivos de `desktop` a una carpeta personal. Desde esa carpeta ejecuta `python -m pip install --target packages cryptography requests sounddevice vosk==0.3.45`. Descarga y descomprime `vosk-model-small-es-0.42` y `vosk-model-spk-0.4` desde el catálogo oficial enlazado arriba, bajo `models`. Crea `server.txt` con la URL base de NEO, sin claves, y abre `pythonw -I -B neo_voice_pc.pyw`. No copies perfiles ni claves entre equipos.
