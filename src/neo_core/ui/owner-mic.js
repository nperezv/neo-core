// Separate owner audio from dictation. Never send these samples to /chat or SpeechRecognition.
(() => {
  "use strict";
  const el = name => document.getElementById("owner-" + name);
  const bytes = s => new TextEncoder().encode(s);
  function b64(raw) {
    let binary = "";
    for (let i=0; i<raw.length; i+=8192) binary += String.fromCharCode(...raw.subarray(i,i+8192));
    return btoa(binary);
  }
  const keyFor = raw => crypto.subtle.importKey("raw",raw,"AES-GCM",false,["encrypt","decrypt"]);
  const usable = () => window.isSecureContext && crypto.subtle && navigator.mediaDevices?.getUserMedia
    && window.AudioWorkletNode && window.indexedDB;
  const secureHint = "Abra el HUD por HTTPS de confianza para verificar la voz con este navegador.";
  let pending = false, enrolling = false, running = false, inspecting = false;
  let proposal = null, reading = null, invitation = null, candidate = null, cancel = null;
  let enrollment = null, recovering = false;
  let generation = 0, currentSession = "", lastStatus = {};
  const preference = "neo_owner_follow_v1";
  let turn = null, autoTimer = null, expiryTimer = null, short = false;
  let manualReason = "";
  const enabled = () => {
    try { return window.localStorage?.getItem(preference)==="on"; }
    catch { return false; }
  };
  function disarm() {
    clearTimeout(autoTimer);
    autoTimer=turn=null;
  }
  function briefHint() {
    if (!enabled()) return "Escucha automática desactivada. Pulse «Responder con voz» y espere a «Escuchando».";
    if (manualReason) return manualReason + " Pulse «Responder con voz».";
    if (!turn) return "Micrófono cerrado. Pulse «Responder con voz» para esta solicitud.";
    return turn.id ? "Preparando la escucha automática…" :
      "El micrófono se abrirá al terminar la pregunta. Espere a «Escuchando».";
  }
  function manualOnly(reason) {
    disarm();
    manualReason=reason;
    if (short && !running) el("feedback").textContent=briefHint();
  }
  el("follow").onchange=()=>{
    disarm();
    try { window.localStorage.setItem(preference,el("follow").checked ? "on" : "off"); }
    catch {
      el("follow").checked=false;
      el("feedback").textContent="No se ha podido guardar la preferencia del navegador.";
      return;
    }
    // This click changes future turns. It is never consent to record a pending one.
    if (short) manualOnly("Escucha automática activada para la próxima orden por voz.");
    else el("feedback").textContent=enabled() ?
      "Escucha automática activada para la próxima prueba por voz. Micrófono cerrado." :
      "Escucha automática desactivada. Micrófono cerrado.";
  };
  function maybeListen() {
    if (!turn?.id || !proposal || autoTimer) return;
    const active=turn;
    if (proposal.request_id!==active.id || lastStatus.request_id!==active.id ||
        !short || !proposal.attempts || !pending) { disarm(); return; }
    autoTimer=setTimeout(async()=>{
      try {
        // Android may already have approved while the prompt was playing.
        if (turn!==active || document.hidden) return;
        const key=await keyStore();
        if (turn!==active) return;
        if (!key) throw new Error("Missing browser key");
        const fresh=await exchange(key,{action:"inspect"});
        if (turn!==active) return;
        if (!fresh.pending || fresh.request_id!==active.id || fresh.digest!==proposal?.digest) {
          manualOnly("La solicitud ha cambiado.");
          void checkApproval();
          return;
        }
        if (!fresh.short_reply || !fresh.attempts) {
          proposal.attempts=fresh.attempts;
          displayPrompt(false);
          return;
        }
        if (document.hidden || !enabled() || running || listening || !short ||
            document.getElementById("send-btn").disabled || Date.now()-active.ended>=3000 ||
            document.getElementById("prompt-input").value.trim()) {
          manualOnly("Se canceló la escucha automática.");
          return;
        }
        void read(true);
      } catch {
        if (turn===active) manualOnly("No pude volver a comprobar la solicitud.");
      } finally {
        if (turn===active) disarm();
      }
    },300);
  }
  const randomId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)),
    n => n.toString(16).padStart(2,"0")).join("");

  function keyStore(save) {
    return new Promise((resolve,reject) => {
      const open = indexedDB.open("neo-owner-v1",1);
      open.onupgradeneeded = () => open.result.createObjectStore("keys");
      open.onerror = () => reject(new Error("No puedo abrir el almacén privado del navegador."));
      open.onsuccess = () => {
        const db = open.result;
        const tx = db.transaction("keys",save ? "readwrite" : "readonly");
        const store = tx.objectStore("keys");
        const req = save ? store.put(save,"hud") : store.get("hud");
        tx.oncomplete = () => { db.close(); resolve(req.result); };
        tx.onabort = () => { db.close(); reject(new Error("No pude guardar el vínculo.")); };
      };
    });
  }

  class ConnectionError extends Error {
    constructor(status) {
      super(status===403 ? "Revise el código y la sesión. Si han pasado 10 minutos, cancele y genere otro código en la consola." :
        "No he podido confirmar la respuesta de NEO. Compruebe la conexión.");
      this.status=status;
    }
  }

  async function postPacket(path,packet,canTimeout) {
    const controller=new AbortController();
    // Verifying an actual approval may also run a long task on the server.
    const timer=canTimeout ? setTimeout(()=>controller.abort(),25000) : null;
    try {
      const result=await fetch(path,{method:"POST", headers:{"Content-Type":"application/octet-stream"},
        redirect:"error",cache:"no-store",body:packet,signal:controller.signal});
      if (!result.ok) throw new ConnectionError(result.status);
      return new Uint8Array(await result.arrayBuffer());
    } catch (e) {
      throw e instanceof ConnectionError ? e : new ConnectionError(0);
    } finally { clearTimeout(timer); }
  }

  async function sealEnvelope(key, fields) {
    const nonce = randomId();
    const sid = currentSession;
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const data = bytes(JSON.stringify({ ...fields, nonce, session: sid }));
    const encrypted = new Uint8Array(await crypto.subtle.encrypt({
      name:"AES-GCM",iv,additionalData:bytes("neo.owner.pcm.1.request")
    },key,data));
    data.fill(0);
    const packet = new Uint8Array(12+encrypted.length);
    packet.set(iv); packet.set(encrypted,12);
    return { packet, nonce, sid };
  }

  async function sha256Hex(text) {
    const digest = await crypto.subtle.digest("SHA-256", bytes(text));
    return Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2,"0")).join("");
  }

  async function exchange(key,fields,pairing=false) {
    const payloadFields = pairing ? { ...fields, enrollment } : fields;
    const { packet, nonce, sid } = await sealEnvelope(key, payloadFields);
    const path = "/v1/approvals/voice?session_id="+encodeURIComponent(sid)+(pairing?"&pairing=true":"");
    let reply;
    try {
      reply=await postPacket(path,packet,pairing || fields.action==="inspect");
    } catch (e) {
      if (!pairing && e.status===403)
        throw new Error("El vínculo o la solicitud ya no son válidos. Compruebe el resultado antes de repetir.");
      throw e;
    }
    let clear;
    try {
      clear = await crypto.subtle.decrypt({name:"AES-GCM",iv:reply.subarray(0,12),
        additionalData:bytes("neo.owner.pcm.1.response")},key,reply.subarray(12));
    } catch (e) {
      if (pairing) throw new ConnectionError(0);
      throw e;
    }
    const value = JSON.parse(new TextDecoder().decode(clear));
    if (value.nonce!==nonce || sid!==currentSession) throw new Error("Respuesta fuera de sesión.");
    if (value.retry) throw Object.assign(new Error(value.retry),{attempts:value.attempts});
    return value;
  }

  // Measure sustained energy in 10 ms frames. A single click must not end the
  // turn before the person starts answering. Retain the full PCM for both decoders.
  function speechActivity(rate) {
    const size=Math.round(rate/100);
    let energy=0, samples=0, frames=0, first=0, last=0, voiced=0;
    let floor=Infinity;
    return data=>{
      for (const x of data) {
        energy+=x*x;
        if (++samples<size) continue;
        frames++;
        const rms=Math.sqrt(energy/samples);
        samples=energy=0;
        floor=Math.min(floor,rms);
        if (rms<Math.max(.006,Math.min(.018,3*floor))) continue;
        if (voiced<8 && frames-last>18) { voiced=0; first=0; }
        if (!voiced) first=frames;
        voiced++;
        last=frames;
      }
      return {started:voiced>=8, quiet:(frames-last)/100, span:(last-first+1)/100};
    };
  }

  function downsample16k(floats, rate) {
    const outLen = Math.floor(floats.length * 16000 / rate);
    const pcm = new Uint8Array(outLen * 2);
    const view = new DataView(pcm.buffer);
    if (rate <= 16000) {
      for (let i = 0; i < outLen; i++) {
        const src = Math.min(floats.length - 1, Math.floor(i * rate / 16000));
        view.setInt16(2 * i, Math.round(Math.max(-1, Math.min(1, floats[src])) * 32767), true);
      }
      return pcm;
    }
    const step = rate / 16000;
    const cutoff = 7200 / (rate / 2);
    const half = Math.ceil(4 * step);
    const width = 2 * half + 1;
    const phases = 64;
    const table = new Float32Array(phases * width);
    for (let p = 0; p < phases; p++) {
      const frac = p / phases;
      let wsum = 0;
      const base = p * width;
      for (let j = 0; j < width; j++) {
        const d = (j - half) - frac;
        if (Math.abs(d) >= half) continue;
        const win = 0.5 * (1 + Math.cos(Math.PI * d / half));
        const x = Math.PI * cutoff * d;
        const w = win * (Math.abs(x) < 1e-6 ? 1 : Math.sin(x) / x);
        table[base + j] = w;
        wsum += w;
      }
      if (wsum) for (let j = 0; j < width; j++) table[base + j] /= wsum;
    }
    for (let i = 0; i < outLen; i++) {
      const center = i * step;
      const baseIdx = Math.floor(center);
      const p = Math.min(phases - 1, Math.floor((center - baseIdx) * phases));
      const tOff = p * width;
      let val = 0;
      if (baseIdx >= half && baseIdx + half < floats.length) {
        for (let j = 0; j < width; j++) val += floats[baseIdx - half + j] * table[tOff + j];
      } else {
        let wsum = 0;
        for (let j = 0; j < width; j++) {
          const idx = baseIdx - half + j;
          if (idx >= 0 && idx < floats.length) {
            const w = table[tOff + j];
            val += floats[idx] * w;
            wsum += w;
          }
        }
        if (wsum) val /= wsum;
      }
      view.setInt16(2 * i, Math.round(Math.max(-1, Math.min(1, val)) * 32767), true);
    }
    return pcm;
  }

  function pcmWorkletUrl() {
    const code="class NeoPCM extends AudioWorkletProcessor { process(inputs) { "+
      "const x=inputs[0]?.[0]; if(x) this.port.postMessage(x.slice()); return true; }}"+
      "registerProcessor('neo-pcm',NeoPCM);";
    return URL.createObjectURL(new Blob([code],{type:"text/javascript"}));
  }

  let turnRec = null, turnRecSeq = 0, lastTurnDiag = "", cachedWorkletUrl = "";

  function workletUrl() {
    if (cachedWorkletUrl) return cachedWorkletUrl;
    const code="class NeoPCM extends AudioWorkletProcessor { process(inputs) { "+
      "const x=inputs[0]?.[0]; if(x) this.port.postMessage(x.slice()); return true; }}"+
      "registerProcessor('neo-pcm',NeoPCM);";
    cachedWorkletUrl = URL.createObjectURL(new Blob([code],{type:"text/javascript"}));
    return cachedWorkletUrl;
  }

  function releaseCapture(rec) {
    if (!rec) return;
    rec.stopped = true;
    try { rec.stream?.getTracks().forEach(t => t.stop()); } catch {}
    try { rec.source?.disconnect(); rec.node?.disconnect(); rec.node?.port?.close?.(); } catch {}
    try { void rec.ctx?.close?.(); } catch {}
  }

  function stopTurnAudio() {
    turnRecSeq++;
    const rec = turnRec;
    turnRec = null;
    if (!rec) return;
    releaseCapture(rec);
    rec.parts?.forEach?.(part => part.fill(0));
  }

  const canPreAuth = () => Boolean(
    lastStatus.audio_ready && lastStatus.audio_registered && lastStatus.hud_linked !== false
    && usable() && !pending && !enrolling && !running && window.location?.protocol === "https:"
  );

  function startTurnAudio() {
    stopTurnAudio();
    lastTurnDiag = "";
    if (!canPreAuth()) {
      lastTurnDiag = lastStatus.audio_registered ? "no_https_o_panel" : "sin_perfil";
      return;
    }
    const seq = ++turnRecSeq;
    const rec = {
      parts: [], total: 0, rate: 16000, maxSamples: 16000 * 16, peak: 0, connected: false, error: "",
      ctx: null, stream: null, source: null, node: null, stopped: false,
    };
    turnRec = rec;
    return (async () => {
      try {
        const streamPromise = navigator.mediaDevices.getUserMedia({
          audio:{channelCount:1,echoCancellation:false,noiseSuppression:false,autoGainControl:false}
        });
        const ctx = rec.ctx = new AudioContext();
        const [stream] = await Promise.all([
          streamPromise,
          ctx.resume(),
          ctx.audioWorklet.addModule(workletUrl()),
        ]);
        rec.stream = stream;
        if (seq !== turnRecSeq || rec.stopped || document.hidden) { releaseCapture(rec); return; }
        rec.rate = ctx.sampleRate || 16000;
        rec.maxSamples = rec.rate * 16;
        rec.source = ctx.createMediaStreamSource(stream);
        rec.node = new AudioWorkletNode(ctx,"neo-pcm",{numberOfOutputs:0});
        rec.node.port.onmessage = ({data}) => {
          if (rec.stopped || seq !== turnRecSeq) return;
          for (let i = 0; i < data.length; i++) {
            const a = Math.abs(data[i]);
            if (a > rec.peak) rec.peak = a;
          }
          rec.parts.push(data);
          rec.total += data.length;
          while (rec.total > rec.maxSamples && rec.parts.length > 1) {
            const dropped = rec.parts.shift();
            rec.total -= dropped.length;
            dropped.fill(0);
          }
        };
        rec.source.connect(rec.node);
        rec.connected = true;
      } catch (err) {
        rec.error = err?.name || "mic_error";
        if (turnRec === rec) {
          lastTurnDiag = "mic:" + rec.error;
        }
        releaseCapture(rec);
      }
    })();
  }

  function finishTurnAudio() {
    turnRecSeq++;
    const rec = turnRec;
    turnRec = null;
    if (!rec) return null;
    releaseCapture(rec);
    if (rec.error) {
      lastTurnDiag = "mic:" + rec.error;
      rec.parts.forEach(part => part.fill(0));
      return null;
    }
    if (!rec.connected || !rec.parts.length) {
      lastTurnDiag = rec.connected ? "sin_frames" : "micro_lento";
      rec.parts.forEach(part => part.fill(0));
      return null;
    }
    if (rec.total < rec.rate * 0.9) {
      lastTurnDiag = "corta:" + (rec.total / rec.rate).toFixed(1) + "s";
      rec.parts.forEach(part => part.fill(0));
      return null;
    }
    if (rec.peak < 0.004) {
      lastTurnDiag = "silencio_paralelo";
      rec.parts.forEach(part => part.fill(0));
      return null;
    }
    lastTurnDiag = "ok";
    const floats = new Float32Array(rec.total);
    let offset = 0;
    for (const part of rec.parts) {
      floats.set(part, offset);
      offset += part.length;
      part.fill(0);
    }
    const pcm = downsample16k(floats, rec.rate);
    floats.fill(0);
    return pcm;
  }

  async function sealTurnAudio(pcm, promptText) {
    if (!pcm || !pcm.length || !promptText) return "";
    try {
      const key = await keyStore();
      if (!key) { lastTurnDiag = "sin_clave_navegador"; return ""; }
      const promptHash = await sha256Hex(promptText);
      const { packet } = await sealEnvelope(key, {
        action: "command",
        pcm: b64(pcm),
        prompt_sha256: promptHash,
      });
      return b64(packet);
    } catch {
      lastTurnDiag = "error_cifrado";
      return "";
    } finally {
      pcm.fill(0);
    }
  }

  async function capture(epoch,brief) {
    stopTurnAudio();
    const ctx = new AudioContext();
    let stream, source, node, timeout;
    const parts=[];
    try {
      await ctx.resume();
      if (epoch!==generation || document.hidden) throw new Error("Lectura cancelada.");
      stream=await navigator.mediaDevices.getUserMedia({
        audio:{channelCount:1,echoCancellation:false,noiseSuppression:false,autoGainControl:false}
      });
      if (epoch!==generation || document.hidden) throw new Error("Lectura cancelada.");
      await ctx.audioWorklet.addModule(workletUrl());
      if (epoch!==generation || document.hidden) throw new Error("Lectura cancelada.");
      source=ctx.createMediaStreamSource(stream);
      node=new AudioWorkletNode(ctx,"neo-pcm",{numberOfOutputs:0});
      let total=0, lastSound=0, span=0;
      const rate=ctx.sampleRate;
      const activity=speechActivity(rate);
      await new Promise((resolve,reject)=>{
        cancel=()=>reject(new Error("Lectura cancelada."));
        timeout=setTimeout(()=>reject(new Error("No he recibido audio continuo.")),brief?8000:13000);
        node.port.onmessage=({data})=>{
          parts.push(data);
          total+=data.length;
          if (brief) {
            const state=activity(data);
            span=state.span;
            if (state.started && state.quiet>=1) resolve();
            else if (!state.started && total>=rate*4)
              reject(new Error("No detecté voz suficiente al abrir el micrófono."));
            else if (total>=rate*7.9)
              reject(new Error("No detecté el final de la respuesta en ocho segundos."));
          } else {
            if (data.some(x=>Math.abs(x)>0.025)) lastSound=total;
            if (total>=rate*10 || (lastSound>=rate*3 && total-lastSound>rate*1.0)) resolve();
          }
        };
        el("feedback").textContent=brief ? "Diga la frase sin prisa. Para cancelar, diga «No lo hagas»." :
          "Escuchando… Lea ahora la frase completa.";
        el("stop").hidden=!brief;
        if (brief) {
          el("title").textContent="Escuchando…";
          el("panel").toggleAttribute("data-listening",true);
          document.getElementById("mic-btn").classList?.add("recording");
        }
        source.connect(node);
      });
      const floats=new Float32Array(total);
      let offset=0;
      for (const part of parts) { floats.set(part,offset); offset+=part.length; }
      const pcm = downsample16k(floats, rate);
      floats.fill(0);
      return {pcm,span};
    } finally {
      clearTimeout(timeout);
      if (epoch===generation) {
        if (brief) closeIndicator();
        cancel=null;
      }
      stream?.getTracks().forEach(t=>t.stop());
      source?.disconnect(); node?.disconnect(); node?.port.close();
      parts.forEach(part=>part.fill(0));
      await ctx.close();
    }
  }

  function closeIndicator() {
    el("stop").hidden=true;
    el("panel").toggleAttribute("data-listening",false);
    if (pending) el("title").textContent="Autorización pendiente";
    document.getElementById("mic-btn").classList?.remove("recording");
  }

  function reset() {
    stopTurnAudio();
    disarm();
    clearTimeout(expiryTimer);
    manualReason="";
    short=false;
    generation++;
    cancel?.();
    cancel=null;
    if (running && short) closeIndicator();
    pending=enrolling=running=inspecting=false;
    reading=invitation=candidate=proposal=enrollment=null;
    recovering=false;
    el("read").textContent="Leer la frase";
    el("key").value="";
    el("details").hidden=true;
    el("details").open=false;
    el("command").textContent="";
    for (const id of ["panel","pair","read","restart","close","secure","settings","strong","stop"]) el(id).hidden=true;
    for (const id of ["start","read","restart","strong"]) el(id).disabled=false;
    for (const id of ["feedback","phrase","action","notice","time"]) el(id).textContent="";
  }

  function showReading(value) {
    recovering=false;
    reading=value;
    el("pair").hidden=true;
    if (value.restart_required) {
      reading=null;
      el("read").hidden=true;
      el("restart").hidden=false;
      el("phrase").textContent="";
      el("title").textContent="Las muestras iniciales no coinciden entre sí";
      el("feedback").textContent="No he podido aislar una sola muestra. Reinicie las cuatro lecturas con el mismo micrófono y tono. Si el código sigue vigente, puede reutilizarlo.";
      return;
    }
    el("read").textContent="Leer la frase";
    el("read").hidden=false;
    el("restart").hidden=!value.repair;
    el("phrase").textContent=value.phrase;
    el("title").textContent=value.relink ? "Verificar mi voz en este navegador" :
      value.repair ? "Repetir la muestra "+value.reading :
      "Registrar mi voz · Lectura "+value.reading+" de 4";
    el("feedback").textContent=value.repair ?
      "La muestra "+value.reading+" difiere de las demás. Conservo las otras dos. Lea la nueva frase y después haremos otra comprobación." :
      "Pulse «Leer la frase». Cuando vea «Escuchando», lea en 4 a 7 segundos, con su tono habitual.";
  }

  function finishEnrollment() {
    reset();
    el("open").hidden=true;
    voiceNote("NEO reconoce su perfil de voz, señor. Navegador vinculado.");
    void checkApproval();
  }

  // Only reconcile state. Never record, resend PCM, or retry an approval here.
  async function recoverEnrollment(epoch) {
    if (epoch!==generation || !enrolling || !invitation) return;
    recovering=true;
    el("pair").hidden=el("restart").hidden=true;
    el("read").hidden=false;
    el("read").textContent="Recuperar registro";
    el("phrase").textContent="";
    el("feedback").textContent="Consultando la última lectura que recibió NEO…";
    try {
      const state=await exchange(invitation,{action:"progress"},true);
      if (epoch!==generation) return;
      const unchanged=reading?.code===state.code;
      showReading(state);
      if (unchanged && !state.restart_required) {
        el("feedback").textContent="NEO sigue esperando esta lectura. Pulse «Leer la frase» y repítala.";
        if (state.reading===4) el("restart").hidden=false;
      }
    } catch (e) {
      if (epoch!==generation) return;
      // The final sample may have committed the profile and consumed the invitation.
      // Only a reply authenticated with this browser's saved key proves that outcome.
      if (e.status===403 && (reading?.reading===4 || reading?.relink)) {
        try {
          const proof=await exchange(candidate,{action:"inspect"});
          if (epoch!==generation) return;
          if (typeof proof.pending==="boolean") { finishEnrollment(); return; }
        } catch (checkError) {
          if (epoch!==generation) return;
          if (checkError instanceof ConnectionError) e=checkError;
        }
      }
      if (e.status===403) {
        el("read").hidden=true;
        el("restart").hidden=false;
        el("feedback").textContent="No hay un registro recuperable para esta sesión. Reinicie las lecturas si el código sigue vigente. Si han pasado 10 minutos, cancele y genere otro código.";
      } else {
        el("feedback").textContent="Cuando vuelva la conexión, pulse «Recuperar registro». El micrófono está cerrado.";
      }
    }
  }

  function secureLink() {
    if (!lastStatus.secure_hud) return false;
    const url=new URL(lastStatus.secure_hud);
    if (url.protocol!=="https:" || url.username || url.password) return true;
    el("secure").href=url.href;
    el("secure").hidden=false;
    return true;
  }

  el("open").onclick=async()=>{
    if (pending || running || listening) return;
    reset();
    el("panel").hidden=el("close").hidden=false;
    if (secureLink()) {
      el("title").textContent="Voz en el HUD";
      el("notice").textContent="Use la dirección HTTPS de NEO para registrar su voz y hacer las peticiones desde esa misma pestaña.";
      el("feedback").textContent="Si el navegador no reconoce el certificado, compruebe su huella en la consola del servidor antes de continuar.";
      return;
    }
    if (lastStatus.audio_registered && lastStatus.hud_linked!==false) {
      const epoch=generation;
      el("title").textContent="Identidad de voz";
      if (!usable()) { el("feedback").textContent=secureHint; return; }
      try {
        const key=await keyStore();
        if (epoch!==generation) return;
        if (!key) throw new Error("Vínculo ausente");
        await exchange(key,{action:"inspect"});
        if (epoch===generation) {
          el("feedback").textContent="Vínculo comprobado. NEO conserva su perfil de voz cifrado en el servidor. El micrófono está cerrado.";
          el("follow").checked=enabled();
          el("settings").hidden=window.location?.protocol!=="https:";
          el("close").textContent="Cerrar";
        }
      } catch {
        if (epoch===generation) el("feedback").textContent="No se ha podido validar el vínculo de este navegador. Compruebe la conexión y use la misma dirección y perfil con los que registró su voz.";
      }
      return;
    }
    enrolling=true;
    el("close").textContent="Cancelar";
    el("title").textContent=lastStatus.audio_registered ? "Vincular este navegador" : "Registrar mi voz en NEO";
    el("notice").textContent=lastStatus.audio_registered ?
      "NEO conserva su perfil. Una lectura de seguridad permitirá vincular este navegador." :
      "NEO formará un perfil con tres muestras de su voz y lo comprobará con una cuarta frase. El audio viaja cifrado al servidor. Solo se guardan las muestras numéricas.";
    el("feedback").textContent="Introduzca aquí el código de diez minutos que muestra la consola del servidor. Mantenga esta pestaña abierta.";
    if (!usable()) { el("feedback").textContent=secureHint; return; }
    el("pair").hidden=false;
    el("key").focus();
  };
  el("close").onclick=reset;
  el("start").onclick=el("restart").onclick=async()=>{
    if (!enrolling || running) return;
    const epoch=generation;
    running=el("start").disabled=el("restart").disabled=el("read").disabled=true;
    try {
      let sessionKey=invitation;
      if (!sessionKey) {
        const raw=Uint8Array.from(atob(el("key").value.trim().replaceAll("-","+").replaceAll("_","/")),
                                  c=>c.charCodeAt(0));
        el("key").value="";
        if (raw.length!==32) throw new Error("El código debe tener 44 caracteres.");
        sessionKey=await keyFor(raw);
        raw.fill(0);
      }
      if (epoch!==generation) return;
      const next=crypto.getRandomValues(new Uint8Array(32));
      const newKey=await keyFor(next);
      const transport=b64(next);
      next.fill(0);
      if (epoch!==generation) return;
      invitation=sessionKey;
      candidate=newKey;
      enrollment=randomId();
      reading=null;
      recovering=false;
      const data=await exchange(sessionKey,{action:"start",transport},true);
      if (epoch!==generation) return;
      showReading(data);
    } catch (e) {
      if (epoch!==generation) return;
      if (e instanceof ConnectionError && e.status!==403) {
        await recoverEnrollment(epoch);
      } else {
        invitation=candidate=reading=enrollment=null;
        recovering=false;
        el("read").hidden=el("restart").hidden=true;
        el("phrase").textContent="";
        el("pair").hidden=false;
        el("feedback").textContent=e.message;
      }
    } finally {
      if (epoch===generation)
        running=el("start").disabled=el("restart").disabled=el("read").disabled=false;
    }
  };

  function showTime() {
    clearTimeout(expiryTimer);
    if (!pending || !proposal) return;
    const now=Date.now();
    const seconds=Math.max(0,Math.ceil((proposal.deadline-now)/1000));
    const left=Math.max(0,Math.ceil((proposal.briefDeadline-now)/1000));
    if (short && !left && !running) {
      displayPrompt(false);
      el("feedback").textContent="Terminó el plazo breve. Pulse «Leer la frase» para usar la frase de seguridad.";
      return;
    }
    el("time").textContent=seconds ? (short ? "Respuesta breve · "+left+" s" :
      "Solicitud · "+seconds+" s") : "Comprobando vigencia…";
    if (!seconds) {
      if (!running) el("read").disabled=true;
      void checkApproval();
      return;
    }
    expiryTimer=setTimeout(showTime,1000);
  }
  function displayPrompt(brief) {
    short=brief;
    if (!brief) disarm();
    el("settings").hidden=!short || window.location?.protocol!=="https:";
    el("follow").checked=enabled();
    el("strong").hidden=!short;
    el("read").textContent=short ? "Responder con voz" : "Leer la frase";
    el("phrase").textContent=short ? "«Sí, adelante, ejecuta la prueba», «Por supuesto, adelante, hazlo» o «Sí, Neo, dale caña ahora»." :
      (proposal.attempts ? proposal.phrase : "");
    el("feedback").textContent=!proposal.attempts ? "Intentos de voz agotados." :
      short ? briefHint() : "Revise la operación. Pulse «Leer la frase» y léala completa.";
    el("read").hidden=!proposal.attempts;
    showTime();
  }
  el("strong").onclick=()=>{ if (!running && proposal) { disarm(); displayPrompt(false); } };
  el("stop").onclick=()=>cancel?.();

  async function inspect() {
    if (inspecting || running || !pending || proposal) return;
    const epoch=generation;
    inspecting=true;
    try {
      if (secureLink()) throw new Error("Complete esta solicitud en Android. Para la próxima petición por voz, abra primero el HUD seguro.");
      if (!lastStatus.audio_ready || !lastStatus.audio_registered || lastStatus.hud_linked===false)
        throw new Error("Este panel aún no verifica la voz. La autorización sigue pendiente en su dispositivo vinculado.");
      if (!usable()) throw new Error(secureHint);
      const key=await keyStore();
      if (!key) throw new Error("Este navegador no tiene la clave del perfil de voz.");
      const p=await exchange(key,{action:"inspect"});
      if (epoch!==generation || !p.pending) return;
      if (p.request_id && p.request_id!==lastStatus.request_id) return;
      const now=Date.now();
      proposal={...p,deadline:now+(p.seconds ?? 0)*1000,briefDeadline:now+(p.reply_seconds ?? 0)*1000};
      const messages=document.getElementById("messages");
      const atEnd=messages.scrollHeight-messages.clientHeight-messages.scrollTop<24;
      el("action").textContent=p.summary ? p.summary[0].toUpperCase()+p.summary.slice(1) : p.label;
      if (p.summary) {
        el("command").textContent=p.label;
        el("details").hidden=false;
      }
      displayPrompt(Boolean(p.attempts && p.short_reply));
      if (atEnd) messages.scrollTop=messages.scrollHeight;
      maybeListen();
    } catch (e) {
      if (epoch===generation) el("feedback").textContent=e.message;
    } finally {
      if (epoch===generation) inspecting=false;
    }
  }

  async function read(automatic=false) {
    if (running || listening || document.getElementById("send-btn").disabled) return;
    if (automatic !== true) window.unlockAudioPlayback?.();
    disarm();
    if (!recovering && !reading && !proposal?.attempts) { await inspect(); return; }
    const epoch=generation;
    const original=proposal;
    const brief=short;
    let submitted=false;
    running=el("read").disabled=el("restart").disabled=el("strong").disabled=true;
    let pcm,span;
    try {
      if (recovering) { await recoverEnrollment(epoch); return; }
      resetAudioQueue();
      el("settings").hidden=true;
      el("feedback").textContent="Preparando el micrófono…";
      ({pcm,span}=await capture(epoch,brief));
      if (epoch!==generation || document.hidden) return;
      el("feedback").textContent="Comprobando frase e identidad en NEO…";
      if (reading) {
        if (reading.reading===4 || reading.relink) await keyStore(candidate);
        if (epoch!==generation) return;
        const value=await exchange(invitation,{action:"sample",code:reading.code,pcm:b64(pcm)},true);
        if (epoch!==generation) return;
        if (value.paired) finishEnrollment();
        else showReading(value);
      } else {
        const key=await keyStore();
        if (epoch!==generation || original!==proposal) return;
        const rawMode = document.getElementById("speak-select")?.value || "none";
        const speakMode = ["none", "browser", "speaker", "both"].includes(rawMode) ? rawMode : "none";
        const wantsBrowser = (brief && automatic === true) || ["browser", "both"].includes(speakMode);
        const wantsSpeaker = ["speaker", "both"].includes(speakMode);
        const speak = wantsBrowser;
        const play=speak ? window.receiptPlayer?.() : null;
        submitted=true;
        const result=await exchange(key,{action:brief?"reply":"verify",digest:original.digest,
          pcm:b64(pcm),speak,speak_mode:wantsSpeaker?(wantsBrowser?"both":"speaker"):(wantsBrowser?"browser":"none")});
        if (result.audio_url && !document.hidden) play?.(result.audio_url);
        if (epoch===generation) {
          el("feedback").textContent="Comprobando el resultado de la operación…";
          void checkApproval();
        }
      }
    } catch (e) {
      if (epoch===generation) {
        if (reading && e instanceof ConnectionError) {
          await recoverEnrollment(epoch);
          return;
        }
        if (original && original===proposal) {
          if (Number.isInteger(e.attempts)) original.attempts=e.attempts;
          displayPrompt(brief && !submitted && Date.now()<original.briefDeadline);
        }
        el("feedback").textContent=e.name==="NotAllowedError" ? "Permita el micrófono en este navegador." : e.message;
        if (brief && !submitted && short)
          el("feedback").textContent+=" No se envió audio. Pulse «Responder con voz» para reintentar.";
        else if (original && submitted && Number.isInteger(e.attempts)) {
          if (brief && span) el("feedback").textContent+=" Voz detectada ≈ "+span.toFixed(1).replace(".",",")+" s.";
          el("feedback").textContent+=e.attempts ?
            " Pulse «Leer la frase» y lea la frase de seguridad con su tono habitual. Intentos restantes · "+e.attempts :
            " Intentos de voz agotados.";
        }
        if (reading?.relink && e.message.includes("Genere otro código")) el("read").hidden=true;
        if (reading?.reading===4) el("restart").hidden=false;
        if (original && submitted) void checkApproval();
      }
    } finally {
      pcm?.fill(0);
      if (epoch===generation) running=el("read").disabled=el("restart").disabled=el("strong").disabled=false;
    }
  }

  el("read").onclick=read;
  document.addEventListener("visibilitychange",()=>{
    if (document.hidden) disarm();
    if (document.hidden && running) reset();
    if (!document.hidden) void checkApproval();
  });
  window.addEventListener("pagehide",reset);
  window.ownerMic={
    reset,
    beginTurn(spoken,mode="browser") {
      disarm();
      manualReason="";
      if (spoken && !["both","browser"].includes(mode)) {
        manualReason="Para abrir el micrófono tras la pregunta, seleccione «Voz en navegador» en la próxima prueba.";
        return;
      }
      if (spoken && !pending && !enrolling && !document.hidden && enabled() &&
          window.location?.protocol==="https:") {
        if (!el("panel").hidden) reset();
        turn={};
        return turn;
      }
    },
    followup(id,active) {
      if (!active || active!==turn || !id || document.hidden || !enabled()) return;
      Object.assign(turn,{id,ended:Date.now()});
      maybeListen();
    },
    interrupted(active) {
      if (active && active===turn) manualOnly("No pude confirmar el final del audio del navegador.");
    },
    startTurnAudio,
    stopTurnAudio,
    finishTurnAudio,
    sealTurnAudio,
    canPreAuth,
    getTurnAudioDiag:()=>lastTurnDiag,
    busy:()=>running,
    handleMic(){
      if (!pending && !enrolling) return false;
      if (running) { cancel?.(); return true; }
      if (!enrolling || (!el("read").hidden && (reading || recovering))) void read();
      return true;
    },
    update(status,sid){
      if (currentSession!==sid || (pending && lastStatus.request_id!==status.request_id)) reset();
      currentSession=sid;
      lastStatus=status;
      el("open").hidden=!status.audio_ready || status.waiting;
      el("open").textContent=status.secure_hud ? "Voz · Abrir HTTPS" :
        (status.hud_linked===false && status.audio_registered ? "Vincular navegador" :
          status.audio_registered ? "Mi voz" : "Vincular mi voz");
      if (!status.challenge_required) {
        if (pending) reset();
        return;
      }
      if (enrolling || (!pending && !el("panel").hidden)) reset();
      pending=true;
      el("panel").hidden=false;
      if (!running) el("title").textContent="Autorización pendiente";
      el("notice").textContent=status.mobile && status.mobile_received ?
        "Solicitud recibida por Android" : "";
      void inspect();
    }
  };
})();
