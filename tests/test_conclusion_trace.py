"""A6 结论溯源：历史版本、复核状态、证据变动降级、trace 反查。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

from core import db  # noqa: E402

UID = 9911
EID = 9921


class ConclusionTraceTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role) VALUES(?,?,?,?)",
              (UID, "trace_u", "x", "user"))
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("INSERT INTO experiments(id,user_id,title,innovation) VALUES(?,?,?,?)",
              (EID, UID, "溯源测试", "A6"))
        cls.rid = db.create_run(EID, 1, "/tmp/t-r", "/tmp/t-l", uid=UID)
        db.ex("UPDATE runs SET status='finished' WHERE id=?", (cls.rid,))
        db.add_metric(cls.rid, "acc", 0.9, step=1)

    def _new_conclusion(self, evidence):
        return db.add_conclusion(0, "结论标题够长了", body="正文",
                                 evidence=evidence, uid=UID)

    def test_history_has_initial_version(self):
        cid = self._new_conclusion([{"run_id": self.rid, "metric": "acc", "value": 0.9}])
        hist = db.conclusion_history(cid)
        self.assertGreaterEqual(len(hist), 1)
        self.assertEqual(hist[0]["verify_status"], "unverified")

    def test_verify_then_stale_when_run_finishes(self):
        cid = self._new_conclusion([{"run_id": self.rid, "metric": "acc", "value": 0.9}])
        self.assertTrue(db.verify_conclusion(cid, 0, UID, "verified"))
        self.assertEqual(db.get_conclusion(cid)["verify_status"], "verified")
        db.invalidate_conclusions_for_run(self.rid)
        self.assertEqual(db.get_conclusion(cid)["verify_status"], "stale")

    def test_evidence_change_resets_verification(self):
        cid = self._new_conclusion([{"run_id": self.rid, "metric": "acc", "value": 0.9}])
        db.verify_conclusion(cid, 0, UID, "verified")
        db.update_conclusion(cid, 0, {"evidence": []}, uid=UID)
        self.assertEqual(db.get_conclusion(cid)["verify_status"], "unverified")

    def test_trace_exposes_points_and_generated_state(self):
        cid = self._new_conclusion([{"run_id": self.rid, "metric": "acc", "value": 0.9,
                                     "clip": "第 3 步"}])
        trace = db.conclusion_trace(cid)
        self.assertEqual(trace["conclusion"]["id"], cid)
        self.assertEqual(trace["generated_with"], "unverified")
        ev = trace["evidence"][0]
        self.assertEqual(ev["run_id"], self.rid)
        self.assertEqual(ev["clip"], "第 3 步")
        self.assertTrue(ev["points"])
        self.assertEqual(ev["points"][0]["metric_id"] > 0, True)

    def test_unknown_conclusion_returns_none(self):
        self.assertIsNone(db.conclusion_trace(999999))


if __name__ == "__main__":
    unittest.main()
