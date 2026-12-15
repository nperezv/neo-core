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

  async function exchange(key,fields,pairing=false) {
    const nonce = randomId();
    const sid = currentSession;
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const data = bytes(JSON.stringify({
      ...fields,nonce,session:sid,enrollment:pairing ? enrollment : undefined
    }));
    const encrypted = new Uint8Array(await crypto.subtle.encrypt({
      name:"AES-GCM",iv,additionalData:bytes("neo.owner.pcm.1.request")
    },key,data));
    data.fill(0);
    const packet = new Uint8Array(12+encrypted.length);
    packet.set(iv); packet.set(encrypted,12);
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
    if (value.retry) throw new Error(value.retry);
    return value;
  }

  async function capture(epoch) {
    const ctx = new AudioContext();
    let stream, source, node, timeout, url;
    const parts=[];
    try {
      await ctx.resume();
      stream=await navigator.mediaDevices.getUserMedia({audio:{channelCount:1,echoCancellation:true}});
      if (epoch!==generation || document.hidden) throw new Error("Lectura cancelada.");
      const code="class NeoPCM extends AudioWorkletProcessor { process(inputs) { "+
        "const x=inputs[0]?.[0]; if(x) this.port.postMessage(x.slice()); return true; }}"+
        "registerProcessor('neo-pcm',NeoPCM);";
      url=URL.createObjectURL(new Blob([code],{type:"text/javascript"}));
      await ctx.audioWorklet.addModule(url);
      if (epoch!==generation || document.hidden) throw new Error("Lectura cancelada.");
      source=ctx.createMediaStreamSource(stream);
      node=new AudioWorkletNode(ctx,"neo-pcm",{numberOfOutputs:0});
      let total=0, lastSound=0;
      const rate=ctx.sampleRate;
      await new Promise((resolve,reject)=>{
        cancel=()=>reject(new Error("Lectura cancelada."));
        timeout=setTimeout(()=>reject(new Error("No he recibido audio continuo.")),13000);
        node.port.onmessage=({data})=>{
          parts.push(data);
          total+=data.length;
          if (data.some(x=>Math.abs(x)>0.025)) lastSound=total;
          if (total>=rate*10 || (lastSound>=rate*4 && total-lastSound>rate*1.25)) resolve();
        };
        el("feedback").textContent="Escuchando… Lea ahora la frase completa.";
        source.connect(node);
      });
      const floats=new Float32Array(total);
      let offset=0;
      for (const part of parts) { floats.set(part,offset); offset+=part.length; }
      // Average source frames to 16 kHz, signed mono little-endian PCM.
      const pcm=new Uint8Array(Math.floor(total*16000/rate)*2);
      const view=new DataView(pcm.buffer);
      for (let i=0; i<pcm.length/2; i++) {
        const a=Math.floor(i*rate/16000), b=Math.max(a+1,Math.floor((i+1)*rate/16000));
        let v=0;
        for (let k=a;k<b;k++) v+=floats[k];
        view.setInt16(2*i,Math.round(Math.max(-1,Math.min(1,v/(b-a)))*32767),true);
      }
      floats.fill(0);
      return pcm;
    } finally {
      clearTimeout(timeout);
      cancel=null;
      stream?.getTracks().forEach(t=>t.stop());
      source?.disconnect(); node?.disconnect(); node?.port.close();
      if (url) URL.revokeObjectURL(url);
      parts.forEach(part=>part.fill(0));
      await ctx.close();
    }
  }

  function reset() {
    generation++;
    cancel?.();
    pending=enrolling=running=inspecting=false;
    reading=invitation=candidate=proposal=enrollment=null;
    recovering=false;
    el("read").textContent="Leer la frase";
    el("key").value="";
    for (const id of ["panel","pair","read","restart","close","secure"]) el(id).hidden=true;
    for (const id of ["start","read","restart"]) el(id).disabled=false;
    for (const id of ["feedback","phrase","action","notice"]) el(id).textContent="";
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
    el("title").textContent=value.repair ? "Repetir la muestra "+value.reading :
      "Registrar mi voz · Lectura "+value.reading+" de 4";
    el("feedback").textContent=value.repair ?
      "La muestra "+value.reading+" difiere de las demás. Conservo las otras dos. Lea la nueva frase y después haremos otra comprobación." :
      "Pulse «Leer la frase». Cuando vea «Escuchando», lea en 5 a 7 segundos, con el mismo tono y distancia al micrófono.";
  }

  function finishEnrollment() {
    reset();
    el("open").hidden=true;
    voiceNote("Voz vinculada a este navegador, señor.");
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
      if (e.status===403 && reading?.reading===4) {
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
    if (lastStatus.audio_registered) {
      const epoch=generation;
      el("title").textContent="Identidad de voz";
      if (!usable()) { el("feedback").textContent=secureHint; return; }
      try {
        const key=await keyStore();
        if (epoch!==generation) return;
        if (!key) throw new Error("Vínculo ausente");
        await exchange(key,{action:"inspect"});
        if (epoch===generation) el("feedback").textContent="Vínculo comprobado. El micrófono está cerrado. Cuando NEO pida autorización, púlselo para leer la frase.";
      } catch {
        if (epoch===generation) el("feedback").textContent="No se ha podido validar el vínculo de este navegador. Compruebe la conexión y use la misma dirección y perfil con los que registró su voz.";
      }
      return;
    }
    enrolling=true;
    el("title").textContent="Vincular la voz de este navegador";
    el("notice").textContent="NEO formará un perfil con tres muestras de su voz y lo comprobará con una cuarta frase. El audio viaja cifrado al servidor. Solo se guardan las muestras numéricas.";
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

  async function inspect() {
    if (inspecting || running || !pending || proposal) return;
    const epoch=generation;
    inspecting=true;
    try {
      if (secureLink()) throw new Error("Complete esta solicitud en Android. Para la próxima petición por voz, abra primero el HUD seguro.");
      if (!lastStatus.audio_ready || !lastStatus.audio_registered)
        throw new Error("Este panel aún no verifica la voz. La autorización sigue pendiente en su dispositivo vinculado.");
      if (!usable()) throw new Error(secureHint);
      const key=await keyStore();
      if (!key) throw new Error("Este navegador no tiene la clave del perfil de voz.");
      const p=await exchange(key,{action:"inspect"});
      if (epoch!==generation || !p.pending) return;
      proposal=p;
      el("action").textContent=p.label;
      el("phrase").textContent=p.attempts ? p.phrase : "";
      el("feedback").textContent=p.attempts ? "Revise la operación. Pulse el micrófono y lea la frase." :
        "Intentos de voz agotados. Sigue disponible la huella.";
      el("read").hidden=!p.attempts;
    } catch (e) {
      if (epoch===generation) el("feedback").textContent=e.message;
    } finally {
      if (epoch===generation) inspecting=false;
    }
  }

  async function read() {
    if (running || listening || document.getElementById("send-btn").disabled) return;
    if (!recovering && !reading && !proposal?.attempts) { await inspect(); return; }
    const epoch=generation;
    const original=proposal;
    running=el("read").disabled=el("restart").disabled=true;
    let pcm;
    try {
      if (recovering) { await recoverEnrollment(epoch); return; }
      resetAudioQueue();
      el("feedback").textContent="Preparando el micrófono…";
      pcm=await capture(epoch);
      if (epoch!==generation || document.hidden) return;
      el("feedback").textContent="Comprobando frase e identidad en NEO…";
      if (reading) {
        if (reading.reading===4) await keyStore(candidate);
        if (epoch!==generation) return;
        const value=await exchange(invitation,{action:"sample",code:reading.code,pcm:b64(pcm)},true);
        if (epoch!==generation) return;
        if (value.paired) finishEnrollment();
        else showReading(value);
      } else {
        const key=await keyStore();
        if (epoch!==generation || original!==proposal) return;
        await exchange(key,{action:"verify",digest:original.digest,pcm:b64(pcm)});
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
        el("feedback").textContent=e.name==="NotAllowedError" ? "Permita el micrófono en este navegador." : e.message;
        if (reading?.reading===4) el("restart").hidden=false;
        if (original && !reading && e.message.includes("agotaron")) {
          proposal.attempts=0;
          el("read").hidden=true;
        }
      }
    } finally {
      pcm?.fill(0);
      if (epoch===generation) running=el("read").disabled=el("restart").disabled=false;
    }
  }

  el("read").onclick=read;
  document.addEventListener("visibilitychange",()=>{
    if (document.hidden && running) reset();
    if (!document.hidden) void checkApproval();
  });
  window.addEventListener("pagehide",reset);
  window.ownerMic={
    reset,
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
        (status.audio_registered ? "Mi voz" : "Vincular mi voz");
      if (!status.challenge_required) {
        if (pending) reset();
        return;
      }
      if (enrolling || (!pending && !el("panel").hidden)) reset();
      pending=true;
      el("panel").hidden=false;
      el("title").textContent="Autorización pendiente";
      el("notice").textContent=status.mobile ?
        (status.mobile_received ? "Solicitud recibida por Android" : "Esperando conexión con la app de Android…") : "";
      void inspect();
    }
  };
})();
