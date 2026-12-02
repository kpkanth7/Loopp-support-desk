export type SpeechVoice = { id: string; name: string; accent: string };
export type Account = {
  scenario: string;
  tier: string;
  contract: string;
  capabilities?: { renewal_path: "human_review" | "simulated_refund" };
  refund_policy?: { days: number | null; cap: number | null } | null;
  invoice: string;
  amount: number;
  billed: number;
  engine: "fixture" | "openai";
  voice_micro_usd: number;
  speech_voices?: SpeechVoice[];
};
export type Evidence = { id: string; title: string; text: string };
export type Event = {
  type: string;
  seq?: number;
  ms?: number;
  text?: string;
  tool?: string;
  label?: string;
  message?: string;
  outcome?: string;
  citation?: Evidence;
  citations?: Evidence[];
  accepted?: string | null;
  reason?: string;
  retryable?: boolean;
  confirmation?: { offer: string; label: string; text: string };
  confirmation_offer?: string;
  threshold?: number;
  candidates?: { id: string; title: string; score: number }[];
  prompt?: string;
  prompt_version?: string;
  model?: string;
  micro_usd?: number;
  usage?: {
    input_tokens?: number;
    output_tokens?: number;
    total_tokens?: number;
  };
  result?: Record<string, unknown>;
};
export type Observation = { kind: string; seq: number; ms: number };
export type Turn = {
  id: string;
  question: string;
  mode: string;
  events: Event[];
  status: string;
  observations?: Observation[];
  confirmation_offer?: string;
};
export type Workspace = {
  account: Account | null;
  scenarios: { id: string; name: string; workspace: string; intro: string }[];
  turns: Turn[];
  code_required: boolean;
};

export async function request<T>(path: string, body?: unknown): Promise<T> {
  const res = await fetch(
    path,
    body === undefined
      ? { cache: "no-store" }
      : {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        },
  );
  if (!res.ok) throw new Error(await errorText(res));
  return res.json();
}

async function errorText(res: Response) {
  const body = await res.json().catch(() => ({}));
  return typeof body.detail === "string"
    ? body.detail
    : "The service could not finish this request. Please retry.";
}

export class TurnRateLimit extends Error {}

export async function streamTurn(
  body: object,
  signal: AbortSignal,
  receive: (event: Event) => void,
) {
  const res = await fetch("/api/turn", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  if (res.status === 429) throw new TurnRateLimit(await errorText(res));
  if (!res.ok || !res.body) throw new Error(await errorText(res));
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  let terminal = false;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += value;
      let boundary;
      while ((boundary = buffer.indexOf("\n\n")) >= 0) {
        const frame = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        if (frame.startsWith("data: ")) {
          const event: Event = JSON.parse(frame.slice(6));
          receive(event);
          if (event.type === "turn.done" || event.type === "turn.failed")
            terminal = true;
        }
      }
    }
    if (!terminal && !signal.aborted)
      throw new Error(
        "Connection interrupted. Reopen the trace or check your receipt.",
      );
  } finally {
    reader.releaseLock();
  }
}
export const usd = (n: number) =>
  (n / 100).toLocaleString("en-US", { style: "currency", currency: "USD" });
