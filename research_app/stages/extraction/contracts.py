"""Extraction contracts: checkpoint version, prompts, compact field sets and schema."""
import re
from pathlib import Path

from research_core import validate

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "skills" / "research-retrieve" / "scripts"

TAXONOMY = validate.TAXONOMY_PROMPT


ATOM_CHECKPOINT_VERSION = "atom-direct-16"
# Requests per block and stage before a single defective item is withheld.
ATOM_ATTEMPTS = 3


# Planning estimates; explicit output truncation still triggers local splitting.
ATOM_INPUT_BYTES = 128000
ATOM_OUTPUT_TOKENS = 14000
ATOM_TIMEOUT_RETRY_SECONDS = 90
ATOM_FIELDS = ((SCRIPTS.parent / "references" / "atoms.md").read_text(encoding="utf-8")
               .split("## 模型提取字段\n\n", 1)[1].split("\n## 宿主记录", 1)[0].rstrip() + "\n")
EXTRACT_PROMPT = (
    "Perform one extraction pass. Return JSON {reasons:{chunk_id:reason},evidence:[...]}. "
    "Give one concise reason per target block, including exclusions; do not repeat extracted claims. Extract all substantive claims "
    "(including table values, competing estimates, assumptions, explanations, recommendations, negations). "
    "Adjacent blocks are context only. Apply human_feedback.\n" + ATOM_FIELDS + TAXONOMY)
REVIEW_PROMPT = (
    "Review each source chunk against its first extraction. Check omissions, fidelity, "
    "classification, attribution, numeric accuracy, scope and uncertainty. Keep supported atoms; "
    "reject unsupported/duplicate atoms; add only new or corrected atoms. Return "
    "{reviews:{chunk_id:{reason:string,reject:{candidate_id:reason},add:[atom objects],"
    "numbers:{numeric_index:{decision:string,reason:string}},unresolved:[]}}}. "
    "Give a concise review reason per block; do not repeat retained claims. Address deterministic candidate_issues when supplied. "
    "For unmapped numbers use metadata/context_only only when not a substantive claim; "
    "otherwise extract. Record unresolved claims. Repair only affected blocks.\n" + ATOM_FIELDS + TAXONOMY)
COMPACT_ATOM_PROTOCOL = "compact-atoms-30"
COMPACT_ATOM_OUTPUT_LIMIT = 9000
ATOM_PRIMARY_TYPES = {subtype: primary for primary, subtypes in validate.TAXONOMY.items() for subtype in subtypes}
COMPACT_SUBTYPES = {f"t{index}": subtype for index, subtype in enumerate(ATOM_PRIMARY_TYPES, 1)}
COMPACT_ATOM_DETAILS = ("value", "unit", "value_literal", "reference_period", "attribution", "indicator",
                        "geography", "original_institution", "publication_date", "event_time", "basis", "qualifier",
                        "value_direction")
COMPACT_SOURCE_FIELDS = (
    'Use exactly one source_id: a listed number ID for a numeric occurrence, otherwise a target excerpt ID. '
    'The host restores the source location and printed value. '
    'Retain independent qualitative claims and exact numerical claims not listed under numbers, such as indices without a unit. '
    'For an unlisted numeric claim use an excerpt source_id and provide value, unit and exact printed value_literal in details. '
    'Use the listed number ID whenever available. If ordinary spaces make one listed number ambiguous, '
    'you may use that ID for separate claims and provide each exact value_literal and value in details. '
)
COMPACT_ATOM_FIELDS = (
    'Use listed excerpt or number IDs in relation_anchors for supporting facts; the host resolves both to source excerpts. '
    'Do not copy excerpts or return block IDs in atoms. Use class codes from taxonomy and a '
    'brief why (one short phrase). Make the claim understandable on its own. Preserve attribution, dates, '
    'direction, conditions, comparisons, limits and uncertainty. '
    'For example, "decreased at an annual rate of 0.2 percent" has printed value 0.2, '
    'literal "0.2 percent", and a claim expressing decrease. Never add a minus sign '
    'to the value or literal unless the source prints that sign. '
    'Give a unit for every numeric claim, in the source\'s own words, read from the text next to the number or from '
    'the table title, header, column, note or sentence that governs it (for example "trillion dirhams", "万亿迪拉姆", '
    '"个百分点"; write a percent sign or "percent" as "%"). Never translate or convert it. When that text is outside '
    'the quote, cite it in relation_anchors. Use unknown only when the source states no unit. '
    'Distinguish an event occurrence or effective date from a statistical reference period and publication date. '
    'For optional event_time use an exact substring of the source quote or a supplied relation anchor. '
    'Do not normalize or reconstruct dates; omit event_time when there is no exact source wording. Preserve the claim. '
    'Use reference_period only when supported. Express verbal direction in the claim; preserve printed signs. '
    'When the source words a numeric change as a rise or a fall, also give value_direction "up" or "down"; '
    'omit it otherwise. '
    'A bare chart number has unit unknown unless its source explicitly supplies a unit; include the header anchor if needed. '
    'Never infer a percent sign or another unit in claim or details from an indicator name alone. '
    'Every atom needs at least one nonempty, distinct, source-supported subject label. '
    'Table titles, year headers and column labels alone are metadata, not evidence. '
    'Treat 翻倍, 加倍 and 两位数 without a printed numeral as qualitative; preserve the wording and omit '
    'value, unit and value_literal. Do not calculate. Use one atom per independent source claim. '
    'Include geography, indicator, reference_period, event_time, original_institution, publication_date and qualifiers '
    'whenever the excerpt, its table header or caption, the section heading or adjacent context determines them. '
    'original_institution is who originally produced the claim, forecast or data, in source wording: the institution named '
    'in the excerpt, otherwise the institution whose report the section heading names. When a report cites another '
    'institution (报告引用摩根大通预测), original_institution is the cited institution and attribution is the citing report. '
    'publication_date is the report date printed in the excerpt or section heading (e.g. 2026年10月); never infer it. '
    'Copy both exactly as printed; never translate them. '
    'A date naming the period the data covers is not a publication date; omit publication_date when unsure. '
    'A chart or table source caption naming one producer (数据来源：) gives original_institution; '
    'a list of compilers does not. Omit geography, institution or date that the source does not determine. '
    'A table or chart value that the context states as 预计/预测 '
    'is a forecast or estimate, not a fact. In prose, a value for a future period marked 预计/预测/预期/有望/将 '
    'or expected/forecast/projected/will is forecast or estimate data; preserve the marker and target period in the claim. '
    'Give each atom its own distinct claim; for 从A到B state what each value is.'
)


def compact_extraction_schema(target_keys, number_keys, *, excerpts, review_keys=None, numeric_only=()):
    string = {"type": "string"}

    def closed(properties):
        return {"type": "object", "properties": properties, "required": list(properties),
                "additionalProperties": False}

    def key_schema(keys):
        return {"type": "string", "enum": list(keys)} if keys else {"type": "null"}

    def items_schema(items, enabled=True):
        return {"type": "array", "items": items, **({} if enabled else {"maxItems": 0})}

    def atom_schema(blocks, numbers, *, include_source=True):
        sources = [key for key, excerpt in excerpts.items() if excerpt["block"] in blocks]
        return closed({
            **({"source_id": key_schema([*sources, *numbers])} if include_source else {}),
            "claim": string, "subjects": items_schema(string),
            "class": key_schema(COMPACT_SUBTYPES), "why": string,
            "details": items_schema(closed({"field": key_schema(COMPACT_ATOM_DETAILS), "value": string})),
            "relation_anchors": items_schema(key_schema([*excerpts, *number_keys])),
        })

    if numeric_only:
        return closed({"numbers": closed({
            number: {"anyOf": [
                atom_schema(target_keys, [number], include_source=False),
                closed({"decision": key_schema(["metadata", "context_only", "unresolved"]), "reason": string}),
                *([items_schema(atom_schema(target_keys, [number], include_source=False))]
                  if ' ' in number_keys[number].get('token', '') else []),
            ]} for number in number_keys})})
    if review_keys is not None:
        atom = atom_schema(target_keys, number_keys)
        atom["properties"]["source_id"] = string
        atom["properties"]["relation_anchors"] = items_schema(string)
        edits = [closed({"op": key_schema(["add"]), "atom": atom}),
                 closed({"op": key_schema(["unresolved"]), "reason": string}),
                 closed({"op": key_schema(["reject"]), "id": string, "reason": string}),
                 closed({"op": key_schema(["exclude_number"]), "id": string,
                         "decision": key_schema(["metadata", "context_only"]), "reason": string})]
        return closed({"reviews": items_schema(closed({"block": string, "reason": string,
                                                        "edits": items_schema({"anyOf": edits})}))})
    return closed({"reasons": closed(dict.fromkeys(target_keys, string)),
                   "evidence": items_schema(atom_schema(target_keys, number_keys))})


def source_excerpts(text, kind):
    """Return verbatim sentences or table rows with their original offsets."""
    marks = [] if kind in ("table_row", "visual_text", "visual_transcription", "csv_row", "tsv_row") \
        else [match.start() for match in re.finditer("[。！？；]", text)]
    boundaries = [0, *sorted(position + 1 for position in [*marks, *validate.line_ends(text, kind)]), len(text)]
    for start, end in zip(boundaries, boundaries[1:]):
        raw = text[start:end]
        if raw.strip():
            yield start + len(raw) - len(raw.lstrip()), raw.strip()
