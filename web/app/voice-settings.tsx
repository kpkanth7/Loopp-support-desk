"use client";

import { memo, useEffect, useRef, useState } from "react";
import type { SpeechVoice } from "./lib";
import {
  getAzureVoicePreference,
  getSpeechVoicePreference,
  previewUtterance,
  setAzureVoicePreference,
  setSpeechVoicePreference,
  suggestedPlaybackVoices,
} from "./voice";

const greeting = "Hi, you’ve reached Loopp Support. How can I help today?";
const languageNames = typeof Intl.DisplayNames === "function"
  ? new Intl.DisplayNames("en", { type: "language" })
  : undefined;

export const VoiceSettings = memo(function VoiceSettings({
  voiceActive,
  disabled,
  azureVoices,
}: {
  voiceActive: boolean;
  disabled: boolean;
  azureVoices?: SpeechVoice[];
}) {
  const opener = useRef<HTMLButtonElement>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const speech = useRef<{ voiceURI: string; utterance: SpeechSynthesisUtterance } | null>(null);
  const clip = useRef<{ id: string; audio: HTMLAudioElement } | null>(null);
  const [voices, setVoices] = useState<SpeechSynthesisVoice[]>([]);
  const [preferred, setPreferred] = useState("");
  const [previewing, setPreviewing] = useState<string | null>(null);
  const [previewError, setPreviewError] = useState(false);
  const [supported, setSupported] = useState(false);
  const fixed = Boolean(azureVoices?.length);

  useEffect(() => {
    if (fixed) {
      setSupported(typeof Audio === "function");
      return () => {
        const current = clip.current;
        clip.current = null;
        current?.audio.pause();
      };
    }
    const synth = window.speechSynthesis;
    if (!synth || typeof SpeechSynthesisUtterance !== "function") return;
    setSupported(true);
    const refresh = () => setVoices(suggestedPlaybackVoices(synth, getSpeechVoicePreference()));
    synth.addEventListener("voiceschanged", refresh);
    refresh();
    return () => {
      synth.removeEventListener("voiceschanged", refresh);
      if (speech.current) {
        speech.current = null;
        synth.cancel();
      }
    };
  }, [fixed]);

  function stopPreview() {
    if (clip.current) {
      const { audio } = clip.current;
      clip.current = null;
      audio.pause();
    }
    if (speech.current) {
      speech.current = null;
      window.speechSynthesis.cancel();
    }
    setPreviewing(null);
  }

  function preview(id: string, choice?: SpeechSynthesisVoice) {
    if (!supported || voiceActive) return;
    const current = clip.current?.id ?? speech.current?.voiceURI;
    if (current !== undefined) {
      if (current === id) stopPreview();
      return;
    }
    setPreviewError(false);
    if (fixed) {
      const audio = new Audio("/voice-previews/" + encodeURIComponent(id) + ".mp3");
      clip.current = { id, audio };
      setPreviewing(id);
      const finish = (failed: boolean) => {
        if (clip.current?.audio !== audio) return;
        clip.current = null;
        setPreviewing(null);
        setPreviewError(failed);
      };
      audio.onended = () => finish(false);
      audio.onerror = () => finish(true);
      void audio.play().catch(() => finish(true));
      return;
    }
    const synth = window.speechSynthesis;
    const utterance = previewUtterance(synth, greeting, choice);
    if (!utterance) {
      setVoices(suggestedPlaybackVoices(synth, preferred));
      setPreviewError(true);
      return;
    }
    let started = false;
    const finish = (failed = false) => {
      if (speech.current?.utterance !== utterance) return;
      speech.current = null;
      setPreviewing(null);
      setPreviewError(failed);
    };
    utterance.onstart = () => { started = true; };
    utterance.onend = () => finish(!started);
    utterance.onerror = () => finish(true);
    speech.current = { voiceURI: id, utterance };
    setPreviewing(id);
    try {
      synth.speak(utterance);
    } catch {
      finish(true);
    }
  }

  function openSettings() {
    if (!dialog.current || !opener.current) return;
    const bounds = opener.current.getBoundingClientRect();
    dialog.current.style.setProperty("--voice-settings-top", `${bounds.bottom + 8}px`);
    dialog.current.style.setProperty("--voice-settings-right", `${Math.max(12, document.documentElement.clientWidth - bounds.right)}px`);
    const saved = azureVoices?.length ? getAzureVoicePreference(azureVoices) : getSpeechVoicePreference();
    setPreferred(saved);
    const synth = window.speechSynthesis;
    setVoices(!fixed && synth ? suggestedPlaybackVoices(synth, saved) : []);
    setPreviewError(false);
    dialog.current.showModal();
    if (list.current) list.current.scrollTop = 0;
  }

  const selected = fixed || voices.some((voice) => voice.voiceURI === preferred) ? preferred : "";
  const notice = previewError
    ? "This preview couldn’t play. Try another voice."
    : preferred && !selected
      ? "Your saved voice is unavailable. Automatic is in use."
      : null;
  const options = azureVoices?.length ? azureVoices.map(({ id, name, accent }) => ({
    id, name, language: accent, voice: undefined,
  })) : [
    { id: "", name: "Automatic", language: "Chooses a voice for this device", voice: undefined },
    ...voices.map((voice, index) => ({
      id: voice.voiceURI,
      name: /^en(?:-|$)/i.test(voice.name) ? `English voice ${index + 1}` : voice.name,
      language: languageNames?.of(voice.lang) ?? voice.lang,
      voice,
    })),
  ];

  return (
    <>
      <button
        ref={opener}
        type="button"
        className="voiceSettingsTrigger"
        aria-label="Voice settings"
        aria-haspopup="dialog"
        title="Voice settings"
        disabled={disabled}
        onClick={openSettings}
      >
        <span className="voiceSettingsIcon" aria-hidden="true"><i /><i /></span>
      </button>
      <dialog
        ref={dialog}
        className="voiceSettingsDialog"
        aria-labelledby="voice-settings-title"
        aria-describedby="voice-settings-note"
        onClick={(event) => {
          if (event.target === event.currentTarget) event.currentTarget.close();
        }}
        onClose={() => {
          stopPreview();
          opener.current?.focus();
        }}
      >
        <header className="voiceSettingsHead">
          <h2 id="voice-settings-title">Voice settings</h2>
          <button
            type="button"
            className="voiceSettingsClose"
            aria-label="Close voice settings"
            onClick={() => dialog.current?.close()}
          >
            <span aria-hidden="true">×</span>
          </button>
          <p id="voice-settings-note">
            {voiceActive
              ? "End voice mode to play a preview."
              : supported
                ? "Preview a voice. Your choice applies to all workspaces in this browser."
                : "Voice playback is unavailable in this browser."}
          </p>
        </header>
        <div ref={list} className="voiceOptions" role="group" aria-label="Playback voice">
          {options.map(({ id, name, language, voice }) => {
            const playing = previewing === id;
            return (
              <div className="voiceOption" key={id} data-selected={selected === id}>
                <label className="voiceChoice">
                  <input
                    type="radio"
                    name="loopp-playback-voice"
                    checked={selected === id}
                    disabled={!supported}
                    onChange={() => {
                      if (previewing !== id) stopPreview();
                      if (fixed) setAzureVoicePreference(id);
                      else setSpeechVoicePreference(id);
                      setPreferred(id);
                    }}
                  />
                  <span className="voiceChoiceIndicator" aria-hidden="true" />
                  <span className="voiceChoiceText">
                    <strong>{name}</strong>
                    <small>{language}</small>
                  </span>
                </label>
                <button
                  type="button"
                  className="voicePreview"
                  data-playing={playing}
                  aria-label={`${playing ? "Stop" : "Play"} preview of ${name}`}
                  title={playing ? "Stop preview" : "Play preview"}
                  disabled={voiceActive || !supported || (previewing !== null && !playing)}
                  onClick={() => preview(id, voice)}
                >
                  <span className="voicePreviewIcon" aria-hidden="true" />
                </button>
              </div>
            );
          })}
        </div>
        {notice && (
          <p className="voicePreviewError" role="status">
            {notice}
          </p>
        )}
      </dialog>
    </>
  );
});
