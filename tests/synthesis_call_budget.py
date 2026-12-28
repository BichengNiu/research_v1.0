"""Synthesis model-call accounting: classify calls, count a recorded cassette, and run a defect profile.

Usage: python tests/synthesis_call_budget.py [CASSETTE.jsonl]
Without a cassette, runs the offline profile and prints its call counts by category.
"""
from collections import Counter
from pathlib import Path
import json
import sys

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]

from research_app import jobs as jobs_mod
from research_app.stages.synthesis import context as context_mod, pipeline as pipeline_mod
from research_app import calls as calls_mod

# Selection calls precede synthesis; the synthesis categories are the application's own.
SELECTION_CATEGORIES = (
    ("Select each source group as a whole", "selection"),
    ("Classify every supplied selected evidence ID", "selection_roles"),
)
SELECTION = {"selection", "selection_roles"}


def category(instructions):
    return next((name for prefix, name in SELECTION_CATEGORIES if instructions.startswith(prefix)),
                None) or jobs_mod.model_category("synthesis_queued", instructions)


def cassette_counts(path):
    """Synthesis calls of a recorded run by category; failed transport calls are counted separately."""
    counts, failed = Counter(), Counter()
    with open(path, encoding="utf-8") as file:
        for line in file:
            row = json.loads(line)
            name = category(row["request"]["messages"][0]["content"])
            if name in SELECTION:
                continue
            (failed if "error" in row else counts)[name] += 1
    return counts, failed


TOPICS = 11
PER_SECTION = 44  # same order as the step-3 material: 482 atoms grouped into 11 semantic sections


def profile_evidence():
    summary = "机构A关于研究事项 {i} 的来源陈述，用于检验分节综合的容量预算。"
    # The item each section's first draft leaves out is program-required (a direct forecast); only that floor is a
    # hard repair requirement, a model-reported important item is a suggestion and triggers no call.
    return {f"E{i:024x}": dict(id=f"E{i:024x}", source="sources/a.txt", location=f"line {i}",
                               quote=summary.format(i=i), summary=summary.format(i=i),
                               original_institution="机构A", value=None,
                               **(dict(relevance="direct", information_type="预测/估计数据") if i % PER_SECTION == 0
                                  else dict(information_type="分析解释")))
            for i in range(TOPICS * PER_SECTION)}


def profile_model(calls, located=False):
    """Defects observed in the step-3 DeepSeek recording, made deterministic.

    Every unit review reports one major finding that one adjudication resolves; each section's
    first draft leaves out one program-required item; the first global audit
    names five sections. Program validation otherwise passes.
    """
    import test_synthesize as fixture

    def draft(evidence):
        candidate, markdown = fixture.candidate(evidence)
        result = fixture.model_draft(candidate, markdown)
        del result["title"], result["abstract"]
        return result

    def model(instructions, payload):
        name = category(instructions)
        calls[name] += 1
        if name == "outline":
            return dict(title="研究材料", topics=[f"主题 {i + 1}" for i in range(TOPICS)])
        if name == "assignment":
            return {"assignments": {str(group["index"]): f'T{group["atoms"][0]["index"] // PER_SECTION + 1}'
                                    for group in payload["groups"]}}
        if name == "review":
            target = "abstract" if "abstract" in payload["draft"] else "P001"
            location = payload.get("locations", [None])[0]
            return {"issues": [dict(severity="major", type="other", target=target, problem="归属表述需要更明确",
                                    evidence="来源原句", suggestion="写明机构",
                                    **(dict(section=location["section"], block=location["block"], claim=0)
                                       if location is not None else {}))]}
        if name == "verdict":
            if "focus" in payload:
                row = payload["focus"]["blocks"][0]
                claim = row["claims"][0]
                return {"patches": [dict(section=row["section"], block=row["block"],
                                         claim=0, text=claim["text"], evidence_ids=claim["evidence_ids"])]}
            return payload["draft"]
        if name == "verify":
            return {"checks": {issue: {"status": "resolved", "reason": "已按来源修正"} for issue in payload["issues"]},
                    "regressions": []}
        if name == "global_audit":
            if located and calls[name] == 1:
                # Located AI findings: one sentence in each of five sections.
                return {"issues": [dict(sections=[row["section_index"]], type="other", problem="归属表述需要核对",
                                        claim=0, block=next(i for i, b in enumerate(row["blocks"]) if b["kind"] == "paragraph"))
                                   for row in payload["sections"][:5]]}
            return {"issues": [dict(sections=[index], type="other", problem="归属表述需要核对")
                               for index in range(5)] if calls[name] == 1 else []}
        if name == "limitations":
            return {"stale": {}}
        if name == "repair" and payload.get("failing_blocks"):
            return {"patches": [{"block": row["index"], "claim": claim, "text": row["claims"][claim]["text"],
                                 "evidence_ids": row["block"]["claims"][claim]["evidence_ids"]}
                                for row in payload["failing_blocks"] for claim in row["patchable_claims"]]}
        if name == "repair":
            # The first draft leaves out one item; the bounded repair writes only that block back.
            missing = payload.get("missing_important_evidence", {})
            return {"additions": [
                {"after": payload["total_blocks"] - 1,
                 "block": {"kind": "paragraph", "claims": [{"text": summary, "evidence_ids": [eid]}]}}
                for eid, summary in missing.items()]}
        if name == "abstract":
            claim = payload["sections"][0]["blocks"][0]["claims"][0]
            return {"abstract": [{k: v for k, v in claim.items() if k in {"text", "evidence_ids"}}]}
        evidence = payload["evidence"]
        if name == "draft" and "peer_sections" not in payload and not payload.get("validation_feedback"):
            omitted = next(iter(evidence))
            result = draft({eid: row for eid, row in evidence.items() if eid != omitted})
            result["important_evidence"] = list(dict.fromkeys(
                [*result.get("important_evidence", []), omitted]))
            return result
        return draft(evidence)
    return model


def run_profile(root, *, located=False):
    """Run one partitioned synthesis under the profile; return the calls by category."""
    import os
    from unittest.mock import patch
    import test_synthesize as fixture

    evidence, calls = profile_evidence(), Counter()
    with patch.dict(os.environ, {"RESEARCH_RETRIEVAL_WORKERS": "4"}):
        pipeline_mod.run(context_mod.SynthesisContext(
            task=fixture.TASK, evidence=evidence, books={"sources/a.txt": {"fields": {}}},
            instructions="Synthesize all evidence",
            payload={"task": fixture.TASK, "scope": "研究事项", "evidence": evidence, "feedback": []},
            generate=calls_mod.bounded(profile_model(calls, located)), root=Path(root)))
    return calls


def report(counts):
    return f"total {sum(counts.values())}: " + ", ".join(f"{name} {count}" for name, count in counts.most_common())


if __name__ == "__main__":
    if len(sys.argv) > 1:
        done, failed = cassette_counts(sys.argv[1])
        print("completed", report(done))
        print("failed   ", report(failed))
    else:
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as temp:
            print(f"profile {TOPICS} sections:", report(run_profile(temp)))
