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
  const node = id => nodes[id] ??= {hidden:false, value:"", textContent:"", focus(){}};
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
      Object.assign(result,{pending:true,digest:"demo",attempts:3,label:"echo 4",phrase:"FRASE"},
        options.proposal);
      metrics.details++;
    } else if (data.action==="reply") {
      assert.equal(data.digest,"demo");
      assert.ok(Buffer.from(data.pcm,"base64").length < 8*32000);
      if (options.retry) result.retry="No pude verificar la voz.";
      else {
        result.settled=true;
        if (data.speak) result.audio_url="/v1/voice/clips/number.mp3";
      }
    } else {
      assert.equal(data.action,"verify");
      assert.equal(data.digest,"demo");
      assert.equal(Buffer.from(data.pcm,"base64").length,320000);
      result.settled=true;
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
        for(let i=0;i<(reply?44:100);i++)
          n.port.onmessage({data:new Float32Array(4800).fill(reply && i>=34?0:.25)});
      },disconnect(){}};}
    },
    AudioWorkletNode:class {constructor(){this.port={close(){}};}disconnect(){}},
    setTimeout,clearTimeout,document:{getElementById:node,addEventListener(k,f){this[k]=f;}},
    addEventListener(){},isSecureContext:true
  });
  env.window=env;
  vm.runInContext(source,env);
  return {env,node,calls,metrics,code};
}

const delay = ms => new Promise(r=>setTimeout(r,ms));
async function followHarness({spoken=true, follow=true, allowed=true, retry=false}={}) {
  const options={follow,proposal:{request_id:"abc",short_reply:allowed},retry};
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
  assert.equal(metrics.opened,5);
  await node("owner-read").onclick();
  assert.equal(metrics.actions.at(-1),"verify");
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
