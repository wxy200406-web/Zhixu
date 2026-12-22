"""Authenticated sessions, run submission and resumable event delivery."""
import asyncio
import base64
import json
import re
from dataclasses import replace

from fastapi import BackgroundTasks, Depends, Header, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from education.core.contracts import validate
from education.core.commitments import PATTERNS
from education.core.context import TOOL_MARKUP, UNREADABLE_REPLY, visible_history
from education.core.types import DomainError, uid
from education.infrastructure.database import Entity, RunEvent, get_entity, list_entities, put_entity


def register_sessions(app, authenticate, database, runtime, clock):
    @app.post("/api/sessions")
    def new_session(actor=Depends(authenticate)):
        session_id = uid("session")
        data = {"session_id": session_id, "student_id": actor.student_id, "active_execution_id": None,
            "summary": "", "created_at": clock.now().isoformat()}
        with database.transaction() as db: put_entity(db, "session", session_id, data, actor.student_id)
        return data

    @app.get("/api/sessions")
    def sessions(actor=Depends(authenticate)):
        with database.transaction() as db:
            return {"sessions": list_entities(db, "session", actor.student_id)}

    @app.get("/api/sessions/{session_id}/messages")
    def history(session_id: str, actor=Depends(authenticate)):
        with database.transaction() as db:
            get_entity(db, "session", session_id, actor.student_id)
            return {"messages": visible_history(db, actor.student_id, session_id)}

    @app.post("/api/sessions/{session_id}/messages")
    async def chat(session_id: str, request: Request, background: BackgroundTasks, actor=Depends(authenticate)):
        return submit(session_id, await request.json(), background, actor)

    @app.post("/api/sessions/{session_id}/photos")
    async def photo(session_id: str, request: Request, background: BackgroundTasks, actor=Depends(authenticate)):
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 3_000_000:
                raise DomainError("invalid_input", "照片过大，请裁剪后重试")
            body.extend(chunk)
        try:
            data = json.loads(body)
            image = data.pop("image")
            raw = base64.b64decode(image, validate=True)
            if not raw.startswith(b"\xff\xd8\xff") or not raw.endswith(b"\xff\xd9"):
                raise ValueError
        except (KeyError, TypeError, AttributeError, ValueError):
            raise DomainError("invalid_input", "照片格式无效，请重新选择照片") from None
        return submit(session_id, data, background, actor, image)

    def submit(session_id, data, background, actor, image=None):
        validate({"$ref": "api.schema.json#/$defs/ChatRequest"}, data)
        if data["session_id"] != session_id: raise DomainError("invalid_input", "会话路径与请求不一致")
        actor = replace(actor, session_id=session_id)
        result = runtime.create_run(actor, data["content"], data["idempotency_key"], image=image)
        # A duplicate POST must not spawn a second executor for the same run.
        with database.transaction() as db:
            key = "executor_" + result["run_id"]
            if not db.get(Entity, ("run_executor", key)):
                put_entity(db, "run_executor", key, {"run_id": result["run_id"]}, actor.student_id)
                background.add_task(runtime.execute, actor, result["run_id"], image=image)
        return result

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str, actor=Depends(authenticate)):
        with database.transaction() as db: return get_entity(db, "run", run_id, actor.student_id)

    @app.post("/api/runs/{run_id}/cancel")
    def cancel(run_id: str, actor=Depends(authenticate)):
        return runtime.cancel(actor, run_id)

    @app.get("/api/runs/{run_id}/events")
    async def events(run_id: str, request: Request, last_event_id: str | None = Header(default=None), after: int = 0, actor=Depends(authenticate)):
        with database.transaction() as db: get_entity(db, "run", run_id, actor.student_id)
        try: cursor = max(after, int(last_event_id or 0))
        except ValueError: raise DomainError("invalid_input", "无效 Last-Event-ID") from None
        async def stream():
            nonlocal cursor
            previous = ""
            while not await request.is_disconnected():
                with database.transaction() as db:
                    # Read status first so a racing commit cannot hide the final events.
                    run = get_entity(db, "run", run_id, actor.student_id)
                    rows = list(db.scalars(select(RunEvent).where(RunEvent.run_id == run_id,
                        RunEvent.student_id == actor.student_id, RunEvent.id > cursor).order_by(RunEvent.id)))
                for row in rows:
                    wire = {"event_id": str(row.id), "run_id": run_id, "type": row.event_type, **row.data}
                    if row.event_type == "final" and TOOL_MARKUP.search(wire["payload"].get("content") or ""):
                        wire["payload"] = {**wire["payload"], "content": UNREADABLE_REPLY}
                    yield "id: " + str(row.id) + "\ndata: " + json.dumps(wire, ensure_ascii=False) + "\n\n"
                    cursor = row.id
                if run["status"] != "running": break
                # Ephemeral snapshots have no SSE id and never advance replay cursors.
                draft = runtime.previews.get(run_id, "")
                if draft and any(re.search(pattern, draft) for pattern in PATTERNS.values()):
                    draft = ""
                if draft != previous:
                    previous = draft
                    yield "data: " + json.dumps({"run_id": run_id, "type": "preview",
                        "payload": {"content": draft}}, ensure_ascii=False) + "\n\n"
                yield ": heartbeat\n\n"
                await asyncio.sleep(.3)
        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
