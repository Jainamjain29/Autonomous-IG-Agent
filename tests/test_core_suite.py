"""Single discovery entrypoint for all tests/core/test_*.py modules.

tests/core/ intentionally has no __init__.py so it never shadows the top-level
`core` package when running `python -m unittest discover -s tests`.
"""
import importlib
import sys
from pathlib import Path

repo_root = str(Path(__file__).resolve().parents[1])
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

import unittest

from tests.core import test_storage_ownership as _test_storage_ownership  # noqa: F401
from tests.core import test_provider_catalog as _test_provider_catalog  # noqa: F401
from tests.core import test_non_local_key_isolation as _test_non_local_key_isolation  # noqa: F401

_CORE_TEST_DIR = Path(__file__).resolve().parent / "core"

for _path in sorted(_CORE_TEST_DIR.glob("test_*.py")):
    _mod = importlib.import_module(f"tests.core.{_path.stem}")
    for _name, _obj in vars(_mod).items():
        if (
            isinstance(_obj, type)
            and issubclass(_obj, unittest.TestCase)
            and _obj.__module__ == _mod.__name__
            and _name not in globals()
        ):
            globals()[_name] = _obj

del _CORE_TEST_DIR, _path, _mod, _name, _obj
