# Loopp Support Desk

I built Loopp to handle a billing question from the first message through the final receipt or support case. You can start in chat, switch to voice, and open the turn trace to see which records and policies the agent used.

**[Try the live demo](https://loopp-support-desk.vercel.app/)** · [Architecture](#architecture) · [Policy catalog](api/policies/catalog.json)

## Try the demo

The desk opens in **Pro** with a fictional $24 renewal. Use **Switch** beside the workspace name to try a different customer. Every invoice, refund, and case in the demo is simulated.

| Workspace | What you can try |
| --- | --- |
| **Pro · Jamie Davis** | Select **Check a refund**. The $24 renewal starts five days old, inside Pro’s seven-day window and $50 limit. When the desk asks for confirmation, turn on **Voice mode** and say “Yes, issue the refund.” Follow up with “When was my refund receipt issued?” |
| **Starter · Mina Patel** | Ask “Can I get a refund on my renewal?” The $12 charge starts five days old. It fits the $25 limit but falls outside Starter’s three-day window. Ask why, then ask when the renewal was billed. |
| **Contract · Rowan Brooks** | Select **Review contract refund** for the $180 team renewal. Negotiated renewals require human review. Ask the desk to open a case, then ask when it was opened. |

- **Voice mode** shows live captions and mic activity. Try speaking while a reply is playing to ask a follow-up. In **Voice settings**, preview Jenny or Ryan and choose the voice that sounds right to you.
- **View trace** shows the tools, policy scores, prompt version, server and browser timings, and the model’s token usage and estimated cost.
- **Compare refund policies** shows the published rules side by side. **Recovery controls** can simulate a policy timeout or a lost response after a refund was recorded.

## Architecture

```mermaid
flowchart TD
    Desk["Next.js desk on Vercel"]
    Desk -->|Chat message| Session["FastAPI resolves the workspace"]
    Desk -->|Mic audio| Voice["FastAPI voice WebSocket"]
    Voice -->|Audio frames| Transcript["OpenAI live transcription"]
    Transcript -->|Captions via FastAPI| VoiceTurn["Desk submits the final transcript"]
    VoiceTurn -->|Voice message| Session
    Session -->|Current request and recent context| Agent["OpenAI Responses agent"]
    Agent -->|Chooses a tool| Tools["FastAPI tools enforce scope and confirmation"]
    Tools -->|Find the applicable policy| Search["Filter by tier, contract and invoice date"]
    Catalog["Versioned policy catalog"] --> Search
    Search -->|Rank matching vectors| DB["Supabase Postgres with pgvector"]
    DB -->|Ranked clause IDs| Search
    Search -->|Policy evidence| Tools
    Tools -->|Look up records or commit an action| DB
    DB -->|Verified records| Tools
    Tools -->|Tool result for the next model step| Agent
    Tools -->|Live status events over SSE| Desk
    Agent -->|Proposed reply| Check["FastAPI validates the reply"]
    Check -->|Chat reply, citations and trace over SSE| Desk
    Check -->|Verified reply text for voice| Speech["Azure Speech"]
    Speech -->|Jenny or Ryan audio| Desk
```

I wanted the model to handle the wording and decide which tool to use next. FastAPI owns the workspace boundary and the checks that decide whether a tool can read a record or write a refund or case. A normal refund turn chains **verify account → retrieve policy → check eligibility**. The next turn can issue the refund after confirmation. Chat and voice share the conversation and the action ledger, so the receipt stays available on either channel. [Agent loop](api/desk_agent.py) · [Action checks](api/tools.py)

### Tech stack

| Technology | What I use it for |
| --- | --- |
| **Next.js, React, TypeScript** | The chat and voice UI, trace drawer, and server-sent event stream. |
| **Python and FastAPI** | Session handling, WebSocket audio, tool execution, reply validation, and request limits. |
| **OpenAI** | `gpt-6-luna` through the Responses API for reasoning and tool calls, `gpt-live-transcribe` for captions, and `text-embedding-3-small` for policy vectors. |
| **Azure Speech** | Jenny and Ryan playback on an F0 Speech resource. The hosted backend uses Vercel OIDC and Microsoft Entra for short-lived credentials. |
| **Supabase Postgres and pgvector** | Workspace sessions, conversations, action and usage ledgers, and vector search for policies. |
| **Vercel** | Hosts the frontend and FastAPI backend under the same public URL. |

## Policies and guardrails

The [policy catalog](api/policies/catalog.json) has six sample documents. They cover Pro and Starter renewal refunds, an archived Pro rule, negotiated contracts, refund receipts, and account verification. I split them by section, keeping each rule and its exceptions together. The catalog currently has one chunk per document.

Live policy search uses 256-dimensional embeddings. It filters by plan, contract status, and invoice date before comparing vectors by cosine similarity. That keeps an archived rule tied to the invoices it actually governed. The live similarity cutoff is **0.32**. Refund eligibility also requires the exact rule in effect for that invoice. Receipts and cases come straight from the current workspace’s ledger. [Retrieval code](api/retrieval.py) · [Database schema](api/schema.sql)

Refunds and cases require explicit customer approval. The server rechecks the pending refund before writing it. If the response is lost after a refund commits, the receipt lookup can recover the original record. **Clear chat** resets conversation context and pending confirmation. The invoice, cases, and receipts stay in the workspace.

## Hosting and spend

I put the limits in the backend so the public demo can stay open on a small budget. Before a metered call, Loopp reserves room in the shared ledger. A request that would exceed the available allowance is rejected before synthesis or inference.

| Limit | Public demo |
| --- | --- |
| **OpenAI** | **$1 lifetime** shared by all visitors across replies, embeddings, and live transcription. |
| **Azure Speech** | **20,000 characters per rolling 24 hours**, **70,000 per rolling seven days**, and **100,000 per UTC calendar month**. Each synthesis request must fit all three. |
| **Chat and voice turns** | **5 submitted turns per minute** per workspace session across both channels. |
| **Microphone** | **90 seconds** per connection, **3 starts per minute**, and one active connection per workspace session. |
| **Speech requests** | **5 per minute** per workspace session and **15 per minute** across the demo. |
| **Agent loop** | Up to **7 model calls per turn** with a **28-second** deadline. |

[Operations](https://loopp-support-desk.vercel.app/operations) shows the ledger to the operator. Turn trace shows the estimate for an individual reply. The bundled voice previews play without a synthesis request. [Budget enforcement](api/store.py)

## Verification

The offline evaluation covers 60 billing cases across development and held-out sets. The regression tests also cover session isolation, safe retries, receipt recovery, voice interruption, and concurrent budget reservations. I used a metered live-model check to exercise tool choice separately from the offline fixtures. [Policy evaluation](evals/cases.json) · [Agent tests](evals/test_desk_agent.py) · [Voice tests](web/tests/voice.test.cjs)
