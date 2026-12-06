"""单元测试：scripts/badcase_labeler/run.py 两层标注外层工作流。"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import httpx
from openpyxl import load_workbook
import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
LABELER_DIR = REPO_ROOT / "scripts" / "badcase_labeler"


def _load_run_module():
    spec = importlib.util.spec_from_file_location("badcase_labeler_run", LABELER_DIR / "run.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


run_mod = _load_run_module()


def _sample_config() -> dict[str, Any]:
    return json.loads((LABELER_DIR / "workflow.json").read_text(encoding="utf-8"))


def _make_batch_run(case_id: str, *, status: str = "succeeded", verdict: str = "", text: str = "", seconds: float = 2.1, error: str = "") -> dict[str, Any]:
    return {
        "case_id": case_id,
        "status": status,
        "table_row": {
            "eval_axes_summary": [
                {
                    "type_id": "jev_choice",
                    "status": status,
                    "verdict": verdict,
                    "text": text,
                    "error": error,
                }
            ]
        },
        "eval_axes": {
            "loop": {
                "seconds": seconds,
                "llm_calls": 1,
                "usage": {"llm_model": "deepseek-v4.1-flash-1017"},
            }
        },
    }


def test_load_input_records_json_and_jsonl_and_validation(tmp_path: Path) -> None:
    arr_file = tmp_path / "in.json"
    arr_file.write_text(json.dumps([
        {"case_id": "c1", "q": "问题1", "a": "回答1"},
        {"case_id": "c2", "q": "问题2", "a": "回答2"},
    ], ensure_ascii=False), encoding="utf-8")
    recs = run_mod.load_input_records(arr_file, {"id": "case_id", "query": "q", "answer": "a"})
    assert recs == [
        {"id": "c1", "query": "问题1", "answer": "回答1"},
        {"id": "c2", "query": "问题2", "answer": "回答2"},
    ]

    jsonl_file = tmp_path / "in.jsonl"
    jsonl_file.write_text(
        json.dumps({"id": "j1", "query": "Q1", "answer": "A1"}) + "\n"
        + json.dumps({"id": "j2", "query": "Q2", "answer": "A2"}) + "\n",
        encoding="utf-8",
    )
    assert len(run_mod.load_input_records(jsonl_file, {})) == 2

    dup_file = tmp_path / "dup.json"
    dup_file.write_text(json.dumps([
        {"id": "c1", "query": "Q1", "answer": "A1"},
        {"id": "c1", "query": "Q2", "answer": "A2"},
    ]), encoding="utf-8")
    with pytest.raises(ValueError, match="重复"):
        run_mod.load_input_records(dup_file, {})

    missing_file = tmp_path / "missing.json"
    missing_file.write_text(json.dumps([{"id": "c1", "query": "Q1", "answer": ""}]), encoding="utf-8")
    with pytest.raises(ValueError, match="缺少非空 answer"):
        run_mod.load_input_records(missing_file, {})


def test_sync_templates_and_scenarios_syncs_files_and_api_payloads(tmp_path: Path) -> None:
    config = _sample_config()
    calls: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200, json={"ok": True})

    dst_dir = tmp_path / "jev_templates" / "badcase_labeler"
    with httpx.Client(base_url="http://127.0.0.1:8049", transport=httpx.MockTransport(handler)) as client:
        run_mod.sync_templates_and_scenarios(
            client,
            config,
            templates_src_dir=LABELER_DIR / "templates",
            templates_dst_dir=dst_dir,
            records=[{"id": "c1", "query": "Q1", "answer": "A1"}],
        )

    assert (dst_dir / "base.json").is_file()
    assert (dst_dir / "knowledge-domain.json").is_file()
    assert [path for path, _ in calls] == [
        "/api/knowledge_source/save",
        "/api/capability/save",
        "/api/capability/save",
    ]
    assert calls[0][1]["name"] == "askbob-badcase-input"
    assert calls[0][1]["entry"]["cases"] == {"c1": "A1"}
    assert calls[1][1]["name"] == "askbob-badcase-l1"
    assert calls[1][1]["entry"]["jev_choice"]["template"] == "badcase_labeler/base.json"
    assert calls[2][1]["name"] == "askbob-badcase-l2-knowledge"
    assert calls[2][1]["entry"]["jev_choice"] == {
        "template": "badcase_labeler/knowledge-domain.json",
        "reason": False,
    }


def test_execute_workflow_routes_only_f1_to_layer2_and_exports_outputs(tmp_path: Path) -> None:
    config = _sample_config()
    records = [
        {"id": "c-ok", "query": "平安御享分红交几年？", "answer": "可选择3年、5年、10年交。"},
        {"id": "c-f1", "query": "北京协和医院是不是平安定点医院？", "answer": "暂无法为您查询指定医院是否在定点医院名单内。"},
        {"id": "c-fail", "query": "测试失败样例", "answer": "测试回答"},
    ]
    batch_starts: list[dict[str, Any]] = []
    jobs: dict[str, list[dict[str, Any]]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path in ("/api/knowledge_source/save", "/api/capability/save"):
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/api/batch_start":
            batch_starts.append(body)
            job_id = f"job-{len(batch_starts)}"
            scenario = body["cases"][0]["scenario"]
            if scenario == "askbob-badcase-l1":
                jobs[job_id] = [
                    _make_batch_run("c-ok", verdict="T:回答正确", text="", seconds=1.8),
                    _make_batch_run("c-f1", verdict="F1:知识缺失", text="用户查询北京协和医院是否为平安定点医院，模型缺少定点医院查询知识。", seconds=2.3),
                    _make_batch_run("c-fail", status="failed", verdict="", text="upstream timeout", error="upstream timeout", seconds=5.0),
                ]
            elif scenario == "askbob-badcase-l2-knowledge":
                jobs[job_id] = [
                    _make_batch_run("c-f1", verdict="定点医院", text="", seconds=1.9),
                ]
            return httpx.Response(200, json={"job_id": job_id})
        if request.url.path == "/api/batch_status":
            return httpx.Response(200, json={"status": "completed", "result": {"runs": jobs[body["job_id"]]}})
        raise AssertionError(f"unexpected path: {request.url.path}")

    out_dir = tmp_path / "out"
    dst_dir = tmp_path / "jev_templates" / "badcase_labeler"
    with httpx.Client(base_url="http://127.0.0.1:8049", transport=httpx.MockTransport(handler)) as client:
        outcome = run_mod.execute_workflow(
            config,
            records,
            client=client,
            templates_src_dir=LABELER_DIR / "templates",
            templates_dst_dir=dst_dir,
            output_dir=out_dir,
            poll_interval=0.0,
        )

    assert len(batch_starts) == 2
    assert [c["id"] for c in batch_starts[0]["cases"]] == ["c-ok", "c-f1", "c-fail"]
    assert [c["id"] for c in batch_starts[1]["cases"]] == ["c-f1"]
    l2_user_msg = batch_starts[1]["cases"][0]["live_request"]["body"]["messages"][0]["content"]
    assert "北京协和医院是不是平安定点医院？" in l2_user_msg
    assert "【第一层标注参考·结果解释1】" in l2_user_msg
    assert "缺少定点医院查询知识" in l2_user_msg

    rows = {r["id"]: r for r in outcome["rows"]}
    assert rows["c-ok"]["标注结果"] == "T:回答正确"
    assert rows["c-ok"]["结果解释1"] == ""
    assert rows["c-ok"]["结果解释2"] == ""
    assert rows["c-f1"]["标注结果"] == "F1:知识缺失"
    assert rows["c-f1"]["结果解释2"] == "定点医院"
    assert rows["c-fail"]["标注结果"] == ""
    assert rows["c-fail"]["结果解释2"] == ""
    assert rows["c-fail"]["layer1"]["status"] == "failed"

    summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["total"] == 3
    assert summary["layer2_counts"]["knowledge_domain"]["triggered"] == 1
    assert summary["layer2_counts"]["knowledge_domain"]["verdict_counts"] == {"定点医院": 1}

    wb = load_workbook(out_dir / "results.xlsx")
    ws = wb.active
    assert [cell.value for cell in ws[1]] == [
        "ID", "用户问题", "模型回答", "标注结果", "结果解释1", "结果解释2",
        "一层状态", "二层状态", "一层耗时(s)", "二层耗时(s)",
    ]
    assert ws.cell(2, 1).value == "c-ok"
    assert ws.cell(2, 6).value in ("", None)
    assert ws.cell(3, 1).value == "c-f1"
    assert ws.cell(3, 6).value == "定点医院"
    assert ws.cell(4, 1).value == "c-fail"
    assert ws.cell(4, 7).value == "failed"
    assert ws.cell(4, 8).value == "skipped"


def test_execute_workflow_skips_layer2_when_no_case_matches(tmp_path: Path) -> None:
    config = _sample_config()
    records = [{"id": "c-ok", "query": "问题", "answer": "回答"}]
    batch_starts: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path in ("/api/knowledge_source/save", "/api/capability/save"):
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/api/batch_start":
            batch_starts.append(body)
            return httpx.Response(200, json={"job_id": "job-1"})
        if request.url.path == "/api/batch_status":
            return httpx.Response(200, json={
                "status": "completed",
                "result": {"runs": [_make_batch_run("c-ok", verdict="T:回答正确", text="")]},
            })
        raise AssertionError(f"unexpected path: {request.url.path}")

    with httpx.Client(base_url="http://127.0.0.1:8049", transport=httpx.MockTransport(handler)) as client:
        outcome = run_mod.execute_workflow(
            config,
            records,
            client=client,
            templates_src_dir=LABELER_DIR / "templates",
            templates_dst_dir=tmp_path / "jev_templates" / "badcase_labeler",
            output_dir=tmp_path / "out",
            poll_interval=0.0,
        )

    assert len(batch_starts) == 1
    assert outcome["summary"]["layer2_counts"]["knowledge_domain"]["triggered"] == 0
