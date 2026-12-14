// No real browser permission, microphone, user key or network required.
const { readFileSync } = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const test = require("node:test");
const { webcrypto, randomBytes } = require("node:crypto");
const source = readFileSync(path.join(__dirname, "../src/neo_core/ui/owner-mic.js"),"utf8");

function harness() {
  const nodes = {}, calls = [];
  const node = id => nodes[id] ??= {hidden:false, value:"", textContent:"", focus(){}};
  const metrics={opened:0, closed:0, stored:null, details:0, checked:0};
  const code=randomBytes(32);
  let browserKey;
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
    const result={nonce:data.nonce};
    if (data.action==="start") browserKey=Buffer.from(data.transport,"base64");
    if (data.action==="sample" || data.action==="start") {
      const reading=(data.action==="start"?0:Number(data.code))+1;
      if (reading<5) Object.assign(result,{reading,code:String(reading),phrase:"Lectura "+reading});
      else result.paired=true;
    } else if (data.action==="inspect") {
      Object.assign(result,{pending:true,digest:"demo",attempts:3,label:"echo 4",phrase:"FRASE"});
      metrics.details++;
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
    crypto:webcrypto,TextEncoder,TextDecoder,URL,Blob,btoa,atob,fetch:exchange,
    resetAudioQueue(){},voiceNote(){},checkApproval(){metrics.checked++;}, listening:false,
    indexedDB:{open(){const req={result:database()};queueMicrotask(()=>req.onsuccess());return req;}},
    navigator:{mediaDevices:{async getUserMedia(){metrics.opened++;return {
      getTracks:()=>[{stop(){metrics.closed++;}}]};}}},
    AudioContext:class {
      constructor(){this.sampleRate=48000;this.audioWorklet={async addModule(){}};}
      async resume(){} async close(){}
      createMediaStreamSource(){return {connect(n){for(let i=0;i<100;i++)
        n.port.onmessage({data:new Float32Array(4800).fill(.25)});},disconnect(){}};}
    },
    AudioWorkletNode:class {constructor(){this.port={close(){}};}disconnect(){}},
    setTimeout,clearTimeout,document:{getElementById:node,addEventListener(){}},
    addEventListener(){},isSecureContext:true
  });
  env.window=env;
  vm.runInContext(source,env);
  return {env,node,calls,metrics,code};
}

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
