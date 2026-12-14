"""Import-direction rules of the application layers (ast scan; nothing is imported)."""
import ast
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "research_app"
CORE = ROOT / "research_core"
# Task entry points registered in the job table; only jobs.py and the UI may call them.
JOB_ENTRY_POINTS = {"retrieve_job", "synthesis_job", "publish", "analysis_dialogue_job",
                    "analysis_execute_job", "analysis_search_job", "analysis_web_job"}
# The only allowed edge back into the job layer: project initialization builds its model transport and the
# execution reset reads the job table, while jobs.py works on projects.
ALLOWED_BACK_EDGES = {("projects", "jobs")}
UNITS = ("calls", "references", "intake", "projects", "jobs", "stages.extraction", "stages.synthesis",
         "stages.selection", "stages.analysis")


def module_name(path):
    parts = path.relative_to(ROOT).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def source_files():
    return [*sorted(APP.rglob("*.py")), ROOT / "streamlit_app.py"]


def imports(path):
    """(module name, imported name or None, line) for every import statement in the file, nested ones included."""
    rows = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            rows += [(alias.name, None, node.lineno) for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            rows += [(node.module, alias.name, node.lineno) for alias in node.names]
    return rows


def internal_targets(path, known):
    """Internal modules the file imports, resolving ``from package import submodule``."""
    targets = set()
    for module, name, _ in imports(path):
        if name and f"{module}.{name}" in known:
            targets.add(f"{module}.{name}")
        elif module in known:
            targets.add(module)
    return targets


def unit_of(name):
    name = name.removeprefix("research_app.")
    return next((unit for unit in UNITS if name == unit or name.startswith(unit + ".")), None)


class Dependencies(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = source_files()
        cls.known = {module_name(path) for path in cls.files}
        cls.graph = {module_name(path): internal_targets(path, cls.known) for path in cls.files}

    def test_core_does_not_import_the_application(self):
        bad = []
        for path in sorted(CORE.rglob("*.py")):
            for module, _, line in imports(path):
                if module == "research_app" or module.startswith("research_app."):
                    bad.append(f"{path.relative_to(ROOT).as_posix()}:{line} imports {module}")
        self.assertEqual(bad, [])

    def test_the_skill_directories_hold_no_code(self):
        bad = [path.relative_to(ROOT).as_posix() for path in sorted((ROOT / "skills").rglob("*"))
               if path.is_file() and path.suffix == ".py"]
        self.assertEqual(bad, [])

    def test_calls_does_not_import_stages_or_jobs(self):
        bad = {target for target in self.graph["research_app.calls"]
               if target.startswith("research_app.stages") or target == "research_app.jobs"}
        self.assertEqual(bad, set())

    def test_extraction_and_synthesis_do_not_import_each_other(self):
        bad = [(module, target) for module, targets in self.graph.items() for target in targets
               if (module.startswith("research_app.stages.extraction") and target.startswith("research_app.stages.synthesis"))
               or (module.startswith("research_app.stages.synthesis") and target.startswith("research_app.stages.extraction"))]
        self.assertEqual(bad, [])

    def test_stages_do_not_import_jobs_or_the_ui(self):
        bad = [(module, target) for module, targets in self.graph.items() if module.startswith("research_app.stages")
               for target in targets if target in {"research_app.jobs", "streamlit_app"}]
        self.assertEqual(bad, [])

    def test_constants_are_referenced_as_module_attributes(self):
        bad = []
        for path in self.files:
            for module, name, line in imports(path):
                if (name and module.startswith("research_app") and f"{module}.{name}" not in self.known
                        and name.isupper()):
                    bad.append(f"{path.relative_to(ROOT).as_posix()}:{line} from {module} import {name}")
        self.assertEqual(bad, [])

    def test_only_jobs_and_the_ui_call_job_entry_points(self):
        allowed = {"research_app/jobs.py", "streamlit_app.py"}
        bad = []
        for path in self.files:
            relative = path.relative_to(ROOT).as_posix()
            if relative in allowed:
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if (isinstance(node, ast.Attribute) and node.attr in JOB_ENTRY_POINTS
                        and isinstance(node.value, ast.Name) and node.value.id.endswith("_mod")):
                    bad.append(f"{relative}:{node.lineno} .{node.attr}")
                elif isinstance(node, ast.ImportFrom) and any(alias.name in JOB_ENTRY_POINTS for alias in node.names):
                    bad.append(f"{relative}:{node.lineno} imports a job entry point")
        self.assertEqual(bad, [])

    def test_unit_graph_has_no_cycle(self):
        edges = {}
        for module, targets in self.graph.items():
            source = unit_of(module)
            for target in targets:
                destination = unit_of(target)
                if source and destination and source != destination and (source, destination) not in ALLOWED_BACK_EDGES:
                    edges.setdefault(source, set()).add(destination)
        state = {}

        def visit(unit, path):
            if state.get(unit) == "done":
                return
            if state.get(unit) == "active":
                self.fail("import cycle between units: " + " -> ".join([*path[path.index(unit):], unit]))
            state[unit] = "active"
            for destination in sorted(edges.get(unit, ())):
                visit(destination, [*path, unit])
            state[unit] = "done"

        for unit in UNITS:
            visit(unit, [])

    def test_allowed_back_edges_are_real(self):
        """An exception that stopped being needed must be removed from the list."""
        present = {(unit_of(module), unit_of(target)) for module, targets in self.graph.items() for target in targets}
        self.assertLessEqual(ALLOWED_BACK_EDGES, present)


if __name__ == "__main__":
    unittest.main()
