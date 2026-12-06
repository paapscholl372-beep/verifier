"""JEV choice 模板加载与场景绑定校验。

模板文件存放于实例数据目录 ``<data_root>/llm_probe_loop/jev_templates/`` 下，
保持原装 System One 文本协议（model + state + questions.<name>.{type='choice', instructions?, criteria}），
不在 JEV 模板内添加自定义字段；reason 产出规则由场景顶层 ``jev_choice.reason`` 独立声明。
"""
from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
from typing import Any

from impl.core import instances
from impl.core.capability_store import _validate_jev_choice

PROJECT = "llm_probe_loop"
TEMPLATES_DIR = "jev_templates"


def templates_root() -> Path:
    return (instances.data_root() / PROJECT / TEMPLATES_DIR).resolve()


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"JEV 模板包含重复 JSON 字段：{key}")
        out[key] = value
    return out


def _reject_constant(value: str) -> Any:
    raise ValueError(f"JEV 模板包含非法 JSON 数值：{value}")


def _is_content(value: Any) -> bool:
    return isinstance(value, (str, dict, list))


def _resolve_template_path(rel_path: str) -> Path:
    root = templates_root()
    candidate = (root / rel_path).resolve()
    if not candidate.is_relative_to(root) or candidate == root:
        raise ValueError(f"模板路径越界：{rel_path!r}")
    if not candidate.is_file():
        raise ValueError(f"JEV 模板文件不存在：{root / rel_path}")
    return candidate


def load_jev_choice_spec(raw_config: Any) -> dict[str, Any]:
    """校验场景顶层 jev_choice 配置并加载对应 JEV choice 模板，返回供内置材料消费的结构。"""
    config = _validate_jev_choice(raw_config)
    path = _resolve_template_path(config["template"])
    try:
        doc = json.loads(
            path.read_text(encoding="utf-8-sig"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
        json.dumps(doc, allow_nan=False)
    except ValueError as exc:
        raise ValueError(f"{config['template']}: JEV 模板 JSON 无效：{exc}") from exc
    if not isinstance(doc, dict) or set(doc) != {"model", "state", "questions"}:
        raise ValueError(f"{config['template']}: JEV 模板顶层必须且只能包含 model / state / questions")
    if not isinstance(doc["model"], str) or not doc["model"].strip():
        raise ValueError(f"{config['template']}: model 必须是非空字符串")
    if not _is_content(doc["state"]):
        raise ValueError(f"{config['template']}: state 必须是字符串、对象或数组")
    questions = doc["questions"]
    if not isinstance(questions, dict) or not questions:
        raise ValueError(f"{config['template']}: questions 必须是非空对象")

    q_name = config.get("question")
    if q_name:
        if q_name not in questions:
            raise ValueError(f"{config['template']}: 未找到指定问题 {q_name!r}（可用：{list(questions)}）")
    elif len(questions) == 1:
        (q_name,) = questions.keys()
    else:
        raise ValueError(f"{config['template']}: 包含多个问题 {list(questions)}，请在 jev_choice.question 指定题名")

    question = questions[q_name]
    if not isinstance(question, dict) or set(question) - {"type", "instructions", "criteria"}:
        raise ValueError(f"{config['template']}.{q_name}: 只允许 type / instructions / criteria 字段")
    if question.get("type") != "choice":
        raise ValueError(f"{config['template']}.{q_name}: jev_choice 轴只支持 type='choice'，实际为 {question.get('type')!r}")
    instructions = question.get("instructions")
    if instructions is not None and not _is_content(instructions):
        raise ValueError(f"{config['template']}.{q_name}.instructions 必须是字符串、对象或数组")
    criteria = question.get("criteria")
    if not isinstance(criteria, dict) or not (1 <= len(criteria) <= 255):
        raise ValueError(f"{config['template']}.{q_name}.criteria 必须是 1–255 项的对象")
    for opt, crit in criteria.items():
        if not isinstance(opt, str) or not opt.strip():
            raise ValueError(f"{config['template']}.{q_name}.criteria 的选项名必须是非空字符串")
        if crit is not None and not _is_content(crit):
            raise ValueError(f"{config['template']}.{q_name}.criteria[{opt!r}] 必须是字符串、对象、数组或 null")

    options = list(criteria.keys())
    raw_reason = config.get("reason", False)
    if raw_reason is False:
        reason_rules: dict[str, bool | str] = {opt: False for opt in options}
    elif raw_reason is True:
        reason_rules = {opt: True for opt in options}
    elif isinstance(raw_reason, str):
        reason_rules = {opt: raw_reason for opt in options}
    elif isinstance(raw_reason, Mapping):
        unknown = sorted(set(raw_reason) - set(options))
        if unknown:
            raise ValueError(f"jev_choice.reason 包含模板 criteria 中不存在的选项：{unknown}")
        reason_rules = {opt: raw_reason.get(opt, False) for opt in options}
    else:
        raise ValueError("jev_choice.reason 配置无效")

    return {
        "question": q_name,
        "instructions": instructions if instructions is not None else "",
        "criteria": dict(criteria),
        "options": options,
        "reason_rules": reason_rules,
    }
