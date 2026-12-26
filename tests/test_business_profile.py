"""Focused business-unit benchmarks. No external AI, network, or live data.

The gold answers are manually specified; simulated reviewers deliberately identify
injected errors. These tests measure engineering correctness and repair paths,
not the accuracy of a real model.
"""
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from threading import Lock
from time import perf_counter, sleep
import json
import os
import unittest
from unittest.mock import patch

from research_app import jobs as jobs_mod
from research_app import chatgpt
from research_core import common
from research_app import host
from research_core import analyze
from research_core import ingest
from research_core import selection
from research_core import document
from research_app.stages import analysis as analysis_mod
from research_app.stages import selection as selection_mod
from research_app.stages.synthesis import pipeline as pipeline_mod
from research_core import retrieve
from research_core import validate
from research_app.stages.extraction import batches as batches_mod, contracts as contracts_mod
from research_app import calls as calls_mod, intake as intake_mod, projects as projects_mod
import test_atom_workflow as atom_fixture
import test_synthesize as synthesis_fixture
import test_analyze as analysis_fixture
from word_fixture import word_fixture

DELAY = .035
GOLD = {
    "The UAE reported higher oil output.": "事实事件",
    "The authors expect tourism demand to improve.": "观点判断",
    "The authors attribute the higher output to relaxed quotas.": "分析解释",
    "Oil output | 4%": "事实数据",
}


class SimulatedModel:
    def __init__(self, respond, delay=DELAY):
        self.respond = respond
        self.delay = delay
        self.lock = Lock()
        self.calls = 0
        self.bytes = 0
        self.output_bytes = 0
        self.active = 0
        self.peak = 0

    def __call__(self, prompt, payload):
        size = len(prompt.encode("utf-8")) + len(common.canonical(payload))
        with self.lock:
            self.calls += 1
            self.bytes += size
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            sleep(self.delay)
            result = self.respond(prompt, payload)
            with self.lock:
                self.output_bytes += len(common.canonical(result))
            return result
        finally:
            with self.lock:
                self.active -= 1

    def metrics(self):
        return dict(model_calls=self.calls, input_bytes=self.bytes, output_bytes=self.output_bytes, peak=self.peak)


def metric(name, elapsed, **fields):
    print("BUSINESS_PROFILE " + json.dumps(dict(unit=name, elapsed_ms=round(elapsed * 1000, 2),
                                                  **fields), ensure_ascii=False), flush=True)


def timed(name, fn, model=None, **fields):
    start = perf_counter()
    result = fn()
    metric(name, perf_counter() - start, **(model.metrics() if model else {}), **fields)
    return result


def scores(expected, actual):
    tp = len(expected & actual)
    fp = len(actual - expected)
    fn = len(expected - actual)
    return dict(tp=tp, fp=fp, fn=fn, precision=tp / (tp + fp) if tp + fp else 0,
                recall=tp / (tp + fn) if tp + fn else 0)


def peer(prompt, data, *, issue=None, revised=None):
    if prompt.startswith("COLLABORATION independent"):
        return {"issues": [issue] if issue and "source fidelity" in prompt else []}
    if prompt.startswith("COLLABORATION cross"):
        return {"opinions": {key: {"status": "support", "reason": "Fixture source check"}
                             for key in data["issues"]}}
    if prompt.startswith("COLLABORATION main"):
        return {"result": revised(data), "decisions": {
            key: {"status": "accept", "reason": "Fixture source correction"}
            for key in data["issues"]}}
    if prompt.startswith("COLLABORATION targeted"):
        return {"checks": {key: {"status": "resolved", "reason": "Fixture source check"}
                           for key in data["issues"]}, "regressions": []}
    raise AssertionError("Unexpected model call: " + prompt[:80])


class BusinessProfile(unittest.TestCase):
    def setUp(self):
        self.raw_word = atom_fixture.word_document()
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(patch.dict(os.environ, {"RESEARCH_DATA_DIR": self.tmp.name,
                                                  "RESEARCH_RETRIEVAL_WORKERS": "4"}))
        # Fail closed if a stage accidentally invokes an external model or public lookup.
        for module, name in ((host, "model"), (host, "lookup"),
                             (chatgpt, "generate"), (chatgpt, "transcribe_image"), (host, "public_html")):
            self.enterContext(patch.object(module, name, side_effect=AssertionError("External AI/lookup forbidden")))

    def create(self, uploads):
        return atom_fixture.staged_project("profile", "Synthetic test", uploads, False)

    def test_01_ingestion_parse_and_metadata(self):
        raw = atom_fixture.word_document()
        folder = timed("upload", lambda: self.create([("report.docx", raw),
            ("bibliography.txt", b"Annual report\nInstitution A")]), documents=2)
        source = "sources/001.docx"
        doc = timed("parse_cold", lambda: intake_mod.parsed_upload(folder, source, persist=True), documents=1)
        expected = set(GOLD) | {"Indicator | Year-over-year change", "Note: Growth excludes condensate."}
        actual = {row["text"] for row in doc["chunks"]}
        self.assertEqual(actual, expected)
        self.assertEqual(doc["parse_status"], "parsed")
        warm = []
        with patch.object(ingest, "parse_document", side_effect=AssertionError("Unexpected reparse")):
            for _ in range(5):
                start = perf_counter()
                cached = intake_mod.parsed_upload(folder, source)
                warm.append(perf_counter() - start)
                self.assertEqual(cached, doc)
        metric("parse_warm_median", median(warm), repeats=5, **scores(expected, actual))
        before = projects_mod.read_project(folder)
        with self.assertRaisesRegex(ValueError, "内容完全相同"):
            self.create([("a.docx", raw), ("b.docx", raw)])
        self.assertEqual(projects_mod.read_project(folder), before)
        state = projects_mod.read_project(folder)
        def metadata(prompt, data):
            if prompt.startswith("COLLABORATION"):
                return peer(prompt, data)
            by_text = {row["text"]: row for row in data["blocks"]}
            if "Annual report" not in by_text:
                return {"fields": {}}
            fields = {key: dict(value=value, quote=value, chunk_id=by_text[value]["chunk_id"])
                      for key, value in (("title", "Annual report"), ("author", "Institution A"))}
            fields["date"] = dict(value="2030", quote="2030", chunk_id=by_text["Annual report"]["chunk_id"])
            return {"fields": fields, "source_type": "report"}
        transport = SimulatedModel(metadata)
        timed("bibliography", lambda: intake_mod.bibliography(folder, state, calls_mod.bounded(transport)),
              transport, documents=2)
        fields = state["books"]["sources/002.txt"]["fields"]
        actual = {(key, row["value"]) for key, row in fields.items()}
        expected = {("title", "Annual report"), ("author", "Institution A")}
        self.assertEqual(actual, expected)
        self.assertTrue(state["books"]["sources/002.txt"]["confirmed"])
        metric("bibliography_accuracy", 0, **scores(expected, actual), unsupported_field_rejected=1)

    def catalog(self, omit=False):
        fixture = atom_fixture.AtomWorkflow()
        folder = self.create([("report.docx", self.raw_word)])
        state = projects_mod.read_project(folder)
        state.update(retrieve_run="catalog", feedback=[], correct=[])
        omitted = "The UAE reported higher oil output."
        def respond(prompt, data):
            result = fixture.extraction(prompt, data)
            if "extraction pass" in prompt:
                if omit:
                    result["evidence"] = [row for row in result["evidence"] if row["quote"] != omitted]
            elif omit:
                item = next(row for row in fixture.extraction("extraction pass",
                    {"target": data["chunks"], "adjacent": data["adjacent"]})["evidence"] if row["quote"] == omitted)
                cid = item.pop("chunk_id")
                result["reviews"][cid]["add"] = [item]
            return result
        transport = SimulatedModel(respond)
        start = perf_counter()
        with patch.object(retrieve, "load_plan", wraps=retrieve.load_plan) as load_plan:
            batches_mod.retrieve_job(folder, state, calls_mod.bounded(transport))
        self.assertEqual(load_plan.call_count, 1)  # finish checks the frozen plan; each submit reuses it.
        elapsed = perf_counter() - start
        _, audit, atoms, _ = retrieve.read_publication(folder, "catalog")
        actual = {(row["quote"], row["information_type"]) for row in atoms.values()}
        expected = set(GOLD.items())
        self.assertEqual(actual, expected)
        number, = [row for row in atoms.values() if row["value"] is not None]
        self.assertEqual((number["value"], number["unit"], number["value_literal"]), ("4", "%", "4%"))
        self.assertEqual(len(number["relation_anchors"]), 2)
        self.assertEqual(audit["status"], "provisional")
        before = expected - {(omitted, GOLD[omitted])} if omit else expected
        metric("atom_repair" if omit else "atom_clean", elapsed, **transport.metrics(),
               initial=scores(expected, before), final=scores(expected, actual), numeric_exact=1,
               relation_anchors=2)
        self.assertEqual(transport.calls, 2)
        return folder, state, atoms

    def test_02_atom_extraction_repair_and_reuse(self):
        folder, state, atoms = self.catalog()
        _, _, repaired = self.catalog(omit=True)
        self.assertEqual(set(atoms), set(repaired))
        state["retrieve_run"] = "catalog-reuse"
        timed("atom_catalog_reuse", lambda: batches_mod.retrieve_job(folder, state,
              lambda *_: self.fail("Accepted catalog must not call AI")), model_calls=0)
        self.assertEqual(retrieve.read_publication(folder, "catalog-reuse")[2], atoms)

    def test_03_selection(self):
        folder, _, atoms = self.catalog()
        expected = {eid for eid, atom in atoms.items() if atom["information_type"] != "观点判断"}
        wrong = next(eid for eid, atom in atoms.items() if atom["information_type"] == "观点判断")
        omitted = next(eid for eid, atom in atoms.items() if atom["information_type"] == "事实事件")
        initial = (expected - {omitted}) | {wrong}
        def respond(prompt, data):
            self.assertIn("Select evidence", prompt)
            correct = expected if "first" in data else initial
            ids = list(atoms)
            decisions = {row["id"]: dict(role="direct" if ids[int(row["id"])] in correct else "exclude",
                                         reason="Compared against the research question") for row in data["atoms"]}
            if "first" in data:
                delta = {"decisions": {
                    eid: decision if data["first"][eid] != decision else None
                    for eid, decision in decisions.items()}}
                self.assertLess(len(common.canonical(delta)), len(common.canonical({"decisions": decisions})))
                return delta
            return {"decisions": decisions}
        request = dict(run="selection",objective="Oil output and its causes; exclude tourism")
        transport = SimulatedModel(respond)
        policy = selection_mod.selection_policy(None)
        start = perf_counter()
        decisions, receipts = selection_mod.review_selection(folder,request,calls_mod.bounded(transport),atoms,{},policy)
        elapsed = perf_counter() - start
        selected = selection.selected_atoms(atoms,decisions)
        self.assertEqual(set(selected), expected)
        self.assertEqual(transport.calls, 2)
        self.assertEqual(set(decisions), set(atoms))
        selection.validate_receipts(receipts,decisions)
        metric("selection_repair", elapsed, **transport.metrics(),
               initial=scores(expected, initial), final=scores(expected, set(selected)))
        timed("selection_reuse", lambda: selection_mod.review_selection(folder,request,
              lambda *_: self.fail("Completed review must not call AI"),atoms,{},policy), model_calls=0)

    def test_04_synthesis_analysis_and_publication(self):
        folder = synthesis_fixture.project(Path(self.tmp.name) / "fixed")
        timed("fixture_catalog_and_selection", lambda: synthesis_fixture.retrieval(folder, "r"),
              model_calls=0)
        _, evidence = document.upstream(folder, "r")
        gold = {"机构A预计2026年石油GDP增长6.5%。", "机构B预计2026年石油GDP增长7.2%。",
                "机构A认为石油增产是增长动力。", "机构B认为生产配额放宽促进产出增长。"}
        self.assertEqual({row["quote"] for row in evidence.values()}, gold)
        candidate, markdown = synthesis_fixture.candidate(evidence)
        books = {row["source"]: {"fields": {}} for row in evidence.values()}
        state = dict(retrieve_run="r", synth_run="s", task=synthesis_fixture.TASK,
                     feedback=[], frozen_books=books, history=[])
        def writer(prompt, data):
            if prompt.startswith("COLLABORATION"):
                return peer(prompt, data)
            self.assertIn("Synthesize all evidence", prompt)
            return synthesis_fixture.model_draft(candidate, markdown)
        transport = SimulatedModel(synthesis_fixture.section_model(writer))
        timed("synthesis_draft", lambda: pipeline_mod.synthesis_job(folder, state, calls_mod.bounded(transport)),
              transport, evidence_count=4)
        actual = {row["statement"] for row in projects_mod.read(folder / "output/.synthesize-s/candidate.json")["units"]}
        self.assertEqual(actual, gold)
        metric("synthesis_claims", 0, **scores(gold, actual))
        timed("synthesis_publish", lambda: pipeline_mod.publish(folder, state, None), model_calls=0)
        self.assertEqual(state["phase"], "published")
        state = dict(analysis_run="a", analysis_request=dict(retrieve_run="r", synthesis_run=None,
                     task=analysis_fixture.TASK_A), analysis_revision=0)
        def analyst(prompt, data):
            if prompt.startswith("COLLABORATION"):
                return peer(prompt, data)
            if "Only return an object with directions" in prompt:
                direction = dict(question="为何增长？", value="解释", hypothesis="候选机制", method="ACH",
                                 gap="缺实际数据", limitation="合成资料", evidence_ids=[next(iter(evidence))])
                return dict(directions=[direction], recommendation="建议研究机制",
                            proposal=analysis_fixture.CONTRACT, next_question=None, gaps=["缺统计"])
            return analysis_fixture.valid_candidate(evidence)
        transport = SimulatedModel(analyst)
        timed("analysis_dialogue", lambda: analysis_mod.analysis_dialogue_job(folder, state, calls_mod.bounded(transport)),
              transport)
        transport = SimulatedModel(analyst)
        timed("analysis_execute_publish", lambda: analysis_mod.analysis_execute_job(folder, state, calls_mod.bounded(transport)),
              transport)
        self.assertEqual(state["phase"], "analysis_published")
        timed("analysis_verify", lambda: self.assertEqual(analyze.verify(folder, "a")["status"], "provisional"),
              model_calls=0)
        # A structurally valid-looking but ungrounded judgment must fail the deterministic gate.
        malformed = analysis_fixture.valid_candidate(evidence)
        malformed["judgments"][0]["supporting_evidence"] = ["invented-id"]
        with self.assertRaises(ValueError):
            analyze.validate_candidate(malformed, evidence)

    def test_05_same_corpus_concurrency_experiment(self):
        # Compare the production scheduler with identical inputs and fixed model latency.
        fixture = atom_fixture.AtomWorkflow()
        uploads = [(f"{i}.txt", f"Oil output increased in region {letter}.".encode())
                   for i, letter in enumerate("ABCD")]
        gold = {raw.decode() for _, raw in uploads}
        def trial(workers):
            folder = self.create(uploads)
            def respond(prompt, data):
                if prompt.startswith("COLLABORATION"):
                    return peer(prompt, data)
                return fixture.extraction(prompt, data)
            transport = SimulatedModel(respond)
            generate = calls_mod.bounded(transport)
            start = perf_counter()
            state = projects_mod.read_project(folder)
            state.update(retrieve_run="profile", feedback=[], correct=[])
            with patch.dict(os.environ, {"RESEARCH_RETRIEVAL_WORKERS": str(workers)}):
                batches_mod.retrieve_job(folder, state, generate)
            _, audit, atoms, _ = retrieve.read_publication(folder, "profile")
            elapsed = perf_counter() - start
            self.assertEqual(audit["status"], "provisional")
            self.assertEqual({row["quote"] for row in atoms.values()}, gold)
            self.assertEqual(transport.calls, 8)
            return elapsed, transport.metrics(), atoms
        serial, parallel = [], []
        for _ in range(3):
            a, b, sa = trial(1)
            c, d, pa = trial(4)
            self.assertEqual(sa, pa)
            serial.append(a)
            parallel.append(c)
        metric("same_corpus_serial_median", median(serial), **b, repeats=3, evidence_count=4)
        metric("same_corpus_parallel_median", median(parallel), **d, repeats=3, evidence_count=4,
               identical_results=True, speedup=round(median(serial)/median(parallel), 3))
        self.assertEqual(b["peak"], 1)
        self.assertEqual(d["peak"], 4)

    def test_06_numeric_validation_matrix(self):
        text = "GDP growth 4.3%"
        cases = [
            ("4.3", "%", "4.3%", True),
            ("4.2", "%", "4.3%", False),
            ("-4.3", "%", "4.3%", False),
            # The unit is the model's judgement; only the printed number is checked here.
            ("4.3", "美元", "4.3%", True),
            ("4.3", "unknown", "4.3%", True),
            ("3", "%", "3%", False),
            ("4.3", "%", "4.3", True),
        ]
        start = perf_counter()
        correct = false_accept = false_reject = 0
        for _ in range(100):
            for value, unit, literal, allowed in cases:
                problems = []
                atom = dict(value=value, unit=unit, value_literal=literal,
                            value_start=text.index(literal), qualifier=None, relation_anchors=[])
                validate.check_numeric(atom, text, 0, len(text), problems.append, "paragraph")
                valid = not problems
                correct += valid == allowed
                false_accept += valid and not allowed
                false_reject += allowed and not valid
        elapsed = perf_counter() - start
        metric("numeric_validation", elapsed, cases=len(cases), repetitions=100,
               correct=correct, false_accept=false_accept, false_reject=false_reject, model_calls=0)
        self.assertEqual(correct, len(cases) * 100)
        self.assertEqual((false_accept, false_reject), (0, 0))

    def test_07_formats_visual_and_ui(self):
        from io import BytesIO
        from openpyxl import Workbook
        from test_streamlit_workflow import StreamlitWorkflow
        html = b'<article><h1>Report</h1><table><tr><td>1,200</td><td>3</td></tr></table></article>'
        def parse_html():
            doc = ingest.parse_document(html, "sources/a.html")
            validate.validate_parse(doc)
            self.assertEqual(doc["parse_status"], "parsed")
            self.assertEqual(doc["chunks"][1]["text"], '"1,200",3')
        timed("parse_html", parse_html, model_calls=0)
        workbook = Workbook()
        workbook.active.title = "Production"
        workbook.active.append(["Output", 1200])
        workbook.create_sheet("Forecast").append(["Forecast", "=1+2"])
        raw = BytesIO()
        workbook.save(raw)
        def parse_xlsx():
            doc = ingest.parse_document(raw.getvalue(), "sources/a.xlsx")
            validate.validate_parse(doc)
            self.assertEqual(doc["parse_status"], "partial")
            self.assertEqual(doc["chunks"][0]["location"], "Production!A1:B1")
            self.assertIn("Forecast!B1", doc["issues"][0])
        timed("parse_xlsx_formula_gate", parse_xlsx, model_calls=0)
        raw_doc = StreamlitWorkflow.image_document()
        folder = self.create([("image.docx", raw_doc)])
        state = projects_mod.read_project(folder)
        source = state["sources"][0]["source"]
        document = timed("visual_parse_unconfirmed", lambda: intake_mod.parsed_upload(folder, source, persist=True),
                         model_calls=0)
        self.assertNotEqual(document["parse_status"], "parsed")
        self.assertEqual(len(document["visuals"]), 2)
        texts = ["Industry | GDP growth\nRetail | 6%", "Unit: percent"]
        mapping = {common.digest(raw): text for (_, raw), text in zip(ingest.images(raw_doc), texts, strict=True)}
        def transcribe(raw, **_settings):
            sleep(DELAY)
            return mapping[common.digest(raw)]
        with patch.dict(os.environ, {"RESEARCH_LOCAL_DEV": "1"}), patch.object(
            chatgpt, "transcribe_image", side_effect=transcribe
        ) as call:
            state.update(provider="chatgpt", ai_settings=projects_mod.resolve_ai_settings("chatgpt"))
            timed("visual_transcription", lambda: intake_mod.bibliography(folder, state, lambda *_: {"fields": {}}),
                  model_calls=2)
            self.assertEqual(call.call_count, 2)
            self.assertCountEqual([row["draft"] for row in state["books"][source]["images"]], texts)
        adapter = {"source_hash": state["sources"][0]["hash"], "images": [
            dict(location=meta["location"], media_hash=meta["media_hash"], status="transcribed",
                 method="visual_transcription", review_note="Verified synthetic fixture", text=text)
            for (meta, _), text in zip(ingest.images(raw_doc), texts, strict=True)
        ]}
        checked = timed("visual_confirmed_parse", lambda: intake_mod.parsed_upload(folder, source, adapter, persist=True),
                        model_calls=0)
        self.assertEqual(checked["parse_status"], "parsed")
        self.assertTrue(all(row["resolved"] for row in checked["visuals"]))
        # Exercise the existing focused UI test (including its setup) in isolation.
        # This measures the full test wall time, not a browser rendering benchmark.
        case = StreamlitWorkflow("test_workbench_and_project_steps_render")
        result = unittest.TestResult()
        timed("ui_module_navigation_test", lambda: case.run(result), model_calls=0)
        self.assertTrue(result.wasSuccessful(), (result.errors, result.failures))

    def test_large_visual_is_split_with_shared_header_and_exact_offsets(self):
        from test_streamlit_workflow import StreamlitWorkflow
        raw = StreamlitWorkflow.image_document()
        images = ingest.images(raw)
        text = "Indicator | Percent\n" + "".join(f"Series {i} | {i}%\n" for i in range(220))
        adapter = {"source_hash": common.digest(raw), "images": [
            dict(location=meta["location"], media_hash=meta["media_hash"], method="visual_transcription",
                 review_note="Fixture", status="transcribed", text=text if i==0 else "Other picture")
            for i,(meta,_) in enumerate(images)]}
        doc = ingest.parse_document(raw, "sources/large.docx", adapter)
        validate.validate_parse(doc)
        loc=images[0][0]["location"]
        parts=[row for row in doc["chunks"] if common.visual_location(row["location"])==loc]
        self.assertGreater(len(parts), 1)
        self.assertEqual("".join(row["text"] for row in parts), text)
        self.assertTrue(all(len(row["text"]) <= 2500 and len(validate.numeric_spans(row)) <= 96 for row in parts))
        contexts = {chunk["chunk_id"]: group + adjacent for _,_,group,adjacent in batches_mod.batch_context(doc["chunks"])
                    for chunk in group}
        self.assertTrue(all(parts[0]["chunk_id"] in {row["chunk_id"] for row in contexts[part["chunk_id"]]} for part in parts[1:]))
        for index, part in enumerate(parts):
            visible = {row["chunk_id"] for row in contexts[part["chunk_id"]]}
            self.assertTrue({row["chunk_id"] for row in parts[max(0, index-1):index+2]} <= visible)
        # Render the actual original image for a claim located in a later segment.
        from research_core.report import render
        evidence=[]
        for i,chunk in enumerate((parts[0],parts[-1]),1):
            line=chunk["text"].splitlines()[0]
            evidence.append(dict(id="E"+str(i)*24, chunk_id=chunk["chunk_id"], source=doc["source"],
                      source_hash=doc["source_hash"], location=chunk["location"], quote=line, quote_start=0,
                      summary=line, information_type="事实数据", information_subtype="水平数据", relation_anchors=[]))
        with TemporaryDirectory() as scratch:
            path=Path(scratch)/"large.docx"
            path.write_bytes(raw)
            html,audit=render({doc["source"]:doc},evidence,{doc["source"]:path},
                              {"status":"provisional"},source_hashes={doc["source"]:doc["source_hash"]})
            self.assertEqual(audit["report_status"],"passed",audit["issues"])
            self.assertEqual(html.count('alt="原始嵌入图表"'),1)
            self.assertIn("查看同一原图",html)

    def test_explicit_distant_caption_reference_keeps_targeted_context(self):
        lines = ["图1：原油产量（万桶）"] + [f"无关背景段落{i}" for i in range(60)] + ["具体趋势参见图1。"]
        document = ingest.parse_document("\n".join(lines).encode(), "sources/reference.txt")
        chunks = document["chunks"]
        target = chunks[-1]["chunk_id"]
        with patch.object(contracts_mod, "ATOM_OUTPUT_TOKENS", 1400):
            group, adjacent = next((group, adjacent) for _, _, group, adjacent in batches_mod.batch_context(chunks)
                                   if any(row["chunk_id"] == target for row in group))
        visible = {row["chunk_id"] for row in group + adjacent}
        self.assertIn(chunks[0]["chunk_id"], visible)
        self.assertNotIn(chunks[20]["chunk_id"], visible)
        self.assertLess(len(visible), len(chunks))

    def test_09_real_word_batch_replay(self):
        qa = jobs_mod.ROOT / "tests" / "fixtures"
        adapters = qa / "word-visuals.json"
        original = common.read_json(qa / "word-annotations.json")
        gold = {row["id"]: row for row in original["evidence"]}
        reviews = {row["chunk_id"]: row for row in original["reviews"]}
        source, raw = word_fixture()
        omitted = next(row["id"] for row in gold.values() if row["value"] is None)

        def trial(limits):
            with TemporaryDirectory() as scratch:
                folder = Path(scratch)
                path = folder / source
                path.parent.mkdir(parents=True)
                path.write_bytes(raw)
                plan = retrieve.plan(folder, "word", adapter_path=adapters)
                job, = plan["jobs"]
                document = retrieve.read_parse(folder / "library", job)
                self.assertEqual(len(document["chunks"]), 83)

                def respond(prompt, payload):
                    first = "extraction pass" in prompt
                    target = payload["target" if first else "chunks"]
                    ids = {row["chunk_id"] for row in target}
                    visible = ids | {row["chunk_id"] for row in payload["adjacent"]}
                    # Replay only anchors visible to the model; the historical fixture
                    # contains two distant cross-image relations outside batch context.
                    def raw_atom(row):
                        return dict(row, relation_anchors=[anchor for anchor in row["relation_anchors"]
                                                           if anchor["chunk_id"] in visible])
                    if first:
                        return dict(reasons={cid: "Fixture first pass" for cid in ids},
                                    evidence=[raw_atom(row) for eid, row in gold.items()
                                              if row["chunk_id"] in ids and eid != omitted])
                    result = {cid: dict(reason="Fixture review", reject={}, add=[], numbers={}, unresolved=[])
                              for cid in ids}
                    if gold[omitted]["chunk_id"] in ids:
                        result[gold[omitted]["chunk_id"]]["add"].append(raw_atom(gold[omitted]))
                    for index, token in payload["numeric_tokens"].items():
                        if token["evidence_ids"]:
                            continue
                        cid = token["chunk_id"]
                        known = {(row["start"], row["end"]): row for row in reviews[cid]["numeric_dispositions"]}
                        # Numbers the historical fixture never listed (names, thresholds) are set aside as labels.
                        row = known.get((token["start"], token["end"]),
                                        dict(decision="metadata", reason="Label."))
                        result[cid]["numbers"][index] = {key: row[key] for key in ("decision", "reason")}
                    return {"reviews": result}

                model = SimulatedModel(respond, delay=.1)
                with patch.multiple(contracts_mod, ATOM_INPUT_BYTES=limits[0], ATOM_OUTPUT_TOKENS=limits[1]):
                    batches = len(list(batches_mod.batch_context(document["chunks"])))
                    start = perf_counter()
                    bundle = atom_fixture.extract_bundle(document, job, [], folder / "checkpoints",
                        calls_mod.bounded(model), report_label="Word fixture",
                        on_progress=lambda *args, **kwargs: None)
                    retrieve.commit(folder, "word", job["key"], bundle)
                    retrieve.finish(folder, "word")
                    elapsed = perf_counter() - start
                _, audit, atoms, _ = retrieve.read_publication(folder, "word")
                self.assertEqual(audit["status"], "provisional")
                self.assertEqual(set(atoms), set(gold))
                self.assertEqual(len(bundle["reviews"]), 83)
                for eid, row in atoms.items():
                    for field in ("quote", "summary", "value", "unit", "information_type", "information_subtype"):
                        self.assertEqual(row[field], gold[eid][field], (eid, field))
                self.assertEqual(model.calls, batches * 2)
                metric("word_replay", elapsed, batches=batches, chunks=83, evidence=len(atoms),
                       **model.metrics(), **scores(set(gold), set(atoms)))
                return batches, model.calls, model.bytes, elapsed

        baseline = trial((contracts_mod.ATOM_INPUT_BYTES, 2200))
        optimized = trial((contracts_mod.ATOM_INPUT_BYTES, contracts_mod.ATOM_OUTPUT_TOKENS))
        self.assertLess(optimized[0], baseline[0])
        self.assertLess(optimized[2], baseline[2])
        metric("word_replay_comparison", optimized[3], baseline_batches=baseline[0],
               optimized_batches=optimized[0], baseline_calls=baseline[1], optimized_calls=optimized[1],
               baseline_bytes=baseline[2], optimized_bytes=optimized[2],
               baseline_ms=round(baseline[3]*1000, 2), speedup=round(baseline[3]/optimized[3], 3))

    def test_08_public_search_capture_and_privacy(self):
        folder = synthesis_fixture.project(Path(self.tmp.name) / "web")
        state = dict(online=True, provider="chatgpt", ai_settings=projects_mod.resolve_ai_settings("chatgpt"), analysis_web_query="UAE public statistics",
                     analysis_return_phase="analysis_review", phase="analysis_search_queued", private="SECRET")
        search = {"results": [dict(title="Source", url="https://example.com/report", reason="Fixture")]}
        def fake_search(_prompt, payload, **options):
            self.assertEqual(payload, {"public_query": "UAE public statistics"})
            self.assertTrue(options["public_search"])
            sleep(DELAY)
            return search
        with patch.object(chatgpt, "local_mode", return_value=True), patch.object(chatgpt, "check_login") as login, patch.object(
                chatgpt, "generate", side_effect=fake_search) as call:
            timed("public_search_mock", lambda: analysis_mod.analysis_search_job(folder, state, None), model_calls=1)
            self.assertEqual(call.call_count, 1)
            login.assert_called_once()
            self.assertEqual(state["analysis_web_results"], search["results"])
        url = "https://example.com/report"
        raw = b'<html lang="en"><head><meta property="og:site_name" content="Example"/></head><body><article><h1>Public report</h1><p>Sample public research text. This complete synthetic report describes public statistical methodology, annual production estimates, data collection procedures, definitions, coverage, time periods, limitations, and revisions. It explains how published estimates can be compared over time and why the original data must be checked before using these estimates in a research report. The text is exclusively a testing fixture and makes no claim about any actual economy.</p></article></body></html>'
        state = dict(online=True, sources=[dict(source="sources/a.txt", label="a",
                     hash=common.file_digest(folder / "sources/a.txt")[0])], books={},
                     analysis_web_url=url, analysis_run="a", phase="analysis_web_queued",
                     history=[], feedback=[])
        with patch.object(host, "public_html", return_value=(raw, url, {"status": 200})) as fetch:
            timed("public_capture_mock", lambda: analysis_mod.analysis_web_job(folder, state, None), model_calls=0)
            self.assertEqual(fetch.call_count, 1)
        self.assertEqual(state["phase"], "bibliography_review")
        source = state["sources"][-1]["source"]
        self.assertEqual(intake_mod.parsed_upload(folder, source)["web"]["url"], url)
        self.assertFalse(state["books"][source]["confirmed"])
        state.update(analysis_web_url="https://example.com/preview", analysis_run="b")
        before = list(state["sources"])
        def incomplete():
            with patch.object(host, "public_html", return_value=(
                    b"<html><h1>Preview</h1></html>", state["analysis_web_url"], {})):
                with self.assertRaises(ValueError):
                    analysis_mod.analysis_web_job(folder, state, None)
            self.assertEqual(state["sources"], before)
        timed("incomplete_web_block", incomplete, model_calls=0)
