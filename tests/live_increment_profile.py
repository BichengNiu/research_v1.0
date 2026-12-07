"""Actual DeepSeek comparison on short, manually transcribed public-source excerpts.

This isolates the increment evaluator, not whole-article extraction. The public
facts/attribution are checked against their linked publications. No API secret
is printed or persisted. Run from the repo: python tests/live_increment_profile.py
"""
import json
import os
import re
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from research_app import workflow as app
from research_app.search import related_candidates
import common
import increments
import retrieve
import validate

# date, publisher, URL, exact short excerpt, period, printed magnitude, expected relation.
CASES = [
    ("2025-04-30", "BEA", "https://www.bea.gov/news/2025/gross-domestic-product-1st-quarter-2025-advance-estimate",
     "Real gross domestic product (GDP) decreased at an annual rate of 0.3 percent in the first quarter of 2025", "2025Q1", "0.3", None),
    ("2025-05-29", "BEA", "https://www.bea.gov/news/2025/gross-domestic-product-second-estimate-corporate-profits-preliminary-estimate-1st-quarter",
     "Real gross domestic product (GDP) decreased at an annual rate of 0.2 percent in the first quarter of 2025", "2025Q1", "0.2", "correction"),
    ("2025-06-26", "BEA", "https://www.bea.gov/news/2025/gross-domestic-product-1st-quarter-2025-third-estimate-gdp-industry-and-corporate-profits",
     "Real gross domestic product (GDP) decreased at an annual rate of 0.5 percent in the first quarter of 2025", "2025Q1", "0.5", "correction"),
    ("2025-06-26", "Reuters", "https://www.reuters.com/world/us/us-first-quarter-gdp-revised-lower-tepid-consumer-spending-2025-06-26/",
     "Gross domestic product decreased at a downwardly revised 0.5% annualized rate last quarter", "2025Q1", "0.5", "duplicate"),
    ("2025-06-26", "AP", "https://apnews.com/article/86d1f15e66c646ac4ce88ffc0a956942",
     "The U.S. economy shrank at a 0.5% annual pace from January through March", "2025Q1", "0.5", "duplicate"),
    ("2025-07-30", "BEA", "https://www.bea.gov/news/2025/gross-domestic-product-2nd-quarter-2025-advance-estimate",
     "Real gross domestic product (GDP) increased at an annual rate of 3.0 percent in the second quarter of 2025", "2025Q2", "3.0", "update"),
]


def publish(root, run, count):
    for index, (_, _, _, quote, _, _, _) in enumerate(CASES[:count]):
        path = root / "sources" / f"{index:02}.txt"
        if not path.exists():
            path.write_text(quote, encoding="utf-8")
    plan = retrieve.plan(root, run)
    books = {}
    for job in plan["jobs"]:
        index = int(Path(job["source"]).stem)
        date, publisher, url, text, period, magnitude, expected = CASES[index]
        title = f"{publisher} {date}"
        books[job["source"]] = {"confirmed": True, "source_type": "webpage",
            "fields": {k: {"value": value, "status": "已确认", "source": "public-source fixture"}
                       for k, value in {"title": title, "publisher": publisher, "date": date, "url": url}.items()}}
        if job["action"] == "reuse":
            continue
        doc = retrieve.read_parse(root/"library", job)
        chunk, = doc["chunks"]
        literal = magnitude + "%" if magnitude + "%" in text else magnitude + " percent"
        vintage = ["advance estimate", "second estimate", "third estimate", "third estimate", "third estimate", "advance estimate"][index]
        direction = "increased" if period == "2025Q2" else "decreased"
        summary = f"BEA {vintage}: US real GDP {direction} {magnitude}% annualized in {period}."
        raw = dict(chunk_id=chunk["chunk_id"], quote=text, quote_start=0, summary=summary, value=magnitude,
                   value_literal=literal, unit="%", value_start=text.index(literal), subjects=["US real GDP"],
                   geography="United States", reference_period=period, indicator="real GDP growth",
                   basis="quarterly annualized rate", qualifier=None, original_institution="BEA",
                   publication_date=date, attribution=f"{publisher} reports BEA {vintage}",
                   information_type="预测/估计数据", information_subtype="估计数据",
                   classification_reason="published estimate", attribute_tags=[], relation_anchors=[])
        atoms = app.attach_candidates([raw], doc, {chunk["chunk_id"]:chunk}, title)
        atom, = atoms.values()
        numeric = validate.number_candidates(doc["chunks"], [atom])
        # Metadata years and any non-claim numbers are explicitly disposed of.
        dispositions = []
        for item in numeric:
            if not item.get("evidence_ids"):
                dispositions.append(dict(start=item["start"], end=item["end"], token=item["token"],
                                         decision="metadata", reason="Reference period, not a separate claim"))
        row = dict(chunk_id=chunk["chunk_id"],
                   first_pass=dict(decision="include", candidates=[atom["id"]], reason="Manually transcribed public fact"),
                   second_pass=dict(decision="include", candidates=[atom["id"]], reason="Matched public release"),
                   final_ids=[atom["id"]], numeric_dispositions=dispositions, unresolved=[])
        bundle = dict(atom_version=validate.ATOM_VERSION, parse_checksum=job["parse_checksum"],
                      retrieval_version=common.RETRIEVE_VERSION, review_method="same_context",
                      review_provenance={"origin": "controlled public-source excerpt fixture"},
                      evidence=[atom], reviews=[row])
        retrieve.commit(root, run, job["key"], bundle)
    return retrieve.finish(root, run, books=books)


def main():
    api_key = os.environ.get("DEEPSEEK_API_KEY")
    if not api_key:
        raise SystemExit("Missing API secret")
    usage = []
    original = app.host.requests.Session.post
    def observed(session, url, *args, **kwargs):
        response = original(session, url, *args, **kwargs)
        if url == app.host.API_URL and response.status_code == 200:
            usage.append(response.json().get("usage", {}))
        return response
    with TemporaryDirectory() as scratch, patch.object(app.host.requests.Session, "post", observed):
        root = Path(scratch)
        (root/"sources").mkdir()
        (root/"library").mkdir()
        publish(root, "before", 1)
        publish(root, "after", len(CASES))
        _, _, atoms, _ = retrieve.read_publication(root, "after")
        start = monotonic()
        def generate(prompt, payload):
            return app.host.model(prompt, payload, api_key=api_key, model_name=app.host.MODEL)
        result = increments.assess(root, "before", "after", generate, related_candidates,
                          invalid_output=(app.host.InvalidModelOutput,))
        elapsed = monotonic()-start
        records = []
        for eid, row in result["decisions"].items():
            idx = int(Path(atoms[eid]["source"]).stem)
            related = [int(Path(atoms[ref["evidence_id"]]["source"]).stem)
                       for ref in row["related_ids"]]
            records.append(dict(publisher=CASES[idx][1], date=CASES[idx][0], url=CASES[idx][2],
                                expected=CASES[idx][-1], actual=row["relation"], reason=row["reason"],
                                increment=row["increment"], related=related, index=idx))
        correct = sum(row["expected"] == row["actual"] for row in records)
        before = len(usage)
        increments.assess(root, "before", "after", generate, related_candidates,
                          invalid_output=(app.host.InvalidModelOutput,))
        assert len(usage) == before, "assessment reuse called the model"
        print("INCREMENT_LIVE " + json.dumps(dict(records=records, correct=correct, total=len(records),
              accuracy=correct/len(records), seconds=elapsed, model_calls=len(usage),
              tokens=sum(u.get("total_tokens", 0) for u in usage), reuse_calls=0,
              metrics=result["metrics"]), ensure_ascii=False), flush=True)
        assert len(records) == len(CASES)-1
        assert correct == len(records), "public-source relation mismatch"
        for row in records:
            idx = row["index"]
            assert not re.search(r"同比|year[- ]on[- ]year|year[- ]over[- ]year|\byoy\b",
                                 row["reason"] + row["increment"], re.I), row
            if idx in (1, 2):
                assert row["related"] == [idx - 1], ("not the latest prior estimate", row)
                for value in (CASES[idx - 1][5], CASES[idx][5]):
                    assert value in row["increment"], ("missing revision value", row)
            elif idx in (3, 4):
                assert row["related"] and set(row["related"]) <= set(range(2, idx)), row
            else:
                assert CASES[idx][5] in row["increment"], ("missing new value", row)
                assert not re.search(r"(?<!\d)0\.[23](?!\d)", row["increment"]), ("superseded estimate", row)


if __name__ == "__main__":
    main()
