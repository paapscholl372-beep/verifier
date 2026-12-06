"""JEV choice 轴提交校验：按 scenario.jev_choice.reason_rules 校验选中选项对应的 reason 约束。"""
from __future__ import annotations


def check(view):
    spec = view.materials.get("scenario.jev_choice") or {}
    rules = spec.get("reason_rules") or {}
    verdict = str(view.own.get("verdict") or "")
    reason = str(view.own.get("reason") or "")
    if verdict not in rules:
        return []
    rule = rules[verdict]
    if rule is False:
        if reason != "":
            return [f"verdict={verdict!r} 配置为不输出 reason，reason 必须填空字符串 \"\""]
        return []
    if not reason.strip():
        hint = f"（要求：{rule}）" if isinstance(rule, str) else ""
        return [f"verdict={verdict!r} 要求填写非空 reason{hint}"]
    return []
