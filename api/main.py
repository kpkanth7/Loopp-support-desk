import asyncio
import hmac
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from .agent import run
from .provider import Provider, Unavailable
from .retrieval import index, renewal_policy
from .scenarios import SCENARIOS, scenario_for, workspace_capabilities
from .speech import AUDIO_ERROR, VOICES, AzureSpeech
from .store import Conflict, Limit, RateLimit, Store, digest, session_id
from .voice import voice_session

logging.getLogger("uvicorn.error.loopp").setLevel(logging.INFO)


class SessionInput(BaseModel):
    tier: Literal["Pro", "Starter", "Contract"] = "Pro"
    code: str = Field(default="", max_length=128)


class TurnInput(BaseModel):
    id: UUID
    text: str = Field(min_length=1, max_length=1000)
    mode: Literal["chat", "voice"] = "chat"
    fault: Literal["search_timeout", "after_commit"] | None = None
    confirmation: UUID | None = None


class Observation(BaseModel):
    kind: Literal[
        "first_visible",
        "final_visible",
        "speech_started",
        "speech_finished",
        "speech_interrupted",
    ]
    seq: int = Field(ge=0, le=100)
    ms: int = Field(ge=0, le=600000)


class SpeechInput(BaseModel):
    voice: Literal["jenny", "ryan"] = "jenny"


def make_app(store=None, provider=None, speech=None):
    db = store or Store()
    llm = provider or Provider(db)
    tts = speech or AzureSpeech()

    @asynccontextmanager
    async def lifespan(_):
        if not db.dsn:
            db.initialize()
            await index(db, llm, live=False)
        yield

    app = FastAPI(
        title="Loopp Support Desk", lifespan=lifespan, docs_url=None, redoc_url=None
    )

    @app.middleware("http")
    async def private_cache(req, next_handler):
        response = await next_handler(req)
        response.headers.setdefault("Cache-Control", "private, no-store")
        return response

    def session(req):
        sid = session_id(req.cookies.get("loopp_session", ""))
        row = db.session(sid)
        if not row:
            raise HTTPException(401, "Open a demo workspace to continue.")
        return sid, row

    def limited(key, limit, window=60):
        try:
            db.rate(key, limit, window)
        except RateLimit as exc:
            raise HTTPException(
                429, str(exc), headers={"Retry-After": str(exc.retry_after)}
            ) from exc

    def info(row):
        rule = renewal_policy(row["tier"], row["contract"], row["billed"])
        with db.transaction() as tx:
            voice = tx.one(
                """SELECT COALESCE(SUM(amount),0) AS total FROM usage
                WHERE kind='transcription' AND trace=? AND settled=1""",
                (row["id"][:12],),
            )
        return {
            "voice_micro_usd": voice["total"],
            "scenario": scenario_for(row),
            "tier": row["tier"],
            "contract": row["contract"],
            "capabilities": workspace_capabilities(row),
            "refund_policy": {
                "days": rule.get("days"),
                "cap": rule.get("cap"),
            } if rule else None,
            "invoice": row["invoice"],
            "amount": row["amount"],
            "billed": row["billed"],
            "engine": "openai" if llm.key else "fixture",
            "speech_voices": [
                {"id": voice, "name": profile["name"], "accent": profile["accent"]}
                for voice, profile in VOICES.items()
            ] if tts.configured else [],
        }

    def set_session_cookie(response, req, token):
        response.set_cookie(
            "loopp_session", token, httponly=True, samesite="strict", max_age=7 * 86400,
            secure=bool(os.getenv("VERCEL")) or req.url.scheme == "https",
        )

    def workspace(row):
        return {
            "account": info(row) if row else None,
            "turns": db.history(row["id"]) if row else [],
            "code_required": bool(os.getenv("REVIEWER_CODE")),
            "scenarios": [
                {"id": key, "name": s.name, "workspace": s.workspace, "intro": s.question}
                for key, s in SCENARIOS.items()
            ],
        }

    @app.get("/api/session")
    def get_session(req: Request, response:Response):
        token=req.cookies.get("loopp_session","")
        # Preserve sessions created before the local prototype was renamed.
        legacy=req.cookies.get("folio_session","") if not token else ""
        sid = session_id(token or legacy)
        row = db.session(sid)
        if row and legacy:
            set_session_cookie(response,req,legacy)
            response.delete_cookie("folio_session")
        return workspace(row)

    @app.post("/api/session")
    def new_session(body: SessionInput, req: Request, response: Response):
        limited("new:" + digest(req.client.host if req.client else "unknown"), 20, 600)
        expected = os.getenv("REVIEWER_CODE", "")
        if (expected and not hmac.compare_digest(expected.encode(), body.code.encode())
                and not db.session(session_id(req.cookies.get("loopp_session", "")))):
            raise HTTPException(403, "Enter the development access code to open this workspace.")
        token = db.create(body.tier)
        set_session_cookie(response,req,token)
        return workspace(db.session(session_id(token)))

    @app.post("/api/session/clear")
    def clear_chat(req: Request):
        sid, row = session(req)
        try:
            db.clear_chat(sid)
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        return workspace(row)

    @app.post("/api/turn")
    async def turn(body: TurnInput, req: Request):
        sid, _ = await asyncio.to_thread(session, req)
        text = body.text.strip()
        if not text:
            raise HTTPException(422, "Enter a message.")
        if body.confirmation and not llm.key:
            raise HTTPException(422, "Confirm this offer in a message.")
        uid = str(body.id)
        try:
            await asyncio.to_thread(limited, "turn:" + sid, 5)
            previous = await asyncio.to_thread(db.begin, sid, uid, text, body.mode)
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc

        async def events():
            def frame(e):
                return "data: " + json.dumps(e, ensure_ascii=False) + "\n\n"

            if previous:
                for e in json.loads(previous["events"]):
                    yield frame(e)
                if previous["status"] == "interrupted":
                    yield frame(
                        {
                            "type": "turn.failed",
                            "message": "This turn was interrupted. Check the receipt or retry.",
                        }
                    )
                return
            try:
                async for e in run(
                    db, llm, sid, uid, text, body.mode, body.fault,
                    confirmation=str(body.confirmation) if body.confirmation else None,
                ):
                    yield frame(e)
            except Exception:
                logging.getLogger("uvicorn.error.loopp").exception(
                    "Turn failed, trace=%s", uid
                )
                fail = {
                    "type": "turn.failed",
                    "message": "The request could not finish. Check your receipt before retrying.",
                }
                yield frame(fail)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store, no-transform",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/turn/{turn_id}/cancel")
    def cancel(turn_id: UUID, req: Request):
        sid, _ = session(req)
        return {"interrupted": db.cancel(sid, str(turn_id))}

    @app.get("/api/turn/{turn_id}/events")
    def replay(turn_id: UUID, req: Request, after: int = 0):
        sid, _ = session(req)
        with db.transaction() as tx:
            row = tx.one(
                """SELECT t.events,t.status FROM turns t JOIN sessions s ON s.id=t.sid
                WHERE t.sid=? AND t.id=? AND t.created>s.chat_cleared_at""",
                (sid, str(turn_id)),
            )
        if not row:
            raise HTTPException(404, "Turn not found.")
        return {
            "events": [e for e in json.loads(row["events"]) if e["seq"] > after],
            "status": row["status"],
        }

    @app.websocket("/api/voice")
    async def voice(ws: WebSocket):
        await voice_session(ws, db, llm)

    @app.post("/api/turn/{turn_id}/speech")
    async def speech_reply(turn_id: UUID, body: SpeechInput, req: Request):
        sid, _ = await asyncio.to_thread(session, req)
        if not tts.configured:
            raise HTTPException(503, AUDIO_ERROR)

        def verified_reply():
            with db.transaction() as tx:
                return tx.one(
                    """SELECT t.events FROM turns t JOIN sessions s ON s.id=t.sid
                    WHERE t.sid=? AND t.id=? AND t.created>s.chat_cleared_at AND t.status='done'""",
                    (sid, str(turn_id)),
                )

        row = await asyncio.to_thread(verified_reply)
        if not row:
            raise HTTPException(404, "Completed reply not found.")
        text = " ".join(e["text"] for e in json.loads(row["events"]) if e["type"] == "answer.delta").strip()
        if not text or len(text) > 2000:
            raise HTTPException(422, "This reply is unavailable for playback.")
        await asyncio.to_thread(limited, "speech:" + sid, 5)
        await asyncio.to_thread(limited, "speech:azure", 15)
        try:
            audio = await tts.render(
                db, llm.pool, sid + ":" + str(turn_id), body.voice, text,
                assertion=req.headers.get("x-vercel-oidc-token"),
            )
        except Limit as exc:
            raise HTTPException(429, str(exc)) from exc
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except Unavailable as exc:
            raise HTTPException(503, str(exc)) from exc
        return Response(audio, media_type="audio/mpeg")

    @app.post("/api/turn/{turn_id}/observations")
    def observe(turn_id: UUID, body: Observation, req: Request):
        sid, _ = session(req)
        uid = str(turn_id)
        with db.transaction(True) as tx:
            row = tx.one("SELECT events FROM turns WHERE sid=? AND id=?", (sid, uid))
            if not row:
                raise HTTPException(404, "Turn not found.")
            if body.seq not in {
                e["seq"]
                for e in json.loads(row["events"])
                if e["type"] == "answer.delta"
            }:
                raise HTTPException(422, "Unknown answer segment.")
            tx.run(
                "INSERT INTO observations VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING",
                (sid, uid, body.kind, body.seq, body.ms),
            )
        return {"recorded": True}

    @app.get("/api/operations")
    def operations(req: Request):
        key = os.getenv("OPERATOR_TOKEN")
        if not key or not hmac.compare_digest(
            req.headers.get("authorization", "").encode(), ("Bearer " + key).encode()
        ):
            raise HTTPException(403, "Operator access required.")
        with db.transaction() as tx:
            rows = tx.all(
                "SELECT id,mode,created,status,events FROM turns ORDER BY created DESC LIMIT 100"
            )
            budgets = tx.all("SELECT * FROM budgets ORDER BY pool")
            now = time.time()
            speech_budgets = [
                window for budget in budgets
                for window in db.speech_windows(tx, budget["pool"], budget["cap"] > 0, now)
            ]
        traces = []
        for row in rows:
            events = json.loads(row.pop("events"))
            failures = [e for e in events if e["type"].endswith(".failed")]
            traces.append(
                {
                    **row,
                    "ms": events[-1]["ms"] if events else 0,
                    "outcome": next(
                        (
                            e.get("outcome")
                            for e in reversed(events)
                            if e.get("outcome")
                        ),
                        None,
                    ),
                    "errors": len(failures),
                    "tools": [e["tool"] for e in events if e["type"] == "tool.started"],
                }
            )
        alerts = [
            f"{b['pool']} allowance above 80%"
            for b in budgets
            if b["cap"] > 0 and b["used"] >= b["cap"] * 0.8
        ]
        if tts.configured:
            alerts.extend(
                f"{w['pool']} speech {w['window']} allowance at or above 80%"
                for w in speech_budgets
                if w["cap"] > 0 and (w["used"] + w["reserved"]) * 5 >= w["cap"] * 4
            )
        if (
            sum(
                r["status"] == "failed" and r["created"] >= time.time() - 300
                for r in traces
            )
            >= 3
        ):
            alerts.append("Three or more turns failed in the last five minutes.")
        return {"traces": traces, "budgets": budgets, "speech_budgets": speech_budgets,
                "speech_configured": tts.configured, "alerts": alerts}

    return app


app = make_app()
