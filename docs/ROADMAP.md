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

**Fase actual.** El laboratorio de infraestructura está validado. Queda pendiente comprobar las rutinas en casa.

**Objetivo de uso por voz.** «Neo, abre el proyecto Atlas, prepara un Debian de pruebas y comprueba que puedes administrarlo». NEO mantiene cada proyecto con su contexto aislado (historial, memoria y carpeta propia en `/workspace/projects/<slug>/`), conserva la voz neural y el altavoz en todo momento, y opera con Claude + Proxmox + AWX sin atajos forzados.

### Proyectos aislados por voz y contexto
- [x] Abrir, nombrar, cerrar, eliminar y retomar proyectos (`open_project`, `resume_project`, `close_project`, `delete_project`, `list_projects`) desde Claude o el selector rápido del HUD, con flujo conversacional natural estilo J.A.R.V.I.S. (sin exigir rutas ni jerga técnica de workspace).
- [x] Aislamiento estricto por proyecto en historial de conversación, memorias (`save_memory` / `search_memories`) y archivos propios (`/workspace/projects/<slug>/`), manteniendo siempre activos Claude, la voz (`EdgeTTS` + altavoz Cast) y todas las herramientas (`pve_lab_*`, `awx_*`, `sandbox_run`, `workspace_delete`, `workspace_git`).
- [x] El modelo local (`Ollama` / `qwen3.5:9b`) queda reservado únicamente cuando el usuario solicita de forma explícita el protocolo `private_server` o la marcha `local`.

### Validación del laboratorio y de la voz en el entorno real
1. [x] **Inspección y control fino en AWX:** AWX 24.6.1 operativo (`ok: true`, `write_enabled: true`). Inventarios, credenciales, proyectos, templates, hosts (`delete_host`), cancelación de jobs (`cancel_job`) y logs verificados.
2. [x] **Proxmox, sandbox e inventario:** `LXC 9000`/`9001` e inventario validado en sandbox; script `deploy/proxmox/create-ansible-template.sh` (`debian12` + `rocky9`, plantilla `8900 · debian12-ansible` creada); soporte de VMs QEMU **Cloud-Init multi-distro** por API (`cloud_images`, `download_cloud_image`, `create_vm`, `clone` con `sshkeys`, `convert_template`) y fallback de IPv4 por ARP/DHCP de **OPNsense**. VM Rocky 9 `9000` (`10.100.30.153`) creada y detectada sin intervención manual.
3. [x] **Credencial Lab SSH + Ciclo Playbook → Git → AWX:** Credenciales `neo-lab-ed25519` y `neo-lab-rocky-ed25519` (ID 4), inventarios y Jobs AWX verificados (`#16` sobre Debian 12 y `#18` sobre Rocky 9 Cloud-Init con `ok=2, unreachable=0, failed=0`, Python 3.9); soporte de `remote_status` / `set_remote` / `pull` / `push` con confirmación explícita en `workspace_git`.
4. [x] **Confirmación hablada selectiva estilo J.A.R.V.I.S.:** Respuestas de voz tempranas dinámicas y no repetitivas emitidas únicamente ante operaciones realmente lentas o esperas prolongadas, sin interrumpir respuestas inmediatas.
5. [x] **Retirada controlada del laboratorio:** Teardown completo validado con confirmación explícita (`pve_lab_lifecycle` sobre VM 9000, `awx_manage` sobre `rocky-ssh-check` id 9 / `rocky-lab` id 4 / `atlas-ssh-check` id 8, `workspace_delete` sobre `ansible/labs/test-debian`, `delete_project` y `delete_memory`), conservando intactos `Demo Inventory`, `Demo Job Template`, `Demo Project` y credenciales SSH.

### [Rutinas inteligentes](RUTINAS.md)

- [x] Recordatorios con acciones, alarmas únicas y semanales, cambios por conversación y unión explícita de duplicados.
- [x] Transición de luces, resumen configurable, voz en cola y entrega independiente por Telegram.
- [x] Calendarios y estimaciones de salida con entidades opcionales de Home Assistant.
- [x] Pruebas locales con PostgreSQL y servicios simulados.
- [ ] Validación física en casa con voz, altavoz, luces, Telegram y entidades reales de calendario y tráfico.

### [Conversación y voz](CONVERSACION.md)

- [x] Coordinar saludo, respuesta y reproducción en navegador, Cast y Home Assistant Assist.
- [x] Adaptar el resumen a la hora local y distinguir los avisos nocturnos del estado actual.
- [x] Tener en cuenta las sesiones de trabajo, las citas cercanas y las peticiones de seguir sin interrupciones.
- [x] Separar las [autorizaciones del servidor](AUTORIZACIONES.md) de los argumentos que propone el modelo.
- [x] Mostrar dictado parcial, permitir interrumpir el audio del navegador y medir su inicio.
- [x] Ofrecer Azure Speech opcional y un [canal familiar experimental](VOZ_FAMILIAR.md) aislado.
- [x] Vincular un [PC de autorización por voz](VOZ_PERSONAL.md) y devolver el resultado al panel de origen.
- [x] Separar el [perfil central de voz](VOZ_PANEL.md) del navegador y verificar en local la continuidad de Assist al cambiar el HUD.
- [x] Permitir una respuesta de voz tras una prueba simple de Python y mantener activa la vía de Android.
- [x] **Checkpoint seguridad y voz familiar (`5468a38`):** biometría Turn-1 con `NVIDIA TitaNet-Large` + recorte acústico `_active_speech_pcm`, modelo de **3 anillos** (Anillo 0 abierto en casa para luces, modo fiesta, clima, web y cálculo/deberes sin sandbox; corte temprano en Turno 1 sin fugar contexto privado ni consultar Proxmox ante voces no verificadas; respuestas variadas con humor seco estilo JARVIS citando solo a «Nelson») y `is_destructive_tool` alineado al ciclo real de Proxmox.
- [ ] Validar en casa la respuesta conversacional, el eco de Cast y la cancelación durante una pregunta.
- [ ] Validar el alta con la voz del propietario, falsos rechazos y otras voces con dispositivos simulados.
- [ ] Validar el botón del propietario en Telegram y la continuidad de las sesiones de Assist en casa.
- [ ] Calibrar el satélite con adultos voluntarios, medir errores y probar televisión, eco e interrupciones.
- [ ] Escuchar el resultado con Claude, la voz configurada y el altavoz de casa.

---

### Bloque A — Administración integral de Proxmox y laboratorio con red aislada *(implementado)*
- [x] Visibilidad de clúster completo en solo lectura (Anillo 1 vía `PVEAuditor` / `pve_lab_inspect` `cluster_guests` y `guest_detail` para VMs/LXC `100–9999`, ISOs y configuración de discos).
- [x] Ampliación de ciclo de vida Proxmox bajo autorización `owner`: ampliación de discos (`resize_disk`), ajuste de CPU/RAM/arranque (`update_resources`), borrado de instantáneas (`delete_snapshot`) y lista blanca opcional `NEO_PVE_MANAGED_VMIDS` para mantenimiento no destructivo fuera de `neo-lab`.
- [x] Ejecución remota SSH confinada al laboratorio (`lab_ssh_exec`, `neo_lab_ed25519` solo en `9000..9999`) + **1 VM Worker Docker en `neo-lab`** (Rocky Linux 9 por defecto via `NEO_PVE_LAB_WORKER_DISTRO=rocky9`, `40 GB` disco, `2 GB` RAM por defecto bajo demanda, red configurable por `NEO_PVE_LAB_BRIDGE`/`NEO_PVE_LAB_VLAN_TAG`) + motor de **contenedores Docker efímeros por misión/sesión** (`start_mission`, `exec_mission`, `fetch_and_import_image`, `close_mission`) para navegación JS/formularios sin CAPTCHA y descarga+descompresión `.7z`/`.tar.xz` (Kali/ISOs) con importación directa a Proxmox. *(Plantilla Windows aparcada; pendiente cierre de VLAN aislada en OPNsense y prueba en vivo.)*

---

### Bloque B — Taller de entregables, imágenes, impresión Wi-Fi y hogar ampliado *(siguiente)*
- [ ] Flujo de entregables por etapas: búsqueda de imágenes (`SearXNG`) + selección visual con Claude Vision + previsualización en HUD / envío por Telegram (`sendPhoto` / `sendDocument`) + generación de `PDF` en carpeta compartida de revisión + impresión directa por Wi-Fi bajo confirmación (**IPP/CUPS**).
- [ ] Música en Anillo 0 con **YouTube Music** (vía **Music Assistant** en Home Assistant) y nuevas entidades de domótica (`climate` / TV).

---

## Fase 3 — Mark III: Comunicación Segura (Correos y Mensajes)
- [ ] Lector de bandeja entrante bajo demanda (Gmail API o IMAP) sin lectura pasiva en segundo plano, con clasificación de urgencia y análisis opcional de enlaces/adjuntos en contenedor Docker efímero destruido al terminar la sesión.
- [ ] Flujo blindado en código de 2 pasos: `create_draft` -> lectura/muestra obligatoria al usuario -> `approve_and_send` tras confirmación explícita.
- [ ] Integración opcional con mensajería externa bajo la misma regla de lectura previa.

---

## Fase 4 — Mark IV: Voz Bidireccional Real y Memoria Semántica Viva
- [ ] Activación de `pgvector` + búsqueda híbrida (vectorial + `tsvector`) y extracción nocturna automática de hechos y expedientes de proyecto.
- [ ] Voz en tiempo real en casa **sin depender del PC gaming**: wake word local en CPU (`openWakeWord` + `Silero VAD`) conectado a **Gemini Live / OpenAI Realtime** (o pipeline rápido STT + Piper/Kokoro).
- [ ] Visión en eventos de cámaras (Frigate / HA) y captura puntual de pantalla en el taller.
