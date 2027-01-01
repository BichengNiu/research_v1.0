"""Synthesis context: evidence views, source paragraphs, capacity and call estimates."""
from collections import defaultdict
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
import re
from typing import Callable

from research_core import common
from research_core import increments
from research_core import information
from research_core import document
from research_app import host
from research_app.stages import selection as selection_mod
from research_app.stages.synthesis import collaboration
from research_app.stages.synthesis import contracts as synthesis_contracts_mod

@dataclass(frozen=True)
class SynthesisContext:
    """What every synthesis stage shares: the frozen task and sources, the request and the model call."""
    task: dict
    evidence: dict
    books: dict
    instructions: str
    payload: dict
    generate: Callable
    root: Path
    previous_large: Path | None = None
    committed: bool = False  # the sections are only checked against their receipt: nothing asked or rewritten

    @property
    def ids(self):
        return list(self.evidence)

    @property
    def zh(self):
        return self.task["language"].lower().startswith("zh")


def restricted_context(payload, subset):
    """The frozen verification and increments context limited to ``subset``, in request order."""
    fields = {}
    if verification := information.restrict_context(payload.get("verification", {}), subset):
        fields["verification"] = verification
    if delta := increments.restrict_context(payload.get("increments", {}), subset):
        fields["increments"] = delta
    return fields


def source_necessary_context(evidence, subset):
    """Same-source context and non-data statements filed under other sections: distinct original text, not citable."""
    sources = {row['source'] for row in subset.values()}
    held = {(row['source'], row['location'], row['quote']) for row in subset.values()}
    rows = {}
    for eid, row in evidence.items():
        place = row['source'], row['location'], row['quote']
        if (eid not in subset and row['source'] in sources and place not in held
                and (row.get('relevance') == 'necessary_context'
                     or row.get('relevance') == 'direct' and row.get('value') is None)):
            rows.setdefault(place, {key: row[key] for key in ('source', 'report_label', 'location', 'quote')
                                    if key in row})
    return list(rows.values())


def source_necessary_evidence(evidence, subset):
    """Selected same-source context with its identity and original location intact."""
    sources = {row['source'] for row in subset.values()}
    return {eid: row for eid, row in evidence.items()
            if eid not in subset and row['source'] in sources
            and (row.get('relevance') == 'necessary_context'
                 or row.get('relevance') == 'direct' and row.get('value') is None)}


def source_paragraphs(evidence, locations=None):
    """Join the distinct selected quotes of each source paragraph in source order.

    Same-chunk relation anchors (such as a table's verbatim header row) are part of that paragraph.
    """
    spans = defaultdict(dict)
    for row in evidence.values():
        quotes = spans[row["source"] + "#" + row["location"]]
        anchors = [anchor for anchor in row.get("relation_anchors") or ()
                   if anchor.get("chunk_id") == row.get("chunk_id")]
        for start, quote in ((row.get("quote_start", 0), row["quote"]),
                             *((anchor["quote_start"], anchor["quote"]) for anchor in anchors)):
            if len(quote) > len(quotes.get(start, "")):
                quotes[start] = quote
    context = {}
    for key, quotes in spans.items():
        if locations is not None and key not in locations:
            continue
        parts, end = [], None
        for start, quote in sorted(quotes.items()):
            if end is not None and start + len(quote) <= end:
                continue
            if end is None:
                parts.append(quote)
            else:
                parts.append(quote[end - start:] if start <= end else "……" + quote)
            end = start + len(quote)
        if len(parts) > 1:
            context[key] = "".join(parts)
    return context


def synthesis_source_context(evidence, books):
    # Source identity is already frozen by selection. Reuse only original, anchored
    # bibliography for selected sources; do not infer metadata from filenames.
    context = {}
    for source in sorted({row["source"] for row in evidence.values()}):
        fields = books[source]["fields"]
        anchored = {}
        for name in ("title", "publisher", "author", "date"):
            field = fields.get(name, {})
            if (field.get("status") == "原件提取" and common.nonempty(field.get("value"))
                    and common.nonempty(field.get("quote")) and host.norm(field["value"])
                    and host.norm(field["value"]) in host.norm(field["quote"])):
                anchored[name] = {key: field[key] for key in ("value", "quote")}
        if anchored:
            context[source] = anchored
    return context


def retained_evidence(candidate):
    """Body evidence an accepted section version cites, and which of it is important."""
    included = {eid for eid, d in candidate["dispositions"].items() if d["status"] == "included"}
    return dict(included=included,
                important={eid for eid in included if candidate["dispositions"][eid]["important"]})


def finding_disclosures(opinions):
    return [f"{collaboration.OPEN_PREFIX}{document.TRACKED_FINDING}{i}】"
            + text.removeprefix(collaboration.OPEN_PREFIX) for i, text in enumerate(opinions, 1)]


def check_finding_disclosures(limitations, disclosures):
    actual = [text for text in limitations
              if text.startswith(collaboration.OPEN_PREFIX + document.TRACKED_FINDING)]
    if len(actual) != len(disclosures) or set(actual) != set(disclosures):
        raise ValueError("终稿未逐条披露全部未决复核意见")


def synthesis_evidence_view(row):
    # Model input only: anchor wording is evidence; storage locators are not.
    return {key: ([{k: v for k, v in anchor.items() if k not in {"chunk_id", "quote_start", "id"}}
                   for anchor in item] if key == "relation_anchors" else item) for key, item in row.items()
            if key not in {"source_hash", "source_id", "claim_id", "chunk_id",
                           "taxonomy_version", "classification_reason", "status", "quote_start", "value_start",
                           "source_block"}
            and (item is not None or key == "value")}


def synthesis_atom_cost(row):
    # Short request IDs and the minimal claim contract substantially reduce output overhead.
    return len(common.canonical(synthesis_evidence_view(row))), 80 + len(row["summary"])


def synthesis_fits(costs, *, overhead=0):
    size, output = overhead, 0
    for row_bytes, row_output in costs:
        size += row_bytes
        output += row_output
    return output <= synthesis_contracts_mod.SYNTHESIS_OUTPUT_TOKENS and size + 4 * output <= synthesis_contracts_mod.SYNTHESIS_INPUT_BYTES


def synthesis_call_estimate(evidence):
    """Estimate the calls of one complete synthesis under the current budgeted flow."""
    rows = list(evidence.values())
    output = sum(80 + len(row.get("summary", "")) for row in rows)
    input_bytes = sum(synthesis_atom_cost(row)[0] for row in rows)
    sections = max(1, -(-len(rows) // synthesis_contracts_mod.SYNTHESIS_EVIDENCE_PER_SECTION),
                   -(-output // 12000), -(-input_bytes // synthesis_contracts_mod.SYNTHESIS_INPUT_BYTES))
    units = min(4, max(1, -(-sections // 3)))
    while units < sections and (output / sections) * (-(-sections // units)) > synthesis_contracts_mod.SYNTHESIS_OUTPUT_TOKENS:
        units += 1
    compact = [dict(index=i, **{k: row[k] for k in
                ("summary", "original_institution", "subjects", "indicator", "reference_period", "value",
                 "unit", "qualifier", "information_type") if k in row and row[k] is not None})
               for i, row in enumerate(rows)]
    batches = sum(1 for _ in selection_mod.selection_batches(compact, max_bytes=90000))
    calls = (1 + batches + sections * (1 + synthesis_contracts_mod.SYNTHESIS_SECTION_REPAIR_RATE) + units * 3 + 4 + 1
             + synthesis_contracts_mod.SYNTHESIS_SEMANTIC_REPAIRS * 2)
    return int(round(calls)), sections


def unit_scoped(value, evidence):
    """Remove other units' evidence IDs from a section request so the model cannot cite them."""
    def foreign(item):
        return isinstance(item, str) and re.fullmatch(document.EID, item) and item not in evidence
    if isinstance(value, dict):
        return {key: unit_scoped(item, evidence) for key, item in value.items() if not foreign(key)}
    if isinstance(value, list):
        return [unit_scoped(item, evidence) for item in value if not foreign(item)]
    if isinstance(value, str):
        # Feedback text (e.g. global audit problems) may name other units' IDs; keep the meaning, not the ID.
        return re.sub(rf"(?<![0-9A-Za-z]){document.EID}(?![0-9a-f])",
                      lambda match: match[0] if match[0] in evidence else "其他章节证据", value)
    return value


def related_candidates(subset, evidence):
    """Context only: candidate evidence outside a review unit that states a value the unit also states."""
    values = {row["value_literal"] for row in subset.values() if common.nonempty(row.get("value_literal"))}
    return {eid: {key: row[key] for key in ("summary", "original_institution", "indicator", "reference_period",
                                            "value", "unit", "location") if row.get(key) is not None}
            for eid, row in islice(((eid, row) for eid, row in evidence.items()
                                    if eid not in subset and row.get("value_literal") in values),
                                   synthesis_contracts_mod.RELATED_CANDIDATE_LIMIT)}


def global_audit_evidence(evidence, cited_ids):
    """All candidates with locations; cited evidence carries its complete original quote."""
    return {eid: {k: row[k] for k in ("summary", "source", "original_institution", "value", "unit",
                  "reference_period", "qualifier", "information_type", "attribution", "relation_anchors",
                  "indicator", "subjects", "geography", "basis", "publication_date", "location")
                  if k in row and row[k] is not None}
                  | ({"quote": row["quote"]} if eid in cited_ids else {})
            for eid, row in evidence.items()}


def source_evidence_context(evidence, cited_ids):
    """Model evidence context with source locations for abstract and limitation review."""
    result = global_audit_evidence(evidence, cited_ids)
    for eid, row in result.items():
        if evidence[eid].get('location') is not None:
            row['location'] = evidence[eid]['location']
    return result


def opinion_context(units, evidence):
    """Body statements with their evidence IDs, and the bounded original text of every evidence item they cite."""
    statements = [dict(id=unit["id"], text=unit["statement"], evidence_ids=unit["evidence_ids"]) for unit in units]
    cited = sorted({eid for unit in units for eid in unit["evidence_ids"]})
    return statements, {eid: {k: evidence[eid][k] for k in ("summary", "original_institution", "indicator",
                              "reference_period", "value", "unit", "publication_date", "location")
                              if evidence[eid].get(k) is not None}
                        | {"quote": evidence[eid]["quote"][:synthesis_contracts_mod.SEMANTIC_QUOTE_LIMIT]} for eid in cited}
