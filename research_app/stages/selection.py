"""Evidence selection stage."""

from research_core import common
from research_core import selection
from research_app import calls, host
from research_app.stages.extraction import contracts as contracts_mod
from research_app.stages.source_blocks import source_blocks

SELECTION_PROMPT = (
    "Select each source group as a whole for the research question. Each group is one paragraph or "
    "a table (or a part of an oversized table). Include counterevidence and necessary context. "
    "Return {decisions:{group_id:{include:boolean,reason:string}}}; give one reason for each group. "
    "Source labels refer to the sources lookup. "
    "Write reasons in the language of the research question. "
    "Do not edit or invent evidence.")
SELECTION_ROLES = (
    "Classify every supplied selected evidence ID as direct, indirect or necessary_context for the "
    "research question. Return {roles:{id:role}}. Source labels refer to the sources lookup. "
    "Do not exclude evidence or edit claims.")

def selection_batches(rows, *, max_bytes=None):
    """Budget the model input and expected output, not a fixed row count."""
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
    return common.key(["selection-groups-2", SELECTION_PROMPT, SELECTION_ROLES,
                       execution_identity, contracts_mod.ATOM_INPUT_BYTES, contracts_mod.ATOM_OUTPUT_TOKENS])


def selection_input_rows(atoms):
    return [dict({key: ([{k: v for k, v in anchor.items() if k not in {"chunk_id", "quote_start", "id"}}
                        for anchor in value] if key == "relation_anchors" else value)
                  for key, value in atom.items()
                  if key not in {"id", "claim_id", "source_id", "chunk_id", "source_hash", "status",
                                 "taxonomy_version", "quote_start", "value_start", "source_block"}
                  and (value is not None or key == "value")},
                 id=str(index), **({"unit_doubt": True} if common.unit_doubt(atom) else {}))
            for index, atom in enumerate(atoms)]


def selection_batch_view(batch):
    """Move repeated source names to a request-local lookup, retaining all semantic fields."""
    sources = {}
    def visit(value):
        if isinstance(value, list):
            return [visit(item) for item in value]
        if isinstance(value, dict):
            result = {key: visit(item) for key, item in value.items()
                      if key != "source" and not (key == "report_label" and "source" in value)}
            if "source" in value:
                source = {key: value[key] for key in ("source", "report_label") if key in value}
                alias = next((key for key, name in sources.items() if name == source), None)
                if alias is None:
                    alias = f"S{len(sources) + 1}"
                    sources[alias] = source
                result["source"] = alias
            return result
        return value
    rows = visit(batch)
    return rows, sources


def selection_groups(atoms):
    """Return source-ordered units, dividing oversized tables only at evidence boundaries."""
    original_ids = list(atoms)
    source_rows = list(atoms.values())
    rows = selection_input_rows(source_rows)
    blocks = source_blocks(source_rows, lambda _: True)
    groups = []
    for number, block in enumerate(blocks):
        # selection_batches also bounds output; never mix two source units within a part.
        unit = [rows[index] for index in block]
        for start, end in selection_batches(unit):
            groups.append(dict(id=str(len(groups)), unit=number, atoms=unit[start:end]))
    return original_ids, groups


def estimated_calls(atoms):
    """Model calls for reviewing ``atoms`` when every group is selected, before retries."""
    _, groups = selection_groups(atoms)
    rows = [row for group in groups for row in group["atoms"]]
    return sum(1 for _ in selection_batches(groups)) + sum(1 for _ in selection_batches(rows))


def review_selection(folder, request, generate, atoms, policy):
    """Select source units, then classify all atoms of each selected unit."""
    original_ids, groups = selection_groups(atoms)
    checkpoint = folder / "checkpoints" / request["run"] / common.key([policy, request])
    context = {key: request[key] for key in ("objective", "scope", "scope_confirmation") if key in request}

    def checked_batches(items, stage, prompt, field, validate):
        def run_batch(bounds, call):
            start, end = bounds
            batch = items[start:end]
            path = checkpoint / f"{stage}-{start}-{end}.json"
            expected = {row["id"] for row in batch}
            def split(call):
                middle = (start + end) // 2
                return run_batch((start, middle), call) + run_batch((middle, end), call)

            if path.is_file():
                saved = common.load_record(path)
                if saved.get("split") is True:
                    return split(call)
                validate(saved, expected)
                calls.note_reused(call)
                return [saved]

            def request_model():
                def check(response):
                    common.fields(response, (field,), label="selection response")
                    result = response[field]
                    validate(result, expected)
                    return result
                shown, sources = selection_batch_view(batch)
                return calls.checked_call(call, prompt, dict(context, sources=sources, **{stage: shown}),
                                          check, attempts=3, error_prefix="Selection validation failed: ")[1]
            try:
                result = request_model()
            except host.OutputTruncated:
                if end - start == 1:
                    if stage != "groups" or len(batch[0]["atoms"]) < 2:
                        raise
                    result = split_group(batch[0], path, call, validate)
                    common.save_record(path, result)
                    return [result]
                common.save_record(path, {"split": True})
                return split(call)
            common.save_record(path, result)
            return [result]

        results = {}
        for batches in calls.fan_out(selection_batches(items), run_batch, generate):
            for result in batches:
                results.update(result)
        return results

    def split_group(group, path, call, validate):
        """A truncated single table part is retried as two parts, then united."""
        middle = len(group["atoms"]) // 2
        results = []
        for number, part in enumerate((group["atoms"][:middle], group["atoms"][middle:])):
            child = dict(group, atoms=part)
            child_path = path.with_name(path.stem + f"-part{number}.json")
            if child_path.is_file():
                result = common.load_record(child_path)
                validate(result, {group["id"]})
                calls.note_reused(call)
            else:
                def check(response):
                    common.fields(response, ("decisions",), label="selection response")
                    result = response["decisions"]
                    validate(result, {group["id"]})
                    return result
                try:
                    shown, sources = selection_batch_view([child])
                    result = calls.checked_call(call, SELECTION_PROMPT,
                        dict(context, sources=sources, groups=shown), check,
                        attempts=3, error_prefix="Selection validation failed: ")[1]
                except host.OutputTruncated:
                    if len(part) < 2:
                        raise
                    result = split_group(child, child_path, call, validate)
                common.save_record(child_path, result)
            results.append(result[group["id"]])
        choice = next((result for result in results if result["include"]), results[0])
        return {group["id"]: choice}

    def require_ids(result, expected, message):
        if not isinstance(result, dict) or result.keys() != expected:
            got = set(result) if isinstance(result, dict) else set()
            detail = [f"{label}: {', '.join(sorted(ids))}" for label, ids in
                      (("missing", expected - got), ("unknown", got - expected)) if ids]
            raise ValueError("; ".join([message, *detail]))

    def validate_groups(result, expected):
        require_ids(result, expected, "selection must cover every supplied group")
        for decision in result.values():
            common.fields(decision, ("include", "reason"), label="group decision")
            if type(decision["include"]) is not bool or not common.nonempty(decision["reason"]):
                raise ValueError("invalid group decision")

    choices = checked_batches(groups, "groups", SELECTION_PROMPT, "decisions", validate_groups)
    unit_choices = {}
    for group in groups:
        decision = choices[group["id"]]
        unit = group["unit"]
        if unit not in unit_choices or (decision["include"] and not unit_choices[unit]["include"]):
            unit_choices[unit] = decision

    selected = [row for group in groups if unit_choices[group["unit"]]["include"] for row in group["atoms"]]
    def validate_roles(result, expected):
        require_ids(result, expected, "selection roles must cover every selected atom")
        if any(role not in {"direct", "indirect", "necessary_context"} for role in result.values()):
            raise ValueError("invalid selection role")

    roles = checked_batches(selected, "atoms", SELECTION_ROLES, "roles", validate_roles) if selected else {}
    decisions = {}
    for group in groups:
        choice = unit_choices[group["unit"]]
        for row in group["atoms"]:
            eid = original_ids[int(row["id"])]
            decisions[eid] = dict(role=roles[row["id"]] if choice["include"] else "exclude",
                                  reason=choice["reason"])
    selection.validate_decisions(decisions, atoms)
    receipt = dict(ids=sorted(decisions), receipt_hash=common.key(["group-selection", request, choices, roles]),
                   result_hash=common.key({"decisions": decisions}))
    selection.validate_receipts([receipt], decisions)
    return decisions, [receipt]
