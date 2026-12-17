// No real browser permission, microphone, user key or network required.
const { readFileSync } = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const test = require("node:test");
const { webcrypto, randomBytes } = require("node:crypto");
const source = readFileSync(path.join(__dirname, "../src/neo_core/ui/owner-mic.js"),"utf8");

function harness(fourthReplies=[], options={}) {
  const nodes = {}, calls = [];
  const node = id => nodes[id] ??= {hidden:false, value:"", textContent:"", focus(){},
    toggleAttribute(name,value){this[name]=value;}};
  const metrics={opened:0, closed:0, stored:null, details:0, checked:0,actions:[]};
  const code=randomBytes(32);
  let browserKey, enrollment, progress, paired=false;
  function database(){
    return {
      close(){},
      transaction(){
        const tx={
          objectStore:()=>({
            put(key){metrics.stored=key;return {result:"hud"};},
            get(){return {result:metrics.stored};}
          })
        };
        queueMicrotask(()=>tx.oncomplete());
        return tx;
      }
    };
  }
  async function exchange(url,req) {
    calls.push(url);
    assert.ok(url.startsWith("/v1/approvals/voice?session_id=hud_main"));
    const secret=url.includes("pairing=true") ? code : browserKey;
    const key=await webcrypto.subtle.importKey("raw",secret,"AES-GCM",false,["encrypt","decrypt"]);
    const enc=new TextEncoder();
    const raw=await webcrypto.subtle.decrypt({name:"AES-GCM",iv:req.body.subarray(0,12),
      additionalData:enc.encode("neo.owner.pcm.1.request")},key,req.body.subarray(12));
    const data=JSON.parse(new TextDecoder().decode(raw));
    assert.equal(data.session,"hud_main");
    metrics.actions.push(data.action);
    const result={nonce:data.nonce};
    if (data.action==="start") {
      browserKey=Buffer.from(data.transport,"base64");
      enrollment=data.enrollment;
      assert.equal(enrollment.length,32);
    }
    if (url.includes("pairing=true")) {
      if (paired) return {ok:false,status:403};
      assert.equal(data.enrollment,enrollment);
    }
    if (data.action==="sample" || data.action==="start") {
      const reading=(data.action==="start"?0:Number(data.code))+1;
      if (reading===5 && fourthReplies.length) Object.assign(result,fourthReplies.shift());
      else if (reading<5) Object.assign(result,{reading,code:String(reading),phrase:"Lectura "+reading});
      else result.paired=paired=true;
      if (result.reading) progress={...result};
    } else if (data.action==="progress") {
      assert.equal(data.pcm,undefined);
      Object.assign(result,progress,{nonce:data.nonce});
    } else if (data.action==="inspect") {
      if (!paired) return {ok:false,status:403};
      Object.assign(result,{pending:true,digest:"demo",attempts:3,label:"echo 4",phrase:"FRASE",
        seconds:119,reply_seconds:35},
        options.proposal);
      metrics.details++;
    } else if (data.action==="reply") {
      assert.equal(data.digest,"demo");
      metrics.replyBytes=Buffer.from(data.pcm,"base64").length;
      assert.ok(metrics.replyBytes < 8*32000);
      if (options.retry) Object.assign(result,{retry:"No pude verificar la voz.",attempts:2});
      else {
        result.settled=true;
        if (data.speak) result.audio_url="/v1/voice/clips/number.mp3";
      }
    } else {
      assert.equal(data.action,"verify");
      assert.equal(data.digest,"demo");
      assert.equal(Buffer.from(data.pcm,"base64").length,320000);
      result.settled=true;
      if (data.speak) result.audio_url="/v1/voice/clips/number.mp3";
    }
    const iv=randomBytes(12);
    const out=await webcrypto.subtle.encrypt({name:"AES-GCM",iv,
      additionalData:enc.encode("neo.owner.pcm.1.response")},key,enc.encode(JSON.stringify(result)));
    return {ok:true,arrayBuffer:async()=>new Uint8Array(Buffer.concat([iv,Buffer.from(out)]))};
  }
  const env = vm.createContext({
    crypto:webcrypto,TextEncoder,TextDecoder,URL,Blob,btoa,atob,fetch:exchange,AbortController,
    resetAudioQueue(){},voiceNote(){},checkApproval(){metrics.checked++;}, listening:false,
    receiptPlayer(){return url=>{metrics.clip=url;};},
    localStorage:{getItem(){return options.follow?"on":null;},setItem(k,v){options.follow=v==="on";}},
    location:{protocol:"https:"},
    indexedDB:{open(){const req={result:database()};queueMicrotask(()=>req.onsuccess());return req;}},
    navigator:{mediaDevices:{async getUserMedia(){metrics.opened++;return {
      getTracks:()=>[{stop(){metrics.closed++;}}]};}}},
    AudioContext:class {
      constructor(){this.sampleRate=48000;this.audioWorklet={async addModule(){}};}
      async resume(){} async close(){}
      createMediaStreamSource(){return {connect(n){
        const reply=metrics.opened===5 && options.proposal?.short_reply;
        if (options.capture && metrics.opened>=5) return options.capture(n);
        for(let i=0;i<(reply?44:100);i++)
          n.port.onmessage({data:new Float32Array(4800).fill(reply && i>=34?0:.25)});
      },disconnect(){}};}
    },
    AudioWorkletNode:class {constructor(){this.port={close(){}};}disconnect(){}},
    setTimeout(fn,ms){return setTimeout(fn,ms).unref();},clearTimeout,
    document:{getElementById:node,addEventListener(k,f){this[k]=f;}},
    addEventListener(){},isSecureContext:true
  });
  env.window=env;
  vm.runInContext(source,env);
  return {env,node,calls,metrics,code};
}

const delay = ms => new Promise(r=>setTimeout(r,ms));
async function followHarness({spoken=true, follow=true, allowed=true, retry=false}={}) {
  const options={follow,proposal:{request_id:"abc",short_reply:allowed,
    summary:"calcular 275 por 48 en el entorno aislado"},retry};
  const h=harness([],options);
  const {env,node,metrics,code}=h;
  const hud=env.ownerMic;
  hud.update({audio_ready:true},"hud_main");
  await node("owner-open").onclick();
  node("owner-key").value=code.toString("base64url");
  await node("owner-start").onclick();
  for(let i=1;i<=4;i++) await node("owner-read").onclick();
  hud.update({audio_registered:true,audio_ready:true},"hud_main");
  const turn=hud.beginTurn(spoken);
  const state={challenge_required:true,audio_ready:true,audio_registered:true,request_id:"abc"};
  hud.update(state,"hud_main");
  for(let i=0;i<100 && !node("owner-phrase").textContent;i++) await delay(5);
  assert.equal(metrics.opened,4);
  return {...h,options,turn,hud,state};
}

test("una sola respuesta tras la reproducción, incluso con sondeo concurrente",async()=>{
  const {hud,turn,metrics,state,node}=await followHarness();
  assert.match(node("owner-phrase").textContent,/adelante/);
  hud.followup("abc",turn);
  hud.update(state,"hud_main");
  for(let i=0;i<150 && metrics.checked<2;i++) await delay(6);
  assert.equal(metrics.actions.at(-1),"reply");
  assert.equal(metrics.clip,"/v1/voice/clips/number.mp3");
  assert.equal(metrics.opened,5);
  assert.equal(metrics.closed,5);
  hud.followup("abc",turn);
  await delay(350);
  assert.equal(metrics.opened,5);
});

test("el rechazo de voz breve ofrece la frase completa sin volver a escuchar",async()=>{
  const {hud,turn,metrics,node}=await followHarness({retry:true});
  hud.followup("abc",turn);
  for(let i=0;i<150 && node("owner-phrase").textContent!=="FRASE";i++) await delay(6);
  assert.equal(node("owner-phrase").textContent,"FRASE");
  assert.match(node("owner-feedback").textContent,/Voz detectada ≈ 3,4 s/);
  assert.match(node("owner-feedback").textContent,/Intentos restantes · 2/);
  assert.match(node("owner-time").textContent,/Solicitud/);
  assert.equal(metrics.opened,5);
  node("speak-select").value="browser";
  await node("owner-read").onclick();
  assert.equal(metrics.actions.at(-1),"verify");
  assert.equal(metrics.clip,"/v1/voice/clips/number.mp3");
});

test("activar en la tarjeta solo arma la siguiente orden dictada, con Android desconectado",async()=>{
  const {hud,turn,metrics,state,node,options}=await followHarness({follow:false});
  hud.update({...state,mobile:true,mobile_received:false},"hud_main");
  assert.equal(node("owner-settings").hidden,false);
  assert.equal(node("owner-follow").checked,false);
  assert.match(node("owner-feedback").textContent,/desactivada/);
  assert.match(node("owner-time").textContent,/Respuesta breve/);
  assert.equal(node("owner-notice").textContent,"");
  assert.equal(node("owner-action").textContent,"Calcular 275 por 48 en el entorno aislado");
  assert.equal(node("owner-details").hidden,false);
  assert.equal(node("owner-command").textContent,"echo 4");
  node("owner-follow").checked=true;
  node("owner-follow").onchange();
  assert.match(node("owner-feedback").textContent,/próxima/);
  hud.followup("abc",turn);
  assert.equal(metrics.opened,4);
  hud.update({audio_ready:true,audio_registered:true},"hud_main");
  options.proposal.request_id="new";
  const next=hud.beginTurn(true,"browser");
  hud.followup("new",next);
  hud.update({...state,mobile:true,request_id:"new"},"hud_main");
  for(let i=0;i<200 && metrics.checked<2;i++) await delay(6);
  assert.equal(metrics.opened,5);
  assert.equal(metrics.closed,5);
  assert.equal(metrics.actions.at(-1),"reply");
});

test("un clic seguido de silencio no gasta el intento y queda disponible la respuesta manual",async()=>{
  const {hud,turn,node,metrics,options,env}=await followHarness();
  const packet=(n,amplitude,seconds)=>n.port.onmessage({data:new Float32Array(
    Math.round(48000*seconds)).fill(amplitude)});
  options.capture=n=>{
    packet(n,.8,.01);
    packet(n,0,4.1);
  };
  hud.followup("abc",turn);
  for(let i=0;i<200 && metrics.closed<5;i++) await delay(6);
  assert.equal(metrics.closed,5);
  assert.equal(metrics.actions.includes("reply"),false);
  assert.match(node("owner-feedback").textContent,/No se envió audio/);
  assert.equal(node("owner-read").textContent,"Responder con voz");
  assert.equal(node("owner-panel")["data-listening"],false);
  options.capture=async n=>{
    assert.match(node("owner-title").textContent,/Escuchando/);
    assert.equal(node("owner-panel")["data-listening"],true);
    packet(n,.8,.01);
    packet(n,0,1.3);
    await delay(1);
    packet(n,.013,3.8);
    packet(n,0,1.1);
  };
  node("speak-select").value="browser";
  await node("owner-read").onclick();
  assert.ok(metrics.replyBytes>6*32000);
  assert.equal(metrics.actions.filter(action=>action==="reply").length,1);
  assert.equal(metrics.clip,"/v1/voice/clips/number.mp3");
  assert.equal(metrics.closed,6);
  assert.equal(env.ownerMic.busy(),false);
});

test("el aviso explica un audio interrumpido y no deja armado el micrófono",async()=>{
  const {hud,turn,node,metrics}=await followHarness();
  hud.interrupted(turn);
  hud.followup("abc",turn);
  await delay(360);
  assert.equal(metrics.opened,4);
  assert.match(node("owner-feedback").textContent,/final del audio/);
  assert.match(node("owner-feedback").textContent,/Responder con voz/);
});

test("un sondeo durante la escucha no borra el aviso ni impide detenerla",async()=>{
  const {hud,turn,node,metrics,options,state}=await followHarness();
  options.capture=()=>{};
  hud.followup("abc",turn);
  for(let i=0;i<200 && metrics.opened<5;i++) await delay(6);
  hud.update(state,"hud_main");
  assert.equal(node("owner-title").textContent,"Escuchando…");
  node("owner-stop").onclick();
  for(let i=0;i<100 && hud.busy();i++) await delay(5);
  assert.equal(metrics.closed,5);
  assert.equal(node("owner-title").textContent,"Autorización pendiente");
  assert.equal(metrics.actions.includes("reply"),false);
  assert.match(node("owner-feedback").textContent,/No se envió audio/);
});

test("sin permiso, petición nueva y visible y comprobación actualizada no hay escucha",async()=>{
  const cases=await Promise.all([
    followHarness({spoken:false}), followHarness({follow:false}), followHarness({allowed:false}),
    followHarness(),followHarness(),followHarness(),followHarness(),followHarness(),
  ]);
  cases.forEach((h,i)=>{
    h.hud.followup(i===3?"other":"abc",h.turn);
    if(i===4) h.hud.reset();
    if(i===5) h.options.proposal={pending:false}; // approved on Android
    if(i===6) {
      h.env.document.hidden=true;
      h.env.document.visibilitychange();
      h.env.document.hidden=false;
    }
    if(i===7) h.node("owner-strong").onclick();
  });
  await delay(500);
  for (const h of cases) assert.equal(h.metrics.opened,4);
});

test("el registro cifra cuatro lecturas, la quinta usa el micrófono del panel sin dictado",async()=>{
  const {env,node,calls,metrics,code}=harness();
  const hud=env.ownerMic;
  hud.update({audio_ready:true},"hud_main");
  assert.equal(hud.handleMic(),false);
  node("owner-open").onclick();
  node("owner-key").value=code.toString("base64url");
  await node("owner-start").onclick();
  for(let i=1;i<=4;i++) {
    assert.equal(node("owner-phrase").textContent,"Lectura "+i);
    await node("owner-read").onclick();
  }
  assert.equal(metrics.stored.extractable,false);
  assert.equal(metrics.opened,4);
  const state={challenge_required:true,audio_ready:true,audio_registered:true,mobile:true};
  hud.update(state,"hud_main");
  for(let i=0;i<100 && !node("owner-phrase").textContent;i++) await new Promise(r=>setTimeout(r,5));
  assert.equal(node("owner-phrase").textContent,"FRASE");
  assert.equal(metrics.opened,4);
  hud.update({...state,mobile_received:true},"hud_main");
  assert.match(node("owner-notice").textContent,/recibida/);
  assert.equal(hud.handleMic(),true);
  for(let i=0;i<100 && hud.busy();i++) await new Promise(r=>setTimeout(r,5));
  assert.equal(metrics.checked,2);
  assert.equal(metrics.opened,5);
  assert.equal(metrics.closed,5);
  assert.equal(calls.length,7);
  hud.update({waiting:false,audio_ready:true,audio_registered:true},"hud_main");
  assert.equal(hud.handleMic(),false);
  assert.equal(node("owner-open").textContent,"Mi voz");
  await node("owner-open").onclick();
  assert.match(node("owner-feedback").textContent,/Vínculo comprobado/);
  assert.equal(metrics.opened,5);
});

async function failedCheck(reply) {
  const h=harness([reply]);
  const {env,node,metrics,code}=h;
  env.ownerMic.update({audio_ready:true},"hud_main");
  await node("owner-open").onclick();
  node("owner-key").value=code.toString("base64url");
  await node("owner-start").onclick();
  for(let i=1;i<=4;i++) await node("owner-read").onclick();
  assert.equal(metrics.checked,0);
  assert.equal(node("owner-restart").hidden,false);
  return h;
}

test("una muestra aislada requiere una nueva lectura y otra comprobación",async()=>{
  const {node,metrics}=await failedCheck({reading:2,repair:true,code:"3",phrase:"Corregir"});
  assert.match(node("owner-title").textContent,/Repetir la muestra 2/);
  assert.equal(node("owner-phrase").textContent,"Corregir");
  await node("owner-read").onclick();
  assert.equal(node("owner-phrase").textContent,"Lectura 4");
  assert.equal(metrics.checked,0);
  await node("owner-read").onclick();
  assert.equal(metrics.checked,1);
  assert.equal(metrics.opened,6);
  assert.equal(metrics.closed,6);
  assert.equal(node("owner-restart").hidden,true);
});

test("se puede repetir solo la cuarta o reiniciar con la invitación en memoria",async()=>{
  const retry=await failedCheck({retry:"Conservo las tres muestras"});
  assert.match(retry.node("owner-feedback").textContent,/Conservo/);
  assert.equal(retry.node("owner-phrase").textContent,"Lectura 4");
  await retry.node("owner-read").onclick();
  assert.equal(retry.metrics.checked,1);
  assert.equal(retry.metrics.opened,5);

  const {node,metrics}=await failedCheck({retry:"Reintente"});
  assert.equal(node("owner-key").value,"");
  await node("owner-restart").onclick();
  assert.equal(node("owner-phrase").textContent,"Lectura 1");
  assert.equal(node("owner-restart").hidden,true);
  assert.equal(metrics.opened,4);
  assert.equal(metrics.checked,0);
  await node("owner-close").onclick();
  assert.equal(node("owner-panel").hidden,true);
});

test("un fallo durante la reparación conserva la muestra a repetir y el reinicio avisa si caducó el código",async()=>{
  const h=await failedCheck({reading:2,repair:true,code:"3",phrase:"Corregir"});
  const {env,node,metrics}=h;
  const realFetch=env.fetch;
  let mode="retry-repair";
  env.fetch=async(url,req)=>{
    if (mode==="retry-repair") {
      mode="ok";
      const enc=new TextEncoder();
      const key=await webcrypto.subtle.importKey("raw",h.code,"AES-GCM",false,["encrypt","decrypt"]);
      const plain=await webcrypto.subtle.decrypt(
        {name:"AES-GCM",iv:req.body.subarray(0,12),additionalData:enc.encode("neo.owner.pcm.1.request")},
        key,req.body.subarray(12));
      const {nonce}=JSON.parse(new TextDecoder().decode(plain));
      const iv=randomBytes(12);
      const out=await webcrypto.subtle.encrypt(
        {name:"AES-GCM",iv,additionalData:enc.encode("neo.owner.pcm.1.response")},
        key,enc.encode(JSON.stringify({nonce,retry:"No entendí la frase"})));
      return {ok:true,arrayBuffer:async()=>new Uint8Array(Buffer.concat([iv,Buffer.from(out)]))};
    }
    if (mode==="expired") return {ok:false,status:403};
    return realFetch(url,req);
  };
  await node("owner-read").onclick();
  assert.match(node("owner-title").textContent,/Repetir la muestra 2/);
  assert.match(node("owner-feedback").textContent,/No entendí la frase/);
  assert.equal(node("owner-phrase").textContent,"Corregir");
  assert.equal(node("owner-restart").hidden,false);
  mode="expired";
  await node("owner-restart").onclick();
  assert.match(node("owner-feedback").textContent,/10 minutos/);
  assert.equal(metrics.checked,0);
  await node("owner-close").onclick();
  assert.equal(node("owner-panel").hidden,true);
});

function loseReply(h) {
  const exchange=h.env.fetch;
  h.env.fetch=async(...args)=>{
    h.env.fetch=exchange;
    await exchange(...args);
    throw new TypeError("response lost");
  };
}

test("recupera el inicio, una muestra, la reparación y el alta sin reenviar audio",async()=>{
  const h=harness([{reading:2,repair:true,code:"3",phrase:"Corregir"}]);
  const {env,node,metrics,code}=h;
  env.ownerMic.update({audio_ready:true},"hud_main");
  await node("owner-open").onclick();
  node("owner-key").value=code.toString("base64url");
  loseReply(h);
  await node("owner-start").onclick();
  for (const phrase of ["Lectura 1","Lectura 2","Lectura 3","Lectura 4","Corregir","Lectura 4"]) {
    assert.equal(node("owner-phrase").textContent,phrase);
    assert.equal(metrics.checked,0);
    loseReply(h);
    await node("owner-read").onclick();
  }
  assert.equal(metrics.opened,6);
  assert.equal(metrics.closed,6);
  assert.equal(metrics.actions.filter(a=>a==="sample").length,6);
  assert.equal(metrics.actions.filter(a=>a==="progress").length,7);
  assert.equal(metrics.actions.at(-1),"inspect");
  assert.equal(metrics.checked,1);
  assert.equal(node("owner-panel").hidden,true);
});

test("recuperar tras un corte largo consulta el estado sin abrir el micro ni vincular",async()=>{
  const {env,node,metrics}=await failedCheck({retry:"Reintente"});
  const normal=env.fetch;
  env.fetch=async()=>{throw new TypeError("offline");};
  await node("owner-read").onclick();
  assert.equal(node("owner-read").textContent,"Recuperar registro");
  assert.equal(node("owner-phrase").textContent,"");
  assert.equal(metrics.opened,5);
  env.fetch=normal;
  await node("owner-read").onclick();
  assert.equal(metrics.opened,5);
  assert.equal(metrics.checked,0);
  assert.equal(metrics.actions.at(-1),"progress");
  assert.equal(node("owner-phrase").textContent,"Lectura 4");
  assert.equal(node("owner-read").textContent,"Leer la frase");
  await node("owner-read").onclick();
  assert.equal(metrics.checked,1);
});

test("una respuesta final truncada exige verificar la clave local antes de anunciar el alta",async()=>{
  const {env,node,metrics}=await failedCheck({retry:"Reintente"});
  const normal=env.fetch;
  env.fetch=async(...args)=>{
    env.fetch=normal;
    await normal(...args);
    return {ok:true,arrayBuffer:async()=>new Uint8Array(20)};
  };
  await node("owner-read").onclick();
  assert.deepEqual(metrics.actions.slice(-3),["sample","progress","inspect"]);
  assert.equal(metrics.checked,1);
  assert.equal(metrics.opened,5);
});

test("al cancelar durante la recuperación una respuesta tardía no reabre el panel",async()=>{
  const {env,node,metrics}=await failedCheck({retry:"Reintente"});
  const normal=env.fetch;
  let release;
  const wait=new Promise(resolve=>{release=resolve;});
  let markStarted;
  const started=new Promise(resolve=>{markStarted=resolve;});
  let sent=false;
  env.fetch=async(...args)=>{
    if (!sent) { sent=true; throw new TypeError("offline"); }
    markStarted();
    await wait;
    return normal(...args);
  };
  const request=node("owner-read").onclick();
  await started;
  node("owner-close").onclick();
  release();
  await request;
  assert.equal(node("owner-panel").hidden,true);
  assert.equal(node("owner-phrase").textContent,"");
  assert.equal(metrics.checked,0);
  assert.equal(metrics.closed,metrics.opened);
});

test("si las referencias son incompatibles no insiste con la cuarta lectura",async()=>{
  const {node,env,metrics}=await failedCheck({restart_required:true});
  assert.match(node("owner-title").textContent,/muestras iniciales/);
  assert.equal(node("owner-phrase").textContent,"");
  assert.equal(node("owner-read").hidden,true);
  assert.equal(env.ownerMic.handleMic(),true);
  assert.equal(metrics.opened,4);
  await node("owner-restart").onclick();
  assert.equal(node("owner-phrase").textContent,"Lectura 1");
  assert.equal(node("owner-read").hidden,false);
  assert.equal(metrics.checked,0);
});

test("un código caducado al leer la cuarta nunca equivale a un alta",async()=>{
  const {env,node,metrics}=await failedCheck({retry:"Reintente"});
  env.fetch=async()=>({ok:false,status:403});
  await node("owner-read").onclick();
  assert.equal(metrics.checked,0);
  assert.equal(node("owner-read").hidden,true);
  assert.match(node("owner-feedback").textContent,/10 minutos/);
});

test("el acceso HTTP señala el mismo HUD por HTTPS sin aceptar códigos ni abrir audio",async()=>{
  const {env,node,calls,metrics}=harness();
  const hud=env.ownerMic;
  const state={audio_ready:true,waiting:false,secure_hud:"https://10.20.30.40:8443"};
  hud.update(state,"hud_main");
  assert.equal(node("owner-open").hidden,false);
  await node("owner-open").onclick();
  assert.equal(node("owner-secure").href,"https://10.20.30.40:8443/");
  assert.equal(node("owner-pair").hidden,true);
  assert.equal(hud.handleMic(),false);
  hud.update({...state,waiting:true,challenge_required:true,mobile:true},"hud_main");
  assert.equal(hud.handleMic(),true);
  assert.match(node("owner-feedback").textContent,/Android/);
  assert.equal(metrics.opened,0);
  assert.deepEqual(calls,[]);
});

test("sin alta o contexto protegido nunca convierte un sí dictado en una prueba de voz",()=>{
  const {env,node,calls,metrics}=harness();
  env.isSecureContext=false;
  env.ownerMic.update({challenge_required:true,audio_ready:true,audio_registered:true},"hud_main");
  assert.equal(env.ownerMic.handleMic(),true);
  assert.match(node("owner-feedback").textContent,/HTTPS/);
  assert.equal(metrics.opened,0);
  assert.deepEqual(calls,[]);
});

test("solicita audio limpio sin DSP del navegador y remuestrea 44.1 kHz sin aliasing",async()=>{
  const {env,node,metrics,code}=harness();
  let constraints=null;
  env.navigator.mediaDevices.getUserMedia=async c=>{
    constraints=c;
    metrics.opened++;
    return {getTracks:()=>[{stop(){metrics.closed++;}}]};
  };
  let capturedPcm="";
  const BaseCtx=env.AudioContext;
  env.AudioContext=class extends BaseCtx {
    constructor(){super(); this.sampleRate=44100;}
    createMediaStreamSource(){return {connect(n){
      const total=44100*4;
      const buf=new Float32Array(total);
      for(let i=0;i<total;i++) buf[i]=0.4*Math.sin(2*Math.PI*400*i/44100);
      n.port.onmessage({data:buf});
      n.port.onmessage({data:new Float32Array(48510).fill(0)});
    },disconnect(){}};}
  };
  const origBtoa=env.btoa;
  env.btoa=s=>{if(s.length>1000)capturedPcm=s; return origBtoa(s);};
  env.ownerMic.update({audio_ready:true},"hud_main");
  await node("owner-open").onclick();
  node("owner-key").value=code.toString("base64url");
  await node("owner-start").onclick();
  await node("owner-read").onclick();
  assert.deepEqual(JSON.parse(JSON.stringify(constraints)),{
    audio:{channelCount:1,echoCancellation:false,noiseSuppression:false,autoGainControl:false}
  });
  assert.equal(metrics.actions.at(-1),"sample");
  const bytes=Buffer.from(capturedPcm,"latin1");
  assert.equal(bytes.length,Math.floor((44100*4+48510)*16000/44100)*2);
  let peak=0;
  for(let i=0;i<400;i++) peak=Math.max(peak,Math.abs(bytes.readInt16LE(i*2)));
  assert.ok(peak>10000 && peak<15000);
});

test("captura PCM paralelo de la orden cifrado y ligado al texto con cierre limpio",async()=>{
  const {env,node,metrics,code}=harness();
  env.ownerMic.update({audio_ready:true},"hud_main");
  await node("owner-open").onclick();
  node("owner-key").value=code.toString("base64url");
  await node("owner-start").onclick();
  for(let i=0;i<4;i++) await node("owner-read").onclick();
  env.ownerMic.update({audio_ready:true,audio_registered:true,hud_linked:true},"hud_main");

  const openedBefore=metrics.opened;
  env.ownerMic.startTurnAudio();
  await new Promise(r=>setTimeout(r,25));
  assert.equal(metrics.opened,openedBefore+1);
  const pcm=env.ownerMic.finishTurnAudio();
  assert.equal(env.ownerMic.getTurnAudioDiag(),"ok");
  assert.equal(metrics.closed,metrics.opened);
  assert.ok(pcm && typeof pcm.subarray==="function" && pcm.length>32000);

  const promptText="Neo ejecuta una prueba de Python que imprima 275 por 48";
  const sealedB64=await env.ownerMic.sealTurnAudio(pcm,promptText);
  assert.ok(sealedB64.length>100);
  const packet=Buffer.from(sealedB64,"base64");
  const key=metrics.stored;
  const enc=new TextEncoder();
  const clear=await webcrypto.subtle.decrypt(
    {name:"AES-GCM",iv:packet.subarray(0,12),additionalData:enc.encode("neo.owner.pcm.1.request")},
    key,
    packet.subarray(12),
  );
  const decoded=JSON.parse(new TextDecoder().decode(clear));
  assert.equal(decoded.action,"command");
  assert.equal(decoded.session,"hud_main");
  const digest=Array.from(
    new Uint8Array(await webcrypto.subtle.digest("SHA-256",enc.encode(promptText))),
    b=>b.toString(16).padStart(2,"0"),
  ).join("");
  assert.equal(decoded.prompt_sha256,digest);
  assert.ok(Buffer.from(decoded.pcm,"base64").length>32000);
});
