"""外层两层 Badcase 机器标注工作流（编排 verifier 的两个独立 jev_choice 场景）。

流程：
1. 将本目录 templates/ 下的纯 JEV 模板同步到目标 verifier 实例的 jev_templates/badcase_labeler/；
2. 将输入 JSON 里的回答写入目标 verifier 的 case_outputs 离线交付源；
3. 按 workflow.json 同步第一层与第二层最小场景配置（均只启用 jev_choice 轴）；
4. 全量跑第一层场景 → 产出「标注结果」+「结果解释1」；
5. 筛出命中 when_verdict_in 的子集，输入组装为「原始 query + 第一层结果解释1」，跑第二层场景 → 产出「结果解释2」；
6. 按 id 合并导出 results.json、results.xlsx 与 summary.json。
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import shutil
import time
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

import httpx
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
TEMPLATE_SUBDIR = "badcase_labeler"


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def load_input_records(path: Path, fields: Mapping[str, str]) -> list[dict[str, str]]:
    """读取 JSON 数组或 JSONL 输入，校验每条都有非空且唯一的 id、非空 query 与 answer。"""
    text = path.read_text(encoding="utf-8-sig").strip()
    if not text:
        raise ValueError(f"输入文件为空：{path}")
    if text.startswith("["):
        raw_items = json.loads(text)
        if not isinstance(raw_items, list):
            raise ValueError(f"JSON 输入顶层必须是数组：{path}")
    else:
        raw_items = [json.loads(line) for line in text.splitlines() if line.strip()]

    id_key = str(fields.get("id") or "id")
    query_key = str(fields.get("query") or "query")
    answer_key = str(fields.get("answer") or "answer")
    records: list[dict[str, str]] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw_items):
        if not isinstance(item, Mapping):
            raise ValueError(f"输入第 {idx} 项必须是 JSON 对象")
        cid = str(item.get(id_key) or "").strip()
        query = str(item.get(query_key) or "").strip()
        answer = str(item.get(answer_key) or "").strip()
        if not cid:
            raise ValueError(f"输入第 {idx} 项缺少非空 {id_key}")
        if cid in seen:
            raise ValueError(f"输入包含重复 {id_key}：{cid}")
        if not query:
            raise ValueError(f"{cid}: 缺少非空 {query_key}")
        if not answer:
            raise ValueError(f"{cid}: 缺少非空 {answer_key}")
        seen.add(cid)
        records.append({"id": cid, "query": query, "answer": answer})
    if not records:
        raise ValueError(f"输入没有记录：{path}")
    return records


def resolve_instance_templates_dir(
    verifier_url: str,
    project: str,
    *,
    repo_root: Path = REPO_ROOT,
    override_root: Path | None = None,
) -> Path:
    """根据目标 verifier_url 的端口定位该实例的 jev_templates/badcase_labeler/ 目录。"""
    if override_root is not None:
        return override_root / TEMPLATE_SUBDIR
    parsed = urlsplit(verifier_url)
    port = str(parsed.port or (443 if parsed.scheme == "https" else 80))
    registry = repo_root / ".runtime" / "instances.json"
    if registry.is_file():
        data = json.loads(registry.read_text(encoding="utf-8"))
        inst_id = (data.get("ports") or {}).get(port)
        if inst_id:
            return repo_root / ".runtime" / "instances" / inst_id / "data" / project / "jev_templates" / TEMPLATE_SUBDIR
    return repo_root / "impl" / "data" / project / "jev_templates" / TEMPLATE_SUBDIR


def _build_scenario_entry(
    layer_cfg: Mapping[str, Any],
    case_outputs_source: str,
) -> dict[str, Any]:
    jev_cfg: dict[str, Any] = {"template": f"{TEMPLATE_SUBDIR}/{layer_cfg['template']}"}
    if layer_cfg.get("question"):
        jev_cfg["question"] = str(layer_cfg["question"])
    if "reason" in layer_cfg and layer_cfg["reason"] is not None:
        jev_cfg["reason"] = layer_cfg["reason"]
    return {
        "capability": str(layer_cfg.get("capability") or layer_cfg["scenario"]),
        "axes": [{"type": "jev_choice", "enabled": True, "description": ""}],
        "case_outputs": {"source": case_outputs_source},
        "jev_choice": jev_cfg,
    }


def sync_templates_and_scenarios(
    client: httpx.Client,
    config: Mapping[str, Any],
    *,
    templates_src_dir: Path,
    templates_dst_dir: Path,
    records: Sequence[Mapping[str, str]] | None = None,
) -> None:
    """把本地纯 JEV 模板、离线回答源及一层/二层最小场景配置同步到目标 verifier。"""
    project = str(config["project"])
    source_name = str(config["case_outputs_source"])
    layer1 = config["layer1"]
    layer2_list = list(config.get("layer2") or [])

    templates_dst_dir.mkdir(parents=True, exist_ok=True)
    needed_templates = [layer1["template"], *(item["template"] for item in layer2_list)]
    for rel in dict.fromkeys(needed_templates):
        src = (templates_src_dir / rel).resolve()
        if not src.is_file():
            raise ValueError(f"本地 JEV 模板不存在：{src}")
        dst = templates_dst_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    if records is not None:
        resp = client.post("/api/knowledge_source/save", json={
            "project": project,
            "name": source_name,
            "entry": {
                "type": "case_outputs",
                "description": f"badcase_labeler 离线问答输入（{len(records)} 条）",
                "cases": {rec["id"]: rec["answer"] for rec in records},
            },
        })
        if resp.status_code != 200:
            raise RuntimeError(f"同步 case_outputs 失败（HTTP {resp.status_code}）：{resp.text}")

    for layer_cfg in [layer1, *layer2_list]:
        resp = client.post("/api/capability/save", json={
            "project": project,
            "name": str(layer_cfg["scenario"]),
            "entry": _build_scenario_entry(layer_cfg, source_name),
        })
        if resp.status_code != 200:
            raise RuntimeError(f"同步场景 {layer_cfg['scenario']!r} 失败（HTTP {resp.status_code}）：{resp.text}")


def build_layer2_user_text(query: str, explanation1: str) -> str:
    """组装第二层用户输入：原始 query + 第一层产出的结果解释1。"""
    exp = str(explanation1 or "").strip()
    if not exp:
        return query
    return f"{query}\n\n【第一层标注参考·结果解释1】\n{exp}"


def _extract_jev_result(run: Mapping[str, Any]) -> dict[str, Any]:
    axes = (run.get("table_row") or {}).get("eval_axes_summary") or []
    ax = next((a for a in axes if a.get("type_id") == "jev_choice"), axes[0] if axes else {})
    loop = (run.get("eval_axes") or {}).get("loop") or {}
    return {
        "status": str(ax.get("status") or run.get("status") or "failed"),
        "verdict": str(ax.get("verdict") or ""),
        "reason": str(ax.get("text") or ""),
        "seconds": loop.get("seconds"),
        "llm_calls": loop.get("llm_calls"),
        "model": str((loop.get("usage") or {}).get("llm_model") or ""),
        "error": str(ax.get("error") or ("" if ax.get("status") == "succeeded" else ax.get("text") or "")),
    }


def run_verifier_batch(
    client: httpx.Client,
    *,
    project: str,
    scenario: str,
    cases: Sequence[Mapping[str, Any]],
    concurrency: int,
    poll_interval: float = 1.0,
) -> dict[str, dict[str, Any]]:
    """调用 verifier /api/batch_start 并轮询至完成，返回 {case_id: 提炼后的 jev_choice 结果}。"""
    if not cases:
        return {}
    start_resp = client.post("/api/batch_start", json={
        "project": project,
        "cases": list(cases),
        "concurrency": concurrency,
    })
    if start_resp.status_code != 200:
        raise RuntimeError(f"启动场景 {scenario!r} 批量失败（HTTP {start_resp.status_code}）：{start_resp.text}")
    job_id = start_resp.json()["job_id"]
    while True:
        st_resp = client.post("/api/batch_status", json={"project": project, "job_id": job_id})
        if st_resp.status_code != 200:
            raise RuntimeError(f"查询批量状态失败（HTTP {st_resp.status_code}）：{st_resp.text}")
        st = st_resp.json()
        status = st.get("status")
        if status in ("completed", "done", "finished", "failed", "cancelled", "paused"):
            runs = ((st.get("result") or {}).get("runs") or [])
            return {str(run.get("case_id") or ""): _extract_jev_result(run) for run in runs}
        time.sleep(poll_interval)


def _make_verifier_case(project: str, scenario: str, case_id: str, user_text: str) -> dict[str, Any]:
    return {
        "id": case_id,
        "project_id": project,
        "scenario": scenario,
        "live_request": {
            "capability_ref": scenario,
            "body": {"messages": [{"role": "user", "content": user_text}]},
        },
        "output": None,
        "reference": None,
    }


def export_excel(rows: Sequence[Mapping[str, Any]], layer2_columns: Sequence[str], path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Badcase两层标注结果"
    headers = ["ID", "用户问题", "模型回答", "标注结果", "结果解释1", *layer2_columns, "一层状态", "二层状态", "一层耗时(s)", "二层耗时(s)"]
    ws.append(headers)
    header_fill = PatternFill(start_color="2563EB", end_color="2563EB", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(vertical="center", horizontal="left", wrap_text=True)

    for row in rows:
        l2_states = [
            f"{name}:{info['status']}"
            for name, info in (row.get("layer2") or {}).items()
        ]
        l2_secs = [
            float(info["seconds"])
            for info in (row.get("layer2") or {}).values()
            if isinstance(info.get("seconds"), (int, float))
        ]
        ws.append([
            row["id"],
            row["query"],
            row["answer"],
            row["标注结果"],
            row["结果解释1"],
            *(row.get(col, "") for col in layer2_columns),
            (row.get("layer1") or {}).get("status", ""),
            "；".join(l2_states) if l2_states else "skipped",
            (row.get("layer1") or {}).get("seconds"),
            round(sum(l2_secs), 1) if l2_secs else "",
        ])
    for excel_row in ws.iter_rows(min_row=2):
        for cell in excel_row:
            cell.alignment = Alignment(vertical="top", horizontal="left", wrap_text=True)
    widths = [26, 40, 46, 18, 50, *(24 for _ in layer2_columns), 12, 22, 12, 12]
    for col_idx, width in enumerate(widths, start=1):
        ws.column_dimensions[ws.cell(1, col_idx).column_letter].width = width
    wb.save(path)


def execute_workflow(
    config: Mapping[str, Any],
    records: Sequence[Mapping[str, str]],
    *,
    client: httpx.Client,
    templates_src_dir: Path,
    templates_dst_dir: Path,
    output_dir: Path,
    poll_interval: float = 1.0,
) -> dict[str, Any]:
    """执行完整两层工作流并落盘 results.json、results.xlsx、summary.json。"""
    t0 = time.monotonic()
    project = str(config["project"])
    concurrency = int(config.get("concurrency") or 4)
    layer1 = config["layer1"]
    layer2_list = list(config.get("layer2") or [])

    sync_templates_and_scenarios(
        client,
        config,
        templates_src_dir=templates_src_dir,
        templates_dst_dir=templates_dst_dir,
        records=records,
    )

    l1_cases = [_make_verifier_case(project, str(layer1["scenario"]), r["id"], r["query"]) for r in records]
    l1_results = run_verifier_batch(
        client,
        project=project,
        scenario=str(layer1["scenario"]),
        cases=l1_cases,
        concurrency=concurrency,
        poll_interval=poll_interval,
    )

    l2_results_by_task: dict[str, dict[str, dict[str, Any]]] = {}
    for task in layer2_list:
        task_name = str(task["name"])
        trigger_verdicts = set(task.get("when_verdict_in") or [])
        matched_cases = []
        for rec in records:
            l1 = l1_results.get(rec["id"]) or {}
            if l1.get("status") == "succeeded" and l1.get("verdict") in trigger_verdicts:
                user_text = build_layer2_user_text(rec["query"], l1.get("reason", ""))
                matched_cases.append(_make_verifier_case(project, str(task["scenario"]), rec["id"], user_text))
        l2_results_by_task[task_name] = run_verifier_batch(
            client,
            project=project,
            scenario=str(task["scenario"]),
            cases=matched_cases,
            concurrency=concurrency,
            poll_interval=poll_interval,
        )

    layer2_columns = [str(task.get("output_column") or task["name"]) for task in layer2_list]
    merged_rows: list[dict[str, Any]] = []
    for rec in records:
        cid = rec["id"]
        l1 = l1_results.get(cid) or {"status": "missing", "verdict": "", "reason": ""}
        row: dict[str, Any] = {
            "id": cid,
            "query": rec["query"],
            "answer": rec["answer"],
            "标注结果": l1.get("verdict", "") if l1.get("status") == "succeeded" else "",
            "结果解释1": l1.get("reason", "") if l1.get("status") == "succeeded" else "",
        }
        l2_meta: dict[str, dict[str, Any]] = {}
        for task, col in zip(layer2_list, layer2_columns):
            task_name = str(task["name"])
            l2 = l2_results_by_task[task_name].get(cid)
            if l2 is not None:
                row[col] = l2.get("verdict", "") if l2.get("status") == "succeeded" else ""
                l2_meta[task_name] = l2
            else:
                row[col] = ""
        row["layer1"] = l1
        row["layer2"] = l2_meta
        merged_rows.append(row)

    output_dir.mkdir(parents=True, exist_ok=True)
    results_json = output_dir / "results.json"
    results_xlsx = output_dir / "results.xlsx"
    summary_json = output_dir / "summary.json"

    results_json.write_text(json.dumps(merged_rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    export_excel(merged_rows, layer2_columns, results_xlsx)

    summary = {
        "total": len(merged_rows),
        "wall_seconds": round(time.monotonic() - t0, 1),
        "layer1_scenario": layer1["scenario"],
        "layer1_verdict_counts": dict(Counter(r["标注结果"] or f"({r['layer1'].get('status')})" for r in merged_rows)),
        "layer2_counts": {
            str(task["name"]): {
                "triggered": len(l2_results_by_task[str(task["name"])]),
                "verdict_counts": dict(Counter(
                    v.get("verdict") or f"({v.get('status')})"
                    for v in l2_results_by_task[str(task["name"])].values()
                )),
            }
            for task in layer2_list
        },
        "files": {
            "json": str(results_json),
            "excel": str(results_xlsx),
        },
    }
    summary_json.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"summary": summary, "rows": merged_rows}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="外层两层 Badcase 机器标注工作流（基于 verifier jev_choice 独立轴）")
    parser.add_argument("--config", type=Path, default=HERE / "workflow.json", help="工作流配置文件路径")
    parser.add_argument("--input", type=Path, default=HERE / "sample_input.json", help="输入 JSON/JSONL 问答文件")
    parser.add_argument("--output-dir", type=Path, default=None, help="结果输出目录（默认 scripts/badcase_labeler/output/<时间戳>）")
    parser.add_argument("--templates-root", type=Path, default=None, help="显式指定目标实例的 jev_templates 根目录")
    parser.add_argument("--sync-only", action="store_true", help="只同步 JEV 模板和两层场景配置到目标 verifier，不跑批量")
    args = parser.parse_args(argv)

    config = load_json(args.config)
    config_dir = args.config.resolve().parent
    templates_src_dir = config_dir / "templates"
    templates_dst_dir = resolve_instance_templates_dir(
        str(config["verifier_url"]),
        str(config["project"]),
        override_root=args.templates_root,
    )

    # 直连本机 verifier，忽略系统 HTTP_PROXY 干扰
    with httpx.Client(base_url=str(config["verifier_url"]), timeout=120.0, trust_env=False) as client:
        if args.sync_only:
            sync_templates_and_scenarios(
                client,
                config,
                templates_src_dir=templates_src_dir,
                templates_dst_dir=templates_dst_dir,
                records=None,
            )
            print(f"同步完成：模板目录 {templates_dst_dir}，目标服务 {config['verifier_url']}")
            return 0

        records = load_input_records(args.input, config.get("input_fields") or {})
        out_dir = args.output_dir or (config_dir / "output" / datetime.now().strftime("%Y%m%d-%H%M%S"))
        outcome = execute_workflow(
            config,
            records,
            client=client,
            templates_src_dir=templates_src_dir,
            templates_dst_dir=templates_dst_dir,
            output_dir=out_dir,
        )
        print(json.dumps(outcome["summary"], ensure_ascii=False, indent=2))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
