"use client";
import { useEffect, useRef, useState } from "react";
type Data = {
  alerts: string[];
  budgets: { pool: string; cap: number; used: number }[];
  speech_configured?: boolean;
  speech_budgets?: { pool: string; window: "day" | "week" | "month"; cap: number;
    used: number; reserved: number; remaining: number }[];
  traces: {
    id: string;
    mode: string;
    status: string;
    outcome: string | null;
    ms: number;
    tools: string[];
    errors: number;
  }[];
};
export default function Operations() {
  const [token, setToken] = useState(""),
    [data, setData] = useState<Data | null>(null),
    [error, setError] = useState("");
  const key = useRef("");
  async function load() {
    try {
      const r = await fetch("/api/operations", {
        headers: { Authorization: "Bearer " + key.current },
        cache: "no-store",
      });
      if (!r.ok)
        throw new Error(
          r.status === 403
            ? "Operator access is required."
            : "Operations are temporarily unavailable.",
        );
      setData(await r.json());
      setError("");
    } catch (e) {
      setError((e as Error).message);
    }
  }
  useEffect(() => {
    const id = setInterval(() => {
      if (key.current) void load();
    }, 10000);
    return () => clearInterval(id);
  }, []);
  return (
    <main className="ops">
      <a href="/">← Support desk</a>
      <h1>
        Operations<span>.</span>
      </h1>
      {error && (
        <p role="alert" className="notice">
          {error}
        </p>
      )}
      {!data ? (
        <form
          onSubmit={(e) => {
            e.preventDefault();
            key.current = token;
            void load();
          }}
        >
          <label>
            Operator token
            <input
              value={token}
              onChange={(e) => setToken(e.target.value)}
              type="password"
              required
            />
          </label>
          <button className="primary">View activity</button>
        </form>
      ) : (
        <>
          <h2>Alerts</h2>
          {data.alerts.length ? (
            data.alerts.map((a) => (
              <p className="notice" key={a}>
                {a}
              </p>
            ))
          ) : (
            <p>No active alerts.</p>
          )}
          <h2>API allowance</h2>
          <div className="metrics">
            {data.budgets.map((b) => (
              <div key={b.pool}>
                <strong>
                  {(b.used / 1e6).toFixed(4)} / {(b.cap / 1e6).toFixed(2)} USD
                </strong>
                <small>{b.pool} · used or reserved</small>
              </div>
            ))}
          </div>
          <h2>Speech character allowance</h2>
          {data.speech_configured === false && <p>Azure Speech needs configuration.</p>}
          {!!data.speech_budgets?.length && (
            <table>
              <thead>
                <tr><th>Pool</th><th>Window</th><th>Used</th><th>Reserved</th><th>Remaining</th><th>Limit</th></tr>
              </thead>
              <tbody>
                {data.speech_budgets.map((b) => (
                  <tr key={b.pool + b.window}>
                    <td>{b.pool}</td>
                    <td>{{ day: "Rolling 24 hours", week: "Rolling 7 days", month: "UTC calendar month" }[b.window]}</td>
                    <td>{b.used.toLocaleString()}</td>
                    <td>{b.reserved.toLocaleString()}</td>
                    <td>{b.remaining.toLocaleString()}</td>
                    <td>{b.cap.toLocaleString()}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          <h2>Recent traces</h2>
          <table>
            <thead>
              <tr>
                <th>Trace</th>
                <th>Channel</th>
                <th>Tool chain</th>
                <th>Outcome</th>
                <th>Time</th>
              </tr>
            </thead>
            <tbody>
              {data.traces.map((t) => (
                <tr key={t.id}>
                  <td>
                    <code title={t.id}>{t.id.slice(0, 8)}</code>
                  </td>
                  <td>{t.mode}</td>
                  <td>{t.tools.join(" → ")}</td>
                  <td>{t.outcome || t.status}</td>
                  <td>{t.ms} ms</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </main>
  );
}
