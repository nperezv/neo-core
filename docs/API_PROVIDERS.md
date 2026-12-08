# Recomendaciones de API IA — Calidad, Precio y Estrategia para NEO

> Fecha de referencia: diciembre de 2026. Los precios de API cambian con frecuencia; verifica siempre la tarifa vigente en la consola del proveedor antes de activar alto volumen.

---

## 1. Respuesta directa: ¿qué elegir?

Para un asistente personal de **un solo usuario** que necesita:
1. Conversación natural con humor seco y criterio (sin rigidez),
2. Uso fiable de múltiples herramientas (domótica, agenda, AWX, Linux, web, correo),
3. Capacidad real de programar en cualquier lenguaje e investigar documentación,
4. Visión multimodal (fotos de errores, racks, pantallas, cámaras),

**la mejor decisión arquitectónica es usar `OpenRouter` como pasarela única (1 sola API key) con una estrategia de "2 marchas" (modelo ágil diario + modelo ingeniero), o empezar directo con Google Gemini / Anthropic.**

---

## 2. Comparativa real Calidad / Precio

| Proveedor / Familia | Precio aprox. por 1M tokens (Input / Output) | Caché de contexto | Ventana | Tool Calling y Código | Visión | Para qué encaja en NEO |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Anthropic Claude Sonnet 5.5** | `~$2.00 / $10.00` | Lectura `~$0.10` (ahorro enorme en prompts fijos) | 1M | **Élite.** El más fiable en herramientas complejas, Ansible/AWX, código multiarchivo y tono natural | Sí | **El mejor "cerebro ingeniero"** y el que mejor mantiene la personalidad JARVIS sin sonar robótico |
| **Anthropic Claude Haiku 5.5** | `~$0.10 / $0.50` | Lectura `~$0.01` | 1M | Muy bueno para tareas rápidas | Sí | **Marcha económica de alta fiabilidad** para domótica, clasificación y charla ligera |
| **Google Gemini 3.8 Flash** | `~$0.75 / $3.75` *(Flash-Lite ~$0.25–$0.30 / $1.50–$2.50)* | Sí | 1M–2M | Muy bueno; gran velocidad y contexto gigante | Sí (nativa) | **Mejor todo-terreno calidad/precio** si quieres usar un solo modelo económico con visión y contexto enorme |
| **OpenAI GPT-6 Luna / GPT-6.2 Sol** | Luna: `~$0.10 / $0.50` · Sol: `~$2.00 / $10.00` | Sí (`~$0.01` / `~$0.10`) | ~1M | Referencia en cumplimiento estricto de esquemas JSON | Sí | **Luna** para clasificación/tareas rápidas; **Sol** compite directo con Sonnet en ingeniería |
| **DeepSeek V4 Flash / V4 Pro** | Flash: `~$0.15–$0.30 / $0.60–$1.20` · Pro: `~$0.66–$1.32 / $1.98–$3.96` *(50 % menos en horas valle)* | Muy agresiva (`~$0.003–$0.044`) | 1M | Muy bueno en código y razonamiento por céntimos | Limitada según variante | **Rey del precio puro** en código y análisis de texto. *Nota:* si prefieres jurisdicción UE/EE. UU. para datos personales, usa Gemini/Anthropic/OpenAI |
| **Qwen vía API (Alibaba / OpenRouter)** | Desde centavos según variante y host | Depende del proveedor | Media/Alta | Bueno en código; el *tool calling* varía según el host en OpenRouter | Según modelo | Útil como alternativa económica o respaldo |

---

## 3. Las 3 configuraciones recomendadas según tu presupuesto

### Opción A — La más equilibrada y potente (Recomendada para NEO)
Usa **OpenRouter** con **dos marchas automáticas** configuradas en `.env`:
- **`NEO_MODEL_FAST` (85–90 % del día):** `google/gemini-3.8-flash` o `anthropic/claude-haiku-5.5` (o `openai/gpt-6-luna`).
  - Domótica, clima, agenda, resúmenes de madrugada, charla cotidiana, clasificación de eventos.
- **`NEO_MODEL_ENGINEER` (10–15 % complejo):** `anthropic/claude-sonnet-5.5` (o `openai/gpt-6.2-sol`).
  - Playbooks de AWX/Ansible, debugging de servidores Linux, programar en cualquier lenguaje en el sandbox, investigar documentación extensa.

**Por qué gana esta opción:** un modelo más barato que falla una cadena de herramientas entra en reintentos y acaba gastando más tokens y tiempo; usar Haiku/Flash para lo cotidiano y Sonnet para ingeniería te da **fiabilidad máxima por unos ~2–8 €/mes** para un solo usuario.

### Opción B — Máxima economía y sencillez (1 solo modelo para todo)
- Directo con **Google Gemini API (`Gemini 3.8 Flash`)** o vía OpenRouter.
- Tiene visión nativa, 1M+ de contexto, buena velocidad y coste muy contenido (~1–4 €/mes de uso personal). Google AI Studio además permite poner límites de gasto y empezar probando rápido.

### Opción C — Mínimo coste en texto y código
- **DeepSeek V4 Flash / V4 Pro** para programación/investigación técnica + **Claude Haiku / Gemini Flash** para datos domésticos/personales.

---

## 4. Embeddings y Voz (sin GPU local)

- **Embeddings para Memoria Semántica (`pgvector`):**
  - **OpenAI `text-embedding-3-small`:** `~$0.02` por 1 millón de tokens (prácticamente gratis para uso personal).
  - **Alternativa 100 % local en CPU:** `fastembed` (ONNX) dentro del contenedor Python, coste `\$0` y sin salir de casa.
- **Voz en Fase 4 (cuando se active):**
  - **Máxima naturalidad (sin PC gaming):** **Gemini Live API** (`~$0.01–$0.02/min` hablado) u **OpenAI Realtime API**, activados únicamente tras un wake word local en CPU (`openWakeWord` + `Silero VAD`).
  - **Coste `\$0` en TTS:** **Piper TTS** en CPU (rápido pero más sintético) o **Kokoro-82M** (más natural, mayor carga de CPU).

---

## 5. Regla de oro financiera: Budget Cap obligatorio

Antes de conectar el servicio 24/7:
1. Activa **Hard Monthly Spend Limit** en OpenRouter (o presupuesto/alerta en Google Cloud / Anthropic / OpenAI) a **`\$5` o `\$10` al mes**.
2. Configura **Prompt Caching** siempre que el proveedor lo soporte: el system prompt y las definiciones de herramientas no cambian entre mensajes y se cobran a una fracción del precio.
3. Activa en `neo-core` un límite de seguridad de **iteraciones máximas por turno** (`NEO_MAX_TOOL_ITERATIONS=8`) y **límite de llamadas proactivas/hora** para evitar bucles infinitos ante un fallo de red.
