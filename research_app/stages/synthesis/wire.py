"""Synthesis wire protocol: transport short numbering."""
from collections import Counter
import json
import re

from research_core import document
from research_app import host
from research_app.stages.synthesis import context as context_mod

REVIEW_EVIDENCE_PROTOCOL = "review-evidence-pool-2"


def pool_review_evidence(payload):
    """Share exact repeated original text and anchors without losing associations."""
    holder = payload.get("input") if isinstance(payload.get("input"), dict) else payload
    evidence = holder.get("evidence")
    if not isinstance(evidence, dict):
        return False
    quotes = Counter(row["quote"] for row in evidence.values()
                     if isinstance(row, dict) and isinstance(row.get("quote"), str))
    anchors = Counter(json.dumps(anchor, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                      for row in evidence.values() if isinstance(row, dict)
                      for anchor in row.get("relation_anchors", []) if isinstance(anchor, dict))
    quote_pool, anchor_pool, quote_ids, anchor_ids = {}, {}, {}, {}
    for row in evidence.values():
        if not isinstance(row, dict):
            continue
        quote = row.get("quote")
        if isinstance(quote, str) and quotes[quote] > 1 and len(quote) > 30:
            if quote not in quote_ids:
                ref = f"Q{len(quote_ids) + 1}"
                quote_ids[quote], quote_pool[ref] = ref, quote
            row["quote_ref"] = quote_ids[quote]
            del row["quote"]
        if isinstance(row.get("relation_anchors"), list):
            shared = []
            for anchor in row["relation_anchors"]:
                key = json.dumps(anchor, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                if isinstance(anchor, dict) and anchors[key] > 1 and len(key) > 20:
                    if key not in anchor_ids:
                        ref = f"A{len(anchor_ids) + 1}"
                        anchor_ids[key], anchor_pool[ref] = ref, anchor
                    shared.append(anchor_ids[key])
                else:
                    shared.append(anchor)
            row["relation_anchors"] = shared
    if quote_pool:
        holder["evidence_quotes"] = quote_pool
    if anchor_pool:
        holder["evidence_anchors"] = anchor_pool
    return bool(quote_pool or anchor_pool)

def compact_synthesis_call(instructions, payload, *, generate):
    """Transport-only aliases; the workflow, checkpoints and publications use full IDs."""
    full = re.compile(r"(?<![A-Za-z0-9_])" + document.EID + r"(?![A-Za-z0-9_])")
    short = re.compile(r"(?<![A-Za-z0-9_])@E[1-9]\d*(?![A-Za-z0-9_])")
    source_text = {"quote", "summary", "value_literal", "text", "statement"}
    ids = set()
    sources = {}
    source_counts = Counter()

    def count_sources(value):
        if isinstance(value, dict):
            if "quote" in value and isinstance(value.get("source"), str):
                source_counts[(value["source"], value.get("report_label"))] += 1
            for item in value.values():
                count_sources(item)
        elif isinstance(value, list):
            for item in value:
                count_sources(item)

    count_sources(payload)

    def walk(value, replace, field=None, *, compact=False):
        if isinstance(value, dict):
            if compact and {"quote", "summary", "id"} <= value.keys():
                value = context_mod.synthesis_evidence_view(value)
            elif compact and field == "increments" and isinstance(value.get("decisions"), dict):
                # A first/new record has no cross-source relation to adjudicate.
                # The complete frozen assessment remains in the request/publication.
                value = {"decisions": {eid: row for eid, row in value["decisions"].items()
                         if row.get("relation") != "new" or row.get("related_ids")}}
            if (compact and "quote" in value and isinstance(value.get("source"), str)
                    and source_counts[(value["source"], value.get("report_label"))] > 1):
                source = {key: value[key] for key in ("source", "report_label") if key in value}
                alias = next((key for key, name in sources.items() if name == source), None)
                if alias is None:
                    alias = f"S{len(sources) + 1}"
                    sources[alias] = source
                value = {key: item for key, item in value.items() if key != "report_label"}
                value["source"] = alias
            result = {}
            for key, item in value.items():
                if (compact and isinstance(item, dict) and item.get("id") == key
                        and {"quote", "summary"} <= item.keys()):
                    item = context_mod.synthesis_evidence_view(item)
                    item.pop("id", None)
                result[replace(key)] = walk(item, replace, key, compact=compact)
            return result
        if isinstance(value, list):
            if compact and field == "relation_anchors":
                value = [{k: v for k, v in item.items() if k not in {"chunk_id", "quote_start", "id"}}
                         if isinstance(item, dict) else item for item in value]
            return [walk(item, replace, field, compact=compact) for item in value]
        if isinstance(value, str) and field not in source_text:
            return replace(value)
        return value

    def collect(value):
        ids.update(full.findall(value))
        return value

    walk(payload, collect)
    if not ids:
        return generate(instructions, payload)
    aliases = {eid: f"@E{i}" for i, eid in enumerate(sorted(ids), 1)}
    reverse = {alias: eid for eid, alias in aliases.items()}

    def encode(value):
        return full.sub(lambda match: aliases[match[0]], value)

    def decode(value):
        # A whole-field ID that lost its E (e.g. "@33") is the same request-local alias.
        if value.startswith("@") and (eid := reverse.get("@E" + value[1:])) is not None:
            return eid
        if full.search(value):
            raise host.InvalidModelOutput("综合模型须使用请求中的短证据编号")
        def resolve(match):
            if match[0] not in reverse:
                raise host.InvalidModelOutput("综合模型使用了未知短证据编号：" + match[0])
            return reverse[match[0]]
        return short.sub(resolve, value)

    shown = walk(payload, encode, compact=True)
    review = (instructions.startswith("Audit reviewed sections for material cross-section")
              or instructions.startswith("COLLABORATION independent review.")
              and isinstance(shown.get("input"), dict) and "article_outline" in shown["input"])
    pooled = pool_review_evidence(shown) if review else False
    if sources:
        names = {}
        for alias, record in sources.items():
            names.setdefault(record["source"], []).append(alias)
        unique = {name: aliases[0] for name, aliases in names.items() if len(aliases) == 1}
        def source_keys(value, field=None):
            if isinstance(value, list):
                return [source_keys(item, field) for item in value]
            if isinstance(value, dict):
                result = {}
                for key, item in value.items():
                    renamed = key
                    if field == "source_context":
                        renamed = unique.get(key, key)
                    elif field == "paragraphs" and isinstance(key, str):
                        for source, alias in unique.items():
                            if key.startswith(source + "#"):
                                renamed = alias + key[len(source):]
                                break
                    result[renamed] = source_keys(item, key)
                return result
            return value
        shown = source_keys(shown)
        shown = dict(shown, evidence_sources=sources)
    source_note = (" Evidence source labels refer to evidence_sources; use the original source name in prose."
                   if sources else "")
    pool_note = (" In the review evidence, quote_ref points to the complete original quote in evidence_quotes; "
                 "string entries in relation_anchors point to complete anchor objects in evidence_anchors. "
                 "Resolve every reference in its enclosing input before judging evidence; IDs retain all associations."
                 if pooled else "")
    response = generate(instructions +
        "\nFor this request, evidence IDs are short strings such as @E1, @E2. "
        "Copy exactly the supplied short IDs in every evidence field or issue reference. "
        "Long E IDs in examples are placeholders; never output them. "
        "Do not insert ID markers into claim text." + source_note + pool_note, shown)
    return walk(response, decode)
