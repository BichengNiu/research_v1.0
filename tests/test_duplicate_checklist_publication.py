"""The duplicate checklist survives publication and is integrity checked."""
import unittest

import test_publication_integrity as fixture
from research_core import common


class DuplicateChecklistPublication(fixture.RetrievalCase):
    def test_checklist_is_published_and_integrity_checked(self):
        folder = self.root / 'checkpoints/S/large'
        folder.mkdir(parents=True)
        common.save_record(folder / 'numeric-duplicate-notices.json', {'notes': ['审查指出：甲；乙']})
        _, evidence = self.baseline()
        candidate, markdown = fixture.candidate(evidence)
        fixture.s.prepare(self.root, 'R', 'S', fixture.TASK)
        _, work = common.run_paths(self.root, 'S', 'synthesize')
        common.write_json(work / 'candidate.json', candidate)
        (work / 'candidate.md').write_text(markdown, encoding='utf-8')
        (work / 'duplicate-notices.md').write_bytes(fixture.s.duplicate_notices_markdown(
            common.load_record(folder / 'numeric-duplicate-notices.json')))
        fixture.s.finish(self.root, 'S')
        path = self.root / 'output/S/duplicate-notices.md'
        self.assertIn('审查指出：甲；乙', path.read_text(encoding='utf-8'))
        self.assertEqual(fixture.s.reuse(self.root, 'R', 'S', fixture.TASK)['status'], 'provisional')
        path.write_text('corrupt', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'duplicate-notices.md'):
            fixture.s.reuse(self.root, 'R', 'S', fixture.TASK)


if __name__ == '__main__':
    unittest.main()
