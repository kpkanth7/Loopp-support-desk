// Both microphone transports submit finalized text through the normal chat endpoint.
type Result = { isFinal: boolean; [index: number]: { transcript: string } };
type Recognition = {
  continuous: boolean;
  interimResults: boolean;
  lang: string;
  start(): void;
  abort(): void;
  onresult:
    | ((event: { resultIndex: number; results: ArrayLike<Result> }) => void)
    | null;
  onspeechstart: (() => void) | null;
  onerror: ((event: { error: string }) => void) | null;
  onend: (() => void) | null;
};
type RecognitionWindow = Window & {
  SpeechRecognition?: new () => Recognition;
  webkitSpeechRecognition?: new () => Recognition;
};
type Listeners = {
  caption: (text: string) => void;
  final: (text: string) => void;
  interrupt: () => void;
  level: (value: number) => void;
  ready: () => void;
  error: (message: string) => void;
};
type Delivery = (
  kind: "speech_started" | "speech_finished" | "speech_interrupted",
) => void;
export type Voice = {
  stop: () => void;
  speak: (text: string, delivery: Delivery) => void;
  silence: () => void;
};

export async function startVoice(
  live: boolean,
  listeners: Listeners,
): Promise<Voice> {
  const synth = window.speechSynthesis;
  if (!synth)
    throw new Error(
      "Speech playback is unavailable in this browser. You can continue in chat.",
    );
  const win = window as RecognitionWindow;
  const Recognizer = win.SpeechRecognition || win.webkitSpeechRecognition;
  if (!live && !Recognizer)
    throw new Error(
      "Fixture voice uses browser dictation. Try Chrome or use chat.",
    );
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: { echoCancellation: true, noiseSuppression: true },
  });
  let ctx: AudioContext | undefined,
    socket: WebSocket | undefined,
    recognition: Recognition | undefined;
  let ended = false,
    speaking = false,
    lastVoice = 0,
    loudFrames = 0,
    active = false,
    ready = false;
  let preRoll: ArrayBuffer[] = [];
  const seen = new Set<string>();
  const partial = new Map<string, string>();
  let delivering: Delivery | undefined;
  const silence = () => {
    delivering?.("speech_interrupted");
    delivering = undefined;
    synth.cancel();
    speaking = false;
  };
  const stop = () => {
    if (ended) return;
    ended = true;
    silence();
    recognition?.abort();
    socket?.close();
    stream.getTracks().forEach((track) => track.stop());
    if (ctx && ctx.state !== "closed") void ctx.close();
    listeners.level(0);
  };
  const fail = (message: string) => {
    if (!ended) {
      stop();
      listeners.error(message);
    }
  };
  const markReady = () => {
    ready = true;
    listeners.ready();
  };
  try {
    ctx = new AudioContext({ sampleRate: 24000 });
    await ctx.audioWorklet.addModule("/mic.js");
    await ctx.resume();
    const input = ctx.createMediaStreamSource(stream);
    const processor = new AudioWorkletNode(ctx, "loopp-mic");
    const mute = ctx.createGain();
    mute.gain.value = 0;
    input.connect(processor).connect(mute).connect(ctx.destination);
    if (live) {
      const url = new URL("/api/voice", location.href);
      url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
      if (process.env.NODE_ENV === "development") url.port = "8000";
      socket = new WebSocket(url);
      socket.onerror = () =>
        fail("The microphone connection failed. You can continue in chat.");
      socket.onclose = () =>
        fail("Voice session ended. Reconnect the microphone to continue.");
      socket.onmessage = (e) => {
        const msg = JSON.parse(e.data);
        if (msg.type === "ready") markReady();
        if (msg.type === "partial") {
          partial.set(msg.id, (partial.get(msg.id) || "") + msg.text);
          listeners.caption(partial.get(msg.id) || "");
        }
        if (msg.type === "final" && !seen.has(msg.id)) {
          seen.add(msg.id);
          partial.delete(msg.id);
          listeners.final(msg.text);
        }
        if (msg.type === "error") fail(msg.text);
      };
    } else if (Recognizer) {
      recognition = new Recognizer();
      recognition.continuous = true;
      recognition.interimResults = true;
      recognition.lang = "en-US";
      recognition.onresult = (e) => {
        const drafts: string[] = [];
        for (let i = e.resultIndex; i < e.results.length; i++) {
          const r = e.results[i];
          if (r.isFinal) listeners.final(r[0].transcript);
          else drafts.push(r[0].transcript);
        }
        listeners.caption(drafts.join(" "));
      };
      recognition.onerror = (e) => {
        if (e.error !== "no-speech" && e.error !== "aborted")
          fail(
            "Browser dictation is unavailable (" +
              e.error +
              "). You can continue in chat.",
          );
      };
      recognition.onend = () => {
        if (!ended)
          fail(
            "Dictation ended. Reconnect the microphone or continue in chat.",
          );
      };
      recognition.start();
      markReady();
    }
    processor.port.onmessage = (e) => {
      if (ended || !ready) return;
      const buf = e.data as ArrayBuffer;
      const samples = new Int16Array(buf);
      let sum = 0;
      for (const n of samples) sum += (n / 32768) ** 2;
      const rms = Math.sqrt(sum / samples.length);
      listeners.level(Math.min(1, rms * 12));
      const now = performance.now();
      if (rms > (speaking ? 0.038 : 0.019)) {
        loudFrames++;
        lastVoice = now;
      } else loudFrames = 0;
      if (!active) {
        preRoll.push(buf);
        if (preRoll.length > 6) preRoll.shift();
        if (loudFrames < 2) return;
        active = true;
        silence();
        listeners.interrupt();
        if (socket?.readyState === WebSocket.OPEN)
          for (const piece of preRoll) socket.send(piece);
        preRoll = [];
      } else if (socket?.readyState === WebSocket.OPEN) socket.send(buf);
      if (active && now - lastVoice > 500) {
        active = false;
        if (socket?.readyState === WebSocket.OPEN) socket.send("commit");
      }
    };
    return {
      stop,
      silence,
      speak(text, delivery) {
        if (ended) return;
        const utterance = new SpeechSynthesisUtterance(text);
        utterance.lang = "en-US";
        utterance.rate = 1;
        const voice = synth
          .getVoices()
          .find((v) => v.localService && v.lang === "en-US");
        if (voice) utterance.voice = voice;
        utterance.onstart = () => {
          speaking = true;
          delivering = delivery;
          delivery("speech_started");
        };
        utterance.onend = () => {
          if (delivering === delivery) {
            delivery("speech_finished");
            delivering = undefined;
          }
          speaking = synth.speaking;
        };
        utterance.onerror = (e) => {
          if (e.error !== "canceled" && e.error !== "interrupted")
            fail(
              "Speech playback is unavailable on this device. Your answer is in chat.",
            );
        };
        synth.speak(utterance);
      },
    };
  } catch (error) {
    stop();
    throw error;
  }
}
