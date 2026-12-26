"""Offline responses for the source-group selection protocol."""

def select(payload, decide=None):
    if "groups" in payload:
        def group_decision(group):
            decision = decide(group["atoms"][0]) if decide else {"role": "direct", "reason": "Relevant"}
            return {"include": decision["role"] != "exclude", "reason": decision["reason"]}
        return {"decisions": {group["id"]: group_decision(group) for group in payload["groups"]}}
    return {"roles": {row["id"]: (decide(row)["role"] if decide else "direct") for row in payload["atoms"]}}


def legacy_report():
    candidates = {
        "E1": dict(id="E1", source="sources/a.txt", location="line 1", summary="Forecast",
                   quote="Growth is 4%", unit="percent", information_type="预测/估计数据", value="4",
                   indicator="Growth", original_institution="Bank", reference_period="2026"),
        "E2": dict(id="E2", source="sources/a.txt", location="line 2", summary="Other", quote="Other text")}
    decisions = {"E1": dict(role="direct", reason="Included"), "E2": dict(role="exclude", reason="Excluded")}
    plan = dict(objective="Question", decisions=decisions)
    selected = {"E1": dict(candidates["E1"], relevance="direct", relevance_reason="Included")}
    return plan, selected, candidates
