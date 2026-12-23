"""Single discovery entrypoint for tests/dashboard/test_dashboard.py.

tests/dashboard/ intentionally has no __init__.py so it never shadows the
top-level `dashboard` package when running `python -m unittest discover -s tests`.
"""
import sys
from pathlib import Path

repo_root = str(Path(__file__).resolve().parents[1])
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from tests.dashboard.test_dashboard import TestDashboardAppTest, TestDashboardHelpers

__all__ = ["TestDashboardAppTest", "TestDashboardHelpers"]
