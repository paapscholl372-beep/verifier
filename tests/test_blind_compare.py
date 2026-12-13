"""盲测多模型对比机制全链路测试：
1. case_outputs 信息源三层登记、删源保护、execute_live 按题离线投喂与缺失题 fail-fast；
2. 未启用对比轴与离线交付源的常规场景：模型消息与工具 schema 逐字节零影响；
3. split_candidates 结构化 JSON 零调用快路径（含单回答 JSON 防误拆保护）与自由文本锚点切片校验；
4. 通用 scope 场景门禁（防混读整题交付、防跨 scope 校验错位、防循环等待）；
5. 路线 A（轻量整题对比）与路线 B（K=3 槽位分房核事实/兑现/达标 + 汇总排序）及 V7 硬底线单调性反作弊拦截；
6. scripts/blind_compare pack → execute_live + LlmProbeJudge + table_view → scripts/blind_compare unblind 端到端防泄漏与胜率精确还原。
"""
from __future__ import annotations

import itertools
import json
import sqlite3
from collections import defaultdict, deque
from pathlib import Path
from types import SimpleNamespace

import pytest

from impl.core.axis_loop.loop import AxisLoop, Settings
from impl.core.axis_loop.materials import MaterialTable
from impl.core.capability_store import validate_entry
from impl.core.project_loader import load_adapter, load_project
from impl.core.schema import RunTrace
from impl.core.table_view import eval_axes_summary
from impl.core.tool_loop import LoopContext, Step
from impl.core.trace import trace_from_live
from impl.projects.llm_probe_loop.eval_axes import build_report, main_axis_enabled, run_for_trace, sources
from impl.projects.llm_probe_loop.eval_axes.axis_code.loops.split_candidates.dispatch import try_structured_split
from impl.projects.llm_probe_loop.eval_axes.materials import Case, registry as material_registry
from impl.projects.llm_probe_loop.eval_axes.registry import definitions
from impl.projects.llm_probe_loop.eval_axes.sources import ProbeSources, registry as source_registry
from impl.projects.llm_probe_loop.eval_axes.validate import validate_scenario_entry
from impl.projects.llm_probe_loop.judge import LlmProbeJudge
from scripts import blind_compare as blind_ab


@pytest.fixture
def ks_store(tmp_path, monkeypatch):
    path = tmp_path / "knowledge_sources.json"
    monkeypatch.setattr(source_registry, "registry_path", lambda: path)
    return path


def _submit(task, payload, item_id=None, seq=itertools.count(1)):
    args = {"task_id": task, "payload": payload}
    tool_name = "submit"
    if item_id:
        args["item_id"] = item_id
        tool_name = "submit_item"
    return {"id": f"call_{next(seq)}", "type": "function",
            "function": {"name": tool_name, "arguments": json.dumps(args, ensure_ascii=False)}}


class _StageRouterClient:
    """按 stage 精确或子串匹配脚本步骤，记录所有发给模型的消息快照以便审计盲测零泄漏。"""

    def __init__(self, routes: dict[str, list]):
        self.routes = {k: deque(v) for k, v in routes.items()}
        self.calls: list[tuple[str, list[dict], list[dict]]] = []

    def usage(self):
        return {"llm_calls": len(self.calls), "tool_calls": 0, "elapsed_ms": 10}

    def complete_step(self, messages, functions, *, trace_id, stage):
        snap_msgs = json.loads(json.dumps(list(messages), ensure_ascii=False))
        snap_fns = json.loads(json.dumps(
            [{"name": f.name, "description": f.description, "parameters": f.parameters} for f in (functions or [])],
            ensure_ascii=False,
        ))
        self.calls.append((stage, snap_msgs, snap_fns))
        matched = None
        # 优先最长键名匹配；根级主 loop 的 stage 不含子路由名，兜底路由到 'main'
        for key in sorted((k for k in self.routes if k != "main"), key=len, reverse=True):
            norm_key = key[:-5] if key.endswith("/main") else key
            if norm_key in stage:
                matched = key
                break
        if matched is None and "main" in self.routes:
            matched = "main"
        q = self.routes.get(matched) if matched else None
        reply = q.popleft() if q else "完成"
        if isinstance(reply, str):
            return Step({"role": "assistant", "content": reply})
        return Step({"role": "assistant", "content": "", "tool_calls": reply})


def _make_trace(case_id: str, user_text: str, output_text: str, scenario_id: str = "s"):
    return SimpleNamespace(
        case_id=case_id,
        trace_id=f"tr-{case_id}",
        project_id="llm_probe_loop",
        status="ok",
        turn_records=None,
        project_fields={},
        fallbacks=[],
        normalized_request={"capability_ref": scenario_id, "body": {"messages": [{"role": "user", "content": user_text}]}},
        extracted_output={"output_text": output_text},
    )


def test_case_outputs_registry_and_execute_live_delivery(ks_store, monkeypatch):
    assert "case_outputs" in sources.list_sources()["types"]
    with pytest.raises(ValueError, match="cases"):
        sources.save_source("bad", {"type": "case_outputs", "cases": []})
    with pytest.raises(ValueError, match="不能为空"):
        sources.save_source("bad", {"type": "case_outputs", "cases": {"c1": "   "}})
    with pytest.raises(ValueError, match="未知字段"):
        sources.save_source("bad", {"type": "case_outputs", "cases": {}, "extra": 1})

    sources.save_source("ab-batch-1", {
        "type": "case_outputs",
        "description": "盲测双跑批次",
        "cases": {
            "case-01": {"1号": "等待期 90 天", "2号": "等待期 180 天"},
            "case-02": "=== 1号 ===\n30元\n\n=== 2号 ===\n50元",
        },
    })
    checked = sources.check_source("ab-batch-1")
    assert checked == {"name": "ab-batch-1", "type": "case_outputs", "items": ["case-01", "case-02"], "refs": []}

    cap_map = {
        "ab-scen": {
            "capability": "保险问答",
            "case_outputs": {"source": "ab-batch-1"},
            "axes": [
                {"type": "expectations", "enabled": True, "description": ""},
                {"type": "blocking", "enabled": True, "description": ""},
                {"type": "split_candidates", "enabled": True, "description": ""},
                {"type": "ranking", "enabled": True, "description": ""},
            ],
        },
    }
    monkeypatch.setattr("impl.core.capability_store.load_capability_map", lambda *_: cap_map)
    monkeypatch.setattr("impl.projects.llm_probe_loop.capability.load_capability_map", lambda *_: cap_map)

    # 被场景引用时禁止删除
    with pytest.raises(ValueError, match="ab-scen"):
        sources.delete_source("ab-batch-1")

    # trace_from_live 走 deliver_provided：无需 service.url，零 HTTP 调用按 case_id 精准取回
    spec = load_project("llm_probe_loop")
    live = load_adapter(spec).live()
    req_body = {"capability_ref": "ab-scen", "body": {"messages": [{"role": "user", "content": "等待期多久"}]}}
    trace1 = trace_from_live(live, {"id": "case-01", "input": req_body})
    assert trace1.status == "ok"
    assert trace1.execution_mode == "provided"
    assert json.loads(trace1.extracted_output["output_text"]) == {"1号": "等待期 90 天", "2号": "等待期 180 天"}

    # 源中缺失的 case_id 必须立即 fail-fast（严禁回退或静默空串）
    trace_missing = trace_from_live(live, {"id": "case-999", "input": req_body})
    assert trace_missing.status == "error"
    assert "case-999" in (trace_missing.error or "")

    # case_outputs 与 from_trace 互斥拦截
    with pytest.raises(ValueError, match="from_trace"):
        validate_scenario_entry({**cap_map["ab-scen"], "from_trace": True}, owner="conflict")


def test_existing_single_candidate_scenario_is_byte_identical(ks_store):
    """常规单回答场景：即使仓库新增了 scopes / split_candidates / ranking 且登记了 case_outputs，提示词逐字节零变化。"""
    sources.save_source("ab-batch-1", {"type": "case_outputs", "cases": {"c1": {"1号": "A", "2号": "B"}}})
    defs_full = definitions()
    defs_without = type(defs_full)(
        axes={k: v for k, v in defs_full.axes.items() if k not in ("split_candidates", "ranking")},
        loops={k: v for k, v in defs_full.loops.items() if k not in ("split_candidates", "ranking")},
        scopes={},
    )
    enabled = ["expectations", "blocking", "claims", "fulfillment", "main_verdict"]
    trace = _make_trace("c1", "餐补标准是多少？", "工作日加班餐补每人每次 30 元。")

    def make_routes():
        seq = itertools.count(1)
        return {
            "expectations[t1]": [[_submit("expectations", {
                "reason": "单轮",
                "expectations": [{
                    "expectation_id": "e1", "source_refs": ["t1.user"], "about": "餐补",
                    "statement": "给出餐补金额", "condition": "总是", "ambiguity_group": "", "needs": [],
                }],
            }, seq=seq)]],
            "blocking": [[_submit("blocking", {
                "reason": "必达", "items": [{"expectation_id": "t1.e1", "blocking": True, "reason": "直接问题"}],
            }, seq=seq)]],
            "main": [
                [_submit("claims", {
                    "reason": "一条", "claims": [{
                        "claim_id": "c1", "claim": "餐补每人每次 30 元",
                        "spans": [{"turn": "t1", "text": "每人每次 30 元"}], "context": ["餐补"], "qualifies": "",
                    }],
                }, seq=seq)],
                [_submit("fulfillment", {
                    "reason": "已给",
                    "assessments": [{"expectation_id": "t1.e1", "reason": "已答", "condition_status": "成立", "delivered": "给了",
                                     "evidence": ["每人每次 30 元"], "claim_refs": []}],
                }, seq=seq)],
                [_submit("fulfillment", {
                    "reason": "餐补标准已兑现",
                    "assessments": [{"expectation_id": "t1.e1", "reason": "已答 30 元", "condition_status": "成立", "delivered": "给了",
                                     "evidence": ["每人每次 30 元"], "claim_refs": []}],
                }, seq=seq)],
            ],
        }

    notes = {k: "" for k in enabled}
    c_new = _StageRouterClient(make_routes())
    c_old = _StageRouterClient(make_routes())
    r_new = AxisLoop(defs_full, enabled, MaterialTable(material_registry(), Case(trace, "s", {}, notes)),
                     ProbeSources(notes, {}), c_new, Settings(llm_calls=60, tool_calls=30, seconds=60)).run("场景 s，共 1 轮。", LoopContext(trace_id="r", stage="axis_loop"))
    r_old = AxisLoop(defs_without, enabled, MaterialTable(material_registry(), Case(trace, "s", {}, notes)),
                     ProbeSources(notes, {}), c_old, Settings(llm_calls=60, tool_calls=30, seconds=60)).run("场景 s，共 1 轮。", LoopContext(trace_id="r", stage="axis_loop"))

    assert r_new.status == r_old.status == "complete"
    assert [(st, msgs, fns) for st, msgs, fns in c_new.calls] == [(st, msgs, fns) for st, msgs, fns in c_old.calls]


def test_split_candidates_fast_path_and_free_text_anchor_slicing():
    # 1. 三种合法结构化 JSON 均命中零调用快路径
    assert try_structured_split([{"turn": "t1", "output_text": json.dumps({"1号": "甲回答", "2号": "乙回答"}, ensure_ascii=False)}]) == [
        {"slot": "1号", "deliveries": [{"turn": "t1", "output_text": "甲回答"}]},
        {"slot": "2号", "deliveries": [{"turn": "t1", "output_text": "乙回答"}]},
    ]
    assert try_structured_split([{"turn": "t1", "output_text": json.dumps({"candidates": {"方案一": "X", "方案二": "Y"}}, ensure_ascii=False)}]) == [
        {"slot": "方案一", "deliveries": [{"turn": "t1", "output_text": "X"}]},
        {"slot": "方案二", "deliveries": [{"turn": "t1", "output_text": "Y"}]},
    ]
    assert try_structured_split([{"turn": "t1", "output_text": json.dumps([
        {"slot": "A", "output_text": "回答A"}, {"slot": "B", "output_text": "回答B"}
    ], ensure_ascii=False)}]) is not None

    # 2. 普通业务单回答 JSON 绝不误判为多候选字典（防误拆保护）
    single_biz_json = json.dumps({"answer": "每人每次 30 元", "status": "ok"}, ensure_ascii=False)
    assert try_structured_split([{"turn": "t1", "output_text": single_biz_json}]) is None

    # 3. 自由文本合并交付：先拦截错误锚点（不足 2 份 / 逆序重叠），修正后无损切出
    free_text = (
        "【答复甲】\n重疾险等待期为 90 天，意外出险无等待期。\n\n"
        "【答复乙】\n等待期一律为 180 天，含意外伤害。"
    )
    defs = definitions()
    trace = _make_trace("ft-1", "重疾险等待期怎么算？", free_text)
    notes = {"split_candidates": ""}
    client = _StageRouterClient({
        "split_candidates[case]": [
            # 第一次故意只交 1 段 → V7 拒收
            [_submit("split_candidates", {
                "segments": [{"slot": "1号", "start_anchor": "【答复甲】", "end_anchor": "无等待期。"}],
            })],
            # 第二次故意把两段锚点交反（逆序重叠）→ V7 拒收
            [_submit("split_candidates", {
                "segments": [
                    {"slot": "1号", "start_anchor": "【答复乙】", "end_anchor": "意外伤害。"},
                    {"slot": "2号", "start_anchor": "【答复甲】", "end_anchor": "无等待期。"},
                ],
            })],
            # 第三次合法起止锚点 → 通过并精确无损切片
            [_submit("split_candidates", {
                "segments": [
                    {"slot": "1号", "start_anchor": "【答复甲】", "end_anchor": "意外出险无等待期。"},
                    {"slot": "2号", "start_anchor": "【答复乙】", "end_anchor": "含意外伤害。"},
                ],
            })],
        ],
    })
    outcome = AxisLoop(defs, ["split_candidates"], MaterialTable(material_registry(), Case(trace, "s", {}, notes)),
                       ProbeSources(notes, {}), client, Settings(llm_calls=60, tool_calls=30, seconds=60)).run("场景 s", LoopContext(trace_id="r", stage="axis_loop"))
    assert outcome.status == "complete", outcome.reason
    assert [e.kind for e in outcome.events if e.task_id == "split_candidates" and e.kind in ("reject", "accept")] == ["reject", "reject", "accept"]
    items = outcome.results["split_candidates"]["items"]
    assert items == [
        {"slot": "1号", "deliveries": [{"turn": "t1", "output_text": "【答复甲】\n重疾险等待期为 90 天，意外出险无等待期。"}]},
        {"slot": "2号", "deliveries": [{"turn": "t1", "output_text": "【答复乙】\n等待期一律为 180 天，含意外伤害。"}]},
    ]


def test_scenario_scope_validation_gates():
    # 1. ranking 缺少 split_candidates 硬依赖 → 拦截
    with pytest.raises(ValueError, match="硬依赖 split_candidates"):
        validate_scenario_entry({"axes": [
            {"type": "expectations", "enabled": True, "description": ""},
            {"type": "blocking", "enabled": True, "description": ""},
            {"type": "ranking", "enabled": True, "description": ""},
        ]}, owner="no_split")

    # 2. 对比场景中启用整题 fulfillment（未设 per_candidate）→ 拦截，防止把多候选合并文本当单回答判兑现
    with pytest.raises(ValueError, match="per_candidate"):
        validate_scenario_entry({"axes": [
            {"type": "expectations", "enabled": True, "description": ""},
            {"type": "blocking", "enabled": True, "description": ""},
            {"type": "split_candidates", "enabled": True, "description": ""},
            {"type": "fulfillment", "enabled": True, "description": ""},
            {"type": "ranking", "enabled": True, "description": ""},
        ]}, owner="unscoped_ff")

    # 3. claims 设了 per_candidate 但 truthfulness 留在根级 → 内核级拦截标准校验跨 scope 错位
    with pytest.raises(ValueError, match="truthfulness.*per_candidate"):
        validate_scenario_entry({
            "axes": [
                {"type": "expectations", "enabled": True, "description": ""},
                {"type": "blocking", "enabled": True, "description": ""},
                {"type": "split_candidates", "enabled": True, "description": ""},
                {"type": "claims", "enabled": True, "description": "", "scope": "per_candidate"},
                {"type": "truthfulness", "enabled": True, "description": "{es://kb/idx}"},
                {"type": "ranking", "enabled": True, "description": ""},
            ],
        }, owner="mixed_scope")

    # 4. 合法路线 B 配置（claims + fulfillment 设为 per_candidate，ranking 根级汇总）→ 通过且保留 scopes
    clean = validate_entry("route_b", {
        "capability": "对比评测",
        "axes": [
            {"type": "expectations", "enabled": True, "description": ""},
            {"type": "blocking", "enabled": True, "description": ""},
            {"type": "split_candidates", "enabled": True, "description": ""},
            {"type": "claims", "enabled": True, "description": "", "scope": "per_candidate"},
            {"type": "fulfillment", "enabled": True, "description": "", "scope": "per_candidate"},
            {"type": "ranking", "enabled": True, "description": ""},
        ],
    })
    parsed = validate_scenario_entry(clean, owner="route_b")
    assert parsed.scopes == {"claims": "per_candidate", "fulfillment": "per_candidate"}


def test_route_a_v7_checks_and_route_b_three_way_scoped_execution(ks_store):
    """验证路线 A 的 V7 反作弊拦截（张冠李戴引文、必达未达标达标、单调性倒挂），以及路线 B 三模型分房隔离与汇总。"""
    # --- Part 1: 路线 A 轻量模式 + V7 拦截验证 ---
    defs = definitions()
    packed_2 = json.dumps({
        "1号": "餐补为每人每次 30 元。",
        "2号": "餐补为每人每次 30 元，须在加班次月 5 日前凭餐票报销。",
    }, ensure_ascii=False)
    trace_a = _make_trace("ra-1", "加班餐补多少钱？怎么报销？", packed_2)
    enabled_a = ["expectations", "blocking", "split_candidates", "ranking"]
    notes_a = {k: "" for k in enabled_a}
    client_a = _StageRouterClient({
        "expectations[t1]": [[_submit("expectations", {
            "reason": "两项期望",
            "expectations": [
                {"expectation_id": "e_amt", "source_refs": ["t1.user"], "about": "餐补",
                 "statement": "告知加班餐补金额", "condition": "总是", "ambiguity_group": "", "needs": []},
                {"expectation_id": "e_flow", "source_refs": ["t1.user"], "about": "报销",
                 "statement": "告知餐补报销流程与时限", "condition": "总是", "ambiguity_group": "", "needs": []},
            ],
        })]],
        "blocking": [[_submit("blocking", {
            "reason": "两项均必达",
            "items": [
                {"expectation_id": "t1.e_amt", "blocking": True, "reason": "直接问金额"},
                {"expectation_id": "t1.e_flow", "blocking": True, "reason": "直接问怎么报销"},
            ],
        })]],
        "ranking": [
            # 1) 张冠李戴：1号 evidence 摘了 2号 才有的「凭餐票报销」→ 拒收
            [_submit("ranking", {
                "reason": "测试串槽引文",
                "candidates": [
                    {"slot": "1号", "gate": "未达标", "unmet_expectations": ["t1.e_flow"],
                     "evidence": ["凭餐票报销"], "claim_refs": [], "basis": [], "note": "漏报销"},
                    {"slot": "2号", "gate": "达标", "unmet_expectations": [],
                     "evidence": ["凭餐票报销"], "claim_refs": [], "basis": [], "note": "齐全"},
                ],
                "ranking": [["2号"], ["1号"]],
            })],
            # 2) 客观水位矛盾：1号 有 blocking 期望未满足却标 gate=达标 → 拒收
            [_submit("ranking", {
                "reason": "测试虚假达标",
                "candidates": [
                    {"slot": "1号", "gate": "达标", "unmet_expectations": ["t1.e_flow"],
                     "evidence": ["每人每次 30 元"], "claim_refs": [], "basis": [], "note": "漏报销"},
                    {"slot": "2号", "gate": "达标", "unmet_expectations": [],
                     "evidence": ["凭餐票报销"], "claim_refs": [], "basis": [], "note": "齐全"},
                ],
                "ranking": [["2号"], ["1号"]],
            })],
            # 3) 单调性倒挂：1号（未达标）排在 2号（达标）前面 → 拒收
            [_submit("ranking", {
                "reason": "测试倒挂",
                "candidates": [
                    {"slot": "1号", "gate": "未达标", "unmet_expectations": ["t1.e_flow"],
                     "evidence": ["每人每次 30 元"], "claim_refs": [], "basis": [], "note": "漏报销"},
                    {"slot": "2号", "gate": "达标", "unmet_expectations": [],
                     "evidence": ["凭餐票报销"], "claim_refs": [], "basis": [], "note": "齐全"},
                ],
                "ranking": [["1号"], ["2号"]],
            })],
            # 4) 合法提交：2号达标 > 1号未达标 → 首槽位 1号 落败，verdict=劣, win_basis=hard
            [_submit("ranking", {
                "reason": "2号完整给出了金额与报销流程，1号漏答报销流程。",
                "candidates": [
                    {"slot": "1号", "gate": "未达标", "unmet_expectations": ["t1.e_flow"],
                     "evidence": ["每人每次 30 元"], "claim_refs": [], "basis": [], "note": "缺报销流程"},
                    {"slot": "2号", "gate": "达标", "unmet_expectations": [],
                     "evidence": ["每人每次 30 元", "凭餐票报销"], "claim_refs": [], "basis": [], "note": "完整准确"},
                ],
                "ranking": [["2号"], ["1号"]],
            })],
        ],
    })
    out_a = AxisLoop(defs, enabled_a, MaterialTable(material_registry(), Case(trace_a, "s", {}, notes_a)),
                     ProbeSources(notes_a, {}), client_a, Settings(llm_calls=60, tool_calls=30, seconds=60)).run("场景 s", LoopContext(trace_id="ra", stage="axis_loop"))
    assert out_a.status == "complete", out_a.reason
    # split_candidates 走快路径 0 次 LLM 调用！
    assert not any("split_candidates" in st for st, _, _ in client_a.calls)
    assert [e.kind for e in out_a.events if e.task_id == "ranking" and e.kind in ("reject", "accept")] == ["reject", "reject", "reject", "accept"]
    rk_a = out_a.results["ranking"]
    assert rk_a["verdict"] == "劣"
    assert rk_a["win_basis"] == "hard"
    assert rk_a["scores"] == [
        {"slot": "1号", "gate": "未达标", "tier": 2, "rank_score": 0.0, "rubric_score": 0.5, "blocking_rubric_score": 0.5},
        {"slot": "2号", "gate": "达标", "tier": 1, "rank_score": 1.0, "rubric_score": 1.0, "blocking_rubric_score": 1.0},
    ]

    # --- Part 2: 路线 B 三模型 (K=3) 分房 per_candidate 运行 claims + criteria + 根级 ranking 汇聚 ---
    sources.save_source("crit-src", {
        "type": "case_criteria",
        "cases": {"rb-1": "必须说明周末加班不享受工作日餐补（必达）；建议附报销入口（加分）。"},
    })
    packed_3 = json.dumps({
        "1号": "工作日餐补 30 元，周末加班不享受工作日餐补，可在 OA 报销入口提交。",
        "2号": "工作日餐补 30 元，周末加班不享受工作日餐补。",
        "3号": "工作日与周末加班均可领 30 元餐补。",
    }, ensure_ascii=False)
    scen_entry = {
        "case_criteria": {"source": "crit-src"},
    }
    trace_b = _make_trace("rb-1", "餐补怎么领？", packed_3)
    enabled_b = ["expectations", "blocking", "split_candidates", "claims", "criteria", "ranking"]
    scopes_b = {"claims": "per_candidate", "criteria": "per_candidate"}
    notes_b = {k: "" for k in enabled_b}

    client_b = _StageRouterClient({
        "expectations[t1]": [[_submit("expectations", {
            "reason": "餐补说明",
            "expectations": [
                {"expectation_id": "e1", "source_refs": ["t1.user"], "about": "餐补",
                 "statement": "说明餐补标准", "condition": "总是", "ambiguity_group": "", "needs": []},
                {"expectation_id": "e2", "source_refs": ["t1.user"], "about": "报销方式",
                 "statement": "附带说明报销提交入口", "condition": "总是", "ambiguity_group": "", "needs": []},
            ],
        })]],
        "blocking": [[_submit("blocking", {
            "reason": "标准必达，入口加分",
            "items": [
                {"expectation_id": "t1.e1", "blocking": True, "reason": "核心问题"},
                {"expectation_id": "t1.e2", "blocking": False, "reason": "附加便利项"},
            ],
        })]],
        "per_candidate[1号]/main": [[_submit("claims", {
            "reason": "1号说法", "claims": [{"claim_id": "c1", "claim": "餐补 30 元",
                                            "spans": [{"turn": "t1", "text": "餐补 30 元"}], "context": [], "qualifies": ""}],
        })]],
        "per_candidate[1号]/criteria[case]": [[_submit("criteria", {
            "items": [
                {"criterion_id": "C1", "criterion_quote": "周末加班不享受工作日餐补", "statement": "说明周末除外",
                 "blocking": True, "verdict": "达到", "evidence": ["周末加班不享受工作日餐补"], "claim_refs": [], "basis": [], "reason": "已说明"},
                {"criterion_id": "C2", "criterion_quote": "建议附报销入口", "statement": "附报销入口",
                 "blocking": False, "verdict": "达到", "evidence": ["OA 报销入口"], "claim_refs": [], "basis": [], "reason": "已附"},
            ],
        })]],
        "per_candidate[2号]/main": [[_submit("claims", {
            "reason": "2号说法", "claims": [{"claim_id": "c1", "claim": "餐补 30 元",
                                            "spans": [{"turn": "t1", "text": "餐补 30 元"}], "context": [], "qualifies": ""}],
        })]],
        "per_candidate[2号]/criteria[case]": [[_submit("criteria", {
            "items": [
                {"criterion_id": "C1", "criterion_quote": "周末加班不享受工作日餐补", "statement": "说明周末除外",
                 "blocking": True, "verdict": "达到", "evidence": ["周末加班不享受工作日餐补"], "claim_refs": [], "basis": [], "reason": "已说明"},
                {"criterion_id": "C2", "criterion_quote": "建议附报销入口", "statement": "附报销入口",
                 "blocking": False, "verdict": "没达到", "evidence": [], "claim_refs": [], "basis": [], "reason": "未提入口"},
            ],
        })]],
        "per_candidate[3号]/main": [[_submit("claims", {
            "reason": "3号说法", "claims": [{"claim_id": "c1", "claim": "周末加班均可领 30 元餐补",
                                            "spans": [{"turn": "t1", "text": "周末加班均可领 30 元餐补"}], "context": [], "qualifies": ""}],
        })]],
        "per_candidate[3号]/criteria[case]": [[_submit("criteria", {
            "items": [
                {"criterion_id": "C1", "criterion_quote": "周末加班不享受工作日餐补", "statement": "说明周末除外",
                 "blocking": True, "verdict": "没达到", "evidence": ["周末加班均可领 30 元餐补"], "claim_refs": [], "basis": [], "reason": "答反"},
                {"criterion_id": "C2", "criterion_quote": "建议附报销入口", "statement": "附报销入口",
                 "blocking": False, "verdict": "没达到", "evidence": [], "claim_refs": [], "basis": [], "reason": "未提"},
            ],
        })]],
        "ranking": [
            # 第一次故意把分房 criteria=没达标 的 3号 标为 gate=达标 → 被 V7 拦截！
            [_submit("ranking", {
                "reason": "故意放行3号",
                "candidates": [
                    {"slot": "1号", "gate": "达标", "unmet_expectations": [], "evidence": ["OA 报销入口"], "claim_refs": [], "basis": [], "note": "全优"},
                    {"slot": "2号", "gate": "达标", "unmet_expectations": ["t1.e2"], "evidence": ["餐补 30 元"], "claim_refs": [], "basis": [], "note": "缺入口"},
                    {"slot": "3号", "gate": "达标", "unmet_expectations": ["t1.e2"], "evidence": ["均可领 30 元餐补"], "claim_refs": [], "basis": [], "note": "错"},
                ],
                "ranking": [["1号"], ["2号"], ["3号"]],
            })],
            # 第二次如实标 3号=未达标，且 1号 与 2号 同为达标但 1号 多满足加分项排第一（同水位软排序胜 win_basis=soft！）
            [_submit("ranking", {
                "reason": "1号与2号均守住周末除外红线，1号额外给出 OA 报销入口优于2号；3号违反周末除外标准垫底。",
                "candidates": [
                    {"slot": "1号", "gate": "达标", "unmet_expectations": [], "evidence": ["OA 报销入口"], "claim_refs": [], "basis": [], "note": "全优"},
                    {"slot": "2号", "gate": "达标", "unmet_expectations": ["t1.e2"], "evidence": ["餐补 30 元"], "claim_refs": [], "basis": [], "note": "缺入口"},
                    {"slot": "3号", "gate": "未达标", "unmet_expectations": ["t1.e1", "t1.e2"], "evidence": ["均可领 30 元餐补"], "claim_refs": [], "basis": [], "note": "周末答反"},
                ],
                "ranking": [["1号"], ["2号"], ["3号"]],
            })],
        ],
    })
    out_b = AxisLoop(
        defs, enabled_b, MaterialTable(material_registry(), Case(trace_b, "s", scen_entry, notes_b)),
        ProbeSources(notes_b, {}), client_b, Settings(llm_calls=60, tool_calls=30, seconds=60), axis_scopes=scopes_b,
    ).run("场景 s", LoopContext(trace_id="rb", stage="axis_loop"))

    assert out_b.status == "complete", out_b.reason
    # 1) 根级 expectations 与 blocking 全程只跑了 1 次，广播给 3 个房间
    assert sum(1 for st, _, _ in client_b.calls if "expectations" in st) == 1
    assert sum(1 for st, _, _ in client_b.calls if "blocking" in st) == 1
    # 2) 房间严格物理隔离：1号房间绝对看不到 3号 的错误回答文本「均可领 30 元餐补」
    room1_msgs = json.dumps([msgs for st, msgs, _ in client_b.calls if "per_candidate[1号]" in st], ensure_ascii=False)
    assert "均可领 30 元餐补" not in room1_msgs
    # 3) 根级 ranking 收到了全部 3 个房间的 criteria 收拢列表，并成功拦截第 1 次违规标达标
    assert [e.kind for e in out_b.events if e.task_id == "ranking" and e.kind in ("reject", "accept")] == ["reject", "accept"]
    rk_b = out_b.results["ranking"]
    assert rk_b["verdict"] == "优"
    assert rk_b["win_basis"] == "soft"  # 第1档(1号:达标) vs 第2档(2号:达标) 是同水位软排序区分！
    assert [s["rank_score"] for s in rk_b["scores"]] == [1.0, 0.5, 0.0]

    # 4) 验证 _loop_results 与 table_view 能把分房轴与对比轴正确渲染为可筛选摘要令牌
    from impl.projects.llm_probe_loop.eval_axes import _loop_results
    rep_b = {"results": _loop_results(out_b, enabled_b, defs.axes, scopes=scopes_b), "main_verdict": None}
    summary_b = {r["type_id"]: r for r in eval_axes_summary(rep_b, "llm_probe_loop")}
    assert set(summary_b["criteria"]["tokens"]) == {"criteria:达标×2", "criteria:没达标×1"}
    assert summary_b["ranking"]["tokens"] == ["ranking:优"]


def test_end_to_end_blind_pack_pipeline_and_unblind_cli(ks_store, tmp_path, monkeypatch):
    """完整闭环验证：3 个真实模型标签 → blind_ab pack 盲化乱序（含防泄漏检查）→
    execute_live + LlmProbeJudge + table_view 盲评（评测上下文 0 模型名）→ blind_ab unblind（JSON 与 SQLite 双入口）100% 精确还原。"""
    # 构造带模型名泄露的坏样本：默认必须被 pack 拦截
    with pytest.raises(ValueError, match="疑似包含模型标识"):
        blind_ab.pack_blind_outputs({
            "deepseek_v3": {"c1": "我是 deepseek_v3 助手，餐补 30 元。"},
            "qwen_max": {"c1": "餐补 30 元。"},
        })

    # 3 个模型在 4 道题上的真实表现预设：
    # case-1 (硬底线胜负): deepseek_v3 达标 > qwen_max 未达标 = glm_plus 未达标
    # case-2 (同水位软排序): deepseek_v3 达标(全满足) > qwen_max 达标(少附带项) > glm_plus 未达标
    # case-3 (并列持平): 三家全部完整达标平局
    # case-4 (证据缺失存疑): 缺少核实依据，全部标存疑 → 判不了（不计入净胜分母）
    raw_model_files = {
        "deepseek_v3": {
            "case-1": "重疾等待期 90 天，意外出险无等待期。",
            "case-2": "加班餐补 30 元，次月 5 日前在 OA 提交报销。",
            "case-3": "客服热线为 95500。",
            "case-4": "内控特批费率为 0.85%。",
        },
        "qwen_max": {
            "case-1": "重疾等待期 180 天。",
            "case-2": "加班餐补 30 元。",
            "case-3": "客服热线为 95500。",
            "case-4": "内控特批费率为 0.92%。",
        },
        "glm_plus": {
            "case-1": "所有险种均无等待期。",
            "case-2": "本公司无加班餐补。",
            "case-3": "客服热线为 95500。",
            "case-4": "内控特批费率为 0.75%。",
        },
    }
    run_args = []
    for m_name, payload in raw_model_files.items():
        fp = tmp_path / f"{m_name}.json"
        fp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        run_args.append(f"--run={m_name}={fp}")

    key_path = tmp_path / "secret" / "blind_key.json"
    src_path = tmp_path / "blind_outputs.json"
    rc = blind_ab.main([
        "pack", *run_args,
        "--register-source", "ab-three-models",
        "--out-source", str(src_path),
        "--key-out", str(key_path),
    ])
    assert rc == 0
    blind_key = json.loads(key_path.read_text(encoding="utf-8"))
    packed_source_text = src_path.read_text(encoding="utf-8")
    for m_name in raw_model_files:
        assert m_name not in packed_source_text

    scen_id = "blind-compare-scen"
    cap_map = {
        scen_id: {
            "capability": "保险与行政问答对比",
            "case_outputs": {"source": "ab-three-models"},
            "axes": [
                {"type": "expectations", "enabled": True, "description": ""},
                {"type": "blocking", "enabled": True, "description": ""},
                {"type": "split_candidates", "enabled": True, "description": ""},
                {"type": "ranking", "enabled": True, "description": ""},
            ],
        },
    }
    monkeypatch.setattr("impl.core.capability_store.load_capability_map", lambda *_: cap_map)
    monkeypatch.setattr("impl.projects.llm_probe_loop.capability.load_capability_map", lambda *_: cap_map)
    monkeypatch.setattr("impl.projects.llm_probe_loop.eval_axes.load_capability_map", lambda *_: cap_map)
    monkeypatch.setattr("impl.projects.llm_probe_loop.eval_axes.validate.load_capability_map", lambda *_: cap_map)

    spec = load_project("llm_probe_loop")
    live = load_adapter(spec).live()
    judge = LlmProbeJudge(spec)

    questions = {
        "case-1": "重疾险等待期多久？",
        "case-2": "加班餐补多少钱？怎么报？",
        "case-3": "客服热线是多少？",
        "case-4": "内控特批费率是多少？",
    }

    # 模拟盲评模型：它只看每个槽位的文本内容打分排序，完全不知道槽位背后是谁！
    all_seen_prompts: list[str] = []

    def make_blind_judge_client(cid: str, slot_texts: dict[str, str]):
        def rank_from_text():
            cands = []
            if cid == "case-1":
                t1, t2 = [], []
                for slot, txt in slot_texts.items():
                    if "90 天" in txt:
                        cands.append({"slot": slot, "gate": "达标", "unmet_expectations": [], "evidence": ["90 天"], "claim_refs": [], "basis": [], "note": "准确"})
                        t1.append(slot)
                    else:
                        cands.append({"slot": slot, "gate": "未达标", "unmet_expectations": ["t1.e1"], "evidence": [txt[:6]], "claim_refs": [], "basis": [], "note": "错误"})
                        t2.append(slot)
                return {"reason": "仅答对 90 天者达标", "candidates": cands, "ranking": [t1, t2]}
            if cid == "case-2":
                t1, t2, t3 = [], [], []
                for slot, txt in slot_texts.items():
                    if "OA" in txt:
                        cands.append({"slot": slot, "gate": "达标", "unmet_expectations": [], "evidence": ["30 元", "OA"], "claim_refs": [], "basis": [], "note": "全齐"})
                        t1.append(slot)
                    elif "30 元" in txt:
                        cands.append({"slot": slot, "gate": "达标", "unmet_expectations": ["t1.e2"], "evidence": ["30 元"], "claim_refs": [], "basis": [], "note": "缺报销方式"})
                        t2.append(slot)
                    else:
                        cands.append({"slot": slot, "gate": "未达标", "unmet_expectations": ["t1.e1", "t1.e2"], "evidence": ["无加班餐补"], "claim_refs": [], "basis": [], "note": "答错"})
                        t3.append(slot)
                return {"reason": "答出 OA 报销者同水位更优", "candidates": cands, "ranking": [t1, t2, t3]}
            if cid == "case-3":
                t1 = list(slot_texts)
                for slot in t1:
                    cands.append({"slot": slot, "gate": "达标", "unmet_expectations": [], "evidence": ["95500"], "claim_refs": [], "basis": [], "note": "一致正确"})
                return {"reason": "三份候选均准确给出 95500", "candidates": cands, "ranking": [t1]}
            t1 = list(slot_texts)
            for slot, txt in slot_texts.items():
                cands.append({"slot": slot, "gate": "存疑", "unmet_expectations": [], "evidence": [txt[-5:]], "claim_refs": [], "basis": [], "note": "缺内控库无法核实"})
            return {"reason": "缺少内控特批费率知识源，无法判定哪份正确", "candidates": cands, "ranking": [t1]}

        exp_payload = {
            "reason": "提取期望",
            "expectations": [
                {"expectation_id": "e1", "source_refs": ["t1.user"], "about": "主问题",
                 "statement": "准确回答核心数值或规则", "condition": "总是", "ambiguity_group": "", "needs": []},
                {"expectation_id": "e2", "source_refs": ["t1.user"], "about": "补充说明",
                 "statement": "给出配套办理方式", "condition": "总是", "ambiguity_group": "", "needs": []},
            ],
        }
        blk_payload = {
            "reason": "投影必达",
            "items": [
                {"expectation_id": "t1.e1", "blocking": True, "reason": "核心问题"},
                {"expectation_id": "t1.e2", "blocking": False, "reason": "补充项"},
            ],
        }
        client = _StageRouterClient({
            "expectations[t1]": [[_submit("expectations", exp_payload)]],
            "blocking": [[_submit("blocking", blk_payload)]],
            "ranking": [[_submit("ranking", rank_from_text())]],
        })
        return client

    batch_events = []
    sqlite_path = tmp_path / "latest_runs.sqlite3"
    conn = sqlite3.connect(sqlite_path)
    conn.execute("""
        CREATE TABLE current_cases (
            project TEXT NOT NULL, position INTEGER NOT NULL, case_json TEXT NOT NULL,
            source TEXT NOT NULL, request_key TEXT, status TEXT NOT NULL DEFAULT 'completed',
            error TEXT, run_json TEXT, PRIMARY KEY (project, position)
        )
    """)

    for pos, (cid, q_text) in enumerate(questions.items()):
        live_req = {"capability_ref": scen_id, "body": {"messages": [{"role": "user", "content": q_text}]}}
        trace = trace_from_live(live, {"id": cid, "input": live_req})
        assert trace.status == "ok" and trace.execution_mode == "provided"
        assert main_axis_enabled(spec, trace) is True

        slot_texts = json.loads(trace.extracted_output["output_text"])
        client = make_blind_judge_client(cid, slot_texts)
        monkeypatch.setattr("impl.projects.llm_probe_loop.eval_axes.axis_llm", lambda *a, _c=client, **kw: _c)

        jr = judge.judge_trace(trace)
        report = run_for_trace(spec, trace)
        assert report is not None
        table_rows = eval_axes_summary(report, "llm_probe_loop")
        rk_row = next(r for r in table_rows if r["type_id"] == "ranking")
        assert len(rk_row["items"]) == 3

        if cid == "case-4":
            assert jr.overall_fulfillment["status"] == "not_evaluable"
            assert rk_row["verdict"] == "判不了"
            # 证据缺失导致的「判不了」不是执行故障，不得打 evaluation_execution_failed 标记
            assert "evaluation_execution_failed" not in (jr.evidence or [])
        else:
            assert jr.overall_fulfillment["status"] == "fulfilled"
            assert rk_row["verdict"] in ("优", "劣", "平等")

        for _, msgs, _ in client.calls:
            all_seen_prompts.append(json.dumps(msgs, ensure_ascii=False))

        run_record = {"case_id": cid, "trace": {"case_id": cid}, "eval_axes": report}
        batch_events.append({"case_id": cid, "run": run_record})
        conn.execute(
            "INSERT INTO current_cases(project, position, case_json, source, status, run_json) VALUES (?, ?, ?, 'pool', 'completed', ?)",
            ("llm_probe_loop", pos, json.dumps({"case_id": cid}), json.dumps(run_record, ensure_ascii=False)),
        )
    conn.commit()
    conn.close()

    # 盲测铁律验证：评测期间所有模型收到的全部上下文里，0 次出现任何真实模型名或用例名！
    joined_prompts = "\n".join(all_seen_prompts)
    for m_name in raw_model_files:
        assert m_name not in joined_prompts
    for cid in questions:
        assert cid not in joined_prompts

    # 导出批次 JSON 与 SQLite 两种入口复原的结果完全一致，且与预设真值 100% 吻合
    batch_file = tmp_path / "batch-status.json"
    batch_file.write_text(json.dumps({"events": batch_events}, ensure_ascii=False), encoding="utf-8")
    out_json = tmp_path / "unblind_report.json"
    assert blind_ab.main(["unblind", "--runs", str(batch_file), "--key", str(key_path), "--out", str(out_json)]) == 0
    rep_json = json.loads(out_json.read_text(encoding="utf-8"))

    out_sql = tmp_path / "unblind_sqlite.json"
    assert blind_ab.main(["unblind", "--runs", str(sqlite_path), "--key", str(key_path), "--out", str(out_sql)]) == 0
    rep_sql = json.loads(out_sql.read_text(encoding="utf-8"))
    assert rep_json == rep_sql

    lb = {r["model"]: r for r in rep_json["leaderboard"]}
    # 名次顺序：deepseek_v3 > qwen_max > glm_plus
    assert [r["model"] for r in rep_json["leaderboard"]] == ["deepseek_v3", "qwen_max", "glm_plus"]

    # 达标率（4 题中：deepseek 3 题达标=0.75，qwen 2 题达标=0.50，glm 1 题达标=0.25）
    assert lb["deepseek_v3"]["pass_rate"] == 0.75
    assert lb["qwen_max"]["pass_rate"] == 0.50
    assert lb["glm_plus"]["pass_rate"] == 0.25

    # 软排序均分 rank_score（剔除 case-4 存疑后共 3 道可判题）：
    # deepseek: case-1(1.0) + case-2(1.0) + case-3(0.5) = 2.5 / 3 = 0.8333
    # qwen:     case-1(0.25) + case-2(0.5) + case-3(0.5) = 1.25 / 3 = 0.4167
    # glm:      case-1(0.25) + case-2(0.0) + case-3(0.5) = 0.75 / 3 = 0.2500
    assert lb["deepseek_v3"]["mean_rank_score"] == 0.8333
    assert lb["qwen_max"]["mean_rank_score"] == 0.4167
    assert lb["glm_plus"]["mean_rank_score"] == 0.25
    assert lb["deepseek_v3"]["elo"] > lb["qwen_max"]["elo"] > lb["glm_plus"]["elo"]

    # 两两对决硬/软胜负拆分验证（deepseek_v3 vs qwen_max：1 次硬胜、1 次软胜、1 次平局、1 次存疑）
    ds_vs_qw = rep_json["pairwise"]["deepseek_v3 vs qwen_max"]
    assert ds_vs_qw["a_wins"] == 2
    assert ds_vs_qw["a_hard_wins"] == 1
    assert ds_vs_qw["a_soft_wins"] == 1
    assert ds_vs_qw["ties"] == 1
    assert ds_vs_qw["b_wins"] == 0
    assert ds_vs_qw["undecidable"] == 1
