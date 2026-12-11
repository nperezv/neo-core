# Hoja de Ruta — De Paso 0 a Mark IV

## Paso 0 — Cimientos y Documentación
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

**Objetivo de uso por voz.** «Neo, abre el proyecto Atlas, prepara un Debian de pruebas y comprueba que puedes administrarlo». NEO mantiene cada proyecto con su contexto aislado (historial, memoria y carpeta propia en `/workspace/projects/<slug>/`), conserva la voz neural y el altavoz en todo momento, y opera con Claude + Proxmox + AWX sin atajos forzados.

### Proyectos aislados por voz y contexto
- [x] Abrir, nombrar, cerrar, archivar y retomar proyectos (`open_project`, `resume_project`, `close_project`, `list_projects`) desde Claude o el selector rápido del HUD.
- [x] Aislamiento estricto por proyecto en historial de conversación, memorias (`save_memory` / `search_memories`) y archivos (`/workspace/projects/<slug>/`), manteniendo siempre activos Claude, la voz (`EdgeTTS` + altavoz Cast) y todas las herramientas (`pve_lab_*`, `awx_*`, `sandbox_run`).
- [x] El modelo local (`Ollama` / `qwen3.5:9b`) queda reservado únicamente cuando el usuario solicita de forma explícita el protocolo `private_server` o la marcha `local`.

### Validación de Mark II en el entorno real
1. [x] **Inspección de AWX:** AWX 24.6.1 operativo (`ok: true`, `write_enabled: true`). Consultas de organizaciones, inventarios, credenciales, proyectos, templates y `ansible_host` en hosts verificadas.
2. [x] **Proxmox, sandbox e inventario:** `LXC 9000` (`neo-lab-test-debian`, `10.100.30.150`) y `LXC 9001` (`neo-lab-atlas-debian12`, `10.100.30.151`) creados en `neo-lab` e inventario validado en sandbox.
3. [x] **Credencial Lab SSH + Job AWX:** Credencial `neo-lab-ed25519` (ID 3) e inventario `atlas-lab` (ID 3) creados desde NEO; Job `#16` (`atlas-ssh-check`, ID 8) completado con `ok=2, unreachable=0, failed=0`.
4. [x] **Confirmación hablada inmediata estilo J.A.R.V.I.S.:** Respuesta de voz temprana («En marcha con el laboratorio / Conectando con AWX, señor») cuando una orden dispara herramientas o requiere tiempo, encadenada en cola con la respuesta final.
5. [ ] **Retirada controlada del laboratorio:** Validar teardown seguro de recursos temporales con confirmación explícita.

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
