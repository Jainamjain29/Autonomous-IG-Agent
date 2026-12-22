import sys
import unittest
from pathlib import Path

repo_root = str(Path(__file__).resolve().parents[3])
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from agents.sync_merge.agent import SyncMergeAgent


class TestSyncMergeAgentStub(unittest.TestCase):
    """Retained for test_agents_stubs compatibility now that step 1 is implemented."""

    def test_stub_returns_not_implemented(self):
        # In step 1, SyncMergeAgent is fully implemented
        agent = SyncMergeAgent()
        self.assertEqual(agent.name, "sync_merge")


if __name__ == "__main__":
    unittest.main()
