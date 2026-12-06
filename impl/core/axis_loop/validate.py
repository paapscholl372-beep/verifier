"""加载期校验（fail fast，spec/alg/axis_loop.md §3.4）：一次收齐全部问题再报。

分两层：
- `check_definitions`：轴定义自身与注册表、标准校验对得上（不看场景）；
- `check_scenario`：某个场景启用的轴，依赖、信息源类别在这个场景里满足。
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Iterable, Optional, Sequence

from . import checks as standard
from . import paths
from .definitions import (
    EXECUTOR_PROGRAM, FILL_PROGRAM, ROLE_EVALUATION, START_TOOL, SUBMIT_PER_ITEM, AxisDef, Definitions, SharedToolDef, Work)
from .materials import BUILTIN_SPACES, RESULT_SPACE, Registry, parse_entry


def _material_schema(name: str, defs: Definitions, registry: Registry) -> Optional[Mapping[str, Any]]:
    if name.startswith(RESULT_SPACE + "."):
        axis = defs.axes.get(name.split(".", 1)[1])
        return axis.output if axis else None
    material = registry.get(name)
    return material.schema if material else None


def readable_results(work: Work) -> set[str]:
    """这份工作能读哪些轴的结果（spec §4.3）：轴读它依赖的轴（可以跨 loop）；被调用启动的 loop 不读轴结果。"""
    return {d.axis for d in work.depends} if isinstance(work, AxisDef) else set()


def check_entry(text: str, work: Work, defs: Definitions, registry: Registry) -> Optional[str]:
    """一条材料选择合不合法（白名单与分发脚本的输出共用这一条规则）。"""
    try:
        entry = parse_entry(text)
    except ValueError as exc:
        return str(exc)
    if entry.space == RESULT_SPACE and entry.axis not in readable_results(work):
        return f"{text} 超出读取范围（可读的轴结果：{sorted(readable_results(work)) or '无'}）"
    schema = _material_schema(entry.name, defs, registry)
    if schema is None:
        return f"{entry.name} 不在注册表里"
    return paths.check_schema(schema, entry.path)


def check_resource_entry(text: str, work: Work, defs: Definitions, registry: Registry) -> Optional[str]:
    """一条 resources 选择合不合法：走得通，且末端类型是 URI 字符串或字符串列表（resources.md §11.1）。"""
    if problem := check_entry(text, work, defs, registry):
        return problem
    entry = parse_entry(text)
    schema = _material_schema(entry.name, defs, registry) or {}
    leaf = paths.leaf_schema(schema, entry.path)
    ok = leaf.get("type") == "string" or (
        leaf.get("type") == "array" and (leaf.get("items") or {}).get("type") == "string"
    )
    return None if ok else f"{text} 的末端类型必须是 string 或 array[string]（URI 列表），实际是 {leaf}"


def _check_work(work: Work, label: str, defs: Definitions, registry: Registry, dispatched: bool = False) -> list[str]:
    errors: list[str] = []
    names: set[str] = set()
    for text in work.materials:
        if problem := check_entry(text, work, defs, registry):
            errors.append(f"{label}.materials: {problem}")
        else:
            names.add(parse_entry(text).name)
    for text in work.resources:
        if problem := check_resource_entry(text, work, defs, registry):
            errors.append(f"{label}.resources: {problem}")
        else:
            names.add(parse_entry(text).name)
    props = work.output.get("properties") or {}
    if work.submit == SUBMIT_PER_ITEM:
        items = props.get(work.items_field) or {}
        if not work.items_field or items.get("type") != "array" or (items.get("items") or {}).get("type") != "object":
            errors.append(f"{label}: 分条交要写 items_field，且它是 output 里元素为对象的列表")
    elif work.items_field:
        errors.append(f"{label}: 一次交齐的不写 items_field")
    if dispatched:
        if not work.code.synthesize:
            errors.append(f"{label}: 所在 loop 有 dispatch.py，必须有 synth.py（合并各份结果）")
    elif bool(work.program_fields) != bool(work.code.synthesize):
        errors.append(f"{label}: 程序填的字段 {list(work.program_fields)} 与 synth.py 必须同时有或同时没有")
    for name, keys in work.explained_fields.items():
        if work.fill(name) != FILL_PROGRAM:
            errors.append(f"{label}.output.{name}: x-explain 只能标在程序填的字段上")
        elif keys is not True and not (isinstance(keys, list) and keys and all(isinstance(k, str) for k in keys)):
            errors.append(f"{label}.output.{name}: x-explain 写 true 或非空的键名列表")
    for use in work.checks:
        if problem := standard.check_params(use.name, use.params):
            errors.append(f"{label}.checks: {problem}")
            continue
        stage = use.params.get("on", "final")
        if stage == "item" and work.submit != SUBMIT_PER_ITEM:
            errors.append(f"{label}.checks.{use.name}: on=item 只用于分条交")
        scope = work.item_schema() if stage == "item" else work.output
        if problem := paths.check_schema(scope, paths.parse(str(use.params["field"]))):
            errors.append(f"{label}.checks.{use.name}.field: {problem}")
        for key in ("of", "material"):
            ref = use.params.get(key)
            if not isinstance(ref, str):
                continue
            head = ref.split(".", 1)[0]
            if head == "own":
                problem = paths.check_schema(scope, paths.parse(ref.split(".", 1)[1]))
            elif head == "params":
                problem = None if isinstance(work, SharedToolDef) else "只有被调用启动的 loop 有 params"
            elif head in (*BUILTIN_SPACES, RESULT_SPACE):
                entry = parse_entry(ref)
                schema = _material_schema(entry.name, defs, registry)
                problem = (f"{entry.name} 不在本任务的材料白名单里" if entry.name not in names
                           else paths.check_schema(schema or {}, entry.path))
            else:
                problem = f"{ref} 的根只能是 own / params / 标准名"
            if problem:
                errors.append(f"{label}.checks.{use.name}.{key}: {problem}")
    return errors


def _wait_cycle(defs: Definitions) -> Optional[list[str]]:
    """谁要等谁（spec/alg/axis_loop.md §3.4、§6.1）：节点是任务，两种边——
    1. 任务 t 依赖任务 u：u → t；
    2. ready loop 要等它的任务依赖的、别的 loop 里的任务全齐才起，所以 loop 里每个任务都被迫等这些：x → m。
    case loop 一开始就在跑，不带来被迫等。有圈就会卡死，没圈就一定跑得通。返回圈上的任务。"""
    from .definitions import START_READY
    ready = {k for k, l in defs.loops.items() if l.start == START_READY}
    waits: dict[str, set[str]] = {k: {d.axis for d in a.depends if d.axis in defs.axes} for k, a in defs.axes.items()}
    for loop in ready:
        members = {k for k, a in defs.axes.items() if a.loop == loop}
        door = {d for m in members for d in waits[m] if defs.axes[d].loop != loop}
        for m in members:
            waits[m] |= door
    state: dict[str, int] = {}

    def visit(key: str, trail: list[str]) -> Optional[list[str]]:
        if state.get(key) == 1:
            return trail[trail.index(key):] + [key]
        if state.get(key) == 2:
            return None
        state[key] = 1
        for up in sorted(waits[key]):
            if found := visit(up, trail + [key]):
                return found
        state[key] = 2
        return None

    for key in sorted(defs.axes):
        if found := visit(key, []):
            return found
    return None


def _check_scopes(defs: Definitions, registry: Registry) -> list[str]:
    errors: list[str] = []
    for name, scope in defs.scopes.items():
        label = f"scope {name}"
        try:
            over_entry = parse_entry(scope.over)
        except ValueError as exc:
            errors.append(f"{label}.over: {exc}")
            continue
        if over_entry.space not in (*BUILTIN_SPACES, RESULT_SPACE) or over_entry.name.startswith("axis."):
            errors.append(f"{label}.over 必须指向 case.* / scenario.* / result.*，实际是 {scope.over!r}")
            continue
        schema = _material_schema(over_entry.name, defs, registry)
        if schema is None:
            errors.append(f"{label}.over: {over_entry.name} 不在注册表或轴定义里")
            continue
        if problem := paths.check_schema(schema, over_entry.path):
            errors.append(f"{label}.over: {problem}")
            continue
        leaf = paths.leaf_schema(schema, over_entry.path)
        item_schema = (leaf.get("items") or {}) if leaf.get("type") == "array" else {}
        if leaf.get("type") != "array" or item_schema.get("type") != "object":
            errors.append(f"{label}.over 的末端必须是元素为 object 的列表（array[object]）")
            continue
        item_props = item_schema.get("properties") if isinstance(item_schema.get("properties"), Mapping) else {}
        if scope.key not in item_props:
            errors.append(f"{label}.key {scope.key!r} 不在 {scope.over} 元素字段里（可用：{sorted(item_props)}）")
        for mat_name, field_path in scope.bindings.items():
            if mat_name.startswith("axis.") or registry.get(mat_name) is None:
                errors.append(f"{label}.bindings: {mat_name!r} 必须是已注册的非 axis.* 内置材料")
                continue
            try:
                parsed = paths.parse(field_path)
            except ValueError as exc:
                errors.append(f"{label}.bindings[{mat_name!r}]: {exc}")
                continue
            if problem := paths.check_schema(item_schema, parsed):
                errors.append(f"{label}.bindings[{mat_name!r}]: {problem}")
    return errors


def check_definitions(defs: Definitions, registry: Registry) -> list[str]:
    errors: list[str] = []
    if cycle := _wait_cycle(defs):
        where = " -> ".join(f"{k}（{defs.axes[k].loop}）" for k in cycle)
        errors.append("依赖会卡死（谁都在等下一个，绕回了自己）：" + where)
    errors += _check_scopes(defs, registry)
    for key, axis in defs.axes.items():
        label = f"axis {key}"
        props = axis.output.get("properties") or {}
        missing = [f for f in ("verdict", "reason") if f not in props]
        if missing:
            errors.append(f"{label}.output 缺 {missing}")
        for dep in axis.depends:
            if dep.axis not in defs.axes:
                errors.append(f"{label}.depends: 未定义的轴 {dep.axis}")
        if axis.trigger:
            dep = next((d for d in axis.depends if d.axis == axis.trigger.axis), None)
            if dep is None or not dep.hard:
                errors.append(f"{label}.trigger 只能引用硬依赖，{axis.trigger.axis} 不是")
            elif axis.trigger.axis in defs.axes:
                bad = sorted(set(axis.trigger.verdict_in) - set(defs.axes[axis.trigger.axis].verdict_values))
                if bad:
                    errors.append(f"{label}.trigger.verdict_in 含 {bad}，不在 {axis.trigger.axis} 的 verdict 枚举里")
        if axis.standalone and axis.role != ROLE_EVALUATION:
            errors.append(f"{label}: standalone=true 只能用于评测轴（role=evaluation）")
        if axis.executor == EXECUTOR_PROGRAM:
            model_fields = [f for f in props if axis.fill(f) != FILL_PROGRAM]
            if model_fields or axis.tools or axis.tool_categories:
                errors.append(f"{label}: 程序任务不能有模型填的字段 {model_fields} 或工具")
        for name in axis.tools:
            if name not in defs.shared_tools:
                errors.append(f"{label}.tools: {name} 不是 start=tool 的 loop")
        for name in axis.optional_tools:
            if name not in axis.tools:
                errors.append(f"{label}.optional_tools: {name} 不在 tools 里")
        loop = defs.loops.get(axis.loop)
        if loop is None:
            errors.append(f"{label}.loop: 未定义的 loop {axis.loop}")
        elif loop.start == START_TOOL:
            errors.append(f"{label}.loop: {axis.loop} 是被调用启动的 loop，不能放轴")
        errors += _check_work(axis, label, defs, registry, dispatched=bool(loop and loop.dispatch))
    for key, tool in defs.shared_tools.items():
        label = f"loop {key}"
        errors += _check_work(tool, label, defs, registry)
        if not tool.description.strip():
            errors.append(f"{label}: description（给调用方看的工具说明）不能为空")
        for name, prop in (tool.params.get("properties") or {}).items():
            if not str((prop or {}).get("description") or "").strip():
                errors.append(f"{label}.params.{name}: 每个参数都要写 description")
    return errors


def scenario_warnings(defs: Definitions, enabled: Sequence[str], selected: Iterable[str]) -> list[str]:
    """场景选用了某类信息源，却没有启用的任务（或它选用的被调用 loop）声明这一类：能跑，但这类证据没人用，
    依赖它的判断会系统性地落到判不了（spec/alg/axis_loop.md §12.2.3）。"""
    used = {c.category for k in enabled if k in defs.axes
            for w in (defs.axes[k], *(defs.shared_tools[t] for t in defs.axes[k].tools if t in defs.shared_tools))
            for c in w.tool_categories}
    return [f"场景选用了 {cat} 类信息源，但没有启用的轴用它" for cat in sorted(set(selected) - used)]


def _scope_wait_cycle(defs: Definitions, enabled: Sequence[str], scopes_of: Mapping[str, str]) -> Optional[list[str]]:
    on = set(enabled)
    by_scope: dict[str, list[str]] = {}
    for k in enabled:
        s = scopes_of.get(k, "")
        if s and s in defs.scopes:
            by_scope.setdefault(s, []).append(k)
    if not by_scope:
        return None
    waits: dict[str, set[str]] = {k: {d.axis for d in defs.axes[k].depends if d.axis in on} for k in enabled if k in defs.axes}
    for s, members in by_scope.items():
        over_entry = parse_entry(defs.scopes[s].over)
        root_prereqs = {over_entry.axis} if over_entry.space == RESULT_SPACE and over_entry.axis in on else set()
        for m in members:
            root_prereqs |= {d for d in waits.get(m, set()) if not scopes_of.get(d, "")}
        for m in members:
            waits[m] = (waits.get(m, set()) | root_prereqs) - {m}
        for r in enabled:
            if not scopes_of.get(r, "") and r in waits and (waits[r] & set(members)):
                waits[r] |= set(members)
    state: dict[str, int] = {}

    def visit(key: str, trail: list[str]) -> Optional[list[str]]:
        if state.get(key) == 1:
            return trail[trail.index(key):] + [key]
        if state.get(key) == 2:
            return None
        state[key] = 1
        for up in sorted(waits.get(key, ())):
            if found := visit(up, trail + [key]):
                return found
        state[key] = 2
        return None

    for key in sorted(waits):
        if found := visit(key, []):
            return found
    return None


def check_scenario(defs: Definitions, enabled: Sequence[str], categories: Iterable[str],
                   axis_scopes: Optional[Mapping[str, str]] = None) -> list[str]:
    """场景启用了哪些轴、选用的信息源有哪些类别、各轴可选绑定的 scope。"""
    errors: list[str] = []
    on = set(enabled)
    available = set(categories)
    scopes_of = {k: str((axis_scopes or {}).get(k) or "").strip() for k in enabled}
    for key in enabled:
        axis = defs.axes.get(key)
        if axis is None:
            errors.append(f"场景启用了未定义的轴 {key}")
            continue
        scope_name = scopes_of.get(key, "")
        if scope_name and scope_name not in defs.scopes:
            errors.append(f"{key}: 场景指定了未定义的 scope {scope_name!r}")
        elif scope_name:
            over_entry = parse_entry(defs.scopes[scope_name].over)
            if over_entry.space == RESULT_SPACE:
                if over_entry.axis not in on:
                    errors.append(f"{key} 所在 scope {scope_name} 需要上游轴 {over_entry.axis}，场景没开")
                elif scopes_of.get(over_entry.axis, ""):
                    errors.append(f"scope {scope_name} 的 over 轴 {over_entry.axis} 必须处于根级（无 scope）")
        for dep in axis.depends:
            if dep.hard and dep.axis not in on:
                errors.append(f"{key} 硬依赖 {dep.axis}，场景没开")
            if dep.axis in on:
                dep_scope = scopes_of.get(dep.axis, "")
                if scope_name and dep_scope and scope_name != dep_scope:
                    errors.append(f"{key}（scope={scope_name}）不能直接依赖另一 scope 的轴 {dep.axis}（scope={dep_scope}）")
                if not scope_name and dep_scope:
                    if axis.trigger and axis.trigger.axis == dep.axis:
                        errors.append(f"{key}（根级）的 trigger 不能引用子 scope 轴 {dep.axis}")
                    for use in axis.checks:
                        for ck in ("of", "material"):
                            ref = use.params.get(ck)
                            if isinstance(ref, str) and ref.startswith(f"result.{dep.axis}"):
                                errors.append(f"{key}（根级）的标准校验引用了子 scope 轴 {dep.axis}，请将 {key} 也设为 scope={dep_scope}")
        # 可选的被调用 loop 缺信息源时只是不提供（运行时 AxisLoop.withheld），必需的才报错
        works: list[Work] = [axis, *(defs.shared_tools[t] for t in axis.tools
                                     if t in defs.shared_tools and t not in axis.optional_tools)]
        for work in works:
            for cat in work.tool_categories:
                if cat.required and cat.category not in available:
                    errors.append(f"{key}（{work.id}）必需 {cat.category} 类信息源，场景一个都没选")
    if not errors and (cycle := _scope_wait_cycle(defs, enabled, scopes_of)):
        errors.append("跨 scope 依赖会卡死：" + " -> ".join(cycle))
    return errors
