# Loopp Support Desk

Loopp Support Desk is a customer-support assessment built around a $24 renewal. Ask whether it qualifies for a refund, confirm by voice and look up the receipt in chat. Switching from Pro to Starter opens an isolated workspace with the same invoice age and a different applicable policy. All accounts and financial actions are fictional.

The [hosted desk](https://loopp-support-desk.vercel.app) currently requires a private development access code. For local testing, follow the setup below. Once the public demo launches, opening the same link will start a Pro workspace. Select **Check a refund** to try it.

## Run locally

Use Node 22, npm, Python 3.13 and uv. Docker runs the same pgvector engine used by the hosted backend.

```sh
cp -n .env.example .env
docker compose up -d --wait db
uv sync --locked
npm --prefix web ci
```

For local pgvector, set `DATABASE_URL=postgresql://postgres:loopp-local-only@127.0.0.1:55439/loopp_support_desk` in `.env`. Leave `OPENAI_API_KEY` empty to run the offline planner. Set a private `OPERATOR_TOKEN` to use the Operations page. Start the API and frontend in separate terminals.

```sh
uv run --env-file .env python -m api.setup_db
uv run --env-file .env uvicorn api.main:app --host 127.0.0.1 --port 8000
```

```sh
npm --prefix web run dev -- --hostname 127.0.0.1 --port 3000
```

Open [the local desk](http://127.0.0.1:3000). For live chat and transcription, set `OPENAI_API_KEY`, run the index command with `--live`, then restart FastAPI. Indexing reuses existing embeddings by content hash. The zero-setup fallback uses SQLite when `DATABASE_URL` is empty locally. Hosted deployments require Postgres.

## Try the assessment

1. Select **Check a refund** on Pro. Inspect the tier, policy excerpt, similarity and completed tools in **Turn trace**.
2. Enable **Voice mode** and say “yes, please.” While the assistant speaks, interrupt it, then ask for the receipt in chat. Live mode streams mic audio to OpenAI for transcription. The browser speaks the verified sentences. Fixture mode uses browser dictation when supported.
3. Switch to Starter and repeat the eligibility question. Pro allows seven days and Starter allows three. Both invoices are five days old. Ask about a chargeback fee to open a human-review case.
4. Under **Recovery controls**, select a policy timeout for the next lookup or a lost response before confirming a refund. The latter reads the committed receipt back from the ledger. Operations shows recent failures and budget alerts behind a separate operator token.

## Architecture

- **Next.js + TypeScript** maintains one conversation across chat and voice. A fetch-based SSE stream appends approved sentences as tools finish. The voice adapter uses a WebSocket, 24 kHz PCM, browser voice-activity detection, interim captions and local playback cancellation.
- **FastAPI** owns an iteration-limited planner, session state and typed tool choices. The live planner uses OpenAI Responses function calling. It sees the legal tools at each stage. The server checks ownership, confirmation expiry, policy version, amount and a unique invoice refund key inside the write transaction. Customer-facing facts come from policy clauses, verified records and receipts.
- **Retrieval** splits six versioned support documents at clause boundaries. Each chunk keeps its heading, rule and exceptions together. SQL filters tier, contract and effective date before exact cosine top-three search. This small corpus fits an exact scan. Live retrieval uses 256-dimensional OpenAI embeddings. Fixture retrieval uses a deterministic hashed vector. Their similarity thresholds are independent.
- **Guardrails** require a supported topic and applicable evidence above threshold. Missing confirmation asks for a next step. Insufficient evidence opens a ticket. This intentionally narrow billing domain makes amounts, denials and completed actions independently checkable. The exact-text renderer trades some expressiveness for auditable replies.
- **Observability** connects each turn to tool spans, the prompt version, policy scores, model usage, estimated cost and structured server logs. Client timing uses the browser clock. Voice delivery distinguishes completed sentences from interrupted playback. The application stores transcripts and retains no raw microphone recordings.

## Verification

```sh
uv run python -m unittest evals.test_support
uv run python -m evals.calibrate
uv run python -m evals.run
npm --prefix web run typecheck
npm --prefix web run build
```

| Check | Observed result |
| --- | --- |
| Development and held-out fixtures | 30/30 in each split matched the expected disposition, evidence and ledger on SQLite and local PostgreSQL with pgvector 0.8.7. |
| Fixture billing facts | 0 unsupported among 191 checks of amounts, identifiers, eligibility, policy limits, account facts and citations. Negative controls catch fabricated amounts and receipts. |
| Live smoke sample | Three text conversations produced the expected Pro eligibility, Starter denial and human ticket. One synthetic microphone recording produced interim and final captions, grounded eligibility and speech playback. The four stored turns passed 19 targeted billing-fact checks. |
| Browser behavior | Chrome showed the first answer while the second SSE frame was withheld. Refund, reload, session switching, trace access and mobile width passed. A separate virtual-mic test interrupted active browser speech via the actual audio worklet. |
| Hosted walkthrough | On Vercel and Supabase, Chrome streamed the Pro eligibility answer and opened the tool trace. Synthetic microphone audio produced interim captions and a final “Yes, please.” The refund committed once, a second audio input interrupted browser speech, and a subsequent chat lookup retrieved the receipt after reload. |

The 60 fixtures exercise the guardrails with a deterministic planner. Four live turns are a smoke sample. The targeted fact checker covers the billing domain and does not estimate a general model hallucination rate. The live embedding threshold is provisional. The offline sweep shows how raising the threshold changes evidence coverage. Real room noise, device-specific voices and production latency still require testing on the recording device.

## Hosting and spend

The Vercel configuration routes the frontend and FastAPI service under one origin. The demo uses a dedicated Postgres project with pgvector, a private schema and a restricted database login. Configure `DATABASE_URL`, `OPENAI_API_KEY` and `OPERATOR_TOKEN` on the server. During private development, set `REVIEWER_CODE` on Vercel. It gates workspace creation and isolates private sessions from previously issued public cookies. The API rate-limits workspace creation, chat turns and voice sessions. [Vercel Services](https://vercel.com/docs/services) and [Supabase pgvector](https://supabase.com/docs/guides/ai/vector-columns).

Before each paid model or embedding request, the backend atomically reserves its estimated maximum cost in the database. Chat uses reported tokens to settle the reservation. Voice reserves $0.034 before connecting and reconciles a time-based estimate when the socket closes. An uncertain charge stays reserved. If the next reservation would exceed the allowance, the app refuses the call before contacting OpenAI. The Operations page shows settled and reserved usage together. OpenAI billing is authoritative for the invoice.

Local calls and code-protected hosted calls use the development pool. This installation divides its $1 development allowance equally between its two databases. Code-free hosted access uses a separate, lifetime public pool, initially $0. At the owner's explicit launch, set that pool to $1 in the existing hosted ledger and remove the development code from the public deployment. Redeploying or opening another workspace does not reset the balance. The backend also limits public reservations to a cumulative $2 if an administrator configures a higher allowance.
