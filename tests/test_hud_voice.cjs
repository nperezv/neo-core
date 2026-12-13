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
