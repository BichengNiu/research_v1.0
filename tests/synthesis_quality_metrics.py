"""Read-only quality metrics (M1-M7) of one finished synthesis run. Reads run artifacts only; calls no model.

Usage: python tests/synthesis_quality_metrics.py PROJECT RUN [--calls calls.json] [--stage NAME]
PROJECT is the project directory holding output/ and checkpoints/; RUN is the synthesis run ID.
--calls is the per-call timing log written by tests/live_synthesis_baseline.py (M7 timing); --stage keeps its rows
of one run. Baseline data<N> directories automatically use adjacent calls.json and cassette-<N>.jsonl
when summary-<N>.json identifies this run. Other projects can supply --cassette manually.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(Path(__file__).resolve().parent), str(ROOT)]
from research_core import document  # noqa: E402
from research_core import retrieve  # noqa: E402
from research_app.stages.synthesis import collaboration  # noqa: E402
from synthesis_call_budget import category  # noqa: E402

from research_core import common  # noqa: E402  (the repository root is on the path)
FAILED_REPAIR = "定向修改未通过程序校验"  # review note the pipeline appends when a semantic repair is rejected
DUPLICATE_WORDS = re.compile(r"重复|duplicate", re.I)


def rate(part, whole):
    return round(part / whole, 4) if whole else None


def normal(text):
    """A limitation or finding without internal wording and without renumbered section references."""
    text = re.sub(rf"^{re.escape(collaboration.OPEN_PREFIX + document.TRACKED_FINDING)}\d+】",
                  collaboration.OPEN_PREFIX, text)
    return re.sub(r"第\d+节", "", document.without_internal(text))


def load_dir(folder, name):
    path = folder / name
    return common.load_record(path) if path.is_file() else None


def newest(paths):
    return max(paths, key=lambda path: path.stat().st_mtime, default=None)


def load_review(folder):
    """(receipt, issues by ID) of one checkpointed review folder; the newest identity when several exist."""
    receipt = newest(folder.glob("*/receipt.json")) if folder.is_dir() else None
    if receipt is None:
        return None
    issues = {}
    for path in sorted(receipt.parent.glob("review-*.json")):
        if path.stem.endswith("-refused"):
            continue
        letter = path.stem.removeprefix("review-")
        for number, issue in enumerate(common.load_record(path)["issues"], 1):
            issues[f"{letter}{number}"] = issue
    for path in sorted(receipt.parent.glob("review-*-refused.json")):
        issues.update(common.load_record(path).get("issues", {}))
    for path in sorted(receipt.parent.glob("verify-*.json")):
        if path.stem.endswith("-refused"):
            continue
        role, dash, round_id = path.stem.removeprefix("verify-").partition("-")
        for number, issue in enumerate(common.load_record(path)["regressions"], 1):
            issues[f"{role}-new-{number}{dash}{round_id}"] = issue
    return dict(receipt=common.load_record(receipt), issues=issues)


def load(project, run):
    """Everything the metrics read, as plain data."""
    final, work = common.run_paths(project, run, "synthesize")
    folder = work if (work / "candidate.json").is_file() else final
    candidate = json.loads((folder / "candidate.json").read_text(encoding="utf-8"))
    request = common.load_record(folder / "request.json")
    evidence = retrieve.read_publication(project, request["input"]["retrieve_run"])[2]
    large = Path(project) / "checkpoints" / run / "large"
    units = sorted(large.glob("review-unit-*"), key=lambda path: int(path.name.rsplit("-", 1)[1]))
    outline = load_dir(large, "outline.json")
    global_audit = load_dir(large, "global-issues.json")
    limitation_check = load_dir(large, "limitations.json")
    resolution = load_dir(large, "global-resolution.json")
    return dict(
        candidate=candidate, evidence=evidence, task=request["task"], usage=load_dir(folder, "usage.json"),
        titles=[row["title"] for row in outline["sections"]] if outline else [],
        units=[load_review(path) for path in units], abstract=load_review(large / "abstract-review"),
        global_issues=global_audit["issues"] if global_audit else [],
        resolved_global=set(resolution["resolved"]) if resolution is not None else None,
        stale=limitation_check["result"]["stale"] if limitation_check else {},
        repaired_sections={int(path.name.rsplit("-", 1)[1]) for path in large.glob("semantic-repair-*")
                           if any(path.glob("repairs/*.json"))})


def recorded_inputs(path, data):
    """Read the pre-filter list from the last successful consistency request."""
    # The transport replaces evidence IDs in free text with request-local aliases.
    def location(name, issue):
        return name, issue.get("section"), issue.get("block"), issue.get("claim")

    submitted = set()
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            system, user = row["request"]["messages"]
            if "result" in row and category(system["content"]) == "limitations":
                data["inputs"] = list(user["content"]["limitations"].values())
            if category(system["content"]) == "verdict" and "focus" in user["content"]:
                for name, issue in user["content"]["issues"].items():
                    submitted.add(location(name, issue))
    for review in data["units"]:
        if review:
            review["located"] = sum(location(name, issue) in submitted
                                    for name, issue in review["issues"].items()
                                    if issue["severity"] in collaboration.MATERIAL)


def m1_coverage(candidate, evidence, task):
    zh = task["language"].lower().startswith("zh")
    dispositions = candidate["dispositions"]
    covered = document.covered_evidence(candidate["units"], evidence)
    important = {eid for eid, d in dispositions.items() if d["important"]}
    required = {eid for eid in important if document.required_importance(evidence[eid])}
    uncovered = {eid for eid in important if dispositions[eid]["status"] == "omitted" and eid not in covered}
    limitations = set(candidate["limitations"])
    undisclosed = sorted(eid for eid in uncovered if document.omission_notice(
        evidence[eid], dispositions[eid]["reason"], zh) not in limitations)
    return dict(evidence=len(evidence), important=len(important), important_covered=len(important & covered),
                important_coverage=rate(len(important & covered), len(important)),
                required=len(required), required_covered=len(required & covered),
                omitted_important=len(uncovered), omitted_important_undisclosed=len(undisclosed),
                undisclosed_ids=undisclosed)


def m2_numbers(candidate, evidence):
    """Program number support of every cited sentence: the same check validate_candidate and validate_abstract run."""
    def measure(sentences):
        total = numeric = unsupported = other = 0
        failures = []
        for label, text, refs in sentences:
            total += 1
            numeric += bool(document.amount_tokens(text))
            try:
                document.validate_claim_support(text, refs, evidence, label)
            except ValueError as exc:
                if "unsupported numbers" in str(exc):
                    unsupported += 1
                else:
                    other += 1
                failures.append(str(exc)[:200])
        return dict(sentences=total, with_numbers=numeric, unsupported_number_sentences=unsupported,
                    other_support_failures=other, number_support_rate=rate(numeric - unsupported, numeric),
                    failures=failures)
    body = [(unit["id"], document.markdown_text(unit["statement"].strip().rstrip("。！？；;!?.，,：:").rstrip())
             .replace("**", ""), set(unit["evidence_ids"])) for unit in candidate["units"]]
    abstract = [("abstract", statement, cited) for paragraph in candidate["abstract"].split("\n\n")
                for statement, cited in document.claim_groups(paragraph, "abstract")] if candidate["abstract"] else []
    return dict(body=measure(body), abstract=measure(abstract))


def funnel(review, limitations):
    """Material findings of one review: adjudicated, resolved, still open, and open ones surviving in the final text."""
    receipt, issues = review["receipt"], review["issues"]
    open_ids = set(receipt.get("open", ()))
    adjudicated = set(receipt["decisions"])
    kept = {normal(text) for text in limitations}
    mapped = [name for name in open_ids if name in issues]
    survive = sum(normal(collaboration.open_note(issues[name])) in kept for name in mapped)
    structured = sum(type(issue.get("block")) is int for issue in issues.values()
                     if issue.get("severity") in collaboration.MATERIAL)
    return dict(issues=receipt["issues"], material=receipt["material"], structured_location=structured,
                located=review.get("located"),
                adjudicated=len(adjudicated), resolved=receipt["material"] - len(open_ids), open=len(open_ids),
                open_never_adjudicated=len(open_ids - adjudicated), open_after_adjudication=len(open_ids & adjudicated),
                open_unmapped=len(open_ids) - len(mapped), open_in_final_limitations=survive)


def global_status(data):
    """Disposition of every global audit finding: repaired, disclosed in the final limitations, or lost."""
    limitations = [normal(text) for text in data["candidate"]["limitations"]]
    rows = []
    for number, issue in enumerate(data["global_issues"]):
        index = issue["sections"][0]
        title = normal(data["titles"][index]) if index < len(data["titles"]) else None
        failed = any(title and title in text and FAILED_REPAIR in text for text in limitations)
        repaired = (issue.get("block") is not None and index in data["repaired_sections"] and not failed)
        if (resolved := data.get("resolved_global")) is not None:
            repaired = number in resolved
        disclosed = normal(collaboration.open_note(issue)) in limitations
        rows.append(dict(type=issue.get("type", "other"),
                         located=issue.get("block") is not None and
                         (data.get("resolved_global") is None or issue.get("claim") is not None),
                         status="repaired" if repaired else "disclosed" if disclosed else "lost"))
    return rows


def m3_review_flow(data):
    limitations = data["candidate"]["limitations"]
    units = [funnel(review, limitations) for review in data["units"] if review]
    abstract = funnel(data["abstract"], limitations) if data["abstract"] else None
    glob = global_status(data)
    summary = Counter()
    for row in [*units, *([abstract] if abstract else [])]:
        summary.update({key: row[key] for key in ("material", "adjudicated", "resolved", "open",
                                                  "open_never_adjudicated", "open_in_final_limitations")})
    return dict(units=units, abstract=abstract,
                global_audit=dict(issues=len(glob), located=sum(row["located"] for row in glob),
                                  **{status: sum(row["status"] == status for row in glob)
                                     for status in ("repaired", "disclosed", "lost")}),
                unit_and_abstract_totals=dict(summary))


def m4_disclosure(data):
    stale = data["stale"]
    kinds = Counter(row.get("kind", "unspecified") if isinstance(row, dict) else "unspecified" for row in stale.values())
    reasons = [row.get("reason", "") if isinstance(row, dict) else row for row in stale.values()]
    duplicates = [row for row in stale.values() if isinstance(row, dict) and row.get("kind") == "duplicate"]
    inputs = data.get("inputs")
    input_keys = {str(i) for i in range(1, len(inputs) + 1)} if inputs is not None else None
    return dict(entered=len(inputs) if inputs is not None else None, stale=len(stale), highest_key=max(map(int, stale), default=0), final_limitations=len(
        data["candidate"]["limitations"]), stale_by_kind=dict(kinds),
        stale_reason_mentions_duplicate=sum(bool(DUPLICATE_WORDS.search(text)) for text in reasons),
        duplicates_without_kept_key=sum(
            not row.get("of") or row["of"] in stale or (input_keys is not None and row["of"] not in input_keys)
            for row in duplicates))


def m5_repeats(data):
    rows = [row for row in global_status(data) if row["type"] == "repeated_fact"]
    return dict(repeated_fact=len(rows), repaired=sum(row["status"] == "repaired" for row in rows),
                disclosed=sum(row["status"] == "disclosed" for row in rows),
                unrepaired_undisclosed=sum(row["status"] == "lost" for row in rows),
                program_dedup_calls=sum(text.startswith("终稿跨节重复事实已定向修复：")
                                        for text in data["candidate"]["limitations"]))


def m6_attribution(data):
    rows = [row for row in global_status(data) if row["type"] in {"multi_source_citation", "forecast_versions"}]
    return {kind: dict(issues=sum(row["type"] == kind for row in rows),
                       **{status: sum(row["type"] == kind and row["status"] == status for row in rows)
                          for status in ("repaired", "disclosed", "lost")})
            for kind in ("multi_source_citation", "forecast_versions")}


# Pipeline order: a call of the trigger category (given the current phase) opens the next phase.
PHASE_OF = {"outline": "outline", "assignment": "assignment", "draft": "drafting", "review": "unit_review",
            "global_audit": "global_audit", "abstract": "abstract_chain", "limitations": "limitations"}


def phase_of(name, current):
    if name == "repair":
        return "semantic_repair" if current in {"global_audit", "semantic_repair"} else current
    if name == "review":
        return current if current in {"unit_review", "abstract_chain"} else "unit_review"
    if name in {"verdict", "verify"}:
        return current
    return PHASE_OF.get(name, current)


def m7_timing(data, calls):
    usage = (data["usage"] or {}).get("payload", data["usage"] or {})
    result = dict(model_calls=usage.get("model_calls"), call_counts=usage.get("model_call_counts"))
    if calls is None:
        return result
    if not calls:
        raise ValueError("No calls match the requested stage")
    calls = sorted(calls, key=lambda row: row["started"])
    first, phases, current = calls[0]["started"], {}, None
    for row in calls:
        current = phase_of(category(row["head"]), current)
        begin = row["started"] - first
        entry = phases.setdefault(current, dict(calls=0, busy_seconds=0.0, start=begin, last_end=0.0))
        entry["calls"] += 1
        entry["busy_seconds"] += row.get("seconds", 0)
        entry["last_end"] = max(entry["last_end"], begin + row.get("seconds", 0))
    order = list(phases)
    wall = max(entry["last_end"] for entry in phases.values())
    for name, following in zip(order, [*order[1:], None]):
        entry = phases[name]
        end = phases[following]["start"] if following else wall
        phases[name] = dict(calls=entry["calls"], busy_seconds=round(entry["busy_seconds"], 1),
                            start=round(entry["start"], 1), seconds=round(end - entry["start"], 1))
    result.update(calls_logged=len(calls), wall_seconds=round(wall, 1), phases=phases,
                  timeouts=sum(row.get("error") == "timeout" for row in calls),
                  failed_calls=sum(row.get("returncode") not in (0, None) for row in calls),
                  output_tokens=sum(row.get("usage", {}).get("output_tokens", 0) for row in calls))
    return result


def metrics(data, calls=None):
    return dict(M1_coverage=m1_coverage(data["candidate"], data["evidence"], data["task"]),
                M2_numbers=m2_numbers(data["candidate"], data["evidence"]),
                M3_review_flow=m3_review_flow(data), M4_disclosure=m4_disclosure(data),
                M5_repeats=m5_repeats(data), M6_attribution=m6_attribution(data),
                M7_timing=m7_timing(data, calls))


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("project", type=Path)
    parser.add_argument("run")
    parser.add_argument("--calls", type=Path)
    parser.add_argument("--stage")
    parser.add_argument("--cassette", type=Path)
    args = parser.parse_args()
    data = load(args.project, args.run)
    source = args.project.resolve().parent.parent.parent
    auto_timing = args.calls is None and args.stage is None
    match = re.fullmatch(r"data(\d+)", source.name)
    if match:
        number = match[1]
        summary = source.parent / f"summary-{number}.json"
        if summary.is_file() and json.loads(summary.read_text(encoding="utf-8"))["run"] == args.run:
            if not args.calls and (source.parent / "calls.json").is_file():
                args.calls = source.parent / "calls.json"
                args.stage = args.stage or f"trial{number}"
            recording = source.parent / f"cassette-{number}.jsonl"
            if not args.cassette and recording.is_file():
                args.cassette = recording
    if args.cassette:
        recorded_inputs(args.cassette, data)
    calls = None
    if args.calls:
        raw = args.calls.read_text(encoding="utf-8")
        # An offline replay can share a log with other trials but has no timed calls of its own.
        if raw.strip() or not auto_timing:
            calls = [row for row in json.loads(raw) if args.stage is None or row.get("stage") == args.stage]
            if auto_timing and not calls:
                calls = None
    print(json.dumps(metrics(data, calls), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
