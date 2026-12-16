// Run with node --test tests/test_hud_voice.cjs. No microphone or browser permissions.
const { readFileSync } = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const test = require("node:test");
const html = readFileSync(path.join(__dirname, "../src/neo_core/ui/index.html"), "utf8");
const source = html.split("<script>")[1].split("</script>")[0];

function setup() {
  const events = [];
  const nodes = {};
  const node = id => nodes[id] ??= {
    value: "", disabled: false, addEventListener(name, fn) { this[name] = fn; },
    classList: { add() {}, remove() {} },
    requestSubmit() { events.push(node("prompt-input").value); },
    pause() { this.paused = true; }, removeAttribute() {},
    play() { this.paused = false; return Promise.resolve(); },
  };
  let rec;
  const env = vm.createContext({
    document: { getElementById: node },
    window: { SpeechRecognition: class {
      constructor() { rec = this; }
      start() { this.onstart(); }
      stop() { this.onend(); }
    } },
    performance: { now: () => 1500 },
    localStorage: { getItem() {}, removeItem() {}, setItem() {} }, setInterval() {},
  });
  vm.runInContext(source.replace(/\n    refreshAll\(\);\s+setInterval/, "\n    setInterval"), env);
  return { events, node, env,
    start() { env.toggleMic(); return rec; },
    say(text, final) { rec.onresult({ results: [{0: { transcript: text }, isFinal: final}] }); },
  };
}

test("solo arma el turno dictado al terminar el audio de su propia petición",async()=>{
  for (const mode of ["after", "before", "interrupted", "typed", "failed"]) {
    const t=setup();
    const {env,node}=t;
    const started=[], followed=[];
    env.window.ownerMic={
      busy:()=>false,handleMic:()=>false,
      beginTurn(spoken) { started.push(spoken); return spoken?"current":null; },
      followup(id,turn) { followed.push([id,turn]); },
    };
    env.appendMsg=()=>{};
    env.createLiveBubble=()=>({setText(){},setMeta(){}});
    env.refreshAll=async()=>{};
    env.TextDecoder=TextDecoder;
    const audio=node("neo-audio");
    const event=event=>({value:new TextEncoder().encode("data: "+JSON.stringify(event)+"\n\n")});
    let i=0;
    env.fetch=async()=>({ok:true,body:{getReader:()=>({async read(){
      if(i++===0) return event({type:"audio",url:"/test.mp3"});
      if(i===2) {
        audio.onplaying();
        if(mode==="before") audio.onended();
        if(mode==="interrupted") env.resetAudioQueue();
        if(mode==="failed") audio.onerror();
        assert.deepEqual(followed,[]);
        return event({type:"done",followup_id:"one",reply:"¿Procedo?"});
      }
      return {done:true};
    }})}});
    if(mode==="typed") node("prompt-input").value="Ejecutar prueba";
    else {
      const rec=t.start();
      t.say("Ejecutar prueba",true);
      rec.onend();
    }
    await node("chat-form").submit({preventDefault(){}});
    assert.deepEqual(started,[mode!=="typed"]);
    if(mode!=="before") assert.deepEqual(followed,[]);
    audio.onended();
    audio.onended();
    assert.deepEqual(followed,["after","before"].includes(mode)?[["one","current"]]:[]);
  }
});

test("el resultado de voz no se reproduce en otra conversación ni en modo silencio",()=>{
  const {env,node}=setup();
  const audio=node("neo-audio");
  const player=env.receiptPlayer();
  const url="/v1/voice/clips/verified.mp3";
  node("speak-select").value="none";
  player(url);
  assert.equal(audio.src,undefined);
  node("speak-select").value="both";
  player("https://example.invalid/");
  assert.equal(audio.src,undefined);
  player(url);
  assert.equal(audio.src,url);
  env.resetAudioQueue();
  player(url+"?stale");
  assert.equal(audio.src,url);
});

test("el panel recibe una sola vez el resultado de una autorización externa", async () => {
  const {env} = setup();
  const receipts = new Map();
  const messages = [];
  env.sessionStorage = {
    getItem: key => receipts.get(key),
    setItem: (key, value) => receipts.set(key, value),
  };
  env.appendMsg = (who, message) => messages.push([who, message]);
  let state = {waiting: true};
  env.fetch = async url => {
    assert.equal(url, "/v1/approvals/status?session_id=hud_main");
    return {ok: true, json: async () => state};
  };
  await env.checkApproval();
  assert.deepEqual(messages, []);
  state = {waiting: false, receipt: "once", message: "El resultado es 4."};
  await env.checkApproval();
  await env.checkApproval();
  assert.deepEqual(messages, [["neo", "El resultado es 4."]]);
});

test("el sondeo previo a la pregunta no oculta la solicitud recién creada",async()=>{
  const {env}=setup();
  const seen=[];
  env.window.ownerMic={update:s=>seen.push(s.request_id)};
  let release, calls=0;
  env.fetch=async()=>{
    const id=++calls;
    if (id===1) await new Promise(resolve=>{release=resolve;});
    return {ok:true,json:async()=>({request_id:id===1?"":"fresh",waiting:id>1})};
  };
  const stale=env.checkApproval();
  await env.checkApproval();
  await env.checkApproval();
  release();
  await stale;
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(seen,["","fresh"]);
});

test("un sí parcial nunca se envía, incluso si hay dos eventos finales", () => {
  const t = setup();
  const r = t.start();
  assert.equal(r.interimResults, true);
  t.say("sí", false);
  assert.equal(t.node("voice-status").textContent, "sí");
  assert.equal(t.node("prompt-input").value, "");
  t.say("sí, pero mañana", true);
  t.say("sí, pero mañana", true);
  assert.deepEqual(t.events, []);
  r.onspeechend();
  r.onend();
  r.onend();
  assert.deepEqual(t.events, ["sí, pero mañana"]);
});

test("cancelación, error, borrador y respuesta en curso", () => {
  for (const kind of ["partial", "error", "draft", "busy"]) {
    const t = setup();
    t.node("send-btn").disabled = kind === "busy";
    if (kind === "draft") t.node("prompt-input").value = "borrador";
    const r = t.start();
    t.say("sí", kind !== "partial");
    if (kind === "error") r.onerror({error:"network"});
    r.onend();
    assert.deepEqual(t.events, []);
    if (kind === "draft") assert.equal(t.node("prompt-input").value, "borrador");
  }
});

test("playing mide un único inicio y el micrófono corta la reproducción anterior", () => {
  const t = setup();
  const audio = t.node("neo-audio");
  const timing = { start: 1300, generation: 0, ack: true, source: "fin del habla detectado" };
  t.env.playStreamUrl("/local", timing);
  assert.equal(timing.firstAudio, undefined);
  audio.onplaying();
  assert.equal(timing.firstAudio, 200);
  assert.match(t.node("voice-status").textContent, /200 ms/);
  t.start();
  assert.equal(audio.paused, true);
  t.env.timingMark(timing, "answer");
  assert.equal(timing.answer, undefined);
});

test("el dictado continuo conserva tramos ya cerrados aunque haya pausas y otro tramo interino", async () => {
  const t = setup();
  const r = t.start();
  assert.equal(r.continuous, true);
  r.stop = () => r.onend();
  const seg1 = Object.assign([{ transcript: "sí me gustaría" }], { isFinal: true });
  const seg2 = Object.assign([{ transcript: "la receta completa" }], { isFinal: true });
  const seg3 = Object.assign([{ transcript: "y los" }], { isFinal: false });
  r.onresult({ results: [seg1, seg2] });
  assert.equal(t.node("voice-status").textContent, "sí me gustaría la receta completa");
  // Resuming speech cancels any pause cutoff; trailing interim text never wipes earlier finalized speech.
  r.onspeechstart();
  r.onresult({ results: [seg1, seg2, seg3] });
  assert.equal(t.node("voice-status").textContent, "sí me gustaría la receta completa y los");
  r.onend();
  assert.deepEqual(t.events, ["sí me gustaría la receta completa"]);
});
