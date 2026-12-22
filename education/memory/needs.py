"""Scenario labels for extraction, never a filter on online recall."""
SCENARIOS = {
    "planning": ("计划", "规划", "安排"),
    "progress": ("进度", "完成率", "复盘", "学习情况"),
    "diagnosis": ("诊断", "薄弱", "错因", "为什么错"),
    "mistakes": ("错题", "订正", "改错"),
    "grading": ("批改", "评分", "判分", "判题"),
    "exercise": ("练习", "出题", "道题练", "刷题", "出一道", "出两道", "出几道"),
    "tutoring": ("讲解", "讲讲", "讲一下", "解释", "怎么解", "辅导", "怎么做", "怎么证", "没懂", "不理解", "是什么"),
}


def scenarios_for(question):
    return sorted(s for s, terms in SCENARIOS.items() if any(t in question for t in terms))
