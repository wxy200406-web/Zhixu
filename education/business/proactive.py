"""Opt-in monitoring and transactional in-app task reminders."""
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select

from education.business.proactive_actions import ActionManager
from education.business.proactive_monitor import observe_grading, observe_schedule
from education.business.proactive_rules import allowed_time, close_need, open_task, save_need
from education.business.common import emit, enqueue, fingerprint
from education.core.types import Actor, DomainError
from education.infrastructure.database import DeliveryRow, Entity, EventRow, list_entities, put_entity


CHECK_HOUR = 18
TASK_EVENTS = {"learning_task_created", "learning_task_updated"}
TASK_END_EVENTS = {"learning_task_completed", "learning_task_cancelled"}
GRADING_EVENTS = {"answer_graded", "grading_revised", "exercise_quarantined"}


class Proactive:
    def __init__(self, clock, settings, services):
        self.clock, self.settings, self.services = clock, settings, services
        self.actions = ActionManager(self)

    def lock_student(self, db, student_id):
        student = db.scalar(select(Entity).where(Entity.kind == "student", Entity.entity_id == student_id)
            .with_for_update().execution_options(populate_existing=True))
        if student is None:
            raise DomainError("forbidden_or_not_found", "学生不存在")
        return ZoneInfo(student.data.get("timezone", self.settings.timezone))

    def preferences(self, db, student_id):
        row = db.get(Entity, ("proactive_settings", student_id), populate_existing=True)
        defaults = {"version": 0, "task_reminders": False, "monitor_learning": False, "open_analysis": False,
            "action_suggestions": False, "prepare_resources": False, "action_policy": "rules",
            "quiet_start_minute": 22 * 60, "quiet_end_minute": 8 * 60}
        return defaults | row.data if row else defaults

    def configure(self, db, actor, expected_version, **changes):
        zone = self.lock_student(db, actor.student_id)
        current = self.preferences(db, actor.student_id)
        if current["version"] != expected_version:
            raise DomainError("version_conflict", "主动学习设置已更新")
        current.update(changes, version=expected_version + 1)
        put_entity(db, "proactive_settings", actor.student_id, current, actor.student_id)
        if any(current[key] for key in ("task_reminders", "monitor_learning", "open_analysis", "action_suggestions",
                "prepare_resources")):
            now = self.clock.now().astimezone(zone)
            self.schedule_check(db, actor, current, max(now, now.replace(hour=CHECK_HOUR, minute=0, second=0, microsecond=0)))
        return current

    def schedule_check(self, db, actor, preferences, when):
        key = fingerprint([actor.student_id, preferences["version"], when.date().isoformat()])
        enqueue(db, self.clock, "proactive_check", {"student_id": actor.student_id,
            "version": preferences["version"]}, "proactive-check:" + key,
            scheduled_at=when.astimezone(self.clock.now().tzinfo))

    def route(self, db, event):
        if not self.settings.proactive_enabled or not event.student_id:
            return
        kind = event.data["event_type"]
        if kind not in TASK_EVENTS | TASK_END_EVENTS | GRADING_EVENTS:
            return
        preferences = self.preferences(db, event.student_id)
        task_event = kind in TASK_EVENTS | TASK_END_EVENTS
        if (task_event and preferences["task_reminders"]) or (kind in GRADING_EVENTS and preferences["monitor_learning"]):
            version = preferences["version"]
            enqueue(db, self.clock, "proactive_event", {"student_id": event.student_id,
                "event_id": event.event_id, "version": version}, f"proactive-event:{event.event_id}:{version}")

    def observe(self, db, payload):
        actor = Actor(payload["student_id"])
        zone = self.lock_student(db, actor.student_id)
        preferences = self.preferences(db, actor.student_id)
        if not self.settings.proactive_enabled or preferences["version"] != payload["version"]:
            return
        now = self.clock.now().astimezone(zone)
        if "event_id" in payload:
            event = db.get(EventRow, payload["event_id"])
            key = (payload["event_id"], "proactive")
            if not event or event.student_id != actor.student_id or db.get(DeliveryRow, key):
                return
            kind = event.data["event_type"]
            if kind in GRADING_EVENTS and preferences["monitor_learning"]:
                observe_grading(db, self.services, actor, now, event)
            if kind in TASK_EVENTS and preferences["task_reminders"] and now.hour >= CHECK_HOUR:
                self.find_due_tasks(db, actor, preferences, now, event.event_id)
            if kind in TASK_END_EVENTS and preferences["task_reminders"]:
                task_id = event.data["payload"]["task_id"]
                task = db.get(Entity, ("task", task_id))
                if task and task.student_id == actor.student_id and task.data["status"] in {"completed", "cancelled"}:
                    for need in list_entities(db, "candidate_need", actor.student_id):
                        if need["need_type"] == "time_risk" and need["scope"]["task_id"] == task_id:
                            close_need(db, actor, need["need_id"], "resolved")
            db.add(DeliveryRow(event_id=event.event_id, subscriber="proactive", data={"status": "success"}))
            self.actions.assess(db, actor, preferences, now)
            return
        next_check = datetime.combine(now.date(), time(CHECK_HOUR), zone)
        if next_check <= now:
            next_check += timedelta(days=1)
        self.schedule_check(db, actor, preferences, next_check)
        ruled = preferences["task_reminders"] and now.hour >= CHECK_HOUR and self.find_due_tasks(db, actor, preferences, now)
        if preferences["monitor_learning"]:
            grading_rule = observe_grading(db, self.services, actor, now)
            schedule_rule = observe_schedule(db, actor, now)
            ruled = ruled or grading_rule or schedule_rule
        if preferences.get("open_analysis") and now.hour >= CHECK_HOUR and not ruled:
            day = now.date().isoformat()
            enqueue(db, self.clock, "proactive_analysis", {"student_id": actor.student_id, "date": day,
                "version": preferences["version"]}, "proactive-analysis:" + fingerprint([actor.student_id, day, preferences["version"]]))
        for need in list_entities(db, "candidate_need", actor.student_id):
            if now >= datetime.fromisoformat(need["expires_at"]):
                close_need(db, actor, need["need_id"], "expired")
        self.actions.assess(db, actor, preferences, now)

    def find_due_tasks(self, db, actor, preferences, now, event_id=None):
        day = now.date().isoformat()
        tasks = [task for task in list_entities(db, "task", actor.student_id) if task["date"] == day and open_task(task)]
        for task in tasks:
            task_id = task["task_id"]
            expiry = datetime.combine(now.date() + timedelta(days=1), time.min, now.tzinfo)
            need_id = save_need(db, actor, "time_risk", {"task_id": task_id, "date": day},
                [{"kind": "task", "id": task_id, "version": task["version"]}], now, expiry,
                "该学习任务在学生当地日期内到期，当前仍待完成", event_id)
            action_id = "action_" + fingerprint([need_id, preferences["version"], task["version"]])
            when = allowed_time(now, preferences)
            if db.get(Entity, ("proactive_action", action_id)):
                continue
            action = {"action_id": action_id, "need_id": need_id, "action_type": "send_reminder",
                "need_version": db.get(Entity, ("candidate_need", need_id)).version,
                "task_id": task_id, "task_version": task["version"], "consent_version": preferences["version"],
                "date": day, "state": "scheduled", "version": 1, "execute_at": when.astimezone(timezone.utc).isoformat(),
                "expires_at": expiry.astimezone(timezone.utc).isoformat()}
            if when >= expiry:
                action.update(state="cancelled", reason="quiet_hours", finished_at=now.isoformat())
            put_entity(db, "proactive_action", action_id, action, actor.student_id)
            if action["state"] == "scheduled":
                enqueue(db, self.clock, "proactive_reminder", {"student_id": actor.student_id,
                    "action_id": action_id}, "remind:" + action_id, scheduled_at=when.astimezone(self.clock.now().tzinfo))
        return bool(tasks)

    def remind(self, db, payload):
        actor = Actor(payload["student_id"])
        zone = self.lock_student(db, actor.student_id)
        row = db.get(Entity, ("proactive_action", payload["action_id"]), populate_existing=True)
        if not row or row.student_id != actor.student_id or row.data["state"] != "scheduled":
            return
        action = dict(row.data)
        preferences = self.preferences(db, actor.student_id)
        task_row = db.scalar(select(Entity).where(Entity.kind == "task", Entity.entity_id == action["task_id"],
            Entity.student_id == actor.student_id).with_for_update().execution_options(populate_existing=True))
        now = self.clock.now().astimezone(zone)
        status, reason = self.reminder_status(db, actor, preferences, action, task_row, now)
        action.update(state=status, reason=reason, version=row.version + 1, finished_at=now.isoformat())
        if status == "succeeded":
            effect = "notice_" + fingerprint([actor.student_id, action["date"]])
            notification = {"notification_id": effect, "action_id": action["action_id"], "task_id": action["task_id"],
                "title": "学习任务待完成", "task_title": task_row.data.get("title"),
                "created_at": now.isoformat(), "date": action["date"]}
            put_entity(db, "proactive_notification", effect, notification, actor.student_id)
            action["notification_id"] = effect
            self.actions.feedback(db, actor, action, "execution", "succeeded", {"kind": "notification", "id": effect})
            for dimension in ("acceptance", "completion", "outcome"):
                self.actions.feedback(db, actor, action, dimension, "unknown")
            emit(db, self.clock, actor, "action_executed", {"action_id": action["action_id"], "notification_id": effect})
        put_entity(db, "proactive_action", row.entity_id, action, actor.student_id, row.version)
        if reason == "task_changed" and task_row and task_row.data["status"] in {"completed", "cancelled"}:
            close_need(db, actor, action["need_id"], "resolved")

    def reminder_status(self, db, actor, preferences, action, task_row, now):
        if not self.settings.proactive_enabled or not preferences["task_reminders"] or preferences["version"] != action["consent_version"]:
            return "cancelled", "consent_changed"
        if now >= datetime.fromisoformat(action["expires_at"]) or now.date().isoformat() != action["date"]:
            return "expired", "window_ended"
        if not task_row or not open_task(task_row.data) or task_row.version != action["task_version"]:
            return "cancelled", "task_changed"
        need = db.get(Entity, ("candidate_need", action["need_id"]))
        if not need or need.student_id != actor.student_id or need.data["status"] != "observing" or need.version != action.get("need_version"):
            return "cancelled", "need_changed"
        if allowed_time(now, preferences) > now:
            return "cancelled", "quiet_hours"
        sent = list_entities(db, "proactive_notification", actor.student_id)
        if any(n["date"] == action["date"] or now - datetime.fromisoformat(n["created_at"]) < timedelta(hours=24)
                for n in sent):
            return "cancelled", "cooldown"
        if any(other["action_type"] == "verification_exercise" and other["state"] == "succeeded"
                and now - datetime.fromisoformat(other["finished_at"]) < timedelta(hours=24)
                for other in list_entities(db, "proactive_action", actor.student_id)):
            return "cancelled", "cooldown"
        return "succeeded", "delivered"
