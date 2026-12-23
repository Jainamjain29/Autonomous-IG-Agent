"""Guard test ensuring every test file in tests/core/ is discovered exactly once."""
import unittest
from collections import Counter
from pathlib import Path


def _iter_test_modules(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _iter_test_modules(item)
        else:
            yield item.__class__.__module__


class TestCoreDiscoveryGuard(unittest.TestCase):
    def test_every_core_test_file_discovered_exactly_once(self):
        repo_root = Path(__file__).resolve().parents[2]
        core_tests_dir = repo_root / "tests" / "core"
        expected_files = sorted(p.stem for p in core_tests_dir.glob("test_*.py"))
        self.assertGreater(len(expected_files), 0)

        loader = unittest.TestLoader()
        suite = loader.discover(start_dir=str(repo_root / "tests"), top_level_dir=str(repo_root))

        discovered_modules = Counter()
        seen_test_ids = set()
        for test_case in _iter_tests(suite):
            mod = test_case.__class__.__module__
            if not mod.startswith("tests.core."):
                continue
            tid = test_case.id()
            if tid in seen_test_ids:
                self.fail(f"Duplicate core test discovered: {tid}")
            seen_test_ids.add(tid)
            discovered_modules[mod] += 1

        for stem in expected_files:
            expected_module = f"tests.core.{stem}"
            self.assertIn(
                expected_module,
                discovered_modules,
                f"Core test file '{stem}.py' is NOT discovered by 'unittest discover -s tests'!",
            )
            self.assertGreater(
                discovered_modules[expected_module],
                0,
                f"Core test module '{expected_module}' ran 0 tests!",
            )


def _iter_tests(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _iter_tests(item)
        else:
            yield item


if __name__ == "__main__":
    unittest.main()
