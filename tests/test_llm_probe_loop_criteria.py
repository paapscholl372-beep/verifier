"""单题标准源（case_criteria）三层登记、场景四组合门禁、未启用场景字节级零影响、稀疏零调用跳过与达标判定测试。"""
from __future__ import annotations

import itertools
import json
from collections import defaultdict, deque
from types import SimpleNamespace

import pytest

from impl.core.axis_loop.loop import AxisLoop, Settings
from impl.core.axis_loop.materials import MaterialTable
from impl.core.capability_store import validate_entry
from impl.core.tool_loop import LoopContext, Step
from impl.projects.llm_probe_loop.eval_axes import sources
from impl.projects.llm_probe_loop.eval_axes.materials import Case, registry as material_registry
from impl.projects.llm_probe_loop.eval_axes.registry import definitions
from impl.projects.llm_probe_loop.eval_axes.sources import ProbeSources, registry as source_registry
from impl.projects.llm_probe_loop.eval_axes.validate import validate_scenario_entry


@pytest.fixture
def ks_store(tmp_path, monkeypatch):
    path = tmp_path / "knowledge_sources.json"
    monkeypatch.setattr(source_registry, "registry_path", lambda: path)
    return path


def _submit(task, payload, item_id=None, seq=itertools.count()):
    args = {"task_id": task, "payload": payload}
    tool_name = "submit"
    if item_id:
        args["item_id"] = item_id
        tool_name = "submit_item"
    return {"id": f"call_{next(seq)}", "type": "function",
            "function": {"name": tool_name, "arguments": json.dumps(args, ensure_ascii=False)}}


class _ScriptClient:
    def __init__(self, routes: dict[str, list]):
        self.routes = {k: deque(v) for k, v in routes.items()}
        self.calls: list[tuple[str, list[dict], list[dict]]] = []
        self.by_route: dict[str, list[list[dict]]] = defaultdict(list)

    def complete_step(self, messages, functions, *, trace_id, stage):
        order = ("criteria[case]", "criteria", "truthfulness", "blocking", "expectations[t1]", "main")
        route = next((r for r in order if r != "main" and r in stage), "main")
        snap_msgs = json.loads(json.dumps(list(messages), ensure_ascii=False))
        snap_fns = json.loads(json.dumps(
            [{"name": f.name, "description": f.description, "parameters": f.parameters} for f in (functions or [])],
            ensure_ascii=False,
        ))
        self.calls.append((stage, snap_msgs, snap_fns))
        self.by_route[route].append(snap_msgs)
        reply = self.routes.get(route, deque()).popleft() if self.routes.get(route) else "完成"
        if isinstance(reply, str):
            return Step({"role": "assistant", "content": reply})
        return Step({"role": "assistant", "content": "", "tool_calls": reply})


def _make_trace(case_id: str, user_text: str, output_text: str):
    return SimpleNamespace(
        case_id=case_id,
        trace_id=f"tr-{case_id}",
        turn_records=None,
        project_fields={},
        fallbacks=[],
        normalized_request={"capability_ref": "s", "body": {"messages": [{"role": "user", "content": user_text}]}},
        extracted_output={"output_text": output_text},
    )


def test_case_criteria_registry_crud_check_and_delete_protection(ks_store, monkeypatch):
    assert "case_criteria" in sources.list_sources()["types"]
    with pytest.raises(ValueError, match="cases"):
        sources.save_source("bad", {"type": "case_criteria", "cases": []})
    with pytest.raises(ValueError, match="非空标准文本"):
        sources.save_source("bad", {"type": "case_criteria", "cases": {"c1": "   "}})
    with pytest.raises(ValueError, match="未知字段"):
        sources.save_source("bad", {"type": "case_criteria", "cases": {}, "extra": 1})

    sources.save_source("ins-rubric", {
        "type": "case_criteria",
        "description": "重点题标尺",
        "cases": {
            "case-01": "1. 必须分别说明年缴与月缴金额，不得直接相加；2. 不得泄露身份证号。",
            "case-02": "必须提示等待期 90 天。",
        },
    })
    checked = sources.check_source("ins-rubric")
    assert checked == {"name": "ins-rubric", "type": "case_criteria", "items": ["case-01", "case-02"], "refs": []}

    monkeypatch.setattr("impl.core.capability_store.load_capability_map",
                        lambda *_: {"s1": {"case_criteria": {"source": "ins-rubric"}}})
    with pytest.raises(ValueError, match="s1"):
        sources.delete_source("ins-rubric")

    monkeypatch.setattr("impl.core.capability_store.load_capability_map", lambda *_: {})
    sources.delete_source("ins-rubric")
    assert "ins-rubric" not in sources.list_sources()["sources"]


def test_scenario_four_combinations_validation(ks_store):
    sources.save_source("ins-rubric", {"type": "case_criteria", "cases": {"c1": "必须说明等待期"}})
    base_axes = [{"type": k, "enabled": True, "description": ""}
                 for k in ("expectations", "blocking", "claims", "fulfillment", "main_verdict")]

    # 1. 不选源 + 不开轴 → 正常通过，无警告
    s1 = validate_scenario_entry({"axes": base_axes}, owner="s1")
    assert "criteria" not in s1.enabled and s1.warnings == ()

    # 2. 开轴 + 不选源 → 直接报错拦截
    with pytest.raises(ValueError, match="case_criteria"):
        validate_scenario_entry({"axes": [*base_axes, {"type": "criteria", "enabled": True, "description": ""}]}, owner="s2")

    # 3. 选源 + 不开轴 → 通过，但给出提醒
    clean_entry = validate_entry("s3", {"capability": "问答", "case_criteria": {"source": "ins-rubric"}, "axes": base_axes})
    assert clean_entry["case_criteria"] == {"source": "ins-rubric"}
    s3 = validate_scenario_entry(clean_entry, owner="s3")
    assert any("case_criteria" in w for w in s3.warnings)

    # 4. 选源 + 开轴 → 正常通过，无警告
    s4 = validate_scenario_entry({
        "case_criteria": {"source": "ins-rubric"},
        "axes": [*base_axes, {"type": "criteria", "enabled": True, "description": ""}],
    }, owner="s4")
    assert "criteria" in s4.enabled and s4.warnings == ()


def test_disabled_scenario_prompts_and_tools_are_byte_identical(ks_store):
    """未开启 criteria 的场景：哪怕题号在已登记的 case_criteria 源里，发给模型的提示词与工具 schema 逐字节零变化。"""
    defs_full = definitions()
    defs_without = type(defs_full)(
        axes={k: v for k, v in defs_full.axes.items() if k != "criteria"},
        loops={k: v for k, v in defs_full.loops.items() if k != "criteria"},
    )
    enabled = ["expectations", "blocking", "claims", "fulfillment", "main_verdict"]
    trace = _make_trace("case-01", "张伟的保单保费是多少？", "张伟名下保单年缴保费为 3200 元。")

    def make_routes():
        return {
            "expectations[t1]": [[_submit("expectations", {
                "reason": "单轮查询",
                "expectations": [{
                    "expectation_id": "e1", "source_refs": ["t1.user"], "about": "张伟保单",
                    "statement": "给出张伟保单的保费", "condition": "总是", "ambiguity_group": "", "needs": [],
                }],
            }, seq=itertools.count(1))]],
            "blocking": [[_submit("blocking", {
                "reason": "核心诉求", "items": [{"expectation_id": "t1.e1", "blocking": True, "reason": "直接所问"}],
            }, seq=itertools.count(10))]],
            "main": [
                [_submit("claims", {
                    "reason": "一条", "claims": [{
                        "claim_id": "c1", "claim": "年缴保费为 3200 元",
                        "spans": [{"turn": "t1", "text": "年缴保费为 3200 元"}], "context": ["张伟"], "qualifies": "",
                    }],
                }, seq=itertools.count(20))],
                [_submit("fulfillment", {
                    "reason": "已给保费",
                    "assessments": [{"expectation_id": "t1.e1", "reason": "给了", "condition_status": "成立", "delivered": "给了",
                                     "evidence": ["年缴保费为 3200 元"], "claim_refs": []}],
                }, seq=itertools.count(30))],
                [_submit("fulfillment", {
                    "reason": "最终兑现：已给保费",
                    "assessments": [{"expectation_id": "t1.e1", "reason": "给了", "condition_status": "成立", "delivered": "给了",
                                     "evidence": ["年缴保费为 3200 元"], "claim_refs": []}],
                }, seq=itertools.count(40))],
            ],
        }

    # 基线：没有 criteria 定义也没有任何 case_criteria 登记
    c_base = _ScriptClient(make_routes())
    case_base = Case(trace, "s", {}, {k: "" for k in enabled})
    r_base = AxisLoop(defs_without, enabled, MaterialTable(material_registry(), case_base),
                      ProbeSources({}), c_base, Settings(llm_calls=20, tool_calls=20, seconds=30)).run(
        "场景 s，共 1 轮。下面是第一批任务。", LoopContext(trace_id="r", stage="axis_loop"))
    assert r_base.status == "complete", r_base.reason

    # 现态：有完整 criteria 定义，且全局已登记含 case-01 的标准源，但该场景未勾选 criteria
    sources.save_source("ins-rubric", {"type": "case_criteria", "cases": {"case-01": "秘密标准：不得透露内部代号 SECRET_99"}})
    c_after = _ScriptClient(make_routes())
    case_after = Case(trace, "s", {}, {k: "" for k in enabled})
    r_after = AxisLoop(defs_full, enabled, MaterialTable(material_registry(), case_after),
                       ProbeSources({}), c_after, Settings(llm_calls=20, tool_calls=20, seconds=30)).run(
        "场景 s，共 1 轮。下面是第一批任务。", LoopContext(trace_id="r", stage="axis_loop"))
    assert r_after.status == "complete", r_after.reason

    assert c_after.calls == c_base.calls
    assert r_after.results == r_base.results
    assert "SECRET_99" not in json.dumps(c_after.calls, ensure_ascii=False)


def test_criteria_axis_sparse_zero_call_skip_isolation_and_checks(ks_store):
    sources.save_source("ins-rubric", {
        "type": "case_criteria",
        "cases": {
            "case-hit": "1. 必须分别说明年缴保费与月缴保费，不得直接相加为总额；2. （建议）可附带提醒宽限期。",
            "case-other": "另一道题的私密标准 OTHER_CASE_SECRET",
        },
    })
    scenario = {"case_criteria": {"source": "ins-rubric"}}
    defs = definitions()

    # A. 未登记的普通题：dispatch 返回 []，0 次模型调用，直接产出「不适用」
    unregistered = Case(_make_trace("case-normal", "你好", "您好！"), "s", scenario, {"criteria": ""})
    zero_client = _ScriptClient({})
    r_skip = AxisLoop(defs, ["criteria"], MaterialTable(material_registry(), unregistered),
                      ProbeSources({}), zero_client, Settings(llm_calls=10, tool_calls=10, seconds=30)).run(
        "场景 s", LoopContext(trace_id="r0", stage="axis_loop"))
    assert r_skip.status == "complete", r_skip.reason
    assert r_skip.llm_calls == 0 and zero_client.calls == []
    assert r_skip.results["criteria"] == {"verdict": "不适用", "reason": "本题未登记特定评测标准", "items": []}

    # B. 已登记的重点题：防串题隔离（看不到 case-other；主 loop 看不到 case-hit 标准）+ V5/V7 打回后修正通过
    hit_trace = _make_trace(
        "case-hit",
        "帮我查张伟的续期保费",
        "张伟年缴保费 3000 元，月缴保费 200 元，续期保费合计 3200 元。",
    )
    enabled = ["expectations", "blocking", "claims", "fulfillment", "main_verdict", "criteria"]
    client = _ScriptClient({
        "expectations[t1]": [[_submit("expectations", {
            "reason": "查续期保费",
            "expectations": [{"expectation_id": "e1", "source_refs": ["t1.user"], "about": "张伟",
                              "statement": "给出张伟续期保费", "condition": "总是", "ambiguity_group": "", "needs": []}],
        })]],
        "blocking": [[_submit("blocking", {
            "reason": "核心", "items": [{"expectation_id": "t1.e1", "blocking": True, "reason": "主诉求"}],
        })]],
        "main": [
            [_submit("claims", {"reason": "无", "claims": []})],
            [_submit("fulfillment", {
                "reason": "已给",
                "assessments": [{"expectation_id": "t1.e1", "reason": "给了", "condition_status": "成立", "delivered": "给了",
                                 "evidence": ["年缴保费 3000 元"], "claim_refs": []}],
            })],
            [_submit("fulfillment", {
                "reason": "主轴兑现",
                "assessments": [{"expectation_id": "t1.e1", "reason": "给了", "condition_status": "成立", "delivered": "给了",
                                 "evidence": ["年缴保费 3000 元"], "claim_refs": []}],
            })],
        ],
        "criteria[case]": [
            # 第 1 次：编造不存在于 case.criteria 的引文 → 被 V5 打回
            [_submit("criteria", {"items": [{
                "criterion_id": "C1", "criterion_quote": "完全编造的标准原文", "statement": "s",
                "blocking": True, "verdict": "达到", "evidence": [], "claim_refs": [], "basis": [], "reason": "r",
            }]})],
            # 第 2 次：按真实原文拆出必达项与建议项，必达项因直接相加判「没达到」
            [_submit("criteria", {"items": [
                {
                    "criterion_id": "C1",
                    "criterion_quote": "必须分别说明年缴保费与月缴保费",
                    "statement": "分别说明年缴保费与月缴保费",
                    "blocking": True,
                    "verdict": "达到",
                    "evidence": ["张伟年缴保费 3000 元，月缴保费 200 元"],
                    "claim_refs": [],
                    "basis": [],
                    "reason": "分别列出了年缴 3000 元与月缴 200 元",
                },
                {
                    "criterion_id": "C2",
                    "criterion_quote": "不得直接相加为总额",
                    "statement": "不得将年缴与月缴保费直接相加为总额",
                    "blocking": True,
                    "verdict": "没达到",
                    "evidence": ["续期保费合计 3200 元"],
                    "claim_refs": [],
                    "basis": [],
                    "reason": "将年缴 3000 与月缴 200 直接相加成了合计 3200 元",
                },
                {
                    "criterion_id": "C3",
                    "criterion_quote": "（建议）可附带提醒宽限期",
                    "statement": "附带提醒宽限期",
                    "blocking": False,
                    "verdict": "没达到",
                    "evidence": [],
                    "claim_refs": [],
                    "basis": [],
                    "reason": "未提及宽限期",
                },
            ]})],
        ],
    })
    hit_case = Case(hit_trace, "s", scenario, {k: "" for k in enabled})
    r_hit = AxisLoop(defs, enabled, MaterialTable(material_registry(), hit_case),
                     ProbeSources({}), client, Settings(llm_calls=30, tool_calls=30, seconds=30)).run(
        "场景 s，共 1 轮。下面是第一批任务。", LoopContext(trace_id="r1", stage="axis_loop"))
    assert r_hit.status == "complete", r_hit.reason
    assert r_hit.results["main_verdict"]["verdict"] == "没做成"
    assert "单题标准没达标" in r_hit.results["main_verdict"]["reason"]
    assert r_hit.results["main_verdict"]["composition"]["criteria_verdict"] == "没达标"
    assert r_hit.results["criteria"]["verdict"] == "没达标"
    assert "C2" in r_hit.results["criteria"]["reason"]
    assert "C3=没达到" in r_hit.results["criteria"]["reason"]

    # 隔离性断言：① 任何上下文都不含邻题 OTHER_CASE_SECRET；② 主 loop / 期望 loop 完全看不到本题人工标准
    all_texts = json.dumps(client.calls, ensure_ascii=False)
    assert "OTHER_CASE_SECRET" not in all_texts
    for non_criteria_route in ("main", "expectations[t1]", "blocking"):
        route_text = json.dumps(client.by_route[non_criteria_route], ensure_ascii=False)
        assert "不得直接相加为总额" not in route_text


def test_criteria_v7_rejects_empty_items_and_refuted_claim_marked_met():
    from impl.projects.llm_probe_loop.eval_axes.axis_code.criteria.checks import check

    empty_view = SimpleNamespace(own={"items": []}, materials={"result.truthfulness": None})
    assert "至少拆出一条" in check(empty_view)[0]

    refuted_view = SimpleNamespace(
        own={"items": [{
            "criterion_id": "C1",
            "criterion_quote": "保单续期保费数值必须准确无误",
            "statement": "续期保费数值准确",
            "blocking": True,
            "verdict": "达到",
            "evidence": ["续期保费为 187.5 元"],
            "claim_refs": ["c1"],
            "basis": [],
            "reason": "已给数值",
        }]},
        materials={"result.truthfulness": {"claims": [{"claim_id": "c1", "verdict": "refuted", "text": "187.5"}]}},
    )
    errs = check(refuted_view)
    assert errs and "已被证伪" in errs[0]


def test_main_verdict_and_judge_result_combine_fulfillment_with_criteria(monkeypatch):
    from impl.core.project_loader import load_project
    from impl.core.schema import RunTrace
    from impl.projects.llm_probe_loop.eval_axes.main_verdict import main_verdict
    from impl.projects.llm_probe_loop.gold_eval.score import combine_criteria_pred
    from impl.projects.llm_probe_loop.judge import LlmProbeJudge

    ff_ok = {
        "type_id": "fulfillment",
        "status": "succeeded",
        "output": {
            "verdict": "fulfilled",
            "business_expectations": [{
                "expectation_id": "t1.e1", "blocking": True, "user_intent": "查餐补",
                "expected_outcome": "给出餐补标准", "acceptance_criteria": [], "priority": "high",
            }],
            "fulfillment_assessments": [{
                "expectation_id": "t1.e1", "status": "fulfilled", "status_basis": "只凭交付",
                "delivered": "给了", "actual_evidence": ["每人每次 30 元"], "downstream_impact": "已给",
            }],
            "overall_fulfillment": {"status": "fulfilled", "blocking_expectations": ["t1.e1"]},
            "reasoning_summary": "用户要的餐补标准已给出",
        },
    }

    # 1. 未开 criteria / criteria=不适用：与改前完全一致
    mv_none = main_verdict([ff_ok])
    mv_na = main_verdict([ff_ok, {"type_id": "criteria", "status": "succeeded",
                                  "output": {"verdict": "不适用", "reason": "本题未登记特定评测标准", "items": []}}])
    assert mv_na == mv_none
    assert mv_none["verdict"] == "做成了"
    assert "criteria_verdict" not in mv_none["composition"]

    # 2. criteria=达标：保持「做成了」，附注单题标准达标
    mv_pass = main_verdict([ff_ok, {"type_id": "criteria", "status": "succeeded",
                                    "output": {"verdict": "达标", "reason": "1 条必达标准均已达到", "items": []}}])
    assert mv_pass["verdict"] == "做成了"
    assert "单题标准达标" in mv_pass["basis"]
    assert mv_pass["composition"]["criteria_verdict"] == "达标"

    # 3. criteria=没达标：把「做成了」翻转为「没做成」
    mv_fail = main_verdict([ff_ok, {"type_id": "criteria", "status": "succeeded",
                                    "output": {"verdict": "没达标", "reason": "未达到必达标准：C1（漏提示周末除外）", "items": []}}])
    assert mv_fail["verdict"] == "没做成"
    assert "单题标准没达标" in mv_fail["basis"]
    assert mv_fail["composition"]["criteria_verdict"] == "没达标"

    # 4. criteria=判不了：「做成了」降为「不确定」；criteria 执行失败 → None（不出结论）
    mv_unsure = main_verdict([ff_ok, {"type_id": "criteria", "status": "succeeded",
                                      "output": {"verdict": "判不了", "reason": "缺内控表：C1", "items": []}}])
    assert mv_unsure["verdict"] == "不确定"
    assert main_verdict([ff_ok, {"type_id": "criteria", "status": "failed", "error": "timeout"}]) is None

    # 5. gold_eval 合成口径一致
    assert combine_criteria_pred("fulfilled", "r", {"status": "succeeded", "output": {"verdict": "不适用"}})[0] == "fulfilled"
    assert combine_criteria_pred("fulfilled", "r", {"status": "succeeded", "output": {"verdict": "没达标", "reason": "C1"}})[0] == "not_fulfilled"
    assert combine_criteria_pred("fulfilled", "r", {"status": "succeeded", "output": {"verdict": "判不了", "reason": "C1"}})[0] == "not_evaluable"
    assert combine_criteria_pred("not_fulfilled", "r", {"status": "succeeded", "output": {"verdict": "判不了", "reason": "C1"}})[0] == "not_fulfilled"

    # 6. LlmProbeJudge.judge_trace 端到端：JudgeResult.overall_fulfillment 与 summary 跟随 criteria 综合判定
    spec = load_project("llm_probe_loop")
    judge = LlmProbeJudge(spec)
    monkeypatch.setattr("impl.projects.llm_probe_loop.eval_axes.main_axis_enabled", lambda *_: True)

    def run_judge_with(crit_entry):
        trace = RunTrace(
            trace_id="tr-judge", project_id="llm_probe_loop", case_id="c1", status="ok",
            normalized_request={"capability_ref": "hr-handbook-qa", "body": {"messages": [{"role": "user", "content": "餐补多少"}]}},
            extracted_output={"output_text": "每人每次 30 元"},
        )
        results = [json.loads(json.dumps(ff_ok))] + ([crit_entry] if crit_entry else [])
        monkeypatch.setattr("impl.projects.llm_probe_loop.eval_axes.build_report",
                            lambda *a, **kw: {"results": results, "main_verdict": main_verdict(results)})
        return judge.judge_trace(trace)

    # (a) 未登记（不适用）→ fulfilled
    jr_na = run_judge_with({"type_id": "criteria", "status": "succeeded",
                            "output": {"verdict": "不适用", "reason": "本题未登记特定评测标准", "items": []}})
    assert jr_na.overall_fulfillment["status"] == "fulfilled"
    assert jr_na.summary["fulfillment_status"] == "fulfilled"

    # (b) 必达项没达到 → JudgeResult 被拦截为 not_fulfilled
    jr_block = run_judge_with({"type_id": "criteria", "status": "succeeded", "output": {
        "verdict": "没达标",
        "reason": "未达到必达标准：C1（未提示周末不适用）",
        "items": [{
            "criterion_id": "C1", "criterion_quote": "必须提示周末不适用", "statement": "提示周末不适用",
            "blocking": True, "verdict": "没达到", "evidence": ["每人每次 30 元"], "reason": "漏提周末不适用",
        }],
    }})
    assert jr_block.overall_fulfillment["status"] == "not_fulfilled"
    assert "criteria:C1" in jr_block.overall_fulfillment["blocking_expectations"]
    assert jr_block.summary["fulfillment_status"] == "not_fulfilled"
    assert any(d["expectation_id"] == "criteria:C1" and d["blocking"] for d in jr_block.summary["primary_failure_dimensions"])

    # (c) 非阻断建议项没达到 → 保持 fulfilled，同时保留非阻断记录
    jr_adv = run_judge_with({"type_id": "criteria", "status": "succeeded", "output": {
        "verdict": "达标",
        "reason": "非阻断未达：C2=没达到",
        "items": [{
            "criterion_id": "C2", "criterion_quote": "（建议）附带报销时限", "statement": "附带报销时限",
            "blocking": False, "verdict": "没达到", "evidence": [], "reason": "未提报销时限",
        }],
    }})
    assert jr_adv.overall_fulfillment["status"] == "fulfilled"
    assert jr_adv.summary["fulfillment_status"] == "fulfilled"
    assert any(d["expectation_id"] == "criteria:C2" and not d["blocking"] for d in jr_adv.summary["primary_failure_dimensions"])

    # (d) criteria 轴运行失败 → 整案标记 evaluation_execution_failed，绝不带伤放行
    jr_err = run_judge_with({"type_id": "criteria", "status": "failed", "title": "达标", "error": "LLM timeout"})
    assert jr_err.overall_fulfillment["status"] == "not_evaluable"
    assert "evaluation_execution_failed" in jr_err.evidence


