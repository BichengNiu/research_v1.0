"""Readable exports reuse accepted reports and the installed PDF engine."""
import unittest

import pymupdf
from research_core import report


class ReportExports(unittest.TestCase):
    def test_evidence_report_preserves_reference_and_quote(self):
        atom = dict(id="E001", summary="石油经济增长 6.5%", source="sources/fixture.txt",
                    location="line:1", quote="2026年增长6.5%", information_type="预测/估计数据")
        page = report.evidence_report([atom], {"sources/fixture.txt": "经济报告"}, "provisional")
        md = report.report_markdown(page).decode("utf-8")
        for value in ("暂定通过", "经济报告", "E001", "2026年增长6.5%"):
            self.assertIn(value, md)
        with self.assertRaises(ValueError):
            report.evidence_report([atom], {}, "blocked")
        with pymupdf.open(stream=report.report_pdf(page), filetype="pdf") as pdf:
            text = "".join(page.get_text().replace(" ", "").replace("\n", "") for page in pdf)
            for value in ("暂定通过", "经济报告", "E001", "2026年增长6.5%"):
                self.assertIn(value, text)

    def test_table_and_long_report_paginate(self):
        page = ("<html><body><main><h1>研究报告</h1><table><tr><th>机构</th><th>数值</th></tr>"
                "<tr><td>国际能源机构</td><td>6.5%</td></tr></table>"
                + "".join(f"<p>证据编号{i:04d} · 研究分析，原文及引用。</p>" for i in range(180))
                + "<h2>附注</h2><p>结束标识</p></main></body></html>").encode("utf-8")
        md = report.report_markdown(page).decode("utf-8")
        self.assertIn("| 机构 | 数值 |", md)
        self.assertIn("| 国际能源机构 | 6.5% |", md)
        with pymupdf.open(stream=report.report_pdf(page), filetype="pdf") as pdf:
            self.assertGreater(len(pdf), 1)
            text = "".join(p.get_text().replace(" ", "").replace("\n", "") for p in pdf)
            for value in ("国际能源机构", "6.5%", "证据编号0000", "证据编号0179", "结束标识"):
                self.assertIn(value, text)
            for p in pdf:
                self.assertTrue(p.get_text().strip())
                for word in p.get_text("words"):
                    self.assertTrue(p.rect.contains(pymupdf.Rect(word[:4])))
                self.assertGreater(p.get_pixmap().width, 0)

    def test_report_never_loads_embedded_external_resources(self):
        with self.assertRaisesRegex(ValueError, "embedded"):
            report.report_pdf(b'<html><body><img src="https://example.invalid/image.png"></body></html>')
