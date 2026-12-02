"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { Account, Event, Turn, Workspace, Observation } from "./lib";
import { request, streamTurn, TurnRateLimit, usd } from "./lib";
import { getAzureVoicePreference, startVoice, type Voice } from "./voice";
import { VoiceSettings } from "./voice-settings";
import { Trace } from "./trace";

const prompts = [
  {
    icon: "↶",
    title: "Check a refund",
    text: "Does my latest renewal qualify for a refund?",
  },
  {
    icon: "▤",
    title: "Find my receipt",
    text: "Can you find my refund receipt?",
  },
  {
    icon: "♧",
    title: "Review my plan",
    text: "What subscription plan am I on?",
  },
];
const invoicePrompt = { icon: "▤", title: "Look up charge", text: "When was my last renewal?" };
const casesPrompt = { icon: "◎", title: "List my active cases", text: "Which of my support cases are active?" };
const contractPrompts = [
  { icon: "↶", title: "Review contract refund", text: "Can I get a refund under my contract?" },
  invoicePrompt,
  { icon: "◎", title: "Find my case", text: "What is the status of my support case?" },
];
let bootstrap: Promise<Workspace> | undefined;
async function initial() {
  const data = await request<Workspace>("/api/session");
  return data.account || data.code_required
    ? data
    : request<Workspace>("/api/session", { tier: "Pro" });
}
function Mark({ small = false }: { small?: boolean }) {
  return (
    <span aria-hidden="true" className={"looppMark" + (small ? " small" : "")}>
      <i />
      <i />
    </span>
  );
}
function Progressive({
  text,
  animate,
  onVisible,
}: {
  text: string;
  animate: boolean;
  onVisible?: (complete: boolean) => void;
}) {
  const [length, setLength] = useState(animate ? 0 : text.length);
  useEffect(() => {
    if (!animate || matchMedia("(prefers-reduced-motion: reduce)").matches) {
      setLength(text.length);
      return;
    }
    const id = setInterval(
      () =>
        setLength((n) => {
          if (n >= text.length) {
            clearInterval(id);
            return n;
          }
          const end = text.indexOf(" ", n + 6);
          return end < 0 ? text.length : end + 1;
        }),
      22,
    );
    return () => clearInterval(id);
  }, [text, animate]);
  useEffect(() => {
    if (!length || !onVisible) return;
    const frame = requestAnimationFrame(() => onVisible(length >= text.length));
    return () => cancelAnimationFrame(frame);
  }, [length, text, onVisible]);
  return <>{text.slice(0, length)}</>;
}
export default function Desk() {
  const [account, setAccount] = useState<Account | null>(null),
    [turns, setTurns] = useState<Turn[]>([]);
  const [scenarios, setScenarios] = useState<Workspace["scenarios"]>([]);
  const scenario = scenarios.find(s => s.id === account?.scenario);
  const refundPolicy = account?.refund_policy;
  const reviewRequired = account?.capabilities
    ? account.capabilities.renewal_path === "human_review" : account?.contract === "negotiated";
  const suggestions = reviewRequired
    ? account?.engine === "openai" ? [contractPrompts[0], invoicePrompt, casesPrompt] : contractPrompts
    : scenario?.id === "Starter" ? [invoicePrompt, prompts[0], prompts[2]] : [prompts[0], invoicePrompt, prompts[1]];
  const clearDialog = useRef<HTMLDialogElement>(null);
  const [clearing, setClearing] = useState(false);
  const [message, setMessage] = useState(""),
    [error, setError] = useState(""),
    [busy, setBusy] = useState(false);
  const [panel, setPanel] = useState(false),
    [chosen, setChosen] = useState<string | null>(null);
  const [picker, setPicker] = useState(false),
    [tier, setTier] = useState("Pro"),
    [code, setCode] = useState(""),
    [needsCode, setNeedsCode] = useState(false);
  const [voiceState, setVoiceState] = useState("off"),
    [caption, setCaption] = useState(""),
    [level, setLevel] = useState(0);
  const [fault, setFault] = useState(""),
    [diagnostics, setDiagnostics] = useState(false);
  const [fresh, setFresh] = useState<Set<string>>(new Set());
  const rendered = useRef(new Map<string, (complete: boolean) => void>());
  const active = useRef<{ id: string; controller: AbortController } | null>(
      null,
    ),
    voice = useRef<Voice | null>(null);
  const voiceGeneration = useRef(0),
    cancelPending = useRef<Promise<unknown>>(Promise.resolve());
  const messages = useRef<HTMLDivElement>(null),
    input = useRef<HTMLTextAreaElement>(null);
  const accept = useCallback((data: Workspace) => {
    setAccount(data.account);
    setScenarios(data.scenarios);
    if (data.account) setTier(data.account.scenario);
    setTurns(data.turns);
    setNeedsCode(data.code_required);
    setPicker(!data.account);
    setFresh(new Set());
  }, []);
  useEffect(() => {
    let mounted = true;
    bootstrap ??= initial().finally(() => { bootstrap = undefined; });
    bootstrap
      .then((data) => {
        if (mounted) accept(data);
      })
      .catch(() => {
        bootstrap = undefined;
        if (mounted)
          setError("The support service is unavailable. Reload to reconnect.");
      });
    return () => {
      mounted = false;
      active.current?.controller.abort();
      voiceGeneration.current++;
      voice.current?.stop();
    };
  }, [accept]);
  useEffect(() => {
    if (messages.current)
      messages.current.scrollTop = messages.current.scrollHeight;
  }, [turns, caption]);
  function stopVoice() {
    voiceGeneration.current++;
    voice.current?.stop();
    voice.current = null;
    setVoiceState("off");
    setCaption("");
    setLevel(0);
  }
  async function interrupt() {
    const prior = active.current;
    if (!prior) return cancelPending.current;
    active.current = null;
    prior.controller.abort();
    setBusy(false);
    setTurns((prev) =>
      prev.map((t) =>
        t.id === prior.id ? { ...t, status: "interrupted" } : t,
      ),
    );
    cancelPending.current = request(
      "/api/turn/" + prior.id + "/cancel",
      {},
    ).catch(() => {});
    return cancelPending.current;
  }
  async function submit(value: string, mode: "chat" | "voice" = "chat", confirmation?: string) {
    const text = value.trim();
    if (!text || !account || (mode === "chat" && active.current)) return;
    if (mode === "voice") await interrupt();
    await cancelPending.current;
    if (active.current) return;
    const id = crypto.randomUUID(),
      controller = new AbortController();
    active.current = { id, controller };
    setBusy(true);
    setError("");
    setMessage("");
    setCaption("");
    setChosen(id);
    setFresh((prev) => new Set(prev).add(id));
    setTurns((prev) => [
      ...prev,
      { id, question: text, mode, status: "running", events: [], confirmation_offer: confirmation },
    ]);
    const started = performance.now();
    const azureVoices = account.speech_voices;
    const speechSegments: { text: string; seq: number }[] = [];
    let firstSeq = 0,
      lastSeq = 0,
      firstPaint = false,
      finalPaint = false,
      finished = false;
    const observe = (kind: Observation["kind"], seq: number) => {
      const data = { kind, seq, ms: Math.round(performance.now() - started) };
      setTurns((prev) =>
        prev.map((t) =>
          t.id === id
            ? { ...t, observations: [...(t.observations || []), data] }
            : t,
        ),
      );
      void request("/api/turn/" + id + "/observations", data).catch(() => {});
    };
    rendered.current.set(id, (complete) => {
      if (!firstPaint && firstSeq) {
        firstPaint = true;
        observe("first_visible", firstSeq);
      }
      if (complete && finished && !finalPaint) {
        finalPaint = true;
        observe("final_visible", lastSeq);
        rendered.current.delete(id);
      }
    });
    const add = (event: Event) => {
      if (active.current?.id !== id) return;
      setTurns((prev) =>
        prev.map((t) =>
          t.id === id
            ? {
                ...t,
                events: [...t.events, event],
                status:
                  event.type === "turn.done"
                    ? "done"
                    : event.type === "turn.failed"
                      ? "failed"
                      : t.status,
              }
            : t,
        ),
      );
      if (event.type === "answer.delta" && event.text && event.seq) {
        lastSeq = event.seq;
        if (!firstSeq) firstSeq = event.seq;
        if (azureVoices?.length) {
          speechSegments.push({ text: event.text, seq: event.seq });
        } else if (voice.current) {
          const seq = event.seq;
          const generation = voiceGeneration.current;
          voice.current.speak(event.text, (kind) => {
            observe(kind, seq);
            if (generation === voiceGeneration.current)
              setVoiceState(kind === "speech_started" ? "speaking" : "listening");
          });
        }
      }
      if (event.type === "turn.done") {
        finished = true;
        if (azureVoices?.length && speechSegments.length && voice.current) {
          const generation = voiceGeneration.current;
          voice.current.speak(speechSegments.map((part) => part.text).join(" "), (kind) => {
            if (kind === "speech_finished") {
              for (const part of speechSegments) observe(kind, part.seq);
            } else observe(kind, speechSegments[0].seq);
            if (generation === voiceGeneration.current)
              setVoiceState(kind === "speech_started" ? "speaking" : "listening");
          }, { id, voice: getAzureVoicePreference(azureVoices) });
        }
      }
    };
    const selectedFault = fault;
    setFault("");
    try {
      await streamTurn(
        { id, text, mode, fault: selectedFault || null, confirmation },
        controller.signal,
        add,
      );
    } catch (e) {
      if (!controller.signal.aborted) {
        const endedVoice =
          e instanceof TurnRateLimit && mode === "voice" && voice.current !== null;
        if (endedVoice) stopVoice();
        const notice = e instanceof Error ? e.message : "Connection interrupted.";
        add({
          type: "turn.failed",
          message: endedVoice
            ? notice + " Select Voice mode to reconnect after the wait."
            : notice,
        });
      }
    } finally {
      if (active.current?.id === id) {
        active.current = null;
        setBusy(false);
      }
    }
  }
  const submitRef = useRef(submit);
  submitRef.current = submit;
  async function toggleVoice() {
    if (voiceState !== "off") {
      stopVoice();
      return;
    }
    const generation = ++voiceGeneration.current;
    setVoiceState("connecting");
    setError("");
    try {
      const device = await startVoice(account?.engine === "openai", {
        ready: () => {
          if (generation === voiceGeneration.current)
            setVoiceState("listening");
        },
        level: (value) => {
          if (generation === voiceGeneration.current) setLevel(value);
        },
        final: (text) => {
          if (generation === voiceGeneration.current)
            void submitRef.current(text, "voice");
        },
        caption: (value) => {
          if (generation === voiceGeneration.current) setCaption(value);
        },
        error: (msg) => {
          if (generation === voiceGeneration.current) {
            stopVoice();
            setError(msg);
          }
        },
        playbackError: (msg) => {
          if (generation === voiceGeneration.current) setError(msg);
        },
      }, Boolean(account?.speech_voices?.length));
      if (generation !== voiceGeneration.current) device.stop();
      else voice.current = device;
    } catch (e) {
      if (generation !== voiceGeneration.current) return;
      stopVoice();
      setError(
        e instanceof Error ? e.message : "Microphone permission is required.",
      );
    }
  }
  async function switchAccount() {
    setError("");
    try {
      stopVoice();
      await interrupt();
      const data = await request<Workspace>("/api/session", { tier, code });
      accept(data);
      setPicker(false);
      setPanel(false);
      setChosen(null);
      setCode("");
      setMessage("");
      setFault("");
      rendered.current.clear();
    } catch (e) {
      setError((e as Error).message);
    }
  }
  async function clearChat() {
    setClearing(true);
    try {
      stopVoice();
      await interrupt();
      accept(await request<Workspace>("/api/session/clear", {}));
      setChosen(null);
      setPanel(false);
      setMessage("");
      setError("");
      setFault("");
      rendered.current.clear();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      clearDialog.current?.close();
      setClearing(false);
      input.current?.focus();
    }
  }
  const selected = turns.find((t) => t.id === chosen) || turns.at(-1);
  const showTrace = (id?: string) => {
    setChosen(id || turns.at(-1)?.id || null);
    setPanel(true);
    void request<Workspace>("/api/session")
      .then(({ account: refreshed }) => {
        if (refreshed) setAccount(current => current?.invoice === refreshed.invoice ? refreshed : current);
      }).catch(() => {});
  };
  const openTools = turns
    .at(-1)
    ?.events.filter((e) => e.type === "tool.started");
  return (
    <div className="shell" data-scenario={account?.scenario}>
      <header className="top">
        <a className="brand" href="/">
          <Mark />
          Loopp
        </a>
        <span className="divider" />
        <span className="workspaceName">Support workspace</span>
        <nav>
          <a className="current" href="/">
            Desk
          </a>
          <a href="/operations">Operations</a>
        </nav>
        <span className="online">
          <i />{" "}
          {account?.engine === "openai" ? "Live provider" : "Fixture mode"}
        </span>
      </header>
      <main className="main">
        <div className="pageHeading">
          <div>
            <button
              type="button"
              className="workspaceSwitch"
              disabled={busy || clearing}
              onClick={() => { setPicker(true); setError(""); }}
            >
              <strong>{scenario ? `${scenario.id} workspace` : "Demo workspace"}</strong>
              <span>Switch</span>
            </button>
            <h1>
              Support desk<span>.</span>
            </h1>
          </div>
          <div className="deskActions">
            <div className="voiceControls">
              <button type="button" className="voiceLaunch" aria-pressed={voiceState !== "off"}
                disabled={!account || clearing} onClick={() => void toggleVoice()}>
                <span className="micGlyph" aria-hidden="true"><i /></span>
                {voiceState === "off" ? "Voice mode" : "End voice"}
              </button>
              <VoiceSettings
                voiceActive={voiceState !== "off"}
                disabled={!account || clearing}
                azureVoices={account?.speech_voices}
              />
            </div>
            <button className="traceButton" onClick={() => showTrace()}>
              <span>≋</span> Turn trace
            </button>
          </div>
        </div>
        <div className="grid">
          <section className="conversation">
            <header className="cardHead">
              <span className="agentIcon">
                <Mark small />
              </span>
              <div>
                <strong>Loopp Assistant</strong>
                <small>{scenario ? scenario.name + " · " + scenario.id : "Billing support"}</small>
              </div>
              <span className="connected">
                <i />
                {busy ? "Working" : "Ready"}
              </span>
              <button className="clearButton" disabled={!turns.length || busy || clearing} onClick={() => {
                stopVoice();
                clearDialog.current?.showModal();
              }}>Clear chat</button>
            </header>
            {voiceState !== "off" && (
              <div className="voiceLive" aria-label="Voice session">
                <span className="wave" aria-hidden="true">
                  {[0.35, 0.7, 1, 0.55, 0.8, 0.45, 0.9, 0.6, 0.35].map((v, i) =>
                    <i key={i} style={{ height: 3 + level * v * 24 }} />)}
                </span>
                <strong aria-live="polite">{voiceState === "connecting" ? "Connecting…" : voiceState === "speaking" ? "Speaking" : busy ? "Responding" : "Listening"}</strong>
                <span>{caption || "Speak naturally. Interrupt to ask a follow-up."}</span>
              </div>
            )}
            <div
              className="messages"
              ref={messages}
              role="log"
              aria-label="Conversation"
              aria-live="off"
            >
              {!turns.length && (
                <div className="welcome">
                  <div className="paperArt" aria-hidden="true">
                    <div className="backPaper" />
                    <div className="frontPaper">
                      <b>ℓ</b>
                      <i />
                      <i />
                      <i />
                      <em>✓</em>
                    </div>
                  </div>
                  <h2>{scenario ? "Hi, " + scenario.name.split(" ")[0] + "." : "How can I help?"}</h2>
                  <p>{scenario?.intro || "Ask about your renewal, subscription or refund."}</p>
                  <div className="suggestions">
                    {suggestions.map((p) => (
                      <button
                        key={p.title}
                        disabled={!account}
                        onClick={() => void submit(p.text)}
                      >
                        <b>{p.icon}</b>
                        {p.title}
                        <span>↗</span>
                      </button>
                    ))}
                  </div>
                </div>
              )}
              {turns.map((t) => {
                const answer = t.events
                  .filter((e) => e.type === "answer.delta")
                  .map((e) => e.text)
                  .join(t.events.some((event) => event.tool === "compare_plans") ? "\n" : " ");
                const sources = new Map(t.events.flatMap((event) =>
                  (event.citations ?? (event.citation ? [event.citation] : [])).map((source) => [source.id, source] as const),
                ));
                const failure = t.events.find((e) => e.type === "turn.failed");
                const confirmation = t.events.at(-1)?.confirmation;
                return (
                  <article key={t.id}>
                    <div className="question">{t.question}</div>
                    <div className="answer">
                      <Mark small />
                      <div>
                        {answer && (
                          <p>
                            <Progressive
                              text={answer}
                              animate={fresh.has(t.id)}
                              onVisible={(complete) =>
                                rendered.current.get(t.id)?.(complete)
                              }
                            />
                          </p>
                        )}
                        {t.status === "running" && !answer && (
                          <p className="status" role="status">
                            {openTools?.at(-1)?.label ||
                              "Checking your request"}
                            …
                          </p>
                        )}
                        {t.status === "interrupted" && (
                          <small>Interrupted</small>
                        )}
                        {failure && (
                          <p className="failure">
                            {failure.message}{" "}
                            {failure.retryable !== false && (
                              <button
                                disabled={busy}
                                onClick={() => void submit(
                                  t.question,
                                  t.mode === "voice" ? "voice" : "chat",
                                  t.confirmation_offer ?? t.events[0]?.confirmation_offer,
                                )}
                              >
                                Retry
                              </button>
                            )}
                          </p>
                        )}
                        {[...sources.values()].map((source) => (
                          <details className="source" key={source.id}>
                            <summary>▤ &nbsp;{source.title}</summary>
                            <p>{source.text}</p>
                            <code>{source.id}</code>
                          </details>
                        ))}
                        {t.status !== "running" && (
                          <button
                            className="textButton"
                            onClick={() => showTrace(t.id)}
                          >
                            View trace ↗
                          </button>
                        )}
                        {confirmation && t.id === turns.at(-1)?.id && (
                          <button
                            className="confirmationButton"
                            disabled={busy}
                            onClick={() => void submit(confirmation.text, "chat", confirmation.offer)}
                          >
                            {confirmation.label}
                          </button>
                        )}
                      </div>
                    </div>
                  </article>
                );
              })}
            </div>
            <div className="composerArea">
              {error && !picker && (
                <p className="notice" role="alert">
                  {error}
                </p>
              )}
              <form
                className="composer"
                onSubmit={(e) => {
                  e.preventDefault();
                  void submit(message);
                }}
              >
                <textarea
                  ref={input}
                  value={message}
                  onChange={(e) => setMessage(e.target.value)}
                  placeholder="Ask about your billing…"
                  rows={1}
                  maxLength={1000}
                  aria-label="Message"
                  onKeyDown={(e) => {
                    if (
                      e.key === "Enter" &&
                      !e.shiftKey &&
                      !e.nativeEvent.isComposing
                    ) {
                      e.preventDefault();
                      void submit(message);
                    }
                  }}
                />
                <div className="composerControls">
                  <button
                    className="send"
                    aria-label="Send message"
                    disabled={!message.trim() || !account || busy}
                  >
                    ↑
                  </button>
                </div>
              </form>
              <div className="footnote">
                <i /> Synthetic account · Simulated transactions
              </div>
            </div>
          </section>
          <aside className="accountPanel">
            <div className="panelHeading">
              <h2>Account context</h2>
              <span className="contextIcon">◎</span>
            </div>
            <div className="persona">
              <span className="avatar" aria-hidden="true">{scenario?.name.split(" ").map(n => n[0]).join("") || "·"}</span>
              <div>
                <strong>{scenario?.name || "Select an account"}</strong>
                <small>{scenario?.workspace || "Demo workspace"}</small>
              </div>
            </div>
            <dl className="facts">
              <div>
                <dt>Subscription</dt>
                <dd className="planTag">{account?.tier || "—"}</dd>
              </div>
              <div>
                <dt>Contract</dt>
                <dd>
                  {account?.contract === "active"
                    ? "Active"
                    : account?.contract === "negotiated"
                      ? "Negotiated"
                      : "—"}
                </dd>
              </div>
            </dl>
            {account && (
              <section className="planPolicy" aria-label="Renewal refund policy">
                <h3>Renewal refunds</h3>
                {reviewRequired ? (
                  <p>Human review required</p>
                ) : refundPolicy?.days != null && refundPolicy.cap != null ? (
                  <p>Within {refundPolicy.days} calendar days <span>Up to {usd(refundPolicy.cap)} per renewal</span></p>
                ) : (
                  <p>Ask about the terms for this invoice.</p>
                )}
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void submit("Compare the refund policies for Starter, Pro, and negotiated contracts.")}
                >
                  Compare refund policies
                </button>
                {account.engine === "openai" && (!reviewRequired || turns.length > 0) && (
                  <div>
                    <button type="button" disabled={busy} onClick={() => void submit(casesPrompt.text)}>
                      View active cases
                    </button>
                  </div>
                )}
              </section>
            )}
            <div className="invoice">
              <div className="invoiceTop">
                <span>Latest renewal</span>
                <b>PAID</b>
              </div>
              <strong>{account ? usd(account.amount) : "—"}</strong>
              <small>USD · Subscription renewal</small>
              <div className="tear" />
              <p>
                <span>Invoice</span>
                <code>{account?.invoice || "—"}</code>
              </p>
              <p>
                <span>Billed</span>
                <span>
                  {account
                    ? new Date(account.billed * 1000).toLocaleDateString(
                        "en-US",
                        { month: "short", day: "numeric", timeZone: "UTC" },
                      )
                    : "—"}
                </span>
              </p>
            </div>
            <div className="demoTools">
              <button
                onClick={() => setDiagnostics(!diagnostics)}
                aria-expanded={diagnostics}
              >
                Recovery controls <span>{diagnostics ? "−" : "+"}</span>
              </button>
              {diagnostics && (
                <label>
                  Next turn
                  <select
                    value={fault}
                    onChange={(e) => setFault(e.target.value)}
                  >
                    <option value="">Normal operation</option>
                    <option value="search_timeout">
                      Simulate policy timeout
                    </option>
                    <option value="after_commit">
                      Lose response after refund
                    </option>
                  </select>
                </label>
              )}
            </div>
          </aside>
        </div>
      </main>
      {panel && (
        <div className="overlay" onClick={() => setPanel(false)}>
          <div
            className="drawer"
            role="dialog"
            aria-label="Turn trace"
            onClick={(e) => e.stopPropagation()}
            onKeyDown={(e) => {
              if (e.key === "Escape") setPanel(false);
            }}
          >
            <Trace turn={selected} voiceCost={account?.voice_micro_usd||0} close={() => setPanel(false)} />
          </div>
        </div>
      )}
      {picker && (
        <div className="overlay center">
          <section
            className="modal"
            role="dialog"
            aria-label="Select a demo account"
          >
            <div className="panelHeading">
              <h2>Open a workspace</h2>
              {account && (
                <button
                  className="close"
                  aria-label="Close"
                  onClick={() => setPicker(false)}
                >
                  ×
                </button>
              )}
            </div>
            <p>Choose a customer to open a fresh billing workspace.</p>
            <label>
              Demo account
              <select value={tier} onChange={(e) => setTier(e.target.value)}>
                {scenarios.map(s => <option key={s.id} value={s.id}>{s.id} · {s.name}</option>)}
              </select>
            </label>
            <p className="scenarioPreview">{scenarios.find(s => s.id === tier)?.intro}</p>
            <p>Each demo account opens a separate invoice and conversation.</p>
            {needsCode && !account && (
              <label>
                Development access code
                <input
                  type="password"
                  value={code}
                  onChange={(e) => setCode(e.target.value)}
                />
              </label>
            )}
            {error && (
              <p className="notice" role="alert">
                {error}
              </p>
            )}
            <button className="primary" onClick={() => void switchAccount()}>
              Open workspace ↗
            </button>
          </section>
        </div>
      )}
      <dialog ref={clearDialog} className="clearDialog" aria-labelledby="clearTitle">
        <h2 id="clearTitle">Clear this chat?</h2>
        <p>This starts a fresh conversation for {scenario?.name}. Your invoice, receipts and support cases stay on the account. Any pending refund confirmation expires.</p>
        <div className="dialogActions">
          <button autoFocus disabled={clearing} onClick={() => clearDialog.current?.close()}>Keep chat</button>
          <button className="primary" disabled={clearing} onClick={() => void clearChat()}>{clearing ? "Clearing…" : "Clear chat"}</button>
        </div>
      </dialog>
    </div>
  );
}
