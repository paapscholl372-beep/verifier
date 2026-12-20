"""兑现：模型只判交付给没给与核事实引用，过程佐证与每条结果由程序按证据组派生（spec/alg/fulfilled.md §2.1）；
输出字段与整体状态同 llm_probe 兑现轴（主轴 M 函数照读）。"""
from impl.core.judge import _derive_overall_status
from impl.projects.llm_probe_loop.process_axes import process_trace

FULFILLED, NOT_FULFILLED, NOT_EVALUABLE, NOT_APPLICABLE = "fulfilled", "not_fulfilled", "not_evaluable", "not_applicable"
PASS, FAIL, UNKNOWN = "pass", "fail", "unknown"


def _names(items, label):
    return "、".join(f"{key}（{label(item)}）" for key, item in items)


def _knowledge(refs, claims):
    """知识组：引用的说法有被否定的 → 不过；结果值的说法都核实了（修饰它的单位等核实不了不挡）→ 过；否则判不了。
    → (结果, 程序依据)。"""
    cited = [(r, claims[r]) for r in refs if r in claims]
    text = lambda c: c.get("text") or ""
    refuted = [(r, c) for r, c in cited if c["verdict"] == "refuted"]
    if refuted:
        return FAIL, "knowledge 组不过：" + _names(refuted, lambda c: f"有矛盾：{text(c)}")
    values = [(r, c) for r, c in cited if not c.get("qualifies")]
    if values and all(c["verdict"] == "verified" for _, c in values):
        return PASS, f"knowledge 组过：{len(values)} 条结果值说法都核实"
    if not values:
        return UNKNOWN, "knowledge 组判不了：没有引用结果值的说法"
    return UNKNOWN, "knowledge 组判不了：" + _names([(r, c) for r, c in values if c["verdict"] != "verified"],
                                                   lambda c: f"查不到：{text(c)}")


def _process_refs(key, rows, unexpected):
    refs = [r for r, row in rows.items()
            if key in (row.get("expectations") or []) or key in (row.get("affected_expectations") or [])]
    refs += [r for r, u in unexpected.items() if key in (u.get("affected_expectations") or [])]
    return list(dict.fromkeys(refs))


def _trace(key, rows, unexpected):
    """trace 组：任一没达到或意外的 affected_expectations 含本期望 → 不过；
    否则任一无法核的 affected_expectations 含本期望，或挂了本期望的过程条目为空 → 判不了；
    否则 → 过（spec/alg/fulfilled.md §2.1）。"""
    text = lambda row: f"{row['verdict']}：{row.get('statement') or ''}"
    hurt = [(r, text(row)) for r, row in rows.items()
            if row["verdict"] == "没达到" and key in (row.get("affected_expectations") or [])]
    hurt += [(r, f"意外：{u.get('observed') or ''}")
             for r, u in unexpected.items() if key in (u.get("affected_expectations") or [])]
    if hurt:
        return FAIL, "trace 组不过：" + _names(hurt, lambda x: x)
    uncheckable = [(r, text(row)) for r, row in rows.items()
                   if row["verdict"] == "无法核" and key in (row.get("affected_expectations") or [])]
    if uncheckable:
        return UNKNOWN, "trace 组判不了：" + _names(uncheckable, lambda x: x)
    linked = [(r, row) for r, row in rows.items() if key in (row.get("expectations") or [])]
    if not linked:
        return UNKNOWN, "trace 组判不了：没有关联本期望的过程条目"
    return PASS, f"trace 组过：{len(linked)} 条过程条目均未伤及本期望"


def _check_evidence_groups(item, needs, evidence, claims, rows, unexpected):
    """核验可用证据组：→ (status_if_bad, tier, missing, basis)。全部通过时 status_if_bad 为 None。"""
    usable = [group for group in needs if all(evidence.get(kind) for kind in group)]
    if not usable:
        wanted = " 或 ".join("+".join(g) for g in needs)
        return NOT_EVALUABLE, [], [list(g) for g in needs], f"缺证据：需要 {wanted}，场景都没配"
    key = item["expectation_id"]
    judge = {"knowledge": lambda: _knowledge(item["claim_refs"], claims),
             "trace": lambda: _trace(key, rows, unexpected)}
    groups, notes = [], []
    for group in usable:
        marks = []
        for kind in group:
            mark, note = judge[kind]()
            marks.append(mark)
            notes.append(note)
        groups.append(FAIL if FAIL in marks else UNKNOWN if UNKNOWN in marks else PASS)
    basis = "；".join(dict.fromkeys(notes))
    if FAIL in groups:
        return NOT_FULFILLED, [], [], basis
    if UNKNOWN in groups:
        return NOT_EVALUABLE, [], [], basis
    return None, sorted({kind for group in usable for kind in group}), [], basis


def derive(item, needs, evidence, claims, rows, unexpected=None):
    """→ (status, 档位, 缺的组, 程序依据)。"""
    unexpected = unexpected or {}
    cond_status = item.get("condition_status", "成立")
    if cond_status == "无法核实":
        return NOT_EVALUABLE, [], [], "前置条件无法核实"
    if cond_status == "不成立":
        if not needs:
            return NOT_APPLICABLE, ["delivery"], [], "前置条件不成立：只凭交付"
        bad, tier, missing, basis = _check_evidence_groups(item, needs, evidence, claims, rows, unexpected)
        if bad is not None:
            return bad, tier, missing, basis
        return NOT_APPLICABLE, tier, [], f"前置条件不成立；{basis}"
    if item["delivered"] == "没给":
        return NOT_FULFILLED, [], [], "交付没给"
    if item["delivered"] == "交付不可读":
        return NOT_EVALUABLE, [], [], "交付不可读"
    if not needs:
        return FULFILLED, ["delivery"], [], "只凭交付：这条不需要额外证据"
    bad, tier, missing, basis = _check_evidence_groups(item, needs, evidence, claims, rows, unexpected)
    if bad is not None:
        return bad, tier, missing, basis
    return FULFILLED, tier, [], basis


def synthesize(view):
    expectations = view.materials["result.expectations"]["expectations"]
    blocking = {i["expectation_id"]: i["blocking"] for i in view.materials["result.blocking"]["items"]}
    evidence = view.materials["scenario.evidence"]
    truth = view.materials.get("result.truthfulness")
    claims = {c["claim_id"]: c for c in (truth or {}).get("claims") or []}
    rows, unexpected = process_trace(view.materials)
    needs = {e["expectation_id"]: e.get("needs") or [] for e in expectations}
    business = [{
        "expectation_id": e["expectation_id"], "blocking": blocking[e["expectation_id"]],
        "user_intent": e.get("about") or "", "expected_outcome": e.get("statement") or "",
        "acceptance_criteria": [{"condition": e.get("condition"), "ambiguity_group": e.get("ambiguity_group")}],
        "priority": "high" if blocking[e["expectation_id"]] else "normal",
        "evidence_refs": [{"source_refs": e.get("source_refs") or []}], "needs": needs[e["expectation_id"]],
    } for e in expectations]
    assessments = []
    for a in view.own["assessments"]:
        key = a["expectation_id"]
        status, tier, missing, basis = derive(a, needs[key], evidence, claims, rows, unexpected)
        assessments.append({"expectation_id": key, "status": status, "status_basis": basis,
                            "condition_status": a.get("condition_status", "成立"),
                            "delivered": a["delivered"],
                            "evidence_tier": tier, "missing_evidence": missing, "actual_evidence": list(a["evidence"]),
                            "downstream_impact": a["reason"], "claim_refs": list(a["claim_refs"]),
                            "process_refs": _process_refs(key, rows, unexpected)})
    status = {a["expectation_id"]: a["status"] for a in assessments}
    groups = {}
    for e in expectations:
        if e.get("ambiguity_group"):
            groups.setdefault(e["ambiguity_group"], []).append(e["expectation_id"])
    for a in assessments:
        group = next((m for m in groups.values() if a["expectation_id"] in m), [])
        if a["status"] != FULFILLED and any(status.get(m) == FULFILLED for m in group):
            a["other_reading_fulfilled"] = True
    by_id = {a["expectation_id"]: a for a in assessments}
    counted = [e for e in business
               if not (by_id.get(e["expectation_id"]) or {}).get("other_reading_fulfilled")]
    overall = {"status": _derive_overall_status(counted, assessments),
               "blocking_expectations": [e["expectation_id"] for e in business if e["blocking"]]}
    statements = {e["expectation_id"]: e.get("statement") or "" for e in expectations}
    not_fulfilled = [{"expectation_id": a["expectation_id"], "statement": statements[a["expectation_id"]]}
                     for a in assessments if blocking[a["expectation_id"]] and a["status"] == NOT_FULFILLED]
    return {"verdict": overall["status"], "business_expectations": business, "fulfillment_assessments": assessments,
            "overall_fulfillment": overall, "not_fulfilled": not_fulfilled, "claims_checked": truth is not None,
            "reasoning_summary": view.own["reason"]}
