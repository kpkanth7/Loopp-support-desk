const assert = require("node:assert/strict");
const { test } = require("node:test");
const {
  getAzureVoicePreference, setAzureVoicePreference,
  playbackUtterance, previewUtterance, professionalPlaybackVoices,
  setSpeechVoicePreference, startVoice, suggestedPlaybackVoices,
} = require("../app/voice.ts");

test("live voice rejects short noise and playback echo while accepting an interruption", async (t) => {
  const packets = [], captions = [], transcripts = [], delivery = [];
  const american = { name: "Samantha", voiceURI: "american", lang: "en-US", localService: true };
  const british = { name: "Daniel", voiceURI: "british", lang: "en-GB", localService: true };
  const novelty = { name: "Boing", voiceURI: "novelty", lang: "en-US", localService: true, default: true };
  let availableVoices = [novelty, american, british];
  let utterance;
  const storage = new Map();
  let socket, processor, time = 0;
  const audioNode = { connect: (node) => node };

  t.mock.method(performance, "now", () => time);
  Object.defineProperty(navigator, "mediaDevices", {
    configurable: true,
    value: { getUserMedia: async () => ({ getTracks: () => [] }) },
  });
  Object.assign(globalThis, {
    window: {
      localStorage: {
        getItem: (key) => storage.get(key),
        setItem: (key, value) => storage.set(key, value),
        removeItem: (key) => storage.delete(key),
      },
      speechSynthesis: {
        cancel() {},
        getVoices: () => availableVoices,
        speak: (speech) => { utterance = speech; speech.onstart(); },
      },
    },
    location: new URL("https://desk.test"),
    SpeechSynthesisUtterance: class {},
    AudioContext: class {
      audioWorklet = { addModule: async () => {} };
      resume = async () => {};
      createMediaStreamSource = () => audioNode;
      createGain = () => ({ ...audioNode, gain: {} });
      close = async () => {};
    },
    AudioWorkletNode: class {
      port = {};
      connect = audioNode.connect;
      constructor() { processor = this; }
    },
    WebSocket: class {
      static OPEN = 1;
      readyState = 1;
      constructor() { socket = this; }
      send(packet) { packets.push(packet); }
      close() {}
    },
  });

  const voice = await startVoice(true, {
    ready() {}, level() {}, error: assert.fail,
    caption: (value) => captions.push(value),
    final: (value) => transcripts.push(value),
  });
  t.after(() => voice.stop());

  function frames(count, amplitude = 0) {
    const samples = Int16Array.from({ length: 960 }, (_, n) => n % 2 ? amplitude : -amplitude);
    for (let n = 0; n < count; n++) {
      time += 40;
      processor.port.onmessage({ data: samples.buffer });
    }
  }

  function receive(type, id, text) {
    socket.onmessage({ data: JSON.stringify({ type, id, text }) });
  }

  receive("ready");
  frames(30);
  frames(2, 2400);
  frames(15);
  assert.deepEqual(packets, []);

  voice.speak("Understood. Let me know if you need anything else.", (kind) => delivery.push(kind));
  assert.equal(utterance.voice, american);
  assert.equal(utterance.lang, "en-US");
  frames(12, 1300);
  assert.deepEqual(delivery, ["speech_started"]);
  assert.deepEqual(packets, []);

  frames(7, 2400);
  voice.speak("A queued reply during capture.", (kind) => delivery.push(kind));
  frames(25);
  assert.equal(packets.at(-1), "commit");
  receive("committed", "echo");
  receive("partial", "echo", "Understood");
  receive("final", "echo", "Understood.");
  assert.deepEqual(transcripts, []);
  assert.equal(captions.at(-1), "");

  setSpeechVoicePreference(british.voiceURI);
  voice.speak("Here is the answer to your invoice question.", (kind) => delivery.push(kind));
  assert.equal(utterance.voice, british);
  assert.equal(utterance.lang, "en-GB");
  frames(12, 2400);
  frames(21);
  assert.equal(packets.filter((packet) => packet === "commit").length, 1);
  frames(6, 2400);
  frames(25);
  assert.equal(packets.filter((packet) => packet === "commit").length, 2);
  receive("final", "customer", "What does that mean?");
  assert.deepEqual(transcripts, []);
  receive("committed", "customer");
  receive("final", "customer", "What does that mean?");
  assert.deepEqual(transcripts, ["What does that mean?"]);
  assert.deepEqual(delivery, ["speech_started", "speech_interrupted", "speech_started", "speech_interrupted"]);

  frames(7, 2400);
  frames(25);
  receive("committed", "filler");
  receive("final", "filler", "Uh, um.");
  assert.deepEqual(transcripts, ["What does that mean?"]);

  availableVoices = [novelty, american];
  assert.equal(playbackUtterance(window.speechSynthesis, "Preview", british.voiceURI).voice, american);
  assert.equal(playbackUtterance(window.speechSynthesis, "Preview", novelty.voiceURI).voice, american);
  voice.speak("Here’s the status of your case.", () => {});
  assert.equal(utterance.voice, american);
});

test("the picker recognizes standard English voices from common browser platforms", () => {
  const names = [
    ["Microsoft David - English (United States)", "en-US"],
    ["Google UK English Female", "en-GB"],
    ["en-us-x-tpf-local", "en-US"],
    ["Samantha (Premium)", "en-US"],
    ["Bad News", "en-US"],
    ["Eddy (English (United Kingdom))", "en-GB"],
    ["Microsoft Hortense - French (France)", "fr-FR"],
  ];
  const voices = names.map(([name, lang]) => ({ name, lang, voiceURI: name }));
  assert.deepEqual(professionalPlaybackVoices({ getVoices: () => voices }), voices.slice(0, 4));
});

test("a named preview requires the same voice identity and never falls back", (t) => {
  const original = globalThis.SpeechSynthesisUtterance;
  globalThis.SpeechSynthesisUtterance = class {};
  t.after(() => { globalThis.SpeechSynthesisUtterance = original; });
  const daniel = { name: "Daniel", voiceURI: "british", lang: "en-GB", localService: true };
  const samantha = { name: "Samantha", voiceURI: "american", lang: "en-US", localService: true };
  const freshDaniel = { ...daniel };
  let current = [samantha, freshDaniel];
  const synth = { getVoices: () => current };
  assert.equal(previewUtterance(synth, "Greeting", daniel).voice, freshDaniel);
  assert.equal(previewUtterance(synth, "Greeting", daniel).lang, "en-GB");
  assert.equal(playbackUtterance(synth, "Reply", daniel.voiceURI).voice, freshDaniel);
  assert.equal(previewUtterance(synth, "Greeting").voice, samantha);

  const conflicting = { ...samantha, voiceURI: daniel.voiceURI };
  current = [samantha, conflicting, freshDaniel];
  assert.deepEqual(suggestedPlaybackVoices(synth, daniel.voiceURI), [samantha]);
  assert.equal(previewUtterance(synth, "Greeting", daniel), undefined);
  assert.equal(playbackUtterance(synth, "Reply", daniel.voiceURI).voice, samantha);

  current = [samantha, conflicting];
  assert.equal(previewUtterance(synth, "Greeting", daniel), undefined);
  current = [samantha];
  assert.equal(previewUtterance(synth, "Greeting", daniel), undefined);

  current = [samantha, freshDaniel];
  globalThis.SpeechSynthesisUtterance = class {
    set voice(_) {}
    get voice() { return null; }
  };
  assert.equal(previewUtterance(synth, "Greeting", daniel), undefined);
});

test("the shortlist deduplicates speaker variants and keeps a saved variant", () => {
  const voices = [
    ["Samantha", "en-US"], ["Daniel", "en-GB"], ["Daniel (Premium)", "en-GB"],
    ["Alex", "en-US"], ["Karen", "en-AU"], ["Moira", "en-IE"],
  ].map(([name, lang]) => ({ name, lang, voiceURI: name, default: name === "Samantha" }));
  const synth = { getVoices: () => voices };
  assert.deepEqual(suggestedPlaybackVoices(synth, "").map((voice) => voice.name), ["Samantha", "Daniel", "Karen", "Moira"]);
  assert.deepEqual(suggestedPlaybackVoices(synth, "Daniel (Premium)").map((voice) => voice.name), ["Daniel (Premium)", "Samantha", "Karen", "Moira"]);
  assert.deepEqual(suggestedPlaybackVoices({ getVoices: () => voices.slice(0, 3) }, "").map((voice) => voice.name), ["Samantha", "Daniel"]);
});

test("Azure playback stops on speech and discards audio that arrives after interruption", async (t) => {
  let socket, processor, time = 0, resolveFetch, signal;
  const spoken = [], starts = [], stops = [], errors = [], delivery = [];
  const audioNode = { connect: (node) => node };
  const nextTick = () => new Promise((resolve) => setImmediate(resolve));
  const saved = new Map();
  const profiles = [{ id: "jenny" }, { id: "ryan" }];

  t.mock.method(performance, "now", () => time);
  t.mock.method(globalThis, "fetch", (_, options) => {
    signal = options.signal;
    assert.equal(JSON.parse(options.body).voice, "ryan");
    return new Promise((resolve) => { resolveFetch = resolve; });
  });
  Object.defineProperty(navigator, "mediaDevices", {
    configurable: true,
    value: { getUserMedia: async () => ({ getTracks: () => [] }) },
  });
  Object.assign(globalThis, {
    window: { localStorage: { getItem: (key) => saved.get(key), setItem: (key, value) => saved.set(key, value) } },
    location: new URL("https://desk.test"),
    AudioContext: class {
      audioWorklet = { addModule: async () => {} };
      resume = async () => {};
      createMediaStreamSource = () => audioNode;
      createGain = () => ({ ...audioNode, gain: {} });
      close = async () => {};
      decodeAudioData = async (audio) => audio;
      createBufferSource = () => ({
        connect() {}, disconnect() {},
        start() { starts.push(true); },
        stop() { stops.push(true); },
      });
    },
    AudioWorkletNode: class {
      port = {};
      connect = audioNode.connect;
      constructor() { processor = this; }
    },
    WebSocket: class {
      static OPEN = 1;
      readyState = 1;
      constructor() { socket = this; }
      send() {}
      close() {}
    },
  });

  const voice = await startVoice(true, {
    ready() {}, level() {}, caption() {}, error: assert.fail,
    final: (value) => spoken.push(value),
    playbackError: (value) => errors.push(value),
  }, true);
  t.after(() => voice.stop());

  function frames(count, amplitude = 0) {
    const samples = Int16Array.from({ length: 960 }, (_, i) => i % 2 ? -amplitude : amplitude);
    for (let i = 0; i < count; i++) {
      time += 40;
      processor.port.onmessage({ data: samples.buffer });
    }
  }
  function receive(type, id, text) {
    socket.onmessage({ data: JSON.stringify({ type, id, text }) });
  }
  function speak(id) {
    voice.speak("Here is the reply about your invoice.", (kind) => delivery.push(kind), {
      id, voice: getAzureVoicePreference(profiles.map((profile) => ({ ...profile }))),
    });
  }

  assert.equal(getAzureVoicePreference(profiles), "jenny");
  setAzureVoicePreference("ryan");
  receive("ready");
  speak("first");
  frames(5, 2400);
  assert.equal(signal.aborted, true);
  resolveFetch(new Response("old audio"));
  await nextTick();
  assert.deepEqual(starts, []);
  frames(25);
  receive("committed", "first");
  receive("final", "first", "Can I ask about a refund?");
  assert.deepEqual(spoken, ["Can I ask about a refund?"]);

  speak("second");
  resolveFetch(new Response("audio"));
  await nextTick();
  assert.deepEqual(delivery, ["speech_started"]);
  frames(2, 2400); // A short burst must pass without cutting the reply.
  frames(8, 200);
  assert.deepEqual(stops, []);
  frames(3, 800); // Quiet speech and a single 40 ms gap.
  frames(1, 200);
  assert.deepEqual(stops, []);
  frames(2, 800);
  assert.deepEqual(stops, [true]);
  assert.deepEqual(delivery, ["speech_started", "speech_interrupted"]);
  frames(25);
  receive("committed", "second");
  receive("final", "second", "What about the date?");
  assert.deepEqual(spoken, ["Can I ask about a refund?", "What about the date?"]);

  speak("third");
  resolveFetch(new Response(JSON.stringify({ detail: "Speech allowance exhausted." }), { status: 429 }));
  await nextTick();
  assert.deepEqual(errors, ["Speech allowance exhausted."]);
  frames(5, 2400);
  frames(25);
  receive("committed", "third");
  receive("final", "third", "Can you show me the receipt?");
  assert.equal(spoken.at(-1), "Can you show me the receipt?");
});
