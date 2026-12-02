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
  level: (value: number) => void;
  ready: () => void;
  error: (message: string) => void;
  playbackError?: (message: string) => void;
};
type Delivery = (
  kind: "speech_started" | "speech_finished" | "speech_interrupted",
) => void;
export type Voice = {
  stop: () => void;
  speak: (text: string, delivery: Delivery, reply?: { id: string; voice: string }) => void;
  silence: () => void;
};

const playbackTailMs = 400;
const turnSilenceMs = 950;
const idleVoiceLevel = 0.019;
const fillerOnly = /^(?:uh+|um+|hmm+|erm+|ah+)(?: (?:uh+|um+|hmm+|erm+|ah+))*$/;

const voicePreferenceKey = "loopp.playbackVoice";
const azurePreferenceKey = "loopp.azurePlaybackVoice";
const playbackLanguage = "en-US";
const standardAppleVoice = /^(?:Alex|Allison|Ava|Daniel|Fiona|Joelle|Karen|Lee|Moira|Oliver|Rishi|Samantha|Serena|Susan|Tessa|Tom|Veena)(?: \((?:Enhanced|Premium)\))?$/i;
const standardBrowserVoice = /^(?:Microsoft |(?:Google|Chrome OS)\b.*\bEnglish\b|English(?: \(.*\))?$|en(?:-|$))/i;
let temporaryVoice: string | undefined;
let temporaryAzureVoice: string | undefined;

export function getAzureVoicePreference(voices: { id: string }[]) {
  let saved = temporaryAzureVoice;
  try { saved ??= window.localStorage.getItem(azurePreferenceKey) ?? undefined; } catch {}
  return voices.find((voice) => voice.id === saved)?.id ?? voices[0]?.id ?? "";
}

export function setAzureVoicePreference(id: string) {
  try {
    window.localStorage.setItem(azurePreferenceKey, id);
    temporaryAzureVoice = undefined;
  } catch {
    temporaryAzureVoice = id;
  }
}

export function getSpeechVoicePreference() {
  if (temporaryVoice !== undefined) return temporaryVoice;
  try {
    return window.localStorage.getItem(voicePreferenceKey) ?? "";
  } catch {
    return "";
  }
}

export function setSpeechVoicePreference(voiceURI: string) {
  try {
    if (voiceURI) window.localStorage.setItem(voicePreferenceKey, voiceURI);
    else window.localStorage.removeItem(voicePreferenceKey);
    temporaryVoice = undefined;
  } catch {
    temporaryVoice = voiceURI;
  }
}

export function professionalPlaybackVoices(synth: SpeechSynthesis) {
  // Browser voices have no quality or novelty flag. Keep known spoken voice families.
  const byURI = new Map<string, SpeechSynthesisVoice>();
  const conflicts = new Set<string>();
  for (const voice of synth.getVoices()) {
    if (!voice.voiceURI) continue;
    const existing = byURI.get(voice.voiceURI);
    if (!existing) byURI.set(voice.voiceURI, voice);
    else if (!sameSpeechVoice(existing, voice)) conflicts.add(voice.voiceURI);
  }
  return [...byURI.values()].filter((voice) =>
    !conflicts.has(voice.voiceURI) && /^en(?:-|$)/i.test(voice.lang)
    && (standardAppleVoice.test(voice.name) || standardBrowserVoice.test(voice.name)),
  );
}

function sameSpeechVoice(first: SpeechSynthesisVoice, second: SpeechSynthesisVoice) {
  return first.voiceURI === second.voiceURI && first.name === second.name
    && first.lang.toLowerCase() === second.lang.toLowerCase()
    && first.localService === second.localService;
}

export function suggestedPlaybackVoices(synth: SpeechSynthesis, preferred: string) {
  const order = (voice: SpeechSynthesisVoice) => {
    if (voice.voiceURI === preferred) return 0;
    return voice.default ? 1 : 2;
  };
  const ranked = professionalPlaybackVoices(synth).sort((a, b) => order(a) - order(b));
  const names = new Set<string>();
  const accents = new Map<string, SpeechSynthesisVoice>();
  const distinctVoices: SpeechSynthesisVoice[] = [];
  for (const voice of ranked) {
    const accent = voice.lang.toLowerCase();
    const family = voice.name.toLowerCase().replace(/ \((?:enhanced|premium)\)$/, "");
    const key = `${family}:${accent}`;
    if (names.has(key)) continue;
    names.add(key);
    distinctVoices.push(voice);
    if (!accents.has(accent)) accents.set(accent, voice);
  }
  return [...new Set([...accents.values(), ...distinctVoices])].slice(0, 4);
}

function speechUtterance(text: string, voice?: SpeechSynthesisVoice) {
  const utterance = new SpeechSynthesisUtterance(text);
  utterance.lang = voice?.lang ?? playbackLanguage;
  if (voice) utterance.voice = voice;
  return utterance;
}

export function previewUtterance(
  synth: SpeechSynthesis,
  text: string,
  choice?: SpeechSynthesisVoice,
) {
  if (!choice) return playbackUtterance(synth, text, "");
  const voice = professionalPlaybackVoices(synth).find((option) => sameSpeechVoice(option, choice));
  if (!voice) return;
  const utterance = speechUtterance(text, voice);
  return utterance.voice && sameSpeechVoice(utterance.voice, voice) ? utterance : undefined;
}

export function playbackUtterance(
  synth: SpeechSynthesis,
  text: string,
  preferredVoiceURI: string,
) {
  const voices = professionalPlaybackVoices(synth);
  const availableVoice = preferredVoiceURI
    ? voices.find((voice) => voice.voiceURI === preferredVoiceURI)
    : undefined;
  const localEnglish = (voice: SpeechSynthesisVoice) => voice.localService && voice.lang === playbackLanguage;
  const voice = availableVoice
    ?? voices.find((option) => option.default && localEnglish(option))
    ?? voices.find(localEnglish)
    ?? voices.find((option) => option.default)
    ?? voices[0];
  return speechUtterance(text, voice);
}

function normalizeSpeech(text: string) {
  return text.normalize("NFKC").toLowerCase().match(/[\p{L}\p{N}]+/gu)?.join(" ") || "";
}

export async function startVoice(
  live: boolean,
  listeners: Listeners,
  azure = false,
): Promise<Voice> {
  const synth = window.speechSynthesis;
  if (!azure && !synth)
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
    audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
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
  let quietLevel = 0.006;
  let preRoll: ArrayBuffer[] = [];
  let playbackText = "",
    playbackUntil = 0,
    segmentPlayback = "",
    recognitionPlayback = "";
  const pendingCommits: string[] = [];
  const committedPlayback = new Map<string, string>();
  const finals = new Map<string, string>();
  const seen = new Set<string>();
  const partial = new Map<string, string>();
  let delivering: Delivery | undefined;
  let audioRequest: AbortController | undefined;
  let audioSource: AudioBufferSourceNode | undefined;
  const recentPlayback = () =>
    speaking || performance.now() < playbackUntil ? playbackText : "";
  const publish = (text: string, playback: string) => {
    const normalized = normalizeSpeech(text);
    if (normalized && !fillerOnly.test(normalized) && !` ${playback} `.includes(` ${normalized} `))
      listeners.final(text);
  };
  const finishTranscript = (id: string) => {
    const text = finals.get(id);
    const playback = committedPlayback.get(id);
    if (text === undefined || playback === undefined) return;
    seen.add(id);
    finals.delete(id);
    committedPlayback.delete(id);
    partial.delete(id);
    listeners.caption("");
    publish(text, playback);
  };
  const silence = () => {
    if (speaking) playbackUntil = performance.now() + playbackTailMs;
    delivering?.("speech_interrupted");
    delivering = undefined;
    if (azure) {
      audioRequest?.abort();
      audioRequest = undefined;
      if (audioSource) {
        audioSource.onended = null;
        audioSource.stop();
        audioSource.disconnect();
        audioSource = undefined;
      }
    } else synth.cancel();
    speaking = false;
  };
  const startDelivery = (text: string, delivery: Delivery) => {
    speaking = true;
    playbackText = normalizeSpeech(text);
    delivering = delivery;
    delivery("speech_started");
  };
  const finishDelivery = (delivery: Delivery) => {
    if (delivering !== delivery) return;
    delivering = undefined;
    speaking = false;
    playbackUntil = performance.now() + playbackTailMs;
    delivery("speech_finished");
  };
  async function playAzureReply(text: string, delivery: Delivery, reply: { id: string; voice: string }) {
    if (!ctx) return;
    const context = ctx;
    if (audioRequest) silence();
    const request = new AbortController();
    audioRequest = request;
    let failure = "Speech playback is unavailable. Your answer is available in chat.";
    try {
      const response = await fetch("/api/turn/" + reply.id + "/speech", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ voice: reply.voice }),
        signal: request.signal,
      });
      if (!response.ok) {
        const detail = await response.json().catch(() => null);
        if (typeof detail?.detail === "string") failure = detail.detail;
        throw new Error(failure);
      }
      const bytes = await response.arrayBuffer();
      if (audioRequest !== request || ended) return;
      const audio = await context.decodeAudioData(bytes);
      if (audioRequest !== request || ended) return;
      const source = context.createBufferSource();
      audioSource = source;
      source.buffer = audio;
      source.connect(context.destination);
      source.onended = () => {
        if (audioRequest !== request) return;
        source.disconnect();
        audioSource = undefined;
        audioRequest = undefined;
        finishDelivery(delivery);
      };
      source.start();
      startDelivery(text, delivery);
    } catch {
      if (audioRequest !== request || ended) return;
      audioSource?.disconnect();
      audioSource = undefined;
      audioRequest = undefined;
      listeners.playbackError?.(failure);
    }
  }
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
        if (msg.type === "committed") {
          const playback = pendingCommits.shift();
          if (playback !== undefined) {
            committedPlayback.set(msg.id, playback);
            finishTranscript(msg.id);
          }
        }
        if (msg.type === "partial" && !seen.has(msg.id)) {
          partial.set(msg.id, (partial.get(msg.id) || "") + msg.text);
          listeners.caption(partial.get(msg.id) || "");
        }
        if (msg.type === "final" && !seen.has(msg.id)) {
          finals.set(msg.id, msg.text);
          finishTranscript(msg.id);
        }
        if (msg.type === "error") fail(msg.text);
      };
    } else if (Recognizer) {
      recognition = new Recognizer();
      recognition.continuous = true;
      recognition.interimResults = true;
      recognition.lang = "en-US";
      recognition.onspeechstart = () => {
        recognitionPlayback = recentPlayback();
      };
      recognition.onresult = (e) => {
        const drafts: string[] = [];
        for (let i = e.resultIndex; i < e.results.length; i++) {
          const r = e.results[i];
          if (r.isFinal) publish(r[0].transcript, recognitionPlayback);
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
      const playback = recentPlayback();
      if (azure && !active && !playback && rms < idleVoiceLevel)
        quietLevel += (rms - quietLevel) * 0.05;
      const bargeIn = azure && Boolean(active ? segmentPlayback : playback);
      const threshold = bargeIn
        ? Math.max(0.018, quietLevel * 3)
        : !active && playback ? 0.045 : idleVoiceLevel;
      if (rms > threshold) {
        loudFrames++;
        lastVoice = now;
      } else loudFrames = bargeIn ? Math.max(0, loudFrames - 1) : 0;
      if (!active) {
        // Keep the first syllable and tolerate a short dip during Azure playback.
        preRoll.push(buf);
        if (preRoll.length > 10) preRoll.shift();
        if (loudFrames < (bargeIn ? 4 : playback ? 7 : 5)) return;
        active = true;
        segmentPlayback = playback;
        silence();
        if (socket?.readyState === WebSocket.OPEN)
          for (const piece of preRoll) socket.send(piece);
        preRoll = [];
      } else if (socket?.readyState === WebSocket.OPEN) socket.send(buf);
      if (active && now - lastVoice > turnSilenceMs) {
        active = false;
        if (socket?.readyState === WebSocket.OPEN) {
          pendingCommits.push(segmentPlayback);
          socket.send("commit");
        }
      }
    };
    return {
      stop,
      silence,
      speak(text, delivery, reply) {
        if (ended || (live && (active || pendingCommits.length || committedPlayback.size))) return;
        if (azure) {
          if (reply) void playAzureReply(text, delivery, reply);
          return;
        }
        const utterance = playbackUtterance(synth, text, getSpeechVoicePreference());
        utterance.onstart = () => {
          if (!ended) startDelivery(text, delivery);
        };
        utterance.onend = () => finishDelivery(delivery);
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
