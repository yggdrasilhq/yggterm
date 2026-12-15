"""Test-only scheduler commands, inherited by installed tick subprocesses."""

import ast
import os
import sys
from pathlib import Path
import tempfile
import unittest
from unittest import mock

_ROOT = Path(__file__).resolve().parent
_FENCE_SEEDS = frozenset({"composer_review", "composer-managed-tick"})


def _referenced_stems(source: str, known_stems: frozenset[str]) -> set[str]:
    tree = ast.parse(source)
    refs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                stem = alias.name.split(".")[-1]
                if stem in known_stems:
                    refs.add(stem)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                stem = node.module.split(".")[-1]
                if stem in known_stems:
                    refs.add(stem)
            for alias in node.names:
                if alias.name in known_stems:
                    refs.add(alias.name)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            for stem in known_stems:
                if stem in node.value:
                    refs.add(stem)
    return refs


def _iter_py_files(root: Path, pattern: str):
    for p in sorted(root.rglob(pattern)):
        rel = p.relative_to(root)
        if any(part.startswith(".") or part == "__pycache__" for part in rel.parts[:-1]):
            continue
        yield p, rel.as_posix()


def _fence_reaching_modules(root: Path = _ROOT) -> set[str]:
    prod_files = {
        p.stem: p
        for p, _ in _iter_py_files(root, "*.py")
        if not p.name.startswith("test_")
    }
    known = frozenset(prod_files.keys()) | _FENCE_SEEDS
    prod_refs = {
        stem: _referenced_stems(p.read_text(encoding="utf-8"), known)
        for stem, p in prod_files.items()
    }
    reaching = set(_FENCE_SEEDS)
    changed = True
    while changed:
        changed = False
        for stem, refs in prod_refs.items():
            if stem not in reaching and (refs & reaching):
                reaching.add(stem)
                changed = True
    return reaching


def _is_scheduler_fixture_import(stmt: ast.stmt) -> tuple[bool, set[str], set[str]]:
    """Return (found, fixture_names, module_names) for an import statement."""
    fixture_names: set[str] = set()
    module_names: set[str] = set()
    if isinstance(stmt, ast.ImportFrom) and stmt.module and stmt.module.endswith("test_scheduler_fixture"):
        for alias in stmt.names:
            if alias.name == "SchedulerFixture":
                fixture_names.add(alias.asname or alias.name)
    elif isinstance(stmt, ast.Import):
        for alias in stmt.names:
            if alias.name.endswith("test_scheduler_fixture"):
                module_names.add(alias.asname or alias.name.split(".")[-1])
    return bool(fixture_names or module_names), fixture_names, module_names


def _is_fixture_call(expr: ast.AST, fixture_names: set[str], module_names: set[str]) -> bool:
    if not isinstance(expr, ast.Call):
        return False
    if isinstance(expr.func, ast.Name) and expr.func.id in fixture_names:
        return True
    if (
        isinstance(expr.func, ast.Attribute)
        and expr.func.attr == "SchedulerFixture"
        and isinstance(expr.func.value, ast.Name)
        and expr.func.value.id in module_names
    ):
        return True
    return False


def _delegated_fixture(tree: ast.Module, root: Path) -> bool:
    """True when module setup and teardown are exactly ``alias.setUpModule()`` and
    ``alias.tearDownModule()`` for one imported sibling test module that itself
    owns the fixture (one level, so a cycle cannot loop)."""
    aliases = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.level == 1 and not stmt.module:
            for alias in stmt.names:
                aliases[alias.asname or alias.name] = alias.name
    calls = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.FunctionDef) and stmt.name in ("setUpModule", "tearDownModule"):
            body = stmt.body
            if (len(body) != 1 or not isinstance(body[0], ast.Expr) or not isinstance(body[0].value, ast.Call)):
                return False
            func = body[0].value.func
            if not (isinstance(func, ast.Attribute) and func.attr == stmt.name
                    and isinstance(func.value, ast.Name) and func.value.id in aliases
                    and not body[0].value.args and not body[0].value.keywords):
                return False
            calls[stmt.name] = aliases[func.value.id]
    if set(calls) != {"setUpModule", "tearDownModule"} or len(set(calls.values())) != 1:
        return False
    target = root / (next(iter(calls.values())) + ".py")
    return target.name.startswith("test_") and target.is_file() and _uses_scheduler_fixture(
        target.read_text(encoding="utf-8"), None)


def _uses_scheduler_fixture(source: str, root: Path | None = _ROOT) -> bool:
    tree = ast.parse(source)
    fixture_names: set[str] = set()
    module_names: set[str] = set()
    setup_fn: ast.FunctionDef | None = None
    teardown_fn: ast.FunctionDef | None = None
    for stmt in tree.body:
        _, fnames, mnames = _is_scheduler_fixture_import(stmt)
        fixture_names.update(fnames)
        module_names.update(mnames)
        if isinstance(stmt, ast.FunctionDef):
            if stmt.name == "setUpModule":
                setup_fn = stmt
            elif stmt.name == "tearDownModule":
                teardown_fn = stmt
    if setup_fn is None or teardown_fn is None:
        return False
    if root is not None and _delegated_fixture(tree, root):
        return True

    setup_globals: set[str] = set()
    bound_name: str | None = None
    for stmt in setup_fn.body:
        if isinstance(stmt, (ast.Return, ast.Raise)):
            break
        _, fnames, mnames = _is_scheduler_fixture_import(stmt)
        fixture_names.update(fnames)
        module_names.update(mnames)
        if isinstance(stmt, ast.Global):
            setup_globals.update(stmt.names)
        elif isinstance(stmt, ast.Assign) and _is_fixture_call(stmt.value, fixture_names, module_names):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id in setup_globals:
                    bound_name = target.id
                    break
    if bound_name is None:
        return False

    for stmt in teardown_fn.body:
        if isinstance(stmt, (ast.Return, ast.Raise)):
            break
        if (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Call)
            and isinstance(stmt.value.func, ast.Attribute)
            and stmt.value.func.attr == "close"
            and isinstance(stmt.value.func.value, ast.Name)
            and stmt.value.func.value.id == bound_name
        ):
            return True
    return False


def find_unhermetic_test_modules(
    root: Path = _ROOT, extra_modules: dict[str, str] | None = None
) -> list[str]:
    reaching = frozenset(_fence_reaching_modules(root))
    missing: list[str] = []
    candidates = {
        rel: p.read_text(encoding="utf-8")
        for p, rel in _iter_py_files(root, "test_*.py")
        if p.name != "test_scheduler_fixture.py"
    }
    if extra_modules:
        candidates.update(extra_modules)
    for name, source in sorted(candidates.items()):
        if (_referenced_stems(source, reaching) & reaching) and not _uses_scheduler_fixture(source):
            missing.append(name)
    return missing


# Installed once, so closing or replacing the module fixture cannot disable the
# check. Module setup registers the exact fixture object before any test runs.
_scheduler_guards = {}
_original_test_run = unittest.TestCase.run


def _guarded_test_run(test, result=None):
    fixture = _scheduler_guards.get(test.__class__.__module__)
    if fixture is not None:
        try:
            fixture.assert_retained()
        except Exception:
            if result is None:
                result = test.defaultTestResult()
            result.startTest(test)
            try:
                result.addFailure(test, sys.exc_info())
            finally:
                result.stopTest(test)
            return result
        test.addCleanup(fixture.assert_retained)
    return _original_test_run(test, result)


unittest.TestCase.run = _guarded_test_run

class SchedulerFixture:
    def __init__(self):
        frame = sys._getframe(1)
        self.module_globals = frame.f_globals if frame.f_code.co_name == "setUpModule" else None
        self.closed = False
        if self.module_globals is not None:
            _scheduler_guards[self.module_globals["__name__"]] = self
        self.temp = tempfile.TemporaryDirectory(prefix="scheduler-test-")
        self.bin = Path(self.temp.name)
        self.write("systemctl", 'echo not-found; exit 4\n')
        self.write("crontab", 'echo "no crontab for user" >&2; exit 1\n')
        # Tests may provide their own fake executables earlier on PATH.
        for name in ("claude", "codex", "agy", "opencode"):
            self.write(name, 'echo "unexpected agent invocation" >&2; exit 127\n')
        self.env = mock.patch.dict(os.environ, {"PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", "")})
        self.env.start()

    def write(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def assert_retained(self):
        if self.closed:
            raise AssertionError("scheduler fixture was closed early")
        if self.module_globals is not None and self.module_globals.get("_scheduler_fixture") is not self:
            raise AssertionError("scheduler fixture was reassigned")
        if os.environ.get("PATH", "").split(os.pathsep)[0] != str(self.bin):
            raise AssertionError("scheduler fixture is not first on PATH")
        for name in ("systemctl", "crontab", "claude", "codex", "agy", "opencode"):
            path = self.bin / name
            if not path.is_file() or not os.access(path, os.X_OK):
                raise AssertionError("scheduler fixture shim missing: " + name)

    def close(self):
        self.closed = True
        self.env.stop()
        self.temp.cleanup()


class SchedulerHermeticityCompletenessTests(unittest.TestCase):
    def test_all_fence_and_tick_modules_use_scheduler_fixture(self):
        missing = find_unhermetic_test_modules()
        self.assertEqual(
            [],
            missing,
            "Test modules reaching the managed fence or tick lack SchedulerFixture: "
            + ", ".join(missing),
        )

    def test_completeness_check_catches_unhermetic_new_module(self):
        synthetic = {
            "test_synthetic_unhermetic.py": (
                "from tools.swarmharness import composer_review\n"
                "def test_x(): pass\n"
            )
        }
        missing = find_unhermetic_test_modules(extra_modules=synthetic)
        self.assertIn("test_synthetic_unhermetic.py", missing)

    def test_completeness_rejects_unreachable_wrong_close_missing_teardown_and_subpackage(self):
        unreachable_branch = (
            "from tools.swarmharness import composer_review\n"
            "from tools.swarmharness.test_scheduler_fixture import SchedulerFixture\n"
            "def setUpModule():\n"
            "    global _f\n"
            "    if False:\n"
            "        _f = SchedulerFixture()\n"
            "def tearDownModule():\n"
            "    _f.close()\n"
        )
        wrong_close = (
            "from tools.swarmharness import composer_review\n"
            "from tools.swarmharness.test_scheduler_fixture import SchedulerFixture\n"
            "def setUpModule():\n"
            "    global _f\n"
            "    _f = SchedulerFixture()\n"
            "def tearDownModule():\n"
            "    _other.close()\n"
        )
        missing_teardown = (
            "from tools.swarmharness import composer_review\n"
            "from tools.swarmharness.test_scheduler_fixture import SchedulerFixture\n"
            "def setUpModule():\n"
            "    global _f\n"
            "    _f = SchedulerFixture()\n"
        )
        local_only = (
            "from tools.swarmharness import composer_review\n"
            "from tools.swarmharness.test_scheduler_fixture import SchedulerFixture\n"
            "def setUpModule():\n"
            "    _f = SchedulerFixture()\n"
            "def tearDownModule():\n"
            "    _f.close()\n"
        )
        subpkg_unhermetic = (
            "from tools.swarmharness import composer_review\n"
            "def test_x(): pass\n"
        )
        synthetic = {
            "test_unreachable.py": unreachable_branch,
            "test_wrong_close.py": wrong_close,
            "test_missing_teardown.py": missing_teardown,
            "test_local_only.py": local_only,
            "introspection/test_subpkg.py": subpkg_unhermetic,
        }
        missing = find_unhermetic_test_modules(extra_modules=synthetic)
        for name in synthetic:
            self.assertIn(name, missing, f"{name} should be rejected")

class SchedulerRuntimeGuardTests(unittest.TestCase):
    def _run_control(self, kind):
        original_path = os.environ.get("PATH", "")
        fixture = SchedulerFixture()
        module_name = "synthetic_scheduler_guard"
        fixture.module_globals = {"_scheduler_fixture": fixture}
        _scheduler_guards[module_name] = fixture

        class Probe(unittest.TestCase):
            def test_probe(self):
                if kind == "path":
                    os.environ["PATH"] = "/unrelated"

        Probe.__module__ = module_name
        try:
            if kind == "closed":
                fixture.close()
            elif kind == "reassigned":
                fixture.module_globals["_scheduler_fixture"] = object()
            result = unittest.TestResult()
            Probe("test_probe").run(result)
            return result
        finally:
            _scheduler_guards.pop(module_name, None)
            if not fixture.closed:
                fixture.close()
            os.environ["PATH"] = original_path

    def test_closed_fixture_fails(self):
        self.assertEqual(len(self._run_control("closed").failures), 1)

    def test_reassigned_path_fails(self):
        result = self._run_control("path")
        self.assertEqual(len(result.failures), 1)

    def test_reassigned_fixture_fails(self):
        self.assertEqual(len(self._run_control("reassigned").failures), 1)

    def test_retained_fixture_passes(self):
        self.assertTrue(self._run_control("good").wasSuccessful())
