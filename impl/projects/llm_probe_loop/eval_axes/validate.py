"""场景轴框的校验（fail fast，spec/alg/axis_loop.md §3.4）：轴定义与场景启用的轴、选用的信息源对得上。

场景条目的 axes[] 沿用 {type, enabled, description}；description 里的 {es://…}/{mcp://…}/{material://…} 是这个轴挑的知识源。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from impl.core.axis_loop.validate import check_definitions, check_scenario, scenario_warnings
from impl.core.capability_store import load_capability_map

from .materials import registry as material_registry
from .registry import PROJECT, definitions
from .sources import (
    load_case_criteria_source, load_case_outputs_source,
    selected_categories, validate_source_capability, validate_source_refs,
)

MAX_DESCRIPTION_CHARS = 20000
CRITERIA_MATERIAL = "case.criteria"
JEV_CHOICE_MATERIAL = "scenario.jev_choice"


@dataclass(frozen=True)
class ScenarioAxes:
    enabled: list[str]            # 按场景框顺序
    notes: dict[str, str]         # 轴 id → 框描述（原文）
    warnings: tuple[str, ...] = ()
    scopes: dict[str, str] = field(default_factory=dict)  # 启用轴 id → 绑定的子 scope 名


def parse_axes(raw: Any, *, owner: str = "axes") -> list[dict[str, Any]]:
    """只校形状（与 capability_store.validate_entry 一致），不查定义。"""
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise ValueError(f"{owner} 必须是列表")
    seen, out = set(), []
    for index, item in enumerate(raw):
        label = f"{owner}[{index}]"
        if not isinstance(item, Mapping) or not str(item.get("type") or "").strip():
            raise ValueError(f"{label} 必须是带 type 的对象")
        if item["type"] in seen:
            raise ValueError(f"{owner}: 同一类型 {item['type']} 只允许一个框")
        seen.add(item["type"])
        if not isinstance(item.get("enabled", False), bool) or not isinstance(item.get("description", ""), str):
            raise ValueError(f"{label}.enabled 必须是布尔值、description 必须是字符串")
        if len(item.get("description", "")) > MAX_DESCRIPTION_CHARS:
            raise ValueError(f"{label}.description 超过 {MAX_DESCRIPTION_CHARS} 字")
        raw_scope = item.get("scope", "")
        if raw_scope is not None and not isinstance(raw_scope, str):
            raise ValueError(f"{label}.scope 必须是字符串")
        scope = str(raw_scope or "").strip()
        box: dict[str, Any] = {"type": str(item["type"]), "enabled": bool(item.get("enabled")), "description": str(item.get("description") or "")}
        if scope:
            box["scope"] = scope
        out.append(box)
    return out


def scenario_axes(entry: Mapping[str, Any], *, owner: str) -> ScenarioAxes:
    boxes = parse_axes(entry.get("axes"), owner=f"{owner}.axes")
    scopes = {b["type"]: b["scope"] for b in boxes if b["enabled"] and b.get("scope")}
    return ScenarioAxes([b["type"] for b in boxes if b["enabled"]], {b["type"]: b["description"] for b in boxes}, scopes=scopes)


def validate_scenario_entry(entry: Mapping[str, Any], *, owner: str) -> ScenarioAxes:
    """保存场景时：启用的轴已定义、依赖齐、知识源引用合法且已登记；选了 trace 源的，登记在、绑定合法。"""
    if "process_obligations" in entry:
        raise ValueError(f"{owner}: 过程职责写进对应本应轴的描述框，不另设 process_obligations（spec/alg/axis_loop.md §2.5）")
    if "boundary" in entry:
        raise ValueError(f"{owner}: 责任范围写进承载性的描述框，不另设 boundary（spec/alg/axis_loop.md §12.3）")
    axes = scenario_axes(entry, owner=owner)
    defs = definitions()
    errors = check_definitions(defs, material_registry())
    for key in axes.enabled:
        try:
            validate_source_refs(axes.notes.get(key) or "")
            validate_source_capability(axes.notes.get(key) or "")
        except ValueError as exc:
            errors.append(f"{key}: {exc}")
    try:
        categories = selected_categories(axes.notes.get(k) or "" for k in axes.enabled)
    except (ValueError, KeyError) as exc:
        errors.append(f"信息源引用解析失败：{exc}")
        categories = set()
    errors += check_scenario(defs, axes.enabled, categories, axis_scopes=axes.scopes)
    on_set = set(axes.enabled)
    if "ranking" in on_set and axes.scopes.get("ranking"):
        errors.append("ranking 是汇总对比轴，必须处于根级（无 scope）")
    if "split_candidates" in on_set and axes.scopes.get("split_candidates"):
        errors.append("split_candidates 必须处于根级（无 scope）")
    if ("split_candidates" in on_set or "ranking" in on_set):
        for k in axes.enabled:
            if k != "split_candidates" and k in defs.axes and "case.deliveries" in defs.axes[k].materials:
                if axes.scopes.get(k) != "per_candidate":
                    errors.append(f"多候选对比场景下，直接读取交付的轴 {k} 必须设置 scope='per_candidate'（或关闭该轴）")
    if "main_verdict" in on_set and axes.scopes.get("fulfillment"):
        errors.append("fulfillment 处于子 scope 时，不能启用整题级 main_verdict")
    if entry.get("business_trace"):
        from impl.projects.llm_probe_loop.business_trace import propagation_headers
        try:
            # 选用合法；trace 源自动发的头（W3C 的 traceparent）不能再在 service 里手写
            generated = {key.lower() for key in propagation_headers(entry["business_trace"])}
            service = entry.get("service") if isinstance(entry.get("service"), Mapping) else {}
            clash = sorted(str(key) for key in dict(service.get("headers") or {}) if str(key).lower() in generated)
            if clash:
                errors.append(f"service.headers 的 {', '.join(clash)} 由评测方按 trace 源自动生成，不要写")
        except ValueError as exc:
            errors.append(f"business_trace: {exc}")
    criteria_sel = entry.get("case_criteria")
    uses_criteria = [k for k in axes.enabled if k in defs.axes
                     and any(m == CRITERIA_MATERIAL or m.startswith(CRITERIA_MATERIAL + ".") for m in defs.axes[k].materials)]
    if criteria_sel:
        if not isinstance(criteria_sel, Mapping) or set(criteria_sel) != {"source"} or not str(criteria_sel.get("source") or "").strip():
            errors.append("case_criteria: 写成 {source: 单题标准源登记名}")
        else:
            try:
                load_case_criteria_source(str(criteria_sel["source"]).strip())
            except ValueError as exc:
                errors.append(f"case_criteria: {exc}")
    elif uses_criteria:
        errors.append(f"{'、'.join(uses_criteria)} 需要选用 case_criteria 单题标准源，场景未选择")
    outputs_sel = entry.get("case_outputs")
    if outputs_sel is not None:
        if not isinstance(outputs_sel, Mapping) or set(outputs_sel) != {"source"} or not str(outputs_sel.get("source") or "").strip():
            errors.append("case_outputs: 写成 {source: 离线交付源登记名}")
        else:
            try:
                load_case_outputs_source(str(outputs_sel["source"]).strip())
            except ValueError as exc:
                errors.append(f"case_outputs: {exc}")
        if entry.get("from_trace"):
            errors.append("case_outputs 与 from_trace 不能同时开启（离线交付源按 case_id 提供回答）")
    jev_sel = entry.get("jev_choice")
    uses_jev = [k for k in axes.enabled if k in defs.axes
                and any(m == JEV_CHOICE_MATERIAL or m.startswith(JEV_CHOICE_MATERIAL + ".") for m in defs.axes[k].materials)]
    if jev_sel is not None:
        from .jev_choice import load_jev_choice_spec
        try:
            load_jev_choice_spec(jev_sel)
        except ValueError as exc:
            errors.append(f"jev_choice: {exc}")
    elif uses_jev:
        errors.append(f"{'、'.join(uses_jev)} 需要配置场景顶层 jev_choice，场景未配置")
    if errors:
        raise ValueError(f"{owner}: 评测轴配置无效：" + "；".join(errors))
    try:  # 选用看全部框（含没启用的）：选了信息源却没开用它的轴，要提醒
        selected = selected_categories(axes.notes.values())
    except (ValueError, KeyError):
        selected = categories
    warnings = list(scenario_warnings(defs, axes.enabled, selected))
    if criteria_sel and not uses_criteria:
        warnings.append("场景选用了 case_criteria 单题标准源，但没有启用的轴用它")
    if jev_sel is not None and not uses_jev:
        warnings.append("场景配置了 jev_choice 模板，但没有启用的轴用它")
    return ScenarioAxes(axes.enabled, axes.notes, tuple(warnings), dict(axes.scopes))


def load_scenario_axes(scenario_id: str) -> ScenarioAxes:
    entry = load_capability_map(PROJECT).get(scenario_id)
    if not isinstance(entry, Mapping):
        raise ValueError(f"场景预设 {scenario_id!r} 不存在")
    return validate_scenario_entry(entry, owner=scenario_id)


def validate_cases(cases: Sequence[Mapping[str, Any]]) -> None:
    """按实际请求里的 capability_ref 校验；同场景一批只校验一次。"""
    checked: set[str] = set()
    for case in cases:
        request = case.get("live_request") or {}
        scenario_id = str(request.get("capability_ref") or "").strip()
        # 内联 capability 请求没有场景轴，沿用项目既有的主判路径。
        if scenario_id and scenario_id not in checked:
            load_scenario_axes(scenario_id)
            checked.add(scenario_id)
