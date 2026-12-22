"""Per-registry tool visibility and model definitions. No execution or database access."""
import re
from copy import deepcopy
from typing import NamedTuple

from education.core.completion import requested_count
from education.core.contracts import documents, tool_catalog


def new_catalog():
    return deepcopy(tool_catalog())


def resolve_refs(schema):
    if isinstance(schema, list): return [resolve_refs(s) for s in schema]
    if not isinstance(schema, dict): return schema
    if "$ref" in schema:
        path, pointer = schema["$ref"].split("#", 1)
        node = documents()[path or "entities.schema.json"]
        for part in pointer.strip("/").split("/"):
            node = node[part]
        return resolve_refs(node)
    return {k: resolve_refs(v) for k, v in schema.items()}


class TaskRoute(NamedTuple):
    kind: str
    allowed: frozenset | None
    complex: bool
    assignment_count: int | None = None


def task_tools(catalog, text, actor, active=False):
    return route_task(catalog, text, actor, active).allowed


def route_task(catalog, text, actor, active=False):
    """Classify once for visibility, effort and the simple assignment completion signal."""
    modules, names = set(), set()
    grading = re.search(r"提交|作答|批改|判分|判题|评分|复核|我的答案", text)
    exercise = re.search(r"(?<!提)出.{0,8}题|类似题|刷题|给我[一二两三四五六七八九十几0-9]+道题|(?:再来|生成|分配).{0,6}题", text)
    exercise = exercise or ("练习" in text and not grading)
    mistakes = re.search(r"错题|错因|错误记录", text)
    planning = re.search(r"计划|规划|学习任务|每日任务|今天的任务|调整.{0,6}任务", text)
    diagnosis = re.search(r"诊断|学情|掌握情况|薄弱", text)
    progress = re.search(r"进度|完成情况|学习记录|打卡", text) or actor.confirmation_authorized
    multi = re.search(r"先.{1,40}再|多步|继续任务", text)
    if exercise or mistakes:
        modules.add("knowledge")
        names.update(("search_exercises", "get_exercise", "get_assigned_exercises",
                      "assign_exercises", "verify_math", "save_exercise"))
        if re.search(r"取消|撤销|修改|替换|换题|调整", text):
            names.update(("update_exercise_assignment", "cancel_exercise_assignment"))
    if mistakes:
        modules.add("mistakes")
        names.update(("get_attempt", "get_attempt_history"))
    if grading:
        modules.add("grading")
        names.update(("get_exercise", "get_assigned_exercises"))
    if diagnosis:
        names.update(("diagnose_student", "get_student_state", "get_attempt_history",
                      "get_learning_progress", "get_mistake_statistics", "search_knowledge"))
    use_plan = exercise and actor.intent == "plan_based" and not re.search(r"创建|制定|修改|调整|取消|更新", text)
    if use_plan:
        names.update(("get_learning_plan", "get_learning_tasks"))
    elif planning:
        modules.add("planning")
        names.update(("get_student_state", "diagnose_student", "search_knowledge", "get_learning_progress"))
    if progress:
        modules.add("progress")
        names.update(("get_student_state", "get_learning_tasks", "diagnose_student"))
    if actor.preferences_authorized:
        names.update(("get_student_state", "update_learning_preferences"))
    if re.search(r"偏好|学习目标|可用时间", text):
        names.add("get_student_state")
    if re.search(r"答疑|知识点|解释|讲解|怎么解|怎么算|求解|证明|积分|导数|函数|方程|不等式|平方根|等于几", text):
        modules.add("knowledge")
        names.add("verify_math")
    # Avoid passing arbitrarily long digit strings to int before execution starts.
    count = requested_count(text) if exercise and not re.search(r"[0-9]{10}", text) else None
    complex_task = bool(active or multi or actor.intent == "personalized" or use_plan
                        or (count and count >= 5) or re.search(r"综合|详细推导|分步骤|多种方法|证明|跨章节", text))
    if not modules and not names:
        return TaskRoute("general", None, complex_task)
    if actor.intent != "generic":
        names.update(("get_student_state", "diagnose_student"))
    if active or planning or multi:
        modules.add("harness")
    names.update(("load_tools", "read_tool_result"))
    allowed = frozenset(n for n, t in catalog.items() if n in names or t["module"] in modules)
    tasks = [kind for kind, match in (
        ("planning", planning and not use_plan), ("mistakes", mistakes), ("grading", grading),
        ("exercise", exercise), ("diagnosis", diagnosis), ("progress", progress),
        ("preferences", actor.preferences_authorized)) if match]
    kind = tasks[0] if tasks else "math" if "knowledge" in modules else "profile"
    complex_task |= len(tasks) > 1
    if kind == "exercise" and not complex_task and "cancel_exercise_assignment" not in allowed:
        return TaskRoute(kind, allowed, complex_task, count or 1)
    return TaskRoute(kind, allowed, complex_task)


def visible(tool, loaded, allowed=None):
    return ((allowed is None or tool["name"] in allowed)
            and (tool["module"] == "harness" or tool["module"] in loaded))


def read_only(tool):
    return not tool["mutating"] and tool["module"] != "harness"


def definitions(catalog, implemented, loaded, diagnostic=False, allowed=None):
    result = [{"type": "function", "function": {"name": t["name"],
        "description": t["description"] + ("（当前切片尚未实现，调用会返回明确错误）" if not implemented(t["name"]) else "") +
            (" 在线验证仅支持K01的一次式分母、平方根、根式分母定义域。过程模板：分母不能为0，所以[一次式]!=0，解得[条件]；"
             "被开方数必须非负，所以[一次式]>=0，解得[条件]；根式在分母，所以[一次式]>0，解得[条件]。"
             "替换方括号为实际表达式；负系数求解须正确反向。其他过程会安全拒绝，不能自称验证成功。" if t["name"] == "save_exercise" else ""),
        "parameters": resolve_refs(t["input_schema"])}} for t in catalog.values()
        if visible(t, loaded, allowed)
        if not diagnostic or read_only(t)]
    if allowed is not None:
        for item in result:
            if item["function"]["name"] == "load_tools":
                modules = {catalog[n]["module"] for n in allowed}
                schema = item["function"]["parameters"]["properties"]["modules"]["items"]
                schema["enum"] = [m for m in schema["enum"] if m in modules]
    return result
