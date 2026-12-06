"""兑现逐条引用的程序检查（spec/alg/fulfilled.md §4）：condition 为总是时 condition_status 必为成立；claim_refs 存在且出处有本轮。"""


def check(view):
    truth = view.materials.get("result.truthfulness")
    claims = {c["claim_id"]: {s["turn"] for s in c["spans"]} for c in (truth or {}).get("claims") or []}
    expectations = view.materials["result.expectations"]["expectations"]
    turn_of = {e["expectation_id"]: e["turn"] for e in expectations}
    cond_of = {e["expectation_id"]: str(e.get("condition") or "").strip() for e in expectations}
    problems = []
    for item in view.own["assessments"]:
        key = item["expectation_id"]
        if cond_of.get(key) in ("", "总是") and item.get("condition_status") != "成立":
            problems.append(f"{key}：condition 为「总是」（无前置条件），condition_status 必须填「成立」")
        unknown = [r for r in item["claim_refs"] if r not in claims]
        if unknown:
            problems.append(f"{key}：claim_refs {unknown} 不在核事实结果里" if truth else f"{key}：没有核事实结果，claim_refs 必须为空")
        other_turn = [r for r in item["claim_refs"] if r in claims and turn_of[key] not in claims[r]]
        if other_turn:
            problems.append(f"{key}：claim_refs {other_turn} 的出处都不在第 {turn_of[key]} 轮，只引出处里有本轮的说法")
    return problems
