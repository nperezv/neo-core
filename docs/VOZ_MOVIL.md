# NEO Mark II · autorizaciones desde Android

NEO hace una sola pregunta. El móvil muestra la operación, su proyecto y su origen. Puede firmarla con la biometría fuerte del dispositivo o, después de registrar su perfil, con la voz. La primera decisión válida cierra la solicitud para todos los dispositivos vinculados. Si otra aprobación llegó antes, compruebe el resultado en el panel original.

Esta versión piloto es un dispositivo de autorización. Para iniciar una conversación siga usando el panel u otro canal de NEO. No necesita tener encendido el PC para aprobar con el móvil. El micrófono se abre al pulsar el botón de voz. No hay escucha ambiental, llamadas ni envío de mensajes desde la app.

## Preparar el servidor

En la consola de su servidor, desde la rama principal, ejecute lo siguiente.

```bash
cd /opt/neo-core &&
git pull --ff-only &&
docker compose up -d --build neo-core &&
docker compose exec -T neo-core python -m neo_core.voice.mobile
```

El último comando muestra un código privado aleatorio de un solo uso, válido durante diez minutos. Introdúzcalo solo en la app. Quien tenga el código durante el alta puede vincular su propio dispositivo. Si caduca, repita únicamente el último comando. El vínculo se guarda en el volumen privado `neo_secrets`, fuera de la carpeta de proyectos. Ejecute un único proceso de NEO, ya que las solicitudes se mantienen en memoria y se pierden al reiniciar.

## Vincular y probar

1. Instale el APK personal en Android 11 o posterior con una biometría fuerte configurada. Compruebe que solo el propietario tiene biometrías registradas. Android puede ofrecer huella u otro método fuerte compatible. El cliente no admite un PIN alternativo.
2. En la misma red, indique la dirección del servidor con puerto, por ejemplo `http://servidor-de-casa:8080`. Introduzca el código y pulse **Vincular con biometría**. Ya puede aprobar desde el móvil sin Telegram.
3. Pulse **Registrar mi voz** y autentíquese. Conceda acceso al micrófono y pulse para leer. Espere al indicador de escucha y lea la frase completa en español, durante cuatro a diez segundos. Se usan tres muestras y una cuarta de comprobación. El perfil de Android se queda en el teléfono. [El panel web tiene su propio registro](VOZ_PANEL.md).
4. Si desea recibir avisos en segundo plano, pulse **Activar avisos** y permita las notificaciones. Desde la versión 2.0.1, conceder ese permiso desde la app inicia el servicio visible. Mantiene una petición abierta hasta un cambio o 23 segundos y vuelve a conectar. El servicio no utiliza el micrófono. Android puede interrumpir la red en reposo o detener la aplicación. Tras reiniciar, vuelva a abrir NEO. Compruebe que aparece **Avisos activos** y que el canal **Autorizaciones** está habilitado. La confirmación de recepción del panel no garantiza que el sistema haya mostrado el aviso.
5. Con el PC apagado, abra el panel de NEO desde el navegador del móvil. Pida «Neo, ejecuta en el entorno aislado un comando de Python que imprima dos más dos». Revise el comando en la app, autorice con la huella y compruebe que aparece 4. Repita con tres más cuatro y lea el desafío de voz. El resultado debe ser 7. Otro «sí» en el chat no autoriza la operación.
6. Vuelva a pedir una prueba. Lea una frase equivocada. Debe permanecer pendiente y la huella debe seguir disponible. Al tercer intento fallido se bloquea la voz para esa solicitud. Rechace la operación y compruebe que queda cerrada. La caducidad predeterminada es de dos minutos.

## Fuera de casa

El APK admite una segunda dirección para el mismo servidor desde **Cambiar dirección del servidor**. La nueva ruta se guarda solo si NEO responde a una consulta autenticada. Puede usar un nombre de red privada que funcione tanto en casa como fuera.

Si aún no hay acceso remoto, configure primero una VPN privada entre Android y el servidor, por ejemplo siguiendo la [guía de instalación de Tailscale](https://tailscale.com/kb/1017/install). Limite el acceso al propietario y al servicio necesario. Compruebe la ruta con los datos móviles y el wifi apagado. No abra el puerto de NEO a Internet. El cifrado del cliente protege este intercambio de autorizaciones, no el resto del panel HTTP.

## Qué se verifica

- El móvil genera dos pares de claves P-256 en Android Keystore. La clave biométrica exige una [autenticación fuerte por operación](https://developer.android.com/identity/sign-in/biometric-auth). La clave de voz exige el dispositivo desbloqueado y la aplicación decide si la voz coincide. El servidor comprueba la firma y confía en la aplicación vinculada. No hay atestación remota del sistema ni comprobación de la huella en Python.
- En el móvil, [Vosk](https://alphacephei.com/vosk/models) comprueba la frase con cuatro palabras aleatorias y [WeSpeaker](https://github.com/wenet-e2e/wespeaker), mediante [sherpa-onnx](https://k2-fsa.github.io/sherpa/onnx/speaker-identification/apk.html), compara la voz. Se conserva localmente un perfil cifrado de tres vectores de 256 componentes. Las grabaciones y vectores no se envían a NEO. Cada comparación debe alcanzar 0,75 y la media 0,85 de similitud coseno. Estos números son umbrales experimentales, no porcentajes de certeza.
- El piloto no incluye detección especializada de voces sintéticas. Puede aceptar imitaciones o rechazar al propietario. No use la voz para acciones cuya ejecución accidental no pueda asumir. Para exigir solo biometría en el móvil, elimine el perfil de voz y revoque cualquier PC que también autorice. [NIST SP 800-63B](https://pages.nist.gov/800-63-4/sp800-63b.html#biometrics) excluye la comparación vocal de su estándar de autenticación.
- El transporte usa AES-256-GCM con contextos separados de petición y respuesta y un identificador aleatorio por intercambio. La firma de aprobación liga método, solicitud, desafío y resumen criptográfico de la operación. El servidor retira el permiso antes de ejecutar y vuelve a comprobar destino, vínculo y caducidad. La pérdida de red después de firmar puede ocultar un resultado válido. Revise el historial antes de repetir.
- El PC ya vinculado conserva su propio mecanismo de autorización. Con uno o más dispositivos vinculados no se emite un botón de Telegram. Al revocar el último dispositivo vuelven a aplicarse las reglas anteriores para peticiones nuevas.

## Pérdida o cambio del dispositivo

Desde la consola privada del servidor, ejecute el comando de revocación. Esta acción invalida el vínculo y las invitaciones del móvil. El PC, si existe, sigue vinculado.

```bash
docker compose exec -T neo-core python -m neo_core.voice.mobile --revoke
```

Si conserva el móvil, pulse **Desvincular este móvil** para borrar sus claves y perfil locales. El borrado local por sí solo no revoca la confianza en el servidor. Para retirar un PC use `python -m neo_core.voice.pair --revoke` dentro del contenedor. Tras cambiar las huellas registradas puede ser necesario volver a vincular el móvil.

## Compilación local y pruebas

Con JDK 17 o 21, Python 3.12 y las herramientas del SDK Android 35 en el PATH, compile desde la raíz. El script comprueba las huellas SHA-256 de las dependencias y los modelos. El APK personal se firma fuera de Git. Conserve la clave para futuras actualizaciones.

```bash
python android/build.py --android-jar "$ANDROID_HOME/platforms/android-35/android.jar"
zipalign -f 4 android/build/unsigned.apk android/build/aligned.apk
apksigner sign --ks /ruta/privada/neo.p12 --out android/build/neo.apk android/build/aligned.apk
apksigner verify --verbose android/build/neo.apk
javac -encoding UTF-8 -d android/build/test android/src/main/java/io/neocore/owner/Proof.java android/test/ProofCheck.java
java -ea -cp android/build/test io.neocore.owner.ProofCheck
python -m pytest tests/test_mobile.py tests/test_owner_device.py
```

El script también admite `--r8` para un JAR D8/R8 independiente, `--cache` para artefactos ya descargados y `--server` para indicar una dirección inicial sin credenciales. Consulte `android/NOTICE` antes de redistribuir los modelos.
