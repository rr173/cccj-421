"""Duplicate receipt identity and merge semantics."""

import unittest

from aquarium.engine import scenario as sc
from aquarium.engine.runner import run


class DuplicateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run()

    def test_each_duplicate_pair_is_byte_identical(self):
        for t in (1, 2):
            by = {}
            for row in self.result.listener.rows(t):
                by.setdefault(row.aud, []).append(row)
            for aud, rows in by.items():
                if len(rows) == 1:
                    continue
                self.assertEqual(len(rows), 2, (t, aud))
                self.assertEqual(rows[0].seg, rows[1].seg)
                self.assertEqual(rows[0].body, rows[1].body)
                self.assertEqual(rows[0].acct, rows[1].acct)
                self.assertNotEqual(rows[0].path, rows[1].path)

    def test_duplicates_are_exactly_the_declared_resends(self):
        merged = self.result.final()["tracks"]
        declared = {d["track"]: [d["from"], d["to"]]
                    for d in sc.DUPLICATE_RESENDS}
        for t in (1, 2):
            self.assertEqual(merged[str(t)]["duplicates_merged"],
                             [declared[t]])

    def test_merge_keeps_one_entry_per_track_and_instant(self):
        for t in (1, 2):
            for aud, rows in self.result.listener.merged(t).items():
                self.assertEqual(rows.aud, aud)
            inst = self.result.join.instants()
            for it in inst.values():
                self.assertLessEqual(it["n_sources"], 2)

    def test_resend_does_not_add_joined_entries(self):
        rep = self.result.final()
        for t in (1, 2):
            for row in rep["tracks"][str(t)]["merged"]:
                span = row["to"] - row["from"] + 1
                self.assertGreater(span, 0)
        dups = sc.DUPLICATE_RESENDS
        for d in dups:
            for a in range(d["from"], d["to"] + 1):
                joined = self.result.join.instants().get(a, {"sources": {}})
                self.assertLessEqual(len(joined["sources"]), 2)


if __name__ == "__main__":
    unittest.main()
