# Voz hoy (Micrófono + Xiaomi L05G) y preparación para Home Assistant Voice Preview Edition

`neo-core` ya incluye infraestructura de voz en español (`edge-tts` neuronal en CPU) y endpoints estándar OpenAI-compatible para conectar el futuro satélite físico de Home Assistant sin reescribir nada.

---

## 1. Probar hoy con micrófono y altavoces en el Web HUD

1. Abre **`http://10.100.30.106:8080/`** en **Chrome** o **Edge**.
2. Como Chrome bloquea el micrófono sobre `http://` en IPs de red local, habilítalo una sola vez en este navegador:
   * Entra en `chrome://flags/#unsafely-treat-insecure-origin-as-secure` *(o `edge://flags/#unsafely-treat-insecure-origin-as-secure`)*.
   * Añade **`http://10.100.30.106:8080`**, ponlo en **Enabled** y reinicia el navegador.
3. En el Web HUD:
   * Pulsa **`🎙️`** para hablarle a Neo.
   * Selecciona la salida en el desplegable: **`Voz en navegador`**, **`Altavoz casa (HA)`** o **`Navegador + Casa`**.

---

## 2. Usar tu Xiaomi Smart Speaker (L05G) como altavoz proactivo

Aunque el micrófono del L05G va cerrado a Google Assistant, su **Google Cast** permite a Home Assistant reproducir audio de Neo (recordatorios, despertador, briefing matinal o cuando le digas *"dilo por el altavoz"*):

1. En Home Assistant ve a **Ajustes → Dispositivos y servicios → Google Cast** y verifica el nombre de entidad de tu Xiaomi (por ejemplo `media_player.altavoz_salon`).
2. En `/opt/neo-core/.env`, configura:
   ```env
   NEO_TTS_ENABLED=true
   NEO_TTS_VOICE=es-ES-AlvaroNeural
   NEO_PUBLIC_BASE_URL=http://10.100.30.106:8080
   NEO_HA_MEDIA_PLAYER=media_player.TU_ENTIDAD_XIAOMI
   ```
3. Reinicia `neo-core`:
   ```bash
   docker compose up -d --build neo-core
   ```
   *(Durante Quiet Hours, solo el Briefing Matinal del despertador hablará por el altavoz para no despertarte de madrugada).*

---

## 3. Cuando compres el Home Assistant Voice Preview Edition (60 €)

`neo-core` ya expone los dos endpoints OpenAI-compatible que espera Home Assistant Assist:

* **Agente conversacional (cerebro + herramientas + memoria Postgres):**
  `POST http://10.100.30.106:8080/v1/chat/completions`
* **Síntesis de voz neuronal (TTS `es-ES-AlvaroNeural`):**
  `POST http://10.100.30.106:8080/v1/audio/speech`

Cuando conectes el **Voice Preview Edition** a Home Assistant:
1. Instala/añade en Home Assistant una integración de **Conversation Agent OpenAI-compatible** (por ejemplo *Extended OpenAI Conversation* o integración OpenAI personalizada apuntando a Base URL `http://10.100.30.106:8080/v1`).
2. Opcionalmente fija `NEO_ASSIST_API_TOKEN` en `.env` para requerir Bearer Auth desde HA.
3. En **Ajustes → Asistentes de voz → Assist**, selecciona ese agente y el pipeline de STT (`Whisper` / `Home Assistant Cloud` / `Wyoming`) + TTS (`Piper` o el endpoint `/v1/audio/speech`).
4. Asigna ese pipeline al **Home Assistant Voice Preview Edition** y tendrás a Neo completo por voz manos libres en casa.
