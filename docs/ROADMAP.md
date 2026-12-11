# Hoja de Ruta — De Paso 0 a Mark IV

## Paso 0 — Cimientos y Documentación (Estado actual)
- [x] Documentación de arquitectura, APIs IA, esencia JARVIS y roadmap.
- [x] Estructura limpia de proyecto Python (`pyproject.toml`, `Dockerfile`, `docker-compose.yml`).
- [x] Esquema PostgreSQL `neo_v3` preparado (`projects`, `memories`, `agenda`, `wake_schedules`, `events_queue`, `drafts`, `protocols`, `tool_audit`).
- [x] Cliente LLM unificado multi-marcha (`OpenRouter` / OpenAI-compatible).
- [x] Cliente Home Assistant atómico (ejecución + verificación física en 1 sola operación).
- [x] Motor base de `Quiet Hours` y catálogo de `Protocolos`.
- [x] Suite inicial de tests automatizados (`pytest`) + repositorio Git.

---

## Fase 1 — Mark I: El Núcleo Vivo (Chat + Domótica + Agenda + Despertador)
- [x] Bucle agéntico completo con *tool calling* real e inyección de contexto vivo en cada turno + soporte nativo Anthropic Prompt Caching.
- [x] Persistencia real contra PostgreSQL (`psycopg_pool`, esquema aislado `neo_v3`) con fallback en memoria.
- [x] Motor de despertador conversacional + cola nocturna + generación real del **Briefing de Mañana** (eventos de madrugada + clima Madrid + sugerencias para salir + agenda).
- [x] Activación real de Protocolos (`sleep_mode`, `deep_work`, `away_guard`, `incident_room`, `private_server`, `clean_slate`).
- [x] Canales iniciales funcionando en paralelo sobre el mismo núcleo: **Web HUD** (`/` con voz neural progresiva y soporte de imágenes/Visión) + **Bot de Telegram** (texto, fotos y avisos proactivos).

---

## Fase 2 — Mark II: Ingeniero, Investigador y Ojos de Sysadmin
- [x] **Investigación web profunda:** integración con **SearXNG** (self-hosted en Docker Compose con fallback DuckDuckGo) + lector SSRF-safe de documentación técnica en Markdown (`web_search`, `fetch_url`).
- [x] **Taller de Código Sandbox:** herramientas de workspace (`read`, `write`, `edit`, `search`, `git`) + contenedor Docker aislado multi-lenguaje (`Python`, `Go`, `Node`, `Bash`, `ansible-lint`) donde Neo escribe, prueba, corrige y verifica.
- [x] **Copiloto AWX / Ansible:** plantillas idempotentes, Vault, Surveys, consulta API AWX + creación de Job Templates, lanzamiento con confirmación y seguimiento hasta completar (`awx_manage`).
- [x] **Watchdog en tiempo real:** monitoreo de Docker / LXC / Proxmox / disco-RAM del host + entidades de Home Assistant (`InfraWatchdog` + `check_system_health`) alimentando la cola nocturna y alertas proactivas.
- [x] **Trabajos en segundo plano:** subagentes asíncronos que avisan al terminar sin bloquear el chat (`BackgroundJobManager` + `/v1/jobs`).
- [x] **Orquestador de Labs Proxmox VE (ampliación Mark II):** gestión declarativa vía API REST con token dedicado sobre Pool `neo-lab` y rango exclusivo `VMID 9000–9999` (linked clones de plantillas Cloud-Init/LXC, snapshots/rollback, inventario temporal para AWX y teardown seguro bajo protocolo `clean_slate`).

---

## Fase 3 — Mark III: Comunicación Segura (Correos y Mensajes)
- [ ] Lector de bandeja entrante (Gmail API o IMAP) con clasificación de urgencia y resumen en el briefing matinal.
- [ ] Flujo blindado en código de 2 pasos: `create_draft` -> lectura/muestra obligatoria al usuario -> `approve_and_send` tras confirmación explícita.
- [ ] Integración opcional con mensajería externa bajo la misma regla de lectura previa.

---

## Fase 4 — Mark IV: Voz Bidireccional Real y Memoria Semántica Viva
- [ ] Activación de `pgvector` + búsqueda híbrida (vectorial + `tsvector`) y extracción nocturna automática de hechos y expedientes de proyecto.
- [ ] Voz en tiempo real en casa **sin depender del PC gaming**: wake word local en CPU (`openWakeWord` + `Silero VAD`) conectado a **Gemini Live / OpenAI Realtime** (o pipeline rápido STT + Piper/Kokoro).
- [ ] Visión en eventos de cámaras (Frigate / HA) y captura puntual de pantalla en el taller.
