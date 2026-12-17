"""过程六轴在 axis loop 里的程序部分（spec/alg/axis_loop.md §12.2，判法 spec/alg/process-axes.md）。

侦探、6 个本应、6 个实际的 checks.py / synth.py 都调这里：判法与 llm_probe 现方案同一份（逐段搬自
eval_axes/adapters/trace_analysis.py、process_common.py、process_expected.py），只换了接入方式——
不分批（材料大用目录 + read_material 按需读），跨批 same_as 取消，引文核对被拒就打回重交。
全部确定性、不调模型、不读写外部状态；输入只有校验 / 合成视图里声明过的材料。
"""
from __future__ import annotations

import copy
import json
import re
from collections.abc import Mapping
from typing import Any

from impl.projects.llm_probe_loop.business_trace.links import AXIS_LINK_TYPES, LINK_TYPES, TYPE_AXES
from impl.projects.llm_probe_loop.business_trace.materials import material_view, model_material

PROCESS_AXES = ("intent_understanding", "planning_routing", "tool_execution",
                "context_memory", "knowledge_data", "model_capability")
UNCLASSIFIED = "unclassified"
MET, NOT_MET, UNCHECKABLE, NOT_APPLICABLE = "达到", "没达到", "无法核", "不适用"
QUOTED = (MET, NOT_MET, NOT_APPLICABLE)  # 必须引原文的取值；只有无法核可以不引
UPSTREAM, UNRESOLVED = "上游:", "未定位:"
TRACE = "case.trace"
ANALYSIS = "result.trace_analysis"

# ---- 侦探：把非标结构归并进统一环节表、按轴派生视图 ------------------------------------------

def _clean_refs(items: list[str]) -> list[str]:
    return [str(r or "").strip().removeprefix("trace://") for r in items if str(r or "").strip()]


def type_axes(link_type: str) -> tuple[str, ...]:
    """环节类型对应的轴；归不了类的属于每个轴。"""
    return PROCESS_AXES if link_type == UNCLASSIFIED else TYPE_AXES[link_type]


def _expand_ends(rows: Mapping[str, Mapping[str, Any]], ends: list[Mapping[str, Any]]) -> set[tuple[str, str]]:
    """端点展开到 (rid, field)：不写字段展开成该记录全部字段。"""
    out: set[tuple[str, str]] = set()
    for end in ends:
        rid, field = end["ref"], end.get("field", "")
        row_fields = (rows.get(rid) or {}).get("fields") or {}
        if not field:
            out.add((rid, ""))
            out.update((rid, name) for name in row_fields)
            continue
        out.add((rid, field))
    return out


def _endpoint_recorded(rows: Mapping[str, Mapping[str, Any]], sources: set[str], contents: Mapping[str, Any],
                       end: Mapping[str, Any]) -> bool:
    """该端点在案卷中是否已有正文记录（未记录/空壳时允许侦探补 input_refs）。"""
    ref, field = end["ref"], end.get("field", "")
    if ref in sources or ref in contents:
        return True
    row = rows.get(ref)
    if row is None:
        return False
    if row.get("kind") == "definitions":
        return True
    raw_fields = row.get("fields") or {}
    if not field:
        return (not raw_fields) or any(
            "value" in info and info.get("status") in {"available", "empty"} for info in raw_fields.values()
        )
    tool_calls = raw_fields.get("tool_calls") or {}
    if field == "content" and tool_calls.get("status") == "available" and bool(tool_calls.get("value")):
        return True
    info = raw_fields.get(field) or {}
    return "value" in info and info.get("status") in {"available", "empty"}


def _has_input_gap(rows: Mapping[str, Mapping[str, Any]], sources: set[str], contents: Mapping[str, Any],
                   link: Mapping[str, Any]) -> bool:
    ins = link.get("input") or []
    return (not ins) or any(not _endpoint_recorded(rows, sources, contents, end) for end in ins)


def _non_root_ancestors(rows: Mapping[str, Mapping[str, Any]], rec_id: str) -> set[str]:
    """rec_id 沿 parent_ref 向上的非顶层运行祖先（排除顶层 run，避免把整轮记录都归到根上）。"""
    out: set[str] = set()
    cur = (rows.get(rec_id) or {}).get("parent_ref")
    while cur and cur in rows and cur not in out:
        row = rows[cur]
        if row.get("kind") == "runs" and not row.get("parent_ref"):
            break
        out.add(cur)
        cur = row.get("parent_ref")
    return out


def _derive_turn(rows: Mapping[str, Mapping[str, Any]], sources: set[str], refs: list[str]) -> str:
    turns: list[str] = []
    for raw in refs:
        rec, _ = _uri_pair(raw)
        row = rows.get(rec)
        if row and row.get("turn"):
            turns.append(str(row["turn"]))
        elif rec in sources:
            turns.append(rec)
        elif m := re.match(r"(turn\d+)(?:/|\.|$)", rec):
            turns.append(m.group(1))
    if not turns:
        return ""
    return max(dict.fromkeys(turns), key=lambda t: int(m.group(1)) if (m := re.search(r"(\d+)", t)) else 0)


def _append_ends(target: list[dict[str, str]], pairs: list[tuple[str, str]], *,
                 rows: Mapping[str, Mapping[str, Any]] | None = None,
                 forbid_overlap: set[tuple[str, str]] | None = None) -> list[tuple[str, str]]:
    seen = {(e["ref"], e.get("field", "")) for e in target}
    added: list[tuple[str, str]] = []
    for rec, field in pairs:
        if not rec or (rec, field) in seen:
            continue
        if forbid_overlap and rows is not None and (_expand_ends(rows, [{"ref": rec, "field": field}]) & forbid_overlap):
            continue
        seen.add((rec, field))
        target.append({"ref": rec, "field": field})
        added.append((rec, field))
    return added


def input_view(dossier: Mapping[str, Any], links: list[Mapping[str, Any]]) -> dict[str, Any]:
    """本应只看的材料：除静态定义（definitions）外，只保留本轴环节显式声明在输入端的字段；空记录整条删掉。"""
    rows = {r["id"]: r for r in dossier.get("records") or []}
    keep = _expand_ends(rows, [end for link in links for end in link.get("input") or []])
    view = copy.deepcopy(material_view(dossier, links))
    kept_records = []
    for rec in view.get("records") or []:
        rid = rec.get("id")
        if rec.get("kind") == "definitions":
            kept_records.append(rec)
            continue
        fields = rec.get("fields") or {}
        if not fields:
            if (rid, "") in keep:
                kept_records.append(rec)
            continue
        for name in [n for n in fields if (rid, n) not in keep]:
            fields.pop(name)
        if fields:
            kept_records.append(rec)
    view["records"] = kept_records
    view["missing_endpoints"] = [m for m in view.get("missing_endpoints", []) if m.get("side") != "output"]
    view["reading_guide"] = "本应阶段只给输入端：记录里只有本轴读到的输入字段，输出端（返回、报错、模型产出、交付）没有给。"
    # 只留输入端记录里还引用到的共享正文与独立正文（输出端的正文不带过来）
    used = _tokens(view["records"])
    view["contents"] = {k: v for k, v in (view.get("contents") or {}).items() if k in used or not _is_output_only(k, links)}
    return model_material(view)


def _tokens(value: Any) -> set[str]:
    return set(re.findall(r"(?:shared|content)#\d+", json.dumps(value, ensure_ascii=False)))


def _is_output_only(ref: str, links: list[Mapping[str, Any]]) -> bool:
    ins = {e["ref"] for link in links for e in link.get("input") or []}
    outs = {e["ref"] for link in links for e in link.get("output") or []}
    return ref in outs and ref not in ins


def _input_uris(dossier: Mapping[str, Any], view: Mapping[str, Any]) -> list[str]:
    """本应阶段开放的 MCP 资源 URI：按 input_view 保留下来的记录与字段拼模板 URI（防污染）。"""
    rows = {r["id"]: r for r in dossier.get("records") or []}
    sources = {s["id"] for s in dossier.get("sources") or []}
    uris: list[str] = []
    for rec in view.get("records") or []:
        rid = rec["id"]
        raw_fields = (rows.get(rid) or {}).get("fields") or {}
        fnames = [f for f in sorted(rec.get("fields") or {}) if f in raw_fields]
        if fnames:
            uris.extend(f"trace://{rid}/fields/{f}" for f in fnames)
        elif rid in rows and not raw_fields:
            uris.append(f"trace://{rid}")
    for ref in sorted(view.get("contents") or {}):
        if ref in sources:
            uris.append(f"trace://{ref}")
    return list(dict.fromkeys(uris))


def _full_uris(dossier: Mapping[str, Any], view: Mapping[str, Any]) -> list[str]:
    """实际阶段开放的 MCP 资源 URI：按 material_view 选中的字段出模板 URI，全字段或无字段记录出整块 URI（不带无关重字段）。"""
    rows = {r["id"]: r for r in dossier.get("records") or []}
    sources = {s["id"] for s in dossier.get("sources") or []}
    uris: list[str] = []
    for rec in view.get("records") or []:
        rid = rec["id"]
        row = rows.get(rid)
        if row is None:
            continue
        raw_fields = row.get("fields") or {}
        fnames = [f for f in sorted(rec.get("fields") or {}) if f in raw_fields]
        if not raw_fields or set(fnames) == set(raw_fields):
            uris.append(f"trace://{rid}")
        elif fnames:
            uris.extend(f"trace://{rid}/fields/{f}" for f in fnames)
    for ref in sorted(view.get("contents") or {}):
        if ref in sources:
            uris.append(f"trace://{ref}")
    return list(dict.fromkeys(uris))


def _view_meta(view: Mapping[str, Any], *, keep_guide: bool = False) -> dict[str, Any]:
    keys = ("missing_endpoints", "input_limitations", *(["reading_guide"] if keep_guide else []))
    return {k: view[k] for k in keys if view.get(k)}


def _enclosing_parent_link(rows: Mapping[str, Mapping[str, Any]], orig_links: list[Mapping[str, Any]],
                           by_id: Mapping[str, dict[str, Any]], link_type: str, recs: list[str]) -> dict[str, Any] | None:
    """若新环节所有端点记录都在某条同类型程序环节的非根祖先链下，返回该父环节以便直接收编归并。"""
    if not recs:
        return None
    for orig in orig_links:
        if orig["link_type"] != link_type:
            continue
        non_root = {
            e["ref"] for side in ("input", "output") for e in orig.get(side) or []
            if e["ref"] in rows and not (rows[e["ref"]].get("kind") == "runs" and not rows[e["ref"]].get("parent_ref"))
        }
        if non_root and all(r in non_root or bool(_non_root_ancestors(rows, r) & non_root) for r in recs):
            return by_id[orig["link_id"]]
    return None


def analysis_result(trace: Mapping[str, Any], own: Mapping[str, Any]) -> dict[str, Any]:
    """侦探的程序填字段：将侦探发现直接归并进统一环节表，再派生每轴的 input_uris / full_uris / feeds。"""
    dossier = trace["dossier"]
    orig_links = list(trace["links"])
    table = [copy.deepcopy(link) for link in orig_links]
    by_id = {link["link_id"]: link for link in table}
    rows = {r["id"]: r for r in dossier.get("records") or []}
    sources = {s["id"] for s in dossier.get("sources") or []}
    contents = dossier.get("contents") or {}

    borrowed: dict[str, set[str]] = {a: set() for a in PROCESS_AXES}
    tool_outputs_by_turn: dict[str, list[tuple[str, str]]] = {}
    standalone_new: list[dict[str, Any]] = []
    suspects: list[dict[str, Any]] = []
    audit_by_id: dict[str, dict[str, Any]] = {}

    def record_audit(link_id: str, link_type: str, origin: str, why: str,
                     in_refs: list[str], out_refs: list[str], axes: list[str], *, off_map: bool) -> None:
        own_axes = type_axes(link_type)
        merged_axes = [a for a in PROCESS_AXES if a in own_axes or a in set(axes)]
        if not off_map and link_id in audit_by_id:
            entry = audit_by_id[link_id]
            if origin not in entry["origin"]:
                entry["origin"].append(origin)
            entry["why"].append(why)
            entry["input_refs"] = list(dict.fromkeys(entry["input_refs"] + in_refs))
            entry["output_refs"] = list(dict.fromkeys(entry["output_refs"] + out_refs))
            entry["axes"] = [a for a in PROCESS_AXES if a in set(entry["axes"]) | set(merged_axes)]
            return
        entry = {
            "link_id": link_id, "link_type": link_type, "origin": [origin], "why": [why],
            "input_refs": list(in_refs), "output_refs": list(out_refs),
            "off_map": off_map, "axes": merged_axes,
        }
        if not off_map:
            audit_by_id[link_id] = entry
        suspects.append(entry)

    for item in trace.get("program_suspects") or []:
        link = by_id[item["link_id"]]
        record_audit(link["link_id"], link["link_type"], "program", item["why"],
                     [e["ref"] for e in link["input"]], [e["ref"] for e in link["output"]], [], off_map=False)

    for item in own.get("existing_links") or []:
        link = by_id[item["link_id"]]
        in_refs = _clean_refs(item.get("input_refs") or [])
        out_refs = _clean_refs(item.get("output_refs") or [])
        in_pairs = [_uri_pair(r) for r in in_refs]
        out_pairs = [_uri_pair(r) for r in out_refs]
        _append_ends(link["input"], in_pairs, rows=rows, forbid_overlap=_expand_ends(rows, link["output"]))
        in_expanded = _expand_ends(rows, link["input"])
        added_out = _append_ends(link["output"], out_pairs, rows=rows, forbid_overlap=in_expanded)
        if link["link_type"] == "tool_execution" and link.get("turn") and added_out:
            tool_outputs_by_turn.setdefault(str(link["turn"]), []).extend(added_out)
        own_axes = set(type_axes(link["link_type"]))
        for axis in item.get("axes") or []:
            if axis in borrowed and axis not in own_axes:
                borrowed[axis].update(in_refs + out_refs)
        record_audit(link["link_id"], link["link_type"], "analysis", item["why"],
                     in_refs, out_refs, list(item.get("axes") or []), off_map=False)

    for item in own.get("new_links") or []:
        ltype = item["link_type"]
        in_refs = _clean_refs(item.get("input_refs") or [])
        out_refs = _clean_refs(item.get("output_refs") or [])
        in_pairs = [_uri_pair(r) for r in in_refs]
        out_pairs = [_uri_pair(r) for r in out_refs]
        all_recs = [rec for rec, _ in (in_pairs + out_pairs) if rec]
        parent_link = _enclosing_parent_link(rows, orig_links, by_id, ltype, all_recs) if ltype != UNCLASSIFIED else None
        if parent_link is not None:
            if _has_input_gap(rows, sources, contents, parent_link):
                _append_ends(parent_link["input"], in_pairs, rows=rows,
                             forbid_overlap=_expand_ends(rows, parent_link["output"]))
                child_out_pairs = out_pairs
            else:
                # 父环节已有外部调用入参时，内部子调用的请求与返回都属于该环节内部执行证据，统一合入 output 防止污染本应
                child_out_pairs = in_pairs + out_pairs
            added_out = _append_ends(parent_link["output"], child_out_pairs, rows=rows,
                                     forbid_overlap=_expand_ends(rows, parent_link["input"]))
            if parent_link["link_type"] == "tool_execution" and parent_link.get("turn") and added_out:
                tool_outputs_by_turn.setdefault(str(parent_link["turn"]), []).extend(added_out)
            own_axes = set(type_axes(parent_link["link_type"]))
            for axis in item.get("axes") or []:
                if axis in borrowed and axis not in own_axes:
                    borrowed[axis].update(in_refs + out_refs)
            record_audit(parent_link["link_id"], parent_link["link_type"], "analysis", item["why"],
                         in_refs, out_refs, list(item.get("axes") or []), off_map=False)
            continue

        turn = _derive_turn(rows, sources, in_refs + out_refs)
        new_id = f"new:{len(standalone_new) + 1}"
        new_link = {
            "link_id": new_id, "link_type": ltype, "turn": turn,
            "input": [{"ref": rec, "field": field} for rec, field in in_pairs if rec],
            "output": [{"ref": rec, "field": field} for rec, field in out_pairs if rec],
            "facts": {}, "basis": "侦探补出的表外环节",
        }
        standalone_new.append(new_link)
        if ltype == "tool_execution" and turn and out_pairs:
            tool_outputs_by_turn.setdefault(turn, []).extend(out_pairs)
        own_axes = set(type_axes(ltype))
        for axis in item.get("axes") or []:
            if axis in borrowed and axis not in own_axes:
                borrowed[axis].update(in_refs + out_refs)
        record_audit(new_id, ltype, "analysis", item["why"],
                     in_refs, out_refs, list(item.get("axes") or []), off_map=True)

    for turn, ends in tool_outputs_by_turn.items():
        for agg_id in (f"knowledge_data:{turn}", f"planning_routing:path:{turn}"):
            agg = by_id.get(agg_id)
            if agg is not None:
                _append_ends(agg["output"], ends, rows=rows, forbid_overlap=_expand_ends(rows, agg["input"]))

    views = []
    for axis in PROCESS_AXES:
        links = [copy.deepcopy(link) for link in table if link["link_type"] in AXIS_LINK_TYPES[axis]]
        for new_link in standalone_new:
            if axis in type_axes(new_link["link_type"]):
                links.append(copy.deepcopy(new_link))
        in_v = input_view(dossier, links)
        full_v = model_material(material_view(dossier, links, extra_refs=sorted(borrowed[axis])))
        views.append({
            "axis": axis, "links": links,
            "input_uris": _input_uris(dossier, in_v),
            "full_uris": _full_uris(dossier, full_v),
            "input_meta": _view_meta(in_v, keep_guide=True),
            "full_meta": _view_meta(full_v, keep_guide=False),
        })
    failed = [c for c in trace["coverage"] if c.get("status") not in ("succeeded",)]
    return {"verdict": "partial" if failed else "complete",
            "reason": f"{len(orig_links)} 个程序环节、{len(standalone_new)} 个独立表外环节、归并记录 {len(suspects)} 条",
            "suspects": suspects, "views": views, "feeds": feeds(views)}


def _uri_pair(uri: str) -> tuple[str, str]:
    raw = str(uri or "").strip().removeprefix("trace://")
    rec, sep, field = raw.rpartition("/fields/")
    return (rec, field) if sep and field else (raw, "")


def feeds(views: list[Mapping[str, Any]]) -> list[dict[str, str]]:
    """from 轴的输出端出现在 to 轴的本应资源里：写 to 的本应时会看到 from 的实际产出，本应分发据此排先后（axis_loop §12.2.2）。"""
    outs = {v["axis"]: {(e["ref"], e.get("field", "")) for link in v["links"] for e in link.get("output") or []} for v in views}
    out = []
    for to in views:
        seen = {_uri_pair(u) for u in to.get("input_uris") or []}
        for frm in views:
            if frm is not to and any(
                (ref, field) in seen or (ref, "") in seen or (not field and any(r == ref for r, _ in seen))
                for ref, field in outs[frm["axis"]]
            ):
                out.append({"from": frm["axis"], "to": to["axis"]})
    return out


def check_analysis(trace: Mapping[str, Any], own: Mapping[str, Any], read_targets: set[tuple[str, str]]) -> list[str]:
    """侦探交的：link_id 在环节表里；至少一端有合法且已读位置；已有输入正文的环节不得追加新 input_refs；同一环节输入输出不重叠。"""
    problems: list[str] = []
    by_id = {link["link_id"]: link for link in trace["links"]}
    dossier = trace.get("dossier") or {}
    source_ids = {s["id"] for s in dossier.get("sources") or []}
    contents = dossier.get("contents") or {}
    rows_by_id: dict[str, Mapping[str, Any]] = {
        r["id"]: r for r in (dossier.get("records") or trace.get("records") or [])
    }
    for sid in source_ids:
        rows_by_id.setdefault(sid, {"id": sid, "fields": {"request_and_response": {"status": "available", "value": {}}}})
    rec_fields: dict[str, set[str]] = {rid: set((r.get("fields") or {}).keys()) for rid, r in rows_by_id.items()}

    def check_refs(label: str, refs: list[str], *, allow_empty: bool = False, is_input: bool = False) -> bool:
        if not refs:
            if not allow_empty:
                problems.append(f"{label} 不能为空")
                return False
            return True
        bad_addr: list[str] = []
        unread: list[str] = []
        whole_with_out: list[str] = []
        for raw in refs:
            rec, field = _uri_pair(raw)
            if not rec or rec not in rec_fields:
                bad_addr.append(f"{raw!r}（记录不存在；写记录编号，或 记录编号/fields/字段名）")
                continue
            if field and field not in rec_fields[rec]:
                bad_addr.append(
                    f"{raw!r}（记录 {rec} 的 fields 只有 {sorted(rec_fields[rec])}；"
                    f"指步骤本身属性如 name/kind/outcome 时写记录编号 {rec!r}）"
                )
                continue
            if is_input and not field and (rec_fields[rec] & {"output", "result"}):
                whole_with_out.append(
                    f"{raw!r}（含输出字段 {sorted(rec_fields[rec] & {'output', 'result'})}，"
                    f"作 input_refs 时必须写到具体输入字段如 {rec}/fields/...，避免把输出带进本应）"
                )
            seen = ((rec, "") in read_targets or (bool(field) and (rec, field) in read_targets))
            if not seen:
                unread.append(raw)
        if bad_addr:
            problems.append(f"{label} 地址不合法：{'；'.join(bad_addr)}")
        if whole_with_out:
            problems.append(f"{label} 粒度过粗：{'；'.join(whole_with_out)}")
        if unread:
            problems.append(f"{label} 必须是已内联给出或此前用 read_material 读回过的位置（没读过：{unread}）")
        return not (bad_addr or whole_with_out or unread)

    for item in own.get("existing_links") or []:
        lid = item["link_id"]
        tag = f"existing_links({lid})"
        orig = by_id.get(lid)
        if orig is None:
            problems.append(f"existing_links：{lid} 不在环节表里")
        in_refs = list(item.get("input_refs") or [])
        out_refs = list(item.get("output_refs") or [])
        if not (in_refs or out_refs):
            problems.append(f"{tag}：input_refs 与 output_refs 至少一端不能为空")
            continue
        ok_in = check_refs(f"{tag}.input_refs", in_refs, allow_empty=True, is_input=True)
        ok_out = check_refs(f"{tag}.output_refs", out_refs, allow_empty=True)
        if orig is not None and ok_in and ok_out:
            orig_in = _expand_ends(rows_by_id, orig.get("input") or [])
            orig_out = _expand_ends(rows_by_id, orig.get("output") or [])
            new_in = _expand_ends(
                rows_by_id, [{"ref": r, "field": f} for x in _clean_refs(in_refs) for r, f in (_uri_pair(x),)]
            )
            added_in = new_in - orig_in
            if added_in and not _has_input_gap(rows_by_id, source_ids, contents, orig):
                problems.append(
                    f"{tag}.input_refs：该环节已有输入端正文，不能追加新的输入位置；"
                    "内部子调用或补充证据请填进 output_refs，以免污染本应输入"
                )
            merged_in = orig_in | new_in
            overlap_out = sorted(dict.fromkeys(
                raw for raw in _clean_refs(out_refs)
                if _expand_ends(rows_by_id, [{"ref": _uri_pair(raw)[0], "field": _uri_pair(raw)[1]}]) & merged_in
            ))
            overlap_in = sorted(dict.fromkeys(
                raw for raw in _clean_refs(in_refs)
                if (_expand_ends(rows_by_id, [{"ref": _uri_pair(raw)[0], "field": _uri_pair(raw)[1]}]) - orig_in) & orig_out
            ))
            if overlap_out or overlap_in:
                problems.append(f"{tag}：同一个位置不能既是该环节的输入端又是输出端：{sorted(set(overlap_out + overlap_in))}")

    for idx, item in enumerate(own.get("new_links") or []):
        tag = f"new_links[{idx}]"
        if item["link_type"] not in (*LINK_TYPES, UNCLASSIFIED):
            problems.append(f"{tag}：link_type {item['link_type']} 不是六类之一或 unclassified")
        in_refs = list(item.get("input_refs") or [])
        out_refs = list(item.get("output_refs") or [])
        if not (in_refs or out_refs):
            problems.append(f"{tag}：input_refs 与 output_refs 至少一端不能为空")
            continue
        ok_in = check_refs(f"{tag}.input_refs", in_refs, allow_empty=True, is_input=True)
        ok_out = check_refs(f"{tag}.output_refs", out_refs, allow_empty=True)
        if ok_in and ok_out:
            in_ends = _expand_ends(
                rows_by_id, [{"ref": r, "field": f} for x in _clean_refs(in_refs) for r, f in (_uri_pair(x),)]
            )
            both = sorted(dict.fromkeys(
                raw for raw in _clean_refs(out_refs)
                if _expand_ends(rows_by_id, [{"ref": _uri_pair(raw)[0], "field": _uri_pair(raw)[1]}]) & in_ends
            ))
            if both:
                problems.append(f"{tag}：同一个位置不能既是输入端又是输出端：{both}")
    return problems


def process_trace(materials: Mapping[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """兑现读的过程六轴逐条结果与意外问题：({<轴>.<id>: 条目}, {<轴>.<unexpected_id>: issue})；没开过程轴为空（spec/alg/fulfilled.md §2.1）。"""
    rows: dict[str, dict[str, Any]] = {}
    unexpected: dict[str, dict[str, Any]] = {}
    for axis in PROCESS_AXES:
        axis_out = materials.get(f"result.{axis}") or {}
        for row in axis_out.get("results") or []:
            rows[f"{axis}.{row['id']}"] = row
        for issue in axis_out.get("issues") or []:
            if issue.get("origin") == "unexpected":
                unexpected[f"{axis}.{issue['item_id']}"] = issue
    return rows, unexpected


# ---- 本应 -----------------------------------------------------------------------------------

def link_turns(links: list[Mapping[str, Any]]) -> set[str]:
    found = {f"t{n}" for link in links for n in re.findall(r"turn(\d+)", json.dumps(link, ensure_ascii=False))}
    return found or {"t1"}


def check_expected(own: Mapping[str, Any], links: list[Mapping[str, Any]], expectation_ids: set[str]) -> list[str]:
    problems = []
    ids = [item["id"] for item in own["expected"]]
    if len(set(ids)) != len(ids):
        problems.append(f"本应清单的 id 不能重复：{ids}")
    turns = link_turns(links)
    stray = [item["id"] for item in own["expected"] if item["turn"] not in turns]
    if stray:
        problems.append(f"这些条目的 turn 不是本轴环节所在的轮 {sorted(turns)}：{stray}")
    unknown = [(item["id"], e) for item in own["expected"] for e in item["expectations"] if e not in expectation_ids]
    if unknown:
        problems.append(f"expectations 里的编号不在需求清单里：{unknown}")
    return problems


# ---- 实际（spec/alg/process-axes.md §3.2–§5：逐条归因与受损期望、程序汇总问题记录与五值） --------

_QUOTE_MARKS = str.maketrans({"“": '"', "”": '"'})


_WHY = {"no_address": "出处不存在（写记录编号，或 记录编号/fields/字段名）",
        "out_of_scope": "这条记录不在本轴材料里",
        "not_found": "出处里找不到这段原文"}


def bad_quotes(row: Mapping[str, Any], resources: Any) -> list[dict[str, Any]]:
    """逐条按资源核（spec/alg/resources.md §10.6）：resources 是本任务可见的资源（TaskView.resources）。"""
    out = []
    for q in row.get("quotes") or []:
        ref, quote = str(q.get("ref") or ""), str(q.get("quote") or "")
        result = resources.cite(ref, quote) if quote.strip() else None
        if result is None or not result.ok:
            why = _WHY[result.reason] if result is not None else _WHY["not_found"]
            if result is not None and result.hint:
                why += f"；{result.hint}"
            out.append({"row": row.get("id"), "ref": ref, "quote": q.get("quote"), "why": why})
    return out


def _bad_attribution(axis: str, item_id: str, attribution: str) -> list[str]:
    if attribution == "本轴":
        return []
    if attribution.startswith(UPSTREAM):
        targets = [x.strip() for x in attribution[len(UPSTREAM):].split(",")]
        allowed = [a for a in PROCESS_AXES if a != axis]
        if not targets or any(t not in allowed for t in targets):
            return [f"{item_id} 的 attribution={attribution!r} 冒号后必须是其他过程轴英文名（逗号分隔，可选 {allowed}）"]
        return []
    if attribution.startswith(UNRESOLVED):
        targets = [x.strip() for x in attribution[len(UNRESOLVED):].split(",")]
        if not targets or any(t not in PROCESS_AXES for t in targets):
            return [f"{item_id} 的 attribution={attribution!r} 冒号后必须是过程六轴英文名（逗号分隔，可选 {list(PROCESS_AXES)}）"]
        return []
    return [f"{item_id} 的 attribution={attribution!r} 格式不合法（只能是 本轴 / 上游:<轴> / 未定位:<候选轴>）"]


def check_actual(axis: str, own: Mapping[str, Any], expected: Mapping[str, Any], expectations: Mapping[str, Any],
                 resources: Any) -> list[str]:
    problems: list[str] = []
    ids = [item["id"] for item in expected["expected"]]
    got = [row["id"] for row in own["actual"]]
    if sorted(got) != sorted(ids) or len(set(got)) != len(got):
        problems.append(f"actual 的 id 必须与本应清单一一对应：本应 {ids}，实际 {got}")
    unexpected_rows = list(own.get("unexpected") or [])
    u_ids = [row["id"] for row in unexpected_rows]
    if len(set(u_ids)) != len(u_ids) or (set(u_ids) & set(ids)):
        problems.append(f"unexpected 的 id 不能重复，也不能与本应清单 id 重名：{u_ids}")
    expectation_ids = {e["expectation_id"] for e in expectations["expectations"]}
    items = {item["id"]: item for item in expected["expected"]}
    for row in own["actual"]:
        # 必须独立查证：trace 证明不了"没做是错的"（spec/alg/process-axes.md §3.2；提交时打回，不由合成改判）
        if row["verdict"] == NOT_MET and items.get(row["id"], {}).get("needs_external") == "是":
            problems.append(f"{row['id']} 必须独立查证（needs_external=是）：trace 证明不了没做是错的，不能判没达到；"
                            "trace 里看得到做到了就判达到并引原文，看不出就判无法核")
        if row["verdict"] == NOT_MET:
            if not row["attribution"]:
                problems.append(f"{row['id']} 判没达到时 attribution 必须填 本轴 / 上游:<轴> / 未定位:<候选轴>")
            else:
                problems += _bad_attribution(axis, row["id"], row["attribution"])
        else:
            if row["attribution"]:
                problems.append(f"{row['id']} 判{row['verdict']}时 attribution 必须填空字符串")
            if row["affected_expectations"]:
                problems.append(f"{row['id']} 判{row['verdict']}时 affected_expectations 必须为 []"
                                "（若确实伤及某条期望结果应判没达到；本应清单外的额外问题写进 unexpected）")
        unknown_exp = [e for e in row["affected_expectations"] if e not in expectation_ids]
        if unknown_exp:
            problems.append(f"{row['id']} 的 affected_expectations 含有不在需求清单里的编号：{unknown_exp}")
        if row["verdict"] in QUOTED and not row.get("quotes"):
            problems.append(f"{row['id']} 判{row['verdict']}但没有引文" + ("（要引原文说明实际走的是哪条路）" if row["verdict"] == NOT_APPLICABLE else "（引不出原文就判无法核）"))
        problems += [json.dumps(b, ensure_ascii=False) for b in bad_quotes(row, resources)]
    for row in unexpected_rows:
        problems += _bad_attribution(axis, f"unexpected {row['id']}", row["attribution"])
        unknown_exp = [e for e in row["affected_expectations"] if e not in expectation_ids]
        if unknown_exp:
            problems.append(f"unexpected {row['id']} 的 affected_expectations 含有不在需求清单里的编号：{unknown_exp}")
        if not row.get("quotes"):
            problems.append(f"unexpected {row['id']} 没有引文")
        problems += [json.dumps(b, ensure_ascii=False) for b in bad_quotes(row, resources)]
    return problems


def _kind(attribution: str) -> str:
    if attribution.startswith(UPSTREAM):
        return "upstream"
    if attribution.startswith(UNRESOLVED):
        return "unresolved"
    return "local"


def actual_result(axis: str, own: Mapping[str, Any], expected: Mapping[str, Any]) -> dict[str, Any]:
    """程序填：轴级五值与组成、问题记录（spec/alg/process-axes.md §4–§5）。模型交的逐条判断原样照搬：
    不能成立的（坏引文、必须独立查证却判没达到、归因与状态不符）已在 check_actual 打回（demand/axis_loop.md §3.3.7）。"""
    items = {item["id"]: item for item in expected["expected"]}
    rows = [dict(row) for row in own["actual"]]
    # 不适用：这一步这次没发生、也不需要（换了路办成）——移出逐条结果，不计入轴级与兑现（spec/alg/process-axes.md §3.2）
    skipped = [r for r in rows if r["verdict"] == NOT_APPLICABLE]
    rows = [r for r in rows if r["verdict"] != NOT_APPLICABLE]
    issues: list[dict[str, Any]] = []
    for r in rows:
        if r["verdict"] != NOT_MET:
            continue
        e = items[r["id"]]
        quotes = list(r.get("quotes") or [])
        issues.append({"problem_id": f"{axis}-P{len(issues) + 1}", "item_id": r["id"], "origin": "expected",
                       "expected": f"{e['statement']}（依据：{e['basis']}）", "observed": r["observed"],
                       "attribution": _kind(r["attribution"]), "attribution_detail": r["attribution"],
                       "affected_expectations": list(r["affected_expectations"]),
                       "subcapability": [e["subcapability"]], "links": sorted(set(r.get("links") or [])),
                       "quotes": quotes, "output_refs": sorted({q["ref"] for q in quotes})})
    unexpected_rows = list(own.get("unexpected") or [])
    for u in unexpected_rows:
        quotes = list(u.get("quotes") or [])
        issues.append({"problem_id": f"{axis}-P{len(issues) + 1}", "item_id": u["id"], "origin": "unexpected",
                       "expected": "本应清单未覆盖", "observed": u["observed"],
                       "attribution": _kind(u["attribution"]), "attribution_detail": u["attribution"],
                       "affected_expectations": list(u["affected_expectations"]),
                       "subcapability": [], "links": [],
                       "quotes": quotes, "output_refs": sorted({q["ref"] for q in quotes})})
    verdicts = [r["verdict"] for r in rows]
    kinds = [i["attribution"] for i in issues]
    counts = {MET: verdicts.count(MET), NOT_MET: verdicts.count(NOT_MET), UNCHECKABLE: verdicts.count(UNCHECKABLE),
              "意外": len(unexpected_rows), "问题·本轴": kinds.count("local"), "问题·上游": kinds.count("upstream"),
              "问题·未定位": kinds.count("unresolved"), "未覆盖": len(expected.get("not_covered") or []),
              "不适用": len(skipped)}
    if "local" in kinds:
        verdict = "problematic"
    elif counts[UNCHECKABLE] or "unresolved" in kinds:
        verdict = "not_evaluable"
    elif counts[MET]:
        verdict = "sound"
    elif "upstream" in kinds:
        verdict = "untested"
    else:
        verdict = "not_applicable"
    results = [{**items[r["id"]], **{k: v for k, v in r.items() if k != "id"}, "id": r["id"]} for r in rows]
    return {"verdict": verdict, "composition": {"counts": counts,
                                                "not_covered": list(expected.get("not_covered") or []),
                                                "not_applicable": [{**items[r["id"]], **{k: v for k, v in r.items() if k != "id"}, "id": r["id"]}
                                                                   for r in skipped]},
            "results": results, "issues": issues}
