import type { Turn } from "./lib";

export function Trace({ turn, voiceCost, close }: { turn?: Turn; voiceCost:number; close: () => void }) {
  const events = turn?.events || [];
  const usage = events.filter((e) => e.type === "model.usage");
  const tokens = usage.reduce(
    (s, e) =>
      s +
      (e.usage?.total_tokens ??
        (e.usage?.input_tokens || 0) + (e.usage?.output_tokens || 0)),
    0,
  );
  const cost = usage.reduce((s, e) => s + (e.micro_usd || 0), 0);
  const evidence = events.find((e) => e.type === "evidence.checked");
  const decision = events.find((e) => e.type === "decision.checked");
  const prompt = events.find((e) => e.prompt);
  return (
    <aside className="tracePanel" aria-label="Turn trace">
      <div className="panelHeading">
        <h2>Turn trace</h2>
        <button className="close" onClick={close} aria-label="Close trace">
          ×
        </button>
      </div>
      {!turn ? (
        <p>Send a message to inspect its tool calls, sources and usage.</p>
      ) : (
        <>
          <p className="mono traceId">{turn.id}</p>
          <div className="metrics">
            <div>
              <strong>{events.at(-1)?.ms ?? 0} ms</strong>
              <small>Server time</small>
            </div>
            <div>
              <strong>{tokens}</strong>
              <small>Text tokens</small>
            </div>
            <div>
              <strong>
                {(cost / 1e6).toLocaleString("en-US", {
                  style: "currency",
                  currency: "USD",
                  minimumFractionDigits: 5,
                })}
              </strong>
              <small>Text + retrieval</small>
            </div>
            {voiceCost>0 && <div><strong>{(voiceCost/1e6).toLocaleString("en-US",{style:"currency",currency:"USD",minimumFractionDigits:5})}</strong><small>Session voice estimate</small></div>}
          </div>
          {!!turn.observations?.length && (
            <section>
              <h3>Browser timing</h3>
              {turn.observations.map((s) => (
                <div className="candidate" key={s.kind + s.seq}>
                  <span>{s.kind.replaceAll("_", " ")}</span>
                  <code>{s.ms} ms</code>
                </div>
              ))}
            </section>
          )}
          <h3>Tool timeline</h3>
          <ol className="timeline">
            {events
              .filter((e) => e.type.startsWith("tool."))
              .map((e) => (
                <li key={e.seq}>
                  <i className={e.type.endsWith("failed") ? "bad" : ""} />
                  <span>
                    <b>{e.label}</b>
                    <small>
                      {e.type.split(".")[1]}
                      {e.result?.tier ? " · " + e.result.tier : ""}
                    </small>
                  </span>
                  <code>{e.ms}ms</code>
                </li>
              ))}
          </ol>
          {evidence && (
            <section>
              <h3>Policy evidence</h3>
              <p>{evidence.reason}</p>
              <small>Similarity threshold {evidence.threshold}</small>
              {evidence.candidates?.map((c) => (
                <div className="candidate" key={c.id}>
                  <span>
                    {c.id === evidence.accepted ? "✓ " : ""}
                    {c.title}
                  </span>
                  <code>{c.score.toFixed(2)}</code>
                </div>
              ))}
            </section>
          )}
          {decision?.reason && (
            <section>
              <h3>Decision</h3>
              <p>{decision.reason}</p>
            </section>
          )}
          {prompt && (
            <details>
              <summary>System prompt{prompt.prompt_version ? ` · ${prompt.prompt_version}` : ""}</summary>
              <p>{prompt.prompt}</p>
            </details>
          )}
          {usage.map((e, i) => (
            <details key={i}>
              <summary>{e.model} usage{e.label ? ` · ${e.label}` : ""}</summary>
              <pre>{JSON.stringify(e.usage, null, 2)}</pre>
            </details>
          ))}
        </>
      )}
    </aside>
  );
}
