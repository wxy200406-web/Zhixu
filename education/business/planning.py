from copy import deepcopy
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from education.business.common import PartialResult, check_version, emit, once, page
from education.core.types import DomainError, uid
from education.infrastructure.database import put_entity


class PlanningMixin:
    def validate_plan(self, db, actor, start_date, end_date, milestones):
        if start_date > end_date or not milestones:
            raise DomainError("invalid_input", "计划需要正确的起止日期和至少一个阶段")
        knowledge = {k["knowledge_id"]: k for k in self.get_knowledge_detail(db, actor,
            list({k for m in milestones for k in m["knowledge_ids"]}))["results"]}
        earliest = {}
        for m in milestones:
            if not start_date <= m["start_date"] <= m["end_date"] <= end_date:
                raise DomainError("validation_failed", "阶段日期必须位于计划范围内")
            for k in m["knowledge_ids"]:
                earliest[k] = min(earliest.get(k, m["start_date"]), m["start_date"])
        for k, start in earliest.items():
            for prerequisite in knowledge[k]["prerequisite_ids"]:
                if prerequisite in earliest and earliest[prerequisite] > start:
                    raise DomainError("validation_failed", "阶段顺序违反知识前置依赖")

    def save_learning_plan(self, db, actor, plan_id, goal, start_date, end_date, milestones,
                           idempotency_key, expected_version=None, reason=None):
        payload = dict(plan_id=plan_id, goal=goal, start_date=start_date, end_date=end_date,
            milestones=milestones, expected_version=expected_version, reason=reason)
        def write():
            from education.business.request_scope import check_write_scope
            check_write_scope(actor, "save_learning_plan", payload)
            self.validate_plan(db, actor, start_date, end_date, milestones)
            previous = self.owned(db, actor, "plan", plan_id) if plan_id else None
            if previous:
                check_version(previous, expected_version)
                if previous["status"] != "active": raise DomainError("precondition_failed", "已结束计划不能修改")
                put_entity(db, "plan_history", plan_id + ":" + str(previous["version"]), previous, actor.student_id)
            now, pid = self.clock.now().isoformat(), plan_id or uid("plan")
            normalized = [deepcopy(m) | {"milestone_id": m.get("milestone_id") or uid("milestone")} for m in milestones]
            if len({m["milestone_id"] for m in normalized}) != len(normalized):
                raise DomainError("invalid_input", "阶段ID重复")
            plan = {"plan_id": pid, "student_id": actor.student_id, "version": previous["version"]+1 if previous else 1,
                "status": "active", "goal": goal, "start_date": start_date, "end_date": end_date, "milestones": normalized,
                "created_at": previous["created_at"] if previous else now, "updated_at": now, "reason": reason}
            affected = []
            if previous:
                for task in self.all_owned(db, actor, "task"):
                    if task["plan_id"] == pid and task["status"] not in ("completed", "cancelled"):
                        old = task["version"]
                        put_entity(db, "task_history", task["task_id"] + ":" + str(old), task, actor.student_id)
                        task.update(needs_replanning=True, version=old+1)
                        put_entity(db, "task", task["task_id"], task, actor.student_id, old)
                        affected.append(task["task_id"])
            put_entity(db, "plan", pid, plan, actor.student_id, expected_version if previous else None)
            if actor.request_scope and actor.request_scope.get("daily_minutes") is not None:
                put_entity(db, "plan_constraints", pid, {"plan_id": pid, "daily_minutes": actor.request_scope["daily_minutes"],
                    "source_run_id": actor.run_id}, actor.student_id)
            emit(db, self.clock, actor, "learning_plan_updated" if previous else "learning_plan_created", {"plan_id": pid, "version": plan["version"], "affected_task_ids": affected})
            return {"plan": plan, "affected_task_ids": affected}
        return once(db, actor, "save_learning_plan", idempotency_key, payload, write)

    def cancel_learning_plan(self, db, actor, plan_id, reason, expected_version):
        plan = self.owned(db, actor, "plan", plan_id)
        check_version(plan, expected_version)
        affected = []
        if plan["status"] == "cancelled": return {"plan": plan, "affected_task_ids": []}
        if plan["status"] == "completed": raise DomainError("precondition_failed", "已完成计划保留历史")
        for task in self.all_owned(db, actor, "task"):
            if task["plan_id"] == plan_id and task["status"] not in ("completed", "cancelled"):
                self.cancel_learning_task(db, actor, task["task_id"], reason, task["version"])
                affected.append(task["task_id"])
        put_entity(db, "plan_history", plan_id + ":" + str(plan["version"]), plan, actor.student_id)
        plan.update(status="cancelled", reason=reason, version=plan["version"]+1, updated_at=self.clock.now().isoformat())
        put_entity(db, "plan", plan_id, plan, actor.student_id, expected_version)
        emit(db, self.clock, actor, "learning_plan_cancelled", {"plan_id": plan_id, "version": plan["version"]})
        return {"plan": plan, "affected_task_ids": affected}

    def save_learning_tasks(self, db, actor, tasks, idempotency_key, daily_minutes_override=None):
        def write():
            from education.business.request_scope import check_write_scope
            check_write_scope(actor, "save_learning_tasks", {})
            if not tasks or len(tasks) > 30:
                raise DomainError("invalid_input", "一次保存1至30个任务")
            existing = self.all_owned(db, actor, "task")
            incoming = [t["task_id"] for t in tasks if t["task_id"]]
            if len(incoming) != len(set(incoming)):
                raise DomainError("invalid_input", "任务ID重复")
            normalized = []
            for item in tasks:
                old = self.owned(db, actor, "task", item["task_id"]) if item["task_id"] else None
                if old:
                    check_version(old, item.get("expected_version"))
                    if old["status"] in ("completed", "cancelled"):
                        raise DomainError("precondition_failed", "已完成/取消任务保留历史")
                if item["knowledge_ids"]: self.get_knowledge_detail(db, actor, item["knowledge_ids"])
                milestone_id = item.get("milestone_id")
                if item["plan_id"]:
                    plan = self.owned(db, actor, "plan", item["plan_id"])
                    if plan["status"] != "active" or not plan["start_date"] <= item["date"] <= plan["end_date"]:
                        raise DomainError("precondition_failed", "任务不属于有效计划日期范围")
                    if milestone_id:
                        milestone = next((m for m in plan["milestones"] if m["milestone_id"] == milestone_id), None)
                        if not milestone or not milestone["start_date"] <= item["date"] <= milestone["end_date"] or not set(item["knowledge_ids"]) <= set(milestone["knowledge_ids"]):
                            raise DomainError("validation_failed", "任务与阶段日期/知识点不匹配")
                elif milestone_id:
                    raise DomainError("invalid_input", "无计划的任务不能引用阶段")
                now = self.clock.now().isoformat()
                value = {k: v for k, v in item.items() if k not in ("expected_version",)}
                value.update(task_id=item["task_id"] or uid("task"), student_id=actor.student_id,
                    milestone_id=milestone_id, status=old["status"] if old else "pending", version=old["version"]+1 if old else 1,
                    needs_replanning=False, created_at=old.get("created_at", now) if old else now, updated_at=now)
                normalized.append((value, old))
            combined = [t for t in existing if t["task_id"] not in incoming] + [t for t, _ in normalized]
            state = self.owned(db, actor, "student_state", actor.student_id)
            available = daily_minutes_override or state.get("daily_available_minutes")
            if available is None:
                raise DomainError("precondition_failed", "请先提供每日可用时间；临时约束不会修改默认偏好")
            for day in {t["date"] for t, _ in normalized}:
                scope = actor.request_scope or {}
                if scope.get("allowed_dates") and day not in scope["allowed_dates"]:
                    raise DomainError("precondition_failed", "临时调整不授权修改其他日期任务")
                total = sum(t["minutes"] for t in combined if t["date"] == day and t["status"] != "cancelled")
                limits = [available]
                if scope.get("daily_minutes") is not None: limits.append(scope["daily_minutes"])
                if day in scope.get("date_minutes", {}): limits.append(scope["date_minutes"][day])
                for task, _ in normalized:
                    if task["plan_id"]:
                        from education.infrastructure.database import Entity
                        constraint = db.get(Entity, ("plan_constraints", task["plan_id"]))
                        if constraint: limits.append(constraint.data["daily_minutes"])
                maximum = min(limits)
                if total > maximum: raise DomainError("validation_failed", f"{day}任务总时间超过可信约束{maximum}分钟")
            for value, old in normalized:
                if old: put_entity(db, "task_history", old["task_id"] + ":" + str(old["version"]), old, actor.student_id)
                put_entity(db, "task", value["task_id"], value, actor.student_id, old["version"] if old else None)
                emit(db, self.clock, actor, "learning_task_updated" if old else "learning_task_created", {"task_id": value["task_id"], "version": value["version"]})
            return {"tasks": [t for t, _ in normalized]}
        return once(db, actor, "save_learning_tasks", idempotency_key,
            {"tasks": tasks, "daily_minutes_override": daily_minutes_override}, write)

    def cancel_learning_task(self, db, actor, task_id, reason, expected_version):
        task = self.owned(db, actor, "task", task_id)
        scope = actor.request_scope or {}
        if scope.get("allowed_dates") and task["date"] not in scope["allowed_dates"]:
            raise DomainError("precondition_failed", "临时调整不授权取消其他日期任务")
        check_version(task, expected_version)
        if task["status"] == "completed": raise DomainError("precondition_failed", "已完成任务保留历史")
        if task["status"] != "cancelled":
            put_entity(db, "task_history", task_id + ":" + str(task["version"]), task, actor.student_id)
            task.update(status="cancelled", reason=reason, version=task["version"]+1, updated_at=self.clock.now().isoformat())
            put_entity(db, "task", task_id, task, actor.student_id, expected_version)
            for a in self.all_owned(db, actor, "assignment"):
                if a["learning_task_id"] == task_id and a["status"] not in ("completed", "cancelled"):
                    self.cancel_exercise_assignment(db, actor, a["assignment_id"], reason, a["version"])
            emit(db, self.clock, actor, "learning_task_cancelled", {"task_id": task_id, "version": task["version"]})
        return {"task": task}

    def generate_daily_tasks(self, db, actor, start_date, idempotency_key, plan_id=None,
        window_days=3, daily_minutes_override=None, focus=None):
        def write():
            state = self.owned(db, actor, "student_state", actor.student_id)
            d_id = state.get("latest_diagnosis_id")
            diagnosis = self.owned(db, actor, "diagnosis", d_id) if d_id else None
            if not diagnosis or diagnosis.get("stale") or state.get("diagnosis_stale"):
                raise DomainError("precondition_failed", "滚动任务需要最新有效诊断", suggested_tools=["diagnose_student"])
            plans = [p for p in self.all_owned(db, actor, "plan") if p["status"] == "active" and (not plan_id or p["plan_id"] == plan_id)]
            if len(plans) != 1: raise DomainError("precondition_failed", "请指定唯一有效计划")
            plan = plans[0]
            available = daily_minutes_override or state.get("daily_available_minutes")
            from education.infrastructure.database import Entity
            constraint = db.get(Entity, ("plan_constraints", plan["plan_id"]))
            scope = actor.request_scope or {}
            limits = [value for value in (available, constraint.data["daily_minutes"] if constraint else None,
                scope.get("daily_minutes")) if value is not None]
            available = min(limits) if limits else None
            if available is None: raise DomainError("precondition_failed", "请提供每日可用时间")
            existing, additions = self.all_owned(db, actor, "task"), []
            scores = {m["knowledge_id"]: m["score"] for m in diagnosis["mastery"]}
            for offset in range(window_days):
                day = (date.fromisoformat(start_date)+timedelta(days=offset)).isoformat()
                if scope.get("allowed_dates") and day not in scope["allowed_dates"]:
                    continue
                stages = [m for m in plan["milestones"] if m["start_date"] <= day <= m["end_date"]]
                if not stages: continue
                day_available = min(available, scope.get("date_minutes", {}).get(day, available))
                remaining = day_available-sum(t["minutes"] for t in existing if t["date"] == day and t["status"] != "cancelled")
                if remaining <= 0: continue
                stage = stages[0]
                k = min(stage["knowledge_ids"], key=lambda k: scores.get(k) if scores.get(k) is not None else -1)
                name = self.get_knowledge_detail(db, actor, [k])["results"][0]["name"]
                additions.append({"task_id": None, "plan_id": plan["plan_id"], "milestone_id": stage["milestone_id"],
                    "knowledge_ids": [k], "date": day, "type": "exercise", "minutes": remaining,
                    "title": name + "巩固练习", "required_count": max(1, remaining//10)})
            if not additions: return {"tasks": []}
            return self.save_learning_tasks(db, actor, additions, "workflow:"+idempotency_key, available)
        return once(db, actor, "generate_daily_tasks", idempotency_key, {"start_date": start_date,
            "plan_id": plan_id, "window_days": window_days, "daily_minutes_override": daily_minutes_override, "focus": focus}, write)

    def get_progress_history(self, db, actor, plan_id=None, time_range=None, granularity="day"):
        # Reconstruct only dates covered by recorded task versions, never invent prior history.
        tasks = self.all_owned(db, actor, "task")
        versions = self.all_owned(db, actor, "task_history")
        if not time_range:
            today = self.today(db, actor)
            time_range = {"start": today, "end": today}
        start, end = date.fromisoformat(time_range["start"]), date.fromisoformat(time_range["end"])
        if start > end or (end-start).days > 366:
            raise DomainError("invalid_input", "历史查询范围应为0至366日")
        history = []
        records = versions+tasks
        student = self.owned(db, actor, "student", actor.student_id)
        tz = ZoneInfo(student.get("timezone", self.timezone))
        def day_of(timestamp):
            return datetime.fromisoformat(timestamp).astimezone(tz).date().isoformat()
        created = [day_of(t["created_at"]) for t in records if t.get("created_at")]
        coverage_start = min(created) if created else self.today(db, actor)
        incomplete = time_range["start"] < coverage_start or any(not t.get("created_at") for t in records)
        step = 7 if granularity == "week" else 1
        for offset in range(0, (end-start).days+1, step):
            day = (start+timedelta(days=offset)).isoformat()
            if day < coverage_start: continue
            # Return known end-of-day snapshots from available histories; caller sees coverage explicitly.
            selected = {}
            for t in versions+tasks:
                timestamp = t.get("updated_at", t.get("created_at", ""))
                if timestamp and day_of(timestamp) <= day and (not plan_id or t["plan_id"] == plan_id):
                    if t["task_id"] not in selected or t.get("version", 1) > selected[t["task_id"]].get("version", 1): selected[t["task_id"]] = t
            due = [t for t in selected.values() if t["date"] <= day and t["status"] != "cancelled"]
            completed = sum(t["status"] == "completed" for t in due)
            history.append({"as_of": day, "plan_id": plan_id, "due_count": len(due), "completed_count": completed,
                "completion_rate": completed/len(due) if due else None, "overdue_count": sum(t["date"] < day and t["status"] != "completed" for t in due),
                "future_count": sum(t["date"] > day and t["status"] != "cancelled" for t in selected.values()),
                "by_date": [], "mastery_note": "完成率不表示掌握率；仅使用已记录版本。"})
        if incomplete:
            return PartialResult({"history": history}, ["请求范围内部分历史版本缺失，未重建这些日期，也未以零值代替。"])
        return {"history": history}
