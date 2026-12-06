# Badcase 两层机器标注工作流

外层编排 `verifier`（`llm_probe_loop`）的两个独立 `jev_choice` 场景，完成 **「标注结果 + 结果解释1 + 结果解释2」** 两层机器标注：

- **第一层场景（`askbob-badcase-l1`）**：全量样本跑 `templates/base.json`，一次调用产出 `标注结果`（`verdict`）+ 按标签规则产出的 `结果解释1`（`reason`，`T/U` 自动留空）。
- **第二层场景（`askbob-badcase-l2-knowledge`）**：仅筛选第一层命中 `when_verdict_in`（默认 `["F1:知识缺失"]`）的子集，把 **原始 `query` + `answer` + 第一层产出的 `结果解释1`** 送入 `templates/knowledge-domain.json`（`reason: false`），产出 `结果解释2`。

## 目录文件

| 文件 | 作用 |
|---|---|
| `workflow.json` | 唯一总配置：目标 verifier 地址、并发、输入字段映射、一层/二层场景定义、reason 规则与二层触发标签 |
| `templates/base.json` | 第一层纯 JEV `choice` 模板（改标签/判准直接改这里） |
| `templates/knowledge-domain.json` | 第二层纯 JEV `choice` 模板（补全缺失知识归类字典直接改这里） |
| `sample_input.json` | 10 条模拟问答 JSON 样例 |
| `run.py` | 自动同步模板与场景 → 跑一层 → 筛命中子集跑二层 → 合并导出 `results.json` / `results.xlsx` / `summary.json` |

## 运行方式

确保目标 verifier 端口（如 `8049`）已启动：

```bash
# 用样例 JSON 跑完两层并导出结果
bash run.sh python scripts/badcase_labeler/run.py --input scripts/badcase_labeler/sample_input.json

# 仅同步修改后的模板和两层场景配置到目标端口（不跑批量）
bash run.sh python scripts/badcase_labeler/run.py --sync-only
```

## 自己增补配置的方式

1. **补全第二层缺失知识分类字典**：直接往 `templates/knowledge-domain.json` 的 `questions.classification.criteria` 里追加类别，重跑 `run.py` 会自动同步到目标端口。
2. **新增另一个二层分类**：把新的纯 JEV JSON 放进 `templates/`，在 `workflow.json` 的 `layer2` 列表里加一项（指定 `when_verdict_in`、`scenario`、`template`、`output_column`）即可，无需改代码。
