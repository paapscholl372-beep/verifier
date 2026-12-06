"""Materials -> base JEV classification -> selected downstream JEV classifications."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

from dotenv import dotenv_values
from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from verifier_excel_to_jev_state import convert
from downstream import load_stages, parse_json, validate_template

HERE = Path(__file__).resolve().parent
BUILDER = HERE.parent / "jev_build_requests.py"


def connection_config(config):
    values = {}
    for key in ("JEV_API_URL", "JEV_API_KEY", "JEV_TIMEOUT_SECONDS"):
        value = config.get(key)
        if not value or value != value.strip() or any(c in value for c in "\r\n"):
            raise ValueError(f"请在 .env 中设置有效的 {key}")
        values[key] = value
    url = urlsplit(values["JEV_API_URL"])
    if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password or url.fragment:
        raise ValueError("JEV_API_URL 必须是完整 HTTP(S) 地址，不含账号或 fragment")
    try:
        timeout = float(values["JEV_TIMEOUT_SECONDS"])
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError
    except ValueError:
        raise ValueError("JEV_TIMEOUT_SECONDS 必须是有限正数") from None
    curl = shutil.which("curl")
    if curl is None:
        raise ValueError("未找到 curl，请安装后再运行")
    return values["JEV_API_URL"], values["JEV_API_KEY"], timeout, curl


def classification_result(data, request):
    if not isinstance(data, dict) or not isinstance(data.get("model"), str) or not data["model"].strip():
        raise ValueError("JEV 响应缺少有效 model")
    answers = data.get("answers")
    if not isinstance(answers, dict):
        raise ValueError("JEV 响应缺少 answers")
    answer = answers.get("classification")
    if (not isinstance(answer, dict) or answer.get("type") != "choice"
            or not isinstance(answer.get("choice"), str)
            or answer["choice"] not in request["questions"]["classification"]["criteria"]):
        raise ValueError("JEV 响应中的 classification 缺失或不符合模板选项")
    labels = request["questions"]["classification"]["criteria"]
    probabilities = answer.get("probabilities")
    if (not isinstance(probabilities, dict)
            or set(probabilities) != set(labels)
            or any(type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1
                   for value in probabilities.values())
            or not math.isclose(sum(probabilities.values()), 1, abs_tol=0.02)):
        raise ValueError("classification.probabilities 必须完整匹配模板选项，均为 0–1 有限数值且总和为 1")
    confidence = answer.get("confidence")
    if type(confidence) not in (int, float) or not math.isfinite(confidence) or not 0 <= confidence <= 1:
        raise ValueError("classification.confidence 必须是 0–1 的有限数值")
    usage = data.get("usage")
    if not isinstance(usage, dict) or any(type(usage.get(k)) is not int or usage[k] < 0
                                         for k in ("input_tokens", "output_tokens")):
        raise ValueError("JEV 响应缺少有效 usage")
    return {"model": data["model"], "answers": answers, "usage": usage,
            "classification": answers["classification"]["choice"]}


def write_classification_table(output_dir, results, labels, stages=()):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "分类结果"
    sheet.append(["traceid", "标签", "confidence", "状态",
                  *(column for stage in stages for column in (f"{stage['id']}:标签", f"{stage['id']}:状态"))])
    detail = workbook.create_sheet("分类概率明细")
    detail.append(["traceid", "最终标签", "confidence", *labels])
    for record in results:
        answer = record.get("answers", {}).get("classification", {})
        probabilities = answer.get("probabilities", {})
        children = record.get("downstream", {})
        sheet.append([record["id"], record.get("classification"), answer.get("confidence"),
                      "succeeded" if answer else "failed",
                      *(value for stage in stages for value in
                        (children[stage['id']].get('classification'), children[stage['id']]['status']))])
        if answer:
            detail.append([record["id"], record["classification"], answer["confidence"],
                           *(probabilities[label] for label in labels)])
    if stages:
        downstream_detail = workbook.create_sheet("下游概率明细")
        downstream_detail.append(["traceid", "任务", "最终标签", "选项", "概率", "confidence"])
        for record in results:
            for stage in stages:
                child = record["downstream"][stage["id"]]
                if child["status"] == "succeeded":
                    answer = child["answers"]["classification"]
                    for label, probability in answer["probabilities"].items():
                        downstream_detail.append([record["id"], stage["id"], child["classification"],
                                                  label, probability, answer["confidence"]])
    for tab in workbook:
        for row in tab:
            for cell in row:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
                    cell.number_format = "@"
                else:
                    cell.number_format = "0.00"
        for cell in tab[1]:
            cell.font = Font(bold=True)
        tab.column_dimensions["A"].width = 44
        tab.column_dimensions["B"].width = 32
        for index in range(3, tab.max_column + 1):
            tab.column_dimensions[get_column_letter(index)].width = 26
        tab.freeze_panes = "C2"
        tab.auto_filter.ref = tab.dimensions
    workbook.save(output_dir / "classification-results.xlsx")
    workbook.close()


def send_requests(output_dir, api_url, api_key, timeout, curl):
    manifest = parse_json((output_dir / "requests/manifest.json").read_text(encoding="utf-8"))
    prepared = []
    for entry in manifest["requests"]:
        name = entry["request_file"]
        if not isinstance(name, str) or Path(name).name != name:
            raise ValueError("manifest 请求文件必须为本目录文件名")
        path = output_dir / "requests" / name
        if path.is_symlink():
            raise ValueError("请求文件不能为符号链接")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != entry["sha256"]:
            raise ValueError(f"请求文件哈希不匹配：{path.name}")
        request = parse_json(raw.decode("utf-8"))
        validate_template(request)
        prepared.append((entry, path, request))
    responses = output_dir / "responses"
    responses.mkdir()
    results = []
    # Secrets go through stdin, never shell text, process arguments or a config file.
    curl_config = "\n".join(f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in [
        ("url", api_url), ("header", f"Authorization: Bearer {api_key}"),
        ("header", "Content-Type: application/json"), ("header", "Accept: application/json"),
        ("max-time", str(timeout)),
    ])
    for index, (entry, path, request) in enumerate(prepared, 1):
        response_path = responses / path.name
        record = {"id": entry["id"], "requested_model": request["model"],
                  "request_sha256": entry["sha256"], "success": False,
                  "http_status": None, "response_file": f"responses/{path.name}"}
        print(f"JEV [{index}/{len(prepared)}] {entry['id']}：发送中", flush=True)
        started = time.monotonic()
        try:
            response = subprocess.run(
                [curl, "--disable", "--config", "-", "--silent", "--show-error",
                 "--request", "POST", "--data-binary", f"@{path.resolve()}",
                 "--output", str(response_path.resolve()), "--write-out", "%{http_code}"],
                input=curl_config, capture_output=True, text=True, encoding="utf-8", timeout=timeout + 5,
            )
            status = response.stdout.strip()
            record["http_status"] = int(status) if status.isdigit() and status != "000" else None
            if response.returncode:
                raise ValueError(f"curl 退出码 {response.returncode}：{response.stderr.strip()}")
            if record["http_status"] != 200:
                raise ValueError(f"JEV HTTP {record['http_status']}，详见原始响应")
            data = parse_json(response_path.read_text(encoding="utf-8"))
            json.dumps(data, allow_nan=False)
            record.update(classification_result(data, request))
            record["success"] = True
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            record["error"] = str(exc).replace(api_key, "[REDACTED]")
        record["elapsed_seconds"] = round(time.monotonic() - started, 2)
        results.append(record)
        (output_dir / "classification-results.json").write_text(
            json.dumps(results, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        if not record["success"]:
            write_classification_table(output_dir, results, list(prepared[0][2]["questions"]["classification"]["criteria"]))
            raise ValueError(f"{entry['id']} 调用失败：{record['error']}；已保存结果，后续请求未发送")
        print(f"  {record['classification']} ({record['elapsed_seconds']}s)", flush=True)
    labels = list(prepared[0][2]["questions"]["classification"]["criteria"])
    write_classification_table(output_dir, results, labels)
    return len(results)


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def build_requests(processed, template, target, model=None):
    command = [sys.executable, str(BUILDER), "--input", str(processed),
               "--template", str(template), "--output-dir", str(target)]
    if model is not None:
        command += ["--model", model]
    result = subprocess.run(command, env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                            capture_output=True, text=True, encoding="utf-8", check=False)
    if result.returncode:
        raise ValueError(f"JEV 请求组装失败：{result.stderr.strip() or result.stdout.strip()}")


def run(input_path, output_dir, template, materials=None, mapping=None, *, model=None, axes_scope="main", tags_scope="bad", downstream_path=None):
    base_template = parse_json(template.read_text(encoding="utf-8-sig"))
    base_labels = validate_template(base_template)
    stages = load_stages(downstream_path, base_labels, model)
    if output_dir.is_symlink() or (output_dir.exists() and not output_dir.is_dir()):
        raise ValueError(f"输出路径必须是普通目录：{output_dir}")
    output_dir = output_dir.resolve()
    # Replacing the output must never remove its own inputs or workflow files.
    for source in [input_path, template, materials, mapping, HERE, BUILDER, downstream_path,
                   *(Path(stage["source_template"]) for stage in stages)]:
        if source is not None and (source.resolve() == output_dir or output_dir in source.resolve().parents):
            raise ValueError(f"输出目录不能包含输入文件或工作流：{source}")
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".jev-pipeline-", dir=output_dir.parent) as temp:
        stage = Path(temp) / "output"
        stage.mkdir()
        processed = stage / "processed.jsonl"
        count = convert(input_path, processed, materials, mapping, axes_scope=axes_scope, tags_scope=tags_scope)
        if mapping is not None:
            (stage / "materials-mapping.json").write_text(mapping.read_text(encoding="utf-8-sig"), encoding="utf-8")
        build_requests(processed, template, stage / "requests", model)
        snapshots = []
        for task in stages:
            relative = f"downstream/{task['id']}/template.json"
            snapshot = stage / relative
            snapshot.parent.mkdir(parents=True)
            write_json(snapshot, task["template"])
            snapshots.append({"id": task["id"], "when": task["when"], "template": relative,
                              "source_template": task["source_template"],
                              "template_sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest()})
        write_json(stage / "downstream.json", snapshots)
        previous = Path(temp) / "previous"
        if output_dir.exists():
            output_dir.rename(previous)
        try:
            stage.rename(output_dir)
        except OSError:
            if previous.exists():
                previous.rename(output_dir)
            raise
    return count


def run_downstream(output_dir, connection):
    """Fan out from base labels only; retain the original state and join by case ID."""
    stages = parse_json((output_dir / "downstream.json").read_text(encoding="utf-8"))
    if not stages:
        return
    results_path = output_dir / "classification-results.json"
    results = parse_json(results_path.read_text(encoding="utf-8"))
    manifest = parse_json((output_dir / "requests/manifest.json").read_text(encoding="utf-8"))
    if ([r["id"] for r in results] != [r["id"] for r in manifest["requests"]]
            or any(not r["success"] for r in results)):
        raise ValueError("基础分类未全部成功，不能执行下游")
    raw = (output_dir / "processed.jsonl").read_bytes()
    if hashlib.sha256(raw).hexdigest() != manifest["input_sha256"]:
        raise ValueError("基础分类后材料发生变化，不能执行下游")
    records = {r["id"]: r for r in (parse_json(line) for line in raw.decode("utf-8-sig").splitlines() if line.strip())}
    base_template = parse_json((output_dir / "requests/template.json").read_text(encoding="utf-8"))
    labels = list(validate_template(base_template))
    by_id = {r["id"]: r for r in results}
    for record in results:
        record["downstream"] = {task["id"]: {
            "status": "not_run" if record["classification"] in task["when"] else "skipped",
            "base_classification": record["classification"],
        } for task in stages}

    def save():
        write_json(results_path, results)
        write_classification_table(output_dir, results, labels, stages)

    save()
    # Validate every snapshot before any downstream request, including unmatched tasks.
    for task in stages:
        template = output_dir / task["template"]
        if hashlib.sha256(template.read_bytes()).hexdigest() != task["template_sha256"]:
            raise ValueError(f"{task['id']}: 下游模板快照发生变化")
    for task in stages:
        selected = [records[r["id"]] for r in results if r["classification"] in task["when"]]
        task_dir = output_dir / "downstream" / task["id"]
        print(f"下游 {task['id']}：命中 {len(selected)}/{len(results)} 条", flush=True)
        if not selected:
            write_json(task_dir / "classification-results.json", [])
            continue
        processed = task_dir / "processed.jsonl"
        processed.write_text("".join(json.dumps(r, ensure_ascii=False, allow_nan=False) + "\n" for r in selected), encoding="utf-8")
        build_requests(processed, output_dir / task["template"], task_dir / "requests")
        try:
            send_requests(task_dir, *connection)
        finally:
            child_results = task_dir / "classification-results.json"
            if child_results.exists():
                for child in parse_json(child_results.read_text(encoding="utf-8")):
                    parent = by_id[child["id"]]
                    parent["downstream"][task["id"]] = {
                        **child, "status": "succeeded" if child["success"] else "failed",
                        "base_classification": parent["classification"],
                        "response_file": f"downstream/{task['id']}/{child['response_file']}",
                    }
            save()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare-only", action="store_true", help="校验两层模板并生成基础请求，不调用服务")
    args = parser.parse_args(argv)
    try:
        config = dotenv_values(HERE / ".env", encoding="utf-8-sig", interpolate=False)

        def configured_path(key, *, required=True, input_file=True):
            value = config.get(key)
            if not value or not value.strip():
                if required:
                    raise ValueError(f"请在 {HERE / '.env'} 中设置 {key}")
                return None
            path = Path(value).expanduser()
            if not path.is_absolute():
                path = HERE / path
            if input_file and not path.is_file():
                raise ValueError(f"{key} 文件不存在：{path}")
            return path

        input_path = configured_path("INPUT_PATH", required=False)
        output_dir = configured_path("OUTPUT_DIR", input_file=False)
        template = configured_path("JEV_TEMPLATE_PATH")
        downstream_path = configured_path("JEV_DOWNSTREAM_PATH", required=False)
        materials = configured_path("MATERIALS_PATH", required=False)
        mapping = configured_path("MATERIALS_MAP_PATH", required=False)
        if (materials is None) != (mapping is None):
            raise ValueError("MATERIALS_PATH 和 MATERIALS_MAP_PATH 必须同时配置或同时留空")
        if input_path is None and materials is None:
            raise ValueError("INPUT_PATH 留空时必须配置 MATERIALS_PATH 和 MATERIALS_MAP_PATH")
        model = config.get("JEV_MODEL")
        if not model or not model.strip() or model != model.strip():
            raise ValueError("请在 .env 中设置非空、无首尾空白的 JEV_MODEL")
        connection = None if args.prepare_only else connection_config(config)
        count = run(input_path, output_dir, template, materials, mapping,
                    model=model,
                    axes_scope=config.get("EVAL_AXES_SCOPE", "main"),
                    tags_scope=config.get("EVAL_TAGS_SCOPE", "bad"), downstream_path=downstream_path)
        print(f"已生成 {count} 个请求体 → {output_dir.resolve()}", flush=True)
        if args.prepare_only:
            print("两层配置已校验，下游请求将在基础分类成功后按标签生成；未发送请求。")
            return
        send_requests(output_dir, *connection)
        run_downstream(output_dir, connection)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"错误：{exc}\n")
    print(f"完成：{count} 条 JEV 分类结果 → {(output_dir / 'classification-results.xlsx').resolve()}")


if __name__ == "__main__":
    main()
