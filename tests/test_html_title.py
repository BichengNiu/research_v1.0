"""Saved-page <h1> title candidates, using offline fixtures."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from research_app import intake, jobs, library_ingest, projects

FIXTURES = Path(__file__).parent / "fixtures" / "html_titles"


class HtmlTitleCandidate(unittest.TestCase):
    def candidate(self, name):
        return intake.html_title_candidate(FIXTURES / name)

    def test_visible_h1_ignores_navigation_footer_and_cookie_headings(self):
        self.assertEqual(self.candidate("single-h1.html"), "Public report")

    def test_page_without_main_h1_has_no_candidate(self):
        self.assertIsNone(self.candidate("no-h1.html"))

    def test_multiple_main_h1_are_ambiguous(self):
        self.assertIsNone(self.candidate("multiple-h1.html"))

    def test_header_inside_article_counts_but_site_header_does_not(self):
        self.assertEqual(self.candidate("header-in-article.html"), "Annual outlook")

    def test_body_classes_and_hero_banner_wrappers_do_not_hide_the_title(self):
        self.assertEqual(self.candidate("body-classes.html"), "Quarterly review")

    def test_intake_fills_labelled_unconfirmed_title_only_when_ai_found_none(self):
        def run(name, fields):
            with TemporaryDirectory() as scratch, patch.object(
                    jobs, "job_generator", return_value=lambda prompt, payload: {"fields": fields}):
                folder, _ = library_ingest.initialize_batch(
                    Path(scratch), [(name, (FIXTURES / name).read_bytes())],
                    provider="chatgpt", api_key=None, credential_secret=None)
                return next(iter(projects.read_project(folder)["books"].values()))

        book = run("single-h1.html", {})
        self.assertEqual(book["fields"]["title"]["value"], "Public report")
        self.assertIn("网页正文", book["fields"]["title"]["status"] + book["fields"]["title"]["source"])
        self.assertFalse(book["confirmed"])
        self.assertEqual(run("no-h1.html", {})["fields"], {})
        found = run("single-h1.html", {"title": {"value": "Site", "quote": "Site", "chunk_id": "metadata-1"}})
        self.assertEqual(found["fields"]["title"]["value"], "Site")


if __name__ == "__main__":
    unittest.main()
