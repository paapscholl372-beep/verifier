"""Two-level routing: every downstream task selects labels from the base result."""
from __future__ import annotations

from pathlib import Path
import sys

from pydantic import BaseModel, ConfigDict, Field

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from jev_build_requests import parse_json, validate_request


class Stage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    when: list[str] = Field(min_length=1)
    template: str = Field(min_length=1)


def validate_template(template):
    validate_request(template)
    if (set(template["questions"]) != {"classification"}
            or template["questions"]["classification"]["type"] != "choice"):
        raise ValueError("每层分类模板必须且只能包含一个 choice 问题 classification")
    return template["questions"]["classification"]["criteria"]


def load_stages(path, base_labels, model):
    """Validate all routes/templates before publishing output or sending requests."""
    if path is None:
        return []
    entries = parse_json(path.read_text(encoding="utf-8-sig"))
    if not isinstance(entries, list):
        raise ValueError("下游配置必须为数组，每项为 id、when、template")
    stages, identifiers = [], set()
    for entry in entries:
        stage = Stage.model_validate(entry)
        if stage.id in identifiers:
            raise ValueError(f"重复下游任务 id：{stage.id}")
        identifiers.add(stage.id)
        if len(set(stage.when)) != len(stage.when) or not set(stage.when) <= set(base_labels):
            raise ValueError(f"{stage.id}: when 必须为不重复的基础模板标签，不能引用下游结果")
        template_path = Path(stage.template).expanduser()
        if not template_path.is_absolute():
            template_path = path.parent / template_path
        template = parse_json(template_path.read_text(encoding="utf-8-sig"))
        validate_template(template)
        if model is not None:
            template["model"] = model
        stages.append({"id": stage.id, "when": stage.when,
                       "source_template": str(template_path.resolve()), "template": template})
    return stages
