"""A4 序列服务：多 run 对齐、误差带、metric_id 锚点。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

from core import db  # noqa: E402
from core.analysis import series  # noqa: E402

UID = 9711
EID = 9721


class SeriesTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role) VALUES(?,?,?,?)",
              (UID, "series_u", "x", "user"))
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("INSERT INTO experiments(id,user_id,title,innovation) VALUES(?,?,?,?)",
              (EID, UID, "序列测试", "A4"))
        cls.runs = []
        for i in range(2):
            rid = db.create_run(EID, 1, "/tmp/s-r", "/tmp/s-l", uid=UID)
            db.ex("UPDATE runs SET status='finished' WHERE id=?", (rid,))
            for step in (1, 2, 3):
                db.add_metric(rid, "acc", 0.5 + 0.1 * step + 0.02 * i, step=step)
            cls.runs.append(rid)

    def test_points_have_metric_id_and_band(self):
        out = series.build(EID, metrics=["acc"])
        self.assertEqual(out["x"], "step")
        self.assertEqual(len(out["metrics"]), 1)
        m = out["metrics"][0]
        self.assertEqual(len(m["runs"]), 2)
        self.assertTrue(all(p["metric_id"] for p in m["runs"][0]["points"]))
        self.assertEqual(len(m["band"]["mean"]), 3)
        self.assertGreater(m["band"]["hi"][0], m["band"]["lo"][0])

    def test_run_filter(self):
        out = series.build(EID, metrics=["acc"], run_ids=[self.runs[0]])
        self.assertEqual(len(out["metrics"][0]["runs"]), 1)
        self.assertIsNone(out["metrics"][0]["band"])

    def test_unknown_metric_is_empty(self):
        out = series.build(EID, metrics=["nope"])
        self.assertEqual(out["metrics"], [])


if __name__ == "__main__":
    unittest.main()
