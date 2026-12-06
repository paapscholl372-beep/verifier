"""jev_choice 轴、loop 级 thinking 开关与 standalone 独立轴主判的端到端单元测试。"""
from __future__ import annotations

from collections import deque
from dataclasses import replace
import itertools
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from impl.core import capability_store, context_store, instances
from impl.core.axis_loop.definitions import Code, parse, parse_axis, parse_loop
from impl.core.axis_loop.validate import check_definitions
from impl.core.config import get_llm_config
from impl.core.llm_client import LlmClient
from impl.core.table_view import eval_axes_summary
from impl.core.tool_loop import Step
from impl.projects.llm_probe_loop.eval_axes import build_report, main_axis_enabled, run_for_trace
from impl.projects.llm_probe_loop.eval_axes.llm import AxisLlm
from impl.projects.llm_probe_loop.eval_axes.materials import registry as material_registry
from impl.projects.llm_probe_loop.eval_axes.validate import validate_scenario_entry
from impl.projects.llm_probe_loop.judge import LlmProbeJudge
from tests.support.fake_openai import FakeOpenAI

PROJECT = "llm_probe_loop"

BASE_TEMPLATE = {
    "model": "jev-latest",
    "state": {},
    "questions": {
        "classification": {
            "type": "choice",
            "instructions": ["依据用户问题与实际交付选择一个标签。"],
            "criteria": {
                "T:回答正确": "核心目标满足，重要事实有依据。",
                "F1:知识缺失": "未能完成核心目标，且可定位具体知识缺口。",
                "F2:回答错误": "关键事实、数值或逻辑错误。",
                "U:不确定": "当前材料不足以判断。",
            },
        }
    },
}


@pytest.fixture
def isolated_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv(instances.INSTANCE_ENV, raising=False)
    monkeypatch.setattr(instances, "ROOT", tmp_path)
    monkeypatch.setattr(capability_store, "ROOT", tmp_path / "impl")
    proj_data = tmp_path / "impl/data" / PROJECT
    (proj_data / "jev_templates/badcase").mkdir(parents=True)
    (proj_data / "jev_templates/badcase/base.json").write_text(
        json.dumps(BASE_TEMPLATE, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return proj_data


def _submit(task: str, payload: dict, seq=itertools.count()) -> dict:
    return {
        "id": f"call_{next(seq)}",
        "type": "function",
        "function": {"name": "submit", "arguments": json.dumps({"task_id": task, "payload": payload}, ensure_ascii=False)},
    }


def _make_trace(scenario_id: str, user_text: str, output_text: str, case_id: str = "c1"):
    return SimpleNamespace(
        case_id=case_id,
        project_id=PROJECT,
        trace_id=f"tr-{case_id}",
        status="ok",
        error="",
        turn_records=None,
        project_fields={},
        fallbacks=[],
        normalized_request={"capability_ref": scenario_id, "body": {"messages": [{"role": "user", "content": user_text}]}},
        input={"capability_ref": scenario_id},
        extracted_output={"output_text": output_text},
    )


class _ScriptStepClient:
    def __init__(self, replies: list):
        self.replies = deque(replies)
        self.calls: list[dict] = []

    def complete_step(self, messages, functions, *, trace_id, stage, thinking=None):
        self.calls.append({
            "trace_id": trace_id,
            "stage": stage,
            "thinking": thinking,
            "tools": [f.name for f in (functions or [])],
            "messages": json.loads(json.dumps(list(messages), ensure_ascii=False)),
        })
        reply = self.replies.popleft()
        if isinstance(reply, str):
            return Step({"role": "assistant", "content": reply})
        return Step({"role": "assistant", "content": "", "tool_calls": reply})

    def usage(self) -> dict:
        return {"llm_calls": len(self.calls), "llm_model": "script-model", "llm_endpoint": "local"}


def test_core_thinking_and_standalone_parsing_and_validation():
    loop_off = parse_loop({"id": "fast", "start": "ready", "thinking": False}, code=Code())
    loop_on = parse_loop({"id": "deep", "start": "ready", "thinking": True}, code=Code())
    loop_default = parse_loop({"id": "norm", "start": "case"}, code=Code())
    assert loop_off.thinking is False and loop_on.thinking is True and loop_default.thinking is None

    with pytest.raises(ValueError, match="thinking"):
        parse_loop({"id": "bad", "start": "ready", "thinking": "off"}, code=Code())
    with pytest.raises(ValueError, match="standalone"):
        parse_axis({
            "id": "a",
            "loop": "norm",
            "standalone": "yes",
            "output": {"type": "object", "properties": {"verdict": {"type": "string"}, "reason": {"type": "string"}}},
        }, code=Code())

    defs = parse({
        "loops": {"main": {"title": "m", "start": "case"}},
        "axes": {
            "bad_analysis": {
                "title": "bad",
                "role": "analysis",
                "standalone": True,
                "materials": [],
                "output": {"type": "object", "properties": {"verdict": {"type": "string"}, "reason": {"type": "string"}}},
            }
        },
    })
    errors = check_definitions(defs, material_registry())
    assert any("standalone=true 只能用于评测轴" in e for e in errors)


def test_jev_choice_four_combinations_and_template_validation(isolated_data: Path):
    base_axes = [{"type": k, "enabled": True, "description": ""}
                 for k in ("expectations", "blocking", "claims", "fulfillment", "main_verdict")]

    # 1. 不配 jev_choice + 不开轴 → 正常通过，无 warning
    s1 = validate_scenario_entry({"axes": base_axes}, owner="s1")
    assert s1.warnings == ()

    # 2. 开 jev_choice 轴 + 不配顶层 jev_choice → 报错拦截
    with pytest.raises(ValueError, match="需要配置场景顶层 jev_choice"):
        validate_scenario_entry({"axes": [{"type": "jev_choice", "enabled": True, "description": ""}]}, owner="s2")

    # 3. 配顶层 jev_choice + 不开轴 → 通过但给提醒
    entry_warn = capability_store.validate_entry("s3", {
        "capability": "测试",
        "axes": base_axes,
        "jev_choice": {"template": "badcase/base.json", "reason": False},
    })
    s3 = validate_scenario_entry(entry_warn, owner="s3")
    assert any("jev_choice" in w for w in s3.warnings)

    # 4. 配顶层 jev_choice + 开轴 → 正常通过，无 warning
    entry_ok = capability_store.validate_entry("s4", {
        "capability": "测试",
        "axes": [{"type": "jev_choice", "enabled": True, "description": ""}],
        "jev_choice": {
            "template": "badcase/base.json",
            "reason": {"T:回答正确": False, "F1:知识缺失": "说明缺少哪条知识"},
        },
    })
    s4 = validate_scenario_entry(entry_ok, owner="s4")
    assert s4.enabled == ["jev_choice"] and s4.warnings == ()

    # 路径越界、未知选项键、非 choice 题型均报错
    for bad_cfg in (
        {"template": "../outside.json"},
        {"template": "/etc/passwd"},
        {"template": "badcase/base.json", "extra": 1},
        {"template": "badcase/base.json", "reason": ""},
    ):
        with pytest.raises(ValueError):
            capability_store.validate_entry("bad", {"capability": "x", "jev_choice": bad_cfg})

    with pytest.raises(ValueError, match="不存在的选项"):
        validate_scenario_entry({
            "axes": [{"type": "jev_choice", "enabled": True, "description": ""}],
            "jev_choice": {"template": "badcase/base.json", "reason": {"F99:不存在": "说明"}},
        }, owner="bad_opt")

    noul_path = isolated_data / "jev_templates/badcase/noul.json"
    noul_path.write_text(json.dumps({
        "model": "jev-latest", "state": {},
        "questions": {"q": {"type": "noul", "criteria": {"true": "是", "false": "否"}}},
    }, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="type='choice'"):
        validate_scenario_entry({
            "axes": [{"type": "jev_choice", "enabled": True, "description": ""}],
            "jev_choice": {"template": "badcase/noul.json"},
        }, owner="bad_type")


def test_jev_choice_reason_checks_and_standalone_judge_flow(isolated_data: Path, monkeypatch: pytest.MonkeyPatch):
    scenarios = {
        "askbob-cls": capability_store.validate_entry("askbob-cls", {
            "capability": "AskBob 问答标注",
            "axes": [{"type": "jev_choice", "enabled": True, "description": ""}],
            "jev_choice": {
                "template": "badcase/base.json",
                "reason": {
                    "T:回答正确": False,
                    "U:不确定": False,
                    "F1:知识缺失": "写明用户问什么、回答具体缺少哪条知识",
                    "F2:回答错误": "指出具体哪项内容有误",
                },
            },
        }),
        "only-claims": {
            "capability": "未启用主轴或独立轴",
            "axes": [{"type": "claims", "enabled": True, "description": ""}],
        },
    }
    (isolated_data / "capability_map.json").write_text(json.dumps(scenarios, ensure_ascii=False), encoding="utf-8")

    spec = SimpleNamespace(project_id=PROJECT)
    judge = LlmProbeJudge(spec)

    # 非 standalone 分析轴单独开启时仍严格阻断，不误放行
    bad_trace = _make_trace("only-claims", "你好", "你好", case_id="c-bad")
    assert main_axis_enabled(spec, bad_trace) is False
    blocked = judge.judge_execution().run(judge, bad_trace, "你好")
    assert blocked.overall_fulfillment["status"] == "not_evaluable"
    assert "evaluation_execution_failed" in blocked.evidence

    # Case 1：依次拦截「枚举外标签」→「需要理由却给空串」→「合法提交通过」
    script_f1 = _ScriptStepClient([
        [_submit("jev_choice", {"verdict": "F9:编造标签", "reason": "错"})],
        [_submit("jev_choice", {"verdict": "F1:知识缺失", "reason": "   "})],
        [_submit("jev_choice", {"verdict": "F1:知识缺失", "reason": "用户问计划甲定点医院名单，回答仅称未收录。"})],
    ])
    monkeypatch.setattr("impl.projects.llm_probe_loop.eval_axes.axis_llm", lambda *a, **kw: script_f1)
    tr_f1 = _make_trace("askbob-cls", "计划甲有哪些定点医院？", "抱歉，当前资料未收录定点医院名单。", case_id="c-f1")
    assert main_axis_enabled(spec, tr_f1) is True
    jr_f1 = judge.judge_execution().run(judge, tr_f1, "计划甲有哪些定点医院？")
    assert "evaluation_execution_failed" not in (jr_f1.evidence or [])
    assert jr_f1.overall_fulfillment["status"] == "fulfilled"
    assert "[JEV 分类判定: F1:知识缺失] 用户问计划甲定点医院名单，回答仅称未收录。" in jr_f1.reasoning_summary
    # 只跑了 jev loop（thinking=False），没有起 main loop
    assert len(script_f1.calls) == 3
    assert all(c["thinking"] is False and "jev" in c["stage"] for c in script_f1.calls)

    rep_f1 = run_for_trace(spec, tr_f1)
    assert len(script_f1.calls) == 3  # 判后 pass 直接取回，不重跑
    rows_f1 = eval_axes_summary(rep_f1, PROJECT)
    assert len(rows_f1) == 1
    assert rows_f1[0]["verdict"] == "F1:知识缺失"
    assert rows_f1[0]["text"] == "用户问计划甲定点医院名单，回答仅称未收录。"
    assert rows_f1[0]["tokens"] == ["jev_choice:F1:知识缺失"]

    # Case 2：命中 reason=False 的标签（T:回答正确）时，多写理由被打回，交 "" 通过且表格说明列保持空串
    script_t = _ScriptStepClient([
        [_submit("jev_choice", {"verdict": "T:回答正确", "reason": "回答很准确"})],
        [_submit("jev_choice", {"verdict": "T:回答正确", "reason": ""})],
    ])
    monkeypatch.setattr("impl.projects.llm_probe_loop.eval_axes.axis_llm", lambda *a, **kw: script_t)
    tr_t = _make_trace("askbob-cls", "1+1等于几？", "等于 2。", case_id="c-t")
    jr_t = judge.judge_execution().run(judge, tr_t, "1+1等于几？")
    assert jr_t.reasoning_summary == "[JEV 分类判定: T:回答正确]"
    rep_t = run_for_trace(spec, tr_t)
    rows_t = eval_axes_summary(rep_t, PROJECT)
    assert rows_t[0]["verdict"] == "T:回答正确"
    assert rows_t[0]["text"] == ""
    assert rows_t[0]["tokens"] == ["jev_choice:T:回答正确"]


@pytest.mark.parametrize(
    ("thinking_mode", "expected_extra"),
    [
        ("reasoning_effort", {}),
        ("enable_thinking", {"enable_thinking": False}),
        ("thinking_type", {"thinking": {"type": "disabled"}}),
        ("none", {}),
    ],
)
def test_loop_thinking_false_translates_by_endpoint_thinking_mode_on_real_http(
    isolated_data: Path,
    monkeypatch: pytest.MonkeyPatch,
    thinking_mode: str,
    expected_extra: dict,
):
    saved_records = []
    monkeypatch.setattr(context_store, "save_context", lambda record: saved_records.append(record) or "")
    monkeypatch.setattr(LlmClient, "_endpoint_probe", staticmethod(lambda _endpoint: True))
    scenarios = {
        "askbob-fast": capability_store.validate_entry("askbob-fast", {
            "capability": "测速场景",
            "axes": [{"type": "jev_choice", "enabled": True, "description": ""}],
            "jev_choice": {"template": "badcase/base.json", "reason": False},
        })
    }
    (isolated_data / "capability_map.json").write_text(json.dumps(scenarios, ensure_ascii=False), encoding="utf-8")

    with FakeOpenAI({"你是评测员": [[("submit", {"task_id": "jev_choice", "payload": {"verdict": "T:回答正确", "reason": ""}})]]}) as fake:
        cfg = replace(
            get_llm_config(),
            provider="deepseek",
            api_key="k",
            base_url=fake.base_url,
            model="generic-relay-model",
            reasoning_effort="high",
            thinking_mode=thinking_mode,
            fallbacks=(),
            stream=False,
            role_policies={},
        )
        real_client = LlmClient(config=cfg)
        real_client._project_id = PROJECT
        real_client._caller = "judge"
        wrapped = AxisLlm(real_client, policy="any")
        monkeypatch.setattr("impl.projects.llm_probe_loop.eval_axes.axis_llm", lambda *a, **kw: wrapped)

        tr = _make_trace("askbob-fast", "年假几天？", "满一年享 5 天带薪年假。", case_id=f"c-http-{thinking_mode}")
        report = build_report(SimpleNamespace(project_id=PROJECT), tr)

        assert report["loop"]["status"] == "complete"
        assert report["loop"]["llm_calls"] == 1
        assert len(fake.requests) == 1
        req_body = fake.requests[0]
        assert "reasoning_effort" not in req_body
        for key, val in expected_extra.items():
            assert req_body.get(key) == val
        if "enable_thinking" not in expected_extra:
            assert "enable_thinking" not in req_body
        if "thinking" not in expected_extra:
            assert "thinking" not in req_body
        assert len(saved_records) == 1
        assert saved_records[0].response["runtime"]["thinking"] is False


def test_thinking_mode_env_resolution_and_validation(tmp_path: Path):
    from impl.core.config import resolve_runtime_config
    from impl.core.config_schema import ConfigError

    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "\n".join([
            "DEEPSEEK_API_KEY=k-main",
            "LLM_THINKING_MODE=enable_thinking",
            "LLM_FALLBACK_1_BASE_URL=https://fb1.example/v1",
            "LLM_FALLBACK_1_MODEL=fb1-m",
            "LLM_FALLBACK_1_API_KEY=k-fb1",
            "LLM_FALLBACK_1_THINKING_MODE=thinking_type",
        ]) + "\n",
        encoding="utf-8",
    )
    resolved = resolve_runtime_config(dotenv_path=dotenv, environ={})
    assert resolved.llm.thinking_mode == "enable_thinking"
    assert resolved.llm.fallbacks[0].thinking_mode == "thinking_type"

    client = LlmClient(config=resolved.llm)
    assert [ep.thinking_mode for ep in client.llm_router.endpoints] == ["enable_thinking", "thinking_type"]

    bad_env = tmp_path / ".env.bad"
    bad_env.write_text("DEEPSEEK_API_KEY=k\nLLM_THINKING_MODE=unknown_mode\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="llm.thinking_mode"):
        resolve_runtime_config(dotenv_path=bad_env, environ={})
