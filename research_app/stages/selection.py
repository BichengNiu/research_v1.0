"""Evidence selection stage."""
import json

from research_core import common
from research_core import selection
from research_app import calls, host
from research_app.stages.extraction import contracts as contracts_mod

SELECTION_PROMPT = (
    "Select evidence for this research question from already accepted source claims. "
    "Return a JSON object with only decisions, mapping each requested ID to an object "
    "with role and a concise specific reason written in the language of the research question. "
    "Roles: direct, indirect, necessary_context, exclude. "
    "Include counterevidence, conflicting sources and context needed to interpret claims. "
    "Respect time, entities and scope. Constituent regions of the studied entity (for example an emirate of "
    "the studied country) and recent short-period data such as monthly price components are within scope "
    "when they inform the asked outlook or risks; do not exclude a claim merely as granular or sub-national. "
    "Do not edit or invent claims.")
SELECTION_REVIEW = (
    "Select evidence: independently review each first decision against its supplied atom and the question. "
    "Check overlooked relevant claims, counterevidence, scope, attribution and necessary context; "
    "correct false inclusions and exclusions. A claim about a constituent region of the studied entity or a "
    "recent short-period indicator that informs the asked outlook or risks is not out of scope merely for "
    "being granular. Return a JSON object with only decisions. "
    "Map each requested ID to null if its first decision is correct, or a replacement object "
    "with role and concise specific reason if it needs correction; also replace a first decision whose reason "
    "is not written in the language of the research question. "
    "Roles: direct, indirect, necessary_context, exclude. Do not edit or invent evidence.")


def selection_batches(rows, *, max_bytes=None):
    """Budget the actual model input and the expected first decisions, not a fixed row count."""
    max_bytes = contracts_mod.ATOM_INPUT_BYTES if max_bytes is None else max_bytes
    start = size = output = 0
    for index, row in enumerate(rows):
        length = len(common.canonical(row)) + 320
        if index > start and (size + length > max_bytes or output + 80 > contracts_mod.ATOM_OUTPUT_TOKENS):
            yield start, index
            start, size, output = index, 0, 0
        size += length
        output += 80
    if start < len(rows):
        yield start, len(rows)


def selection_policy(execution_identity):
    return common.key(["selection-direct-6", SELECTION_PROMPT, SELECTION_REVIEW,
                       execution_identity, contracts_mod.ATOM_INPUT_BYTES, contracts_mod.ATOM_OUTPUT_TOKENS])


def selection_input_rows(atoms):
    return [dict({key: value for key, value in atom.items()
                  if key not in {"id", "source_hash", "status", "taxonomy_version", "quote_start",
                                 "value_start", "report_label"} and (value is not None or key == "value")},
                 id=str(index)) for index, atom in enumerate(atoms)]


def review_selection(folder, request, generate, atoms, prior, policy):
    """Shared two-pass review of an explicitly frozen candidate set."""
    run = request["run"]
    # Keep semantic fields (including qualitative value=null) and original source locations.
    original_ids = list(atoms)
    rows = selection_input_rows(atoms.values())
    identity = common.key([policy, request, prior])
    checkpoint = folder / "checkpoints" / run / identity

    def batch_selection(bounds, generate, initial=None):
        start, end = bounds
        batch = rows[start:end]
        ids = {row["id"]: row for row in batch}
        actual = {original_ids[int(index)]: atoms[original_ids[int(index)]] for index in ids}
        path = checkpoint / f"{start}-{end}.json"
        first_path = checkpoint / f"{start}-{end}-first.json"
        if first_path.exists():
            initial = common.load_record(first_path)
        if initial is not None:
            selection.validate_decisions(initial, ids)
        def split():
            middle = (start + end) // 2
            return [item for lo, hi in ((start, middle), (middle, end))
                    for item in batch_selection((lo, hi), generate,
                        {str(i): initial[str(i)] for i in range(lo, hi)} if initial is not None else None)]
        if path.exists():
            previous = common.load_record(path)
            if previous["request"] != request:
                raise ValueError("查找相关信息的断点与已选定的请求不一致")
            if previous.get("split") is True:
                return split()
            result, receipt = previous["decisions"], previous["receipt"]
            selection.validate_decisions(result, actual)
            selection.validate_receipts([receipt], result)
            calls.note_reused(generate)
            return [(result, receipt)]
        if first_path.is_file():
            calls.note_reused(generate)

        payload = {"objective": request["objective"], "atoms": batch}

        def decide(prompt, data, *, initial=None, expected=None):
            expected = ids if expected is None else expected
            error = ""
            accepted = {}
            stalled = 0
            while stalled < 3:
                pending = {eid: row for eid, row in expected.items() if eid not in accepted}
                request_data = dict(data, atoms=list(pending.values()), validation_feedback=error)
                if initial is not None:
                    request_data["first"] = {eid: initial[eid] for eid in pending}
                example_id = next(iter(pending))
                example = {"decisions": {example_id: None if initial is not None else
                           {"role": "direct", "reason": "specific reason"}}}
                contract = (prompt + "\nReturn valid JSON only. Requested string IDs: " + json.dumps(list(pending))
                            + "\nExample shape (illustrative decision only): " + json.dumps(example)
                            + "\nCopy the exact requested ID keys; do not renumber them. Cover each requested ID.")
                if error:
                    contract += "\nCorrect the rejected response: " + error
                before = len(accepted)
                try:
                    response = generate(contract, request_data)
                    common.fields(response, ("decisions",), label="research selection response")
                    result = response["decisions"]
                    if not isinstance(result, dict):
                        raise ValueError("decisions must be an object keyed by requested IDs")
                    unknown = result.keys() - pending.keys()
                    if unknown:
                        raise ValueError("selection returned unknown or already accepted IDs: " + ", ".join(sorted(unknown)))
                    errors = []
                    for eid, row in result.items():
                        if initial is not None and row is None:
                            row = initial[eid]
                        try:
                            selection.validate_decisions({eid: row}, {eid: pending[eid]})
                            selection.check_reason_language(row, request["objective"])
                        except (ValueError, KeyError, TypeError) as exc:
                            errors.append(eid + ": " + str(exc))
                        else:
                            accepted[eid] = row
                    if accepted.keys() == expected.keys():
                        selection.validate_decisions(accepted, expected)
                        return accepted
                    error = "; ".join(errors + ["selection must cover every supplied atom; missing or invalid requested IDs: " + ", ".join(
                        eid for eid in expected if eid not in accepted)])
                except (host.OutputTruncated, host.ModelTransportError):
                    raise
                except (ValueError, KeyError, TypeError) as exc:
                    error = str(exc)
                stalled = 0 if len(accepted) > before else stalled + 1
            raise ValueError("查找相关信息的校验失败：" + error)

        try:
            if initial is None:
                initial = {i: prior[original_ids[int(i)]] for i in ids if original_ids[int(i)] in prior}
                missing = {i: row for i, row in ids.items() if i not in initial}
                if missing:
                    initial |= decide(SELECTION_PROMPT, dict(payload, atoms=list(missing.values())), expected=missing)
            if not first_path.exists():
                common.save_record(first_path, initial)
            result = decide(SELECTION_REVIEW, dict(payload, first=initial), initial=initial)
        except host.OutputTruncated:
            if end - start == 1:
                raise
            common.save_record(path, dict(request=request, split=True))
            return split()
        result = {original_ids[int(index)]: decision for index, decision in result.items()}
        receipt = dict(ids=sorted(actual), receipt_hash=common.key(
            ["direct-review", request, initial, result]), result_hash=common.key({"decisions": result}))
        selection.validate_receipts([receipt], result)
        common.save_record(path, dict(request=request, decisions=result, receipt=receipt))
        first_path.unlink(missing_ok=True)
        return [(result, receipt)]

    decisions, receipts = {}, []
    for batches in calls.fan_out(selection_batches(rows), batch_selection, generate):
        for result, receipt in batches:
            decisions.update(result)
            receipts.append(receipt)
    return decisions, receipts
