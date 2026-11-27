"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { Account, Event, Turn, Workspace, Observation } from "./lib";
import { request, streamTurn, usd } from "./lib";
import { startVoice, type Voice } from "./voice";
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
    setTurns(data.turns);
    setNeedsCode(data.code_required);
    setPicker(!data.account);
    setFresh(new Set());
  }, []);
  useEffect(() => {
    let mounted = true;
    bootstrap ??= initial();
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
  async function submit(value: string, mode: "chat" | "voice" = "chat") {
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
      { id, question: text, mode, status: "running", events: [] },
    ]);
    const started = performance.now();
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
        if (voice.current) {
          const seq = event.seq;
          voice.current.speak(event.text, (kind) => observe(kind, seq));
        }
      }
      if (event.type === "turn.done") finished = true;
    };
    const selectedFault = fault;
    setFault("");
    try {
      await streamTurn(
        { id, text, mode, fault: selectedFault || null },
        controller.signal,
        add,
      );
    } catch (e) {
      if (!controller.signal.aborted)
        add({
          type: "turn.failed",
          message: e instanceof Error ? e.message : "Connection interrupted.",
        });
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
        level: setLevel,
        interrupt: () => {
          if (generation === voiceGeneration.current) void interrupt();
        },
        final: (text) => {
          if (generation === voiceGeneration.current)
            void submitRef.current(text, "voice");
        },
        caption: setCaption,
        error: (msg) => {
          if (generation === voiceGeneration.current) {
            stopVoice();
            setError(msg);
          }
        },
      });
      if (generation !== voiceGeneration.current) device.stop();
      else voice.current = device;
    } catch (e) {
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
      bootstrap = Promise.resolve(data);
      accept(data);
      setPicker(false);
      setPanel(false);
      setChosen(null);
      setCode("");
    } catch (e) {
      setError((e as Error).message);
    }
  }
  const selected = turns.find((t) => t.id === chosen) || turns.at(-1);
  const showTrace = (id?: string) => {
    setChosen(id || turns.at(-1)?.id || null);
    setPanel(true);
    void request<Workspace>("/api/session").then(data=>{if(data.account)setAccount(data.account);}).catch(()=>{});
  };
  const openTools = turns
    .at(-1)
    ?.events.filter((e) => e.type === "tool.started");
  return (
    <div className="shell">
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
            <p className="breadcrumb">
              Workspace <span>/</span> Support desk
            </p>
            <h1>
              Support desk<span>.</span>
            </h1>
          </div>
          <button className="traceButton" onClick={() => showTrace()}>
            <span>≋</span> Turn trace
          </button>
        </div>
        <div className="grid">
          <section className="conversation">
            <header className="cardHead">
              <span className="agentIcon">
                <Mark small />
              </span>
              <div>
                <strong>Loopp Assistant</strong>
                <small>Billing support</small>
              </div>
              <span className="connected">
                <i />
                {busy ? "Working" : "Ready"}
              </span>
            </header>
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
                  <h2>How can I help?</h2>
                  <p>
                    Check a renewal, find a receipt, or ask about your
                    subscription.
                  </p>
                  <div className="suggestions">
                    {prompts.map((p) => (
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
                  .join(" ");
                const source = t.events.find((e) => e.citation)?.citation;
                const failure = t.events.find((e) => e.type === "turn.failed");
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
                            <button
                              disabled={busy}
                              onClick={() => void submit(t.question)}
                            >
                              Retry
                            </button>
                          </p>
                        )}
                        {source && (
                          <details className="source">
                            <summary>▤ &nbsp;{source.title}</summary>
                            <p>{source.text}</p>
                            <code>{source.id}</code>
                          </details>
                        )}
                        {t.status !== "running" && (
                          <button
                            className="textButton"
                            onClick={() => showTrace(t.id)}
                          >
                            View trace ↗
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
              {voiceState !== "off" && (
                <div className="voiceLive">
                  <span className="wave">
                    {[0.35, 0.7, 1, 0.55, 0.8, 0.45, 0.9, 0.6, 0.35].map(
                      (v, i) => (
                        <i key={i} style={{ height: 3 + level * v * 24 }} />
                      ),
                    )}
                  </span>
                  {caption ||
                    (voiceState === "connecting"
                      ? "Connecting microphone…"
                      : "Listening · synthesized voice enabled")}
                </div>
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
                    type="button"
                    className={
                      "voiceButton " + (voiceState !== "off" ? "enabled" : "")
                    }
                    disabled={!account}
                    onClick={() => void toggleVoice()}
                  >
                    <span>≋</span>
                    {voiceState === "off" ? "Voice mode" : "End voice"}
                  </button>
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
              <span className="avatar">JD</span>
              <div>
                <strong>Jamie Davis</strong>
                <small>Demo customer</small>
              </div>
              <button
                onClick={() => {
                  setPicker(true);
                  setError("");
                }}
                disabled={busy}
              >
                Switch
              </button>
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
            <p>Each workspace starts with its own invoice and conversation.</p>
            <label>
              Demo account
              <select value={tier} onChange={(e) => setTier(e.target.value)}>
                <option>Pro</option>
                <option>Starter</option>
                <option>Contract</option>
              </select>
            </label>
            {needsCode && (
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
    </div>
  );
}
