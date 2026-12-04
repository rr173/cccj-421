"""Run every test module explicitly (works with ``python -I``)."""

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.dirname(ROOT))
sys.path.insert(0, HERE)

MODULES = ["test_scenario", "test_join", "test_streaming", "test_restart",
           "test_api", "test_duplicates", "test_end_to_end",
           "test_program", "test_program_story", "test_guide_api",
           "test_visit", "test_visit_api",
           "test_receiver", "test_receiver_api"]

if __name__ == "__main__":
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for name in MODULES:
        suite.addTests(loader.loadTestsFromName(name))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
