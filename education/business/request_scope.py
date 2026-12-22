"""Conservative constraints derived from the authenticated student's current message."""
import re
from datetime import timedelta


def explicit_teaching_preference(content):
    text = content.strip()
    if not text.startswith(("以后", "今后", "从今以后")) or any(mark in text for mark in ("“", "”", "「", "」", '"')):
        return False
    order = re.search(r"先[^。！？\n]{1,32}(?:再|然后)[^。！？\n]{1,32}", text)
    if not order or re.search(r"不是|并非|只限|仅限|临时|今天|这次|不要.{0,5}保存|举个例子", text):
        return False
    return any(word in order[0] for word in ("例子", "定义", "推导", "讲解", "证明", "例题"))


def request_scope(content, today):
    scope = {}
    if re.search(r"先问我.*(?:时间|分钟)|(?:时间|分钟).*(?:未确定|没确定)", content):
        scope["ask_before_planning"] = True
    if any(text in content for text in ("暂时不要修改", "只建议", "先不修改", "不要实际修改")):
        scope["read_only"] = True
    daily = re.search(r"每天\s*(\d{1,3})\s*分钟", content)
    if daily:
        scope["daily_minutes"] = int(daily[1])
    temporary = re.search(r"明天(?:只有|仅有|只剩|就有)?\s*(\d{1,3})\s*分钟", content)
    if temporary:
        tomorrow = (today + timedelta(days=1)).isoformat()
        scope["date_minutes"] = {tomorrow: int(temporary[1])}
        if any(text in content for text in ("别改其他天", "不要改其他天", "其他天不变", "只调整明天")):
            scope["allowed_dates"] = [tomorrow]
    return scope


def check_write_scope(actor, tool, arguments):
    from education.core.types import DomainError
    scope = actor.request_scope or {}
    if scope.get("read_only"):
        raise DomainError("precondition_failed", "当前请求仅需建议，不授权修改业务状态")
    if (scope.get("teaching_preference_only") and tool == "update_learning_preferences"
            and set(arguments) - {"expected_state_version", "preferences"}):
        raise DomainError("precondition_failed", "当前消息只授权修改教学偏好")
    if scope.get("allowed_dates") and tool in ("save_learning_plan", "cancel_learning_plan", "update_learning_preferences"):
        raise DomainError("precondition_failed", "单日临时调整不授权修改长期计划或默认偏好")
    if scope.get("ask_before_planning") and tool in ("save_learning_plan", "save_learning_tasks", "generate_daily_tasks"):
        raise DomainError("precondition_failed", "学生要求先询问学习时间，尚未授权保存规划或任务")
