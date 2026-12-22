"""Student notification preferences and versioned action decisions."""
from typing import Literal

from fastapi import Depends, Query
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from education.business.common import page
from education.infrastructure.database import get_entity, list_entities


class ProactiveSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(ge=0)
    task_reminders: bool
    monitor_learning: bool = False
    open_analysis: bool = False
    action_suggestions: bool = False
    prepare_resources: bool = False
    action_policy: Literal["rules", "model"] = "rules"
    quiet_start_minute: int = Field(default=1320, ge=0, le=1439)
    quiet_end_minute: int = Field(default=480, ge=0, le=1439)


class ActionRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(strict=True, ge=1)


class ActionApproval(ActionRevision):
    payload_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    execute_at: AwareDatetime | None = None


def register_proactive(app, authenticate, database, settings):
    @app.get("/api/proactive/settings")
    def proactive_settings(actor=Depends(authenticate)):
        with database.transaction() as db:
            return app.state.worker.proactive.preferences(db, actor.student_id) | {"available": settings.proactive_enabled}

    @app.put("/api/proactive/settings")
    def set_proactive_settings(body: ProactiveSettingsRequest, actor=Depends(authenticate)):
        with database.transaction() as db:
            return app.state.worker.proactive.configure(db, actor, **body.model_dump()) | {"available": settings.proactive_enabled}

    @app.get("/api/proactive/notifications")
    def proactive_notifications(limit: int = Query(20, ge=1, le=100), cursor: str | None = None,
                              actor=Depends(authenticate)):
        with database.transaction() as db:
            notices = list_entities(db, "proactive_notification", actor.student_id)
        notices.sort(key=lambda item: (item["created_at"], item["notification_id"]), reverse=True)
        items, next_cursor = page(notices, limit, cursor)
        return {"notifications": items, "next_cursor": next_cursor}

    @app.get("/api/proactive/actions")
    def proactive_actions(limit: int = Query(30, ge=1, le=100), cursor: str | None = None,
                          actor=Depends(authenticate)):
        with database.transaction() as db:
            actions = list_entities(db, "proactive_action", actor.student_id)
        actions.sort(key=lambda item: (item["state"] in {"awaiting_approval", "scheduled"},
            item.get("created_at", item.get("execute_at", "")), item["action_id"]), reverse=True)
        items, next_cursor = page(actions, limit, cursor)
        return {"actions": items, "next_cursor": next_cursor}

    @app.get("/api/proactive/actions/{action_id}")
    def proactive_action(action_id: str, actor=Depends(authenticate)):
        with database.transaction() as db:
            value = get_entity(db, "proactive_action", action_id, actor.student_id)
            feedback = [item for item in list_entities(db, "action_feedback", actor.student_id)
                if item["action_id"] == action_id]
            trace = get_entity(db, "trace", value["trace_span_id"], actor.student_id) if value.get("trace_span_id") else None
            return {"action": value, "feedback": feedback, "trace": trace}

    @app.post("/api/proactive/actions/{action_id}/approve")
    def approve_action(action_id: str, body: ActionApproval, actor=Depends(authenticate)):
        with database.transaction() as db:
            return app.state.worker.proactive.actions.command(db, actor, action_id, "approve", **body.model_dump())

    @app.post("/api/proactive/actions/{action_id}/{command}")
    def stop_action(action_id: str, command: Literal["reject", "cancel"], body: ActionRevision,
                    actor=Depends(authenticate)):
        with database.transaction() as db:
            return app.state.worker.proactive.actions.command(db, actor, action_id, command, **body.model_dump())
