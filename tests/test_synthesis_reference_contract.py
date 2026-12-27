import unittest

from research_app import references
from research_core.document.publication import publication_references


class ReferenceContractTests(unittest.TestCase):
    def test_undated_compilation_splits_evidence_by_its_actual_date(self):
        a, b = 'E' + '1' * 24, 'E' + '2' * 24
        evidence = {a: {'id': a, 'source': 'sources/news.txt', 'publication_date': '2024-01-01'},
                    b: {'id': b, 'source': 'sources/news.txt', 'publication_date': '2024-02-01'}}
        candidate = {'units': [{'evidence_ids': [a, b]}]}
        rows = references.reference_rows(candidate, evidence, {'sources/news.txt': {'fields': {}}})
        self.assertEqual({row['date'] for row in rows}, {'2024-01-01', '2024-02-01'})
        self.assertEqual({eid for row in rows for eid in row['evidence_ids']}, {a, b})

    def test_undated_reference_is_named_as_such(self):
        rows, _ = publication_references([{'author': None, 'title': '报告', 'date': None, 'evidence_ids': []}],
                                         zh=True)
        self.assertEqual(rows[0]['citation_year'], '日期不详')


if __name__ == '__main__':
    unittest.main()
