from contextlib import asynccontextmanager
from dataclasses import replace

from fastapi import Depends, FastAPI, Header, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from education.api.proactive import register_proactive
from education.api.sessions import register_sessions
from education.config import ROOT
from education.core.contracts import tool_catalog, validate
from education.core.runtime import Runtime
from education.core.tools import ToolRegistry
from education.core.types import Actor, DomainError
from education.infrastructure.database import list_entities, put_entity
from education.startup import build_components
from education.memory.service import MemoryService
from education.memory.provider import MemoryProvider


class ExtractionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    message_ids: list[str] = Field(min_length=1, max_length=20)
    idempotency_key: str = Field(min_length=1, max_length=200)


class MemoryCorrectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    content: str = Field(min_length=1, max_length=12000)
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=1, max_length=200)


def create_app(settings=None, *, database=None, clock=None, llm=None):
    components = build_components(settings, database=database, clock=clock, llm=llm)
    settings, clock, database = components.settings, components.clock, components.database
    services, llm = components.services, components.llm
    memory = MemoryService(clock, settings)
    memory_reader = MemoryProvider(clock, settings, services.embedding)
    registry = ToolRegistry(database, services, clock, memory=memory_reader)
    services.llm, services.diagnostic_registry = llm, registry
    runtime = Runtime(database, registry, llm, clock, settings)

    @asynccontextmanager
    async def lifespan(app):
        # Process loss never silently leaves runs looking active forever.
        with database.transaction() as db:
            for run in list_entities(db, "run", public=True):
                if run["status"] == "running":
                    run.update(status="partial", stop_reason="process_restarted", finished_at=clock.now().isoformat())
                    put_entity(db, "run", run["run_id"], run, run["student_id"])
        yield

    app = FastAPI(title="Education Agent", version="0.1.0", lifespan=lifespan)
    app.state.database, app.state.services, app.state.registry, app.state.runtime = database, services, registry, runtime
    app.state.worker = components.worker()
    app.state.memory = memory
    app.state.memory_reader = memory_reader

    @app.exception_handler(DomainError)
    async def domain_error(request, exc):
        if getattr(exc, "diagnostic_audit", None):
            from education.core.diagnostic_audit import recover
            with database.transaction() as db:
                recover(db, exc.diagnostic_audit, clock, exc.code)
        code = 404 if exc.code == "forbidden_or_not_found" else 409 if exc.code in ("version_conflict", "duplicate_conflict") else 422
        return JSONResponse(status_code=code, content={"error": exc.wire()})

    @app.exception_handler(StaleDataError)
    @app.exception_handler(IntegrityError)
    async def conflict(request, exc):
        return JSONResponse(status_code=409, content={"error": DomainError("version_conflict", "并发写入冲突，请使用相同幂等键重试").wire()})

    def authenticate(authorization: str | None = Header(default=None)):
        import secrets
        token = authorization.removeprefix("Bearer ") if authorization and authorization.startswith("Bearer ") else ""
        student_id = next((sid for saved, sid in settings.auth_tokens.items() if token and secrets.compare_digest(token, saved)), None)
        if not student_id:
            from fastapi import HTTPException
            raise HTTPException(401, "需要有效的服务端会话令牌")
        return Actor(student_id)

    def call(name, actor, args):
        validate(tool_catalog()[name]["input_schema"], args)
        with database.transaction() as db:
            result = getattr(services, name)(db, actor, **args)
            validate(tool_catalog()[name]["result_schema"], result)
            return result

    @app.get("/api/health")
    def health():
        with database.transaction() as db: db.execute(select(1))
        return {"status": "ok", "model_configured": bool(settings.llm_api_key and settings.llm_model),
            "embedding_provider": settings.embedding_provider, "data": "synthetic", "stage": "development"}

    @app.get("/api/me")
    def me(actor=Depends(authenticate)):
        return call("get_student_state", actor, {})

    register_proactive(app, authenticate, database, settings)

    @app.get("/api/memories")
    def memories(limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0), actor=Depends(authenticate)):
        with database.transaction() as db:
            return memory.list(db, actor, limit, offset)

    @app.post("/api/memories/extractions")
    def extract_memories(body: ExtractionRequest, actor=Depends(authenticate)):
        with database.transaction() as db:
            return memory.request_extraction(db, actor, body.message_ids, body.idempotency_key)

    @app.get("/api/memories/{memory_id}")
    def memory_detail(memory_id: str, actor=Depends(authenticate)):
        with database.transaction() as db:
            return memory.detail(db, actor, memory_id)

    @app.delete("/api/memories/{memory_id}")
    def delete_memory(memory_id: str, expected_version: int = Query(..., ge=1),
                      idempotency_key: str = Query(..., min_length=1, max_length=200), actor=Depends(authenticate)):
        with database.transaction() as db:
            return memory.delete(db, actor, memory_id, expected_version, idempotency_key)

    @app.post("/api/memories/{memory_id}/corrections")
    def correct_memory(memory_id: str, body: MemoryCorrectionRequest, actor=Depends(authenticate)):
        if not body.content.strip():
            raise DomainError("invalid_input", "纠正原文不能为空")
        with database.transaction() as db:
            return memory.correct(db, actor, memory_id, **body.model_dump())

    @app.patch("/api/preferences")
    async def preferences(request: Request, actor=Depends(authenticate)):
        return call("update_learning_preferences", replace(actor, preferences_authorized=True), await request.json())

    @app.get("/api/knowledge")
    def knowledge(query: str = "", actor=Depends(authenticate)):
        return call("search_knowledge", actor, {"query": query, "limit": 100})

    def search_args(query, knowledge_id, retrieval_mode):
        args = {"query": query, "retrieval_mode": retrieval_mode, "limit": 100}
        if knowledge_id: args["knowledge_ids"] = [knowledge_id]
        return args

    @app.get("/api/exercises")
    def exercises(query: str = "", knowledge_id: str | None = None, retrieval_mode: str = "keyword", actor=Depends(authenticate)):
        return call("search_exercises", actor, search_args(query, knowledge_id, retrieval_mode))

    @app.get("/api/exercises/{exercise_id}")
    def exercise(exercise_id: str, actor=Depends(authenticate)):
        return call("get_exercise", actor, {"exercise_ids": [exercise_id]})

    @app.get("/api/assignments")
    def assignments(actor=Depends(authenticate)):
        return call("get_assigned_exercises", actor, {"limit": 100})

    @app.post("/api/assignments")
    async def assign(request: Request, actor=Depends(authenticate)):
        return call("assign_exercises", actor, await request.json())

    @app.patch("/api/assignments/{assignment_id}")
    async def update_assignment(assignment_id: str, request: Request, actor=Depends(authenticate)):
        return call("update_exercise_assignment", actor, {**(await request.json()), "assignment_id": assignment_id})

    @app.post("/api/attempts")
    async def submit(request: Request, actor=Depends(authenticate)):
        data = await request.json()
        validate({"$ref": "api.schema.json#/$defs/SubmitAnswerRequest"}, data)
        if len(data["student_answer"]) > 16000:
            raise DomainError("invalid_input", "答案过长")
        with database.transaction() as db:
            result = services.submit_answer(db, actor, **data)
            validate({"$ref": "api.schema.json#/$defs/SubmitAnswerResponse"}, result)
            return result

    @app.get("/api/attempts")
    def attempts(actor=Depends(authenticate)):
        return call("get_attempt_history", actor, {"limit": 100})

    @app.get("/api/attempts/{attempt_id}")
    def attempt(attempt_id: str, actor=Depends(authenticate)):
        return call("get_attempt", actor, {"attempt_id": attempt_id, "include_grading_history": True})

    @app.post("/api/attempts/{attempt_id}/revise")
    async def revise(attempt_id: str, request: Request, actor=Depends(authenticate)):
        return call("revise_grading", actor, {**(await request.json()), "attempt_id": attempt_id})

    @app.get("/api/mistakes")
    def mistakes(query: str = "", knowledge_id: str | None = None, retrieval_mode: str = "keyword", actor=Depends(authenticate)):
        return call("search_mistakes", actor, search_args(query, knowledge_id, retrieval_mode))

    @app.get("/api/mistakes/statistics")
    def mistake_statistics(actor=Depends(authenticate)):
        return call("get_mistake_statistics", actor, {})

    @app.get("/api/mistakes/{mistake_id}")
    def mistake(mistake_id: str, actor=Depends(authenticate)):
        return call("get_mistake_details", actor, {"mistake_ids": [mistake_id]})

    @app.patch("/api/mistakes/{mistake_id}")
    async def annotate(mistake_id: str, request: Request, actor=Depends(authenticate)):
        return call("update_mistake_annotation", actor, {**(await request.json()), "mistake_id": mistake_id})

    @app.get("/api/plans")
    def plans(actor=Depends(authenticate)):
        return call("get_learning_plan", actor, {"limit": 100})

    @app.post("/api/plans")
    async def save_plan(request: Request, actor=Depends(authenticate)):
        return call("save_learning_plan", actor, await request.json())

    @app.post("/api/plans/{plan_id}/cancel")
    async def cancel_plan(plan_id: str, request: Request, actor=Depends(authenticate)):
        return call("cancel_learning_plan", actor, {**(await request.json()), "plan_id": plan_id})

    @app.get("/api/tasks")
    def tasks(actor=Depends(authenticate)):
        return call("get_learning_tasks", actor, {"limit": 100})

    @app.post("/api/tasks")
    async def save_tasks(request: Request, actor=Depends(authenticate)):
        return call("save_learning_tasks", actor, await request.json())

    @app.post("/api/tasks/generate")
    async def generate_tasks(request: Request, actor=Depends(authenticate)):
        return call("generate_daily_tasks", actor, await request.json())

    @app.post("/api/tasks/{task_id}/cancel")
    async def cancel_task(task_id: str, request: Request, actor=Depends(authenticate)):
        return call("cancel_learning_task", actor, {**(await request.json()), "task_id": task_id})

    @app.post("/api/tasks/{task_id}/confirm")
    async def confirm(task_id: str, request: Request, actor=Depends(authenticate)):
        return call("confirm_task_completion", replace(actor, confirmation_authorized=True), {**(await request.json()), "task_id": task_id})

    @app.get("/api/progress")
    def progress(actor=Depends(authenticate)):
        return call("get_learning_progress", actor, {})

    @app.get("/api/progress/history")
    async def progress_history(start: str, end: str, actor=Depends(authenticate)):
        return await registry.invoke(actor, "get_progress_history", {"time_range": {"start": start, "end": end}}, {"progress"})

    @app.get("/api/diagnoses")
    def diagnoses(actor=Depends(authenticate)):
        return call("get_student_state", actor, {"fields": ["mastery", "diagnoses"], "limit": 100})

    @app.post("/api/diagnoses")
    async def diagnose(request: Request, actor=Depends(authenticate)):
        data = await request.json()
        validate(tool_catalog()["diagnose_student"]["input_schema"], data)
        with database.transaction() as db:
            result = await services.diagnose_student(db, actor, **data)
            validate(tool_catalog()["diagnose_student"]["result_schema"], result)
            return result

    @app.get("/api/diagnoses/evidence")
    def evidence(knowledge_id: str = "K01", actor=Depends(authenticate)):
        with database.transaction() as db:
            stats, evidence = services.diagnostic_evidence(db, actor, [knowledge_id])
            return {"statistics": stats, "evidence_count": len(evidence)}

    register_sessions(app, authenticate, database, runtime, clock)

    from fastapi.staticfiles import StaticFiles
    dist = ROOT / "frontend" / "dist"
    if dist.exists():
        app.mount("/", StaticFiles(directory=dist, html=True), name="student-ui")
    return app
