"""第二十版 H4：运行进度预测（ETA）。

覆盖：
- 有 step + 日志总步数时给出剩余区间、依据与置信度；
- 只有步长、没有总步数 → 不给硬编的数字；
- 没有进度时退回同实验历史时长并标「样本不足」；
- 到期 / 超预算 / 即将完成提醒每类每 run 只发一次，只提醒不杀 run；
- 项目开关关掉后不发提醒；
- 结束时记录「预计 vs 实际」误差。
"""
import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import config  # noqa: E402
import app as app_module  # noqa: E402
from core import db  # noqa: E402
from core.analysis import eta as eta_mod  # noqa: E402

UID, PID, EID = 863001, 863002, 863003


class EtaTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("INSERT OR REPLACE INTO users(id,username,password_hash,role,created_at) "
              "VALUES(?,?,?,?,?)", (UID, "eta_u", "x", "member", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
              "VALUES(?,?,?,?,?)", (PID, UID, "H4 测试项目", "", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, UID, "owner", db.now()))
        cls.host_id = db.ensure_local_host(UID)
        db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
              "exec_target,default_host_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
              (EID, UID, PID, "H4 ETA 实验", "x" * 20, "running", "local",
               cls.host_id, db.now()))
        with cls.client.session_transaction() as sess:
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        cls.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def setUp(self):
        self._ctx = config.as_user(UID)
        self._ctx.__enter__()
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM notifications WHERE user_id=?", (UID,))
        db.ex("UPDATE projects SET eta_alerts=1 WHERE id=?", (PID,))

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def _running_run(self, ago=600, **fields):
        rid = db.create_run(EID, self.host_id, remote_dir="", local_dir="")
        db.ex("UPDATE runs SET status='running', started_at=?, log_tail=? WHERE id=?",
              (db.now() - ago, fields.pop("log_tail", ""), rid))
        if fields:
            db.ex("UPDATE runs SET %s WHERE id=?" % ", ".join("%s=?" % k for k in fields),
                  list(fields.values()) + [rid])
        return rid

    def _metric(self, rid, step, value, ago):
        db.ex("INSERT INTO metrics(run_id,name,value,step,ts) VALUES(?,?,?,?,?)",
              (rid, "val/acc", value, step, db.now() - ago))

    def test_estimate_with_total_steps(self):
        rid = self._running_run(ago=600, log_tail="Epoch 1/10 step 30/100\n")
        for step, ago in ((10, 540), (20, 480), (30, 420)):
            self._metric(rid, step, 0.5 + step / 100.0, ago)
        data = eta_mod.estimate(db.get_run(rid),
                                log_lines=(db.get_run(rid)["log_tail"] or "").split("\n"))
        self.assertEqual(data["confidence"], "medium")
        self.assertIsNotNone(data["remaining_p50_sec"])
        self.assertGreaterEqual(data["remaining_p90_sec"], data["remaining_p50_sec"])
        self.assertIn("总步数", data["basis"])
        self.assertGreater(data["finish_at_p50"], time.time() - 5)

    def test_no_total_steps_gives_no_number(self):
        rid = self._running_run(ago=600)
        for step, ago in ((10, 540), (20, 480), (30, 420)):
            self._metric(rid, step, 0.5, ago)
        data = eta_mod.estimate(db.get_run(rid), log_lines=[])
        self.assertIsNone(data["remaining_sec"])
        self.assertEqual(data["confidence"], "low")
        self.assertIn("没有总步数", data["basis"])

    def test_history_fallback(self):
        old = db.create_run(EID, self.host_id, remote_dir="", local_dir="")
        db.ex("UPDATE runs SET status='finished', started_at=?, finished_at=? WHERE id=?",
              (db.now() - 7200, db.now() - 3600, old))
        rid = self._running_run(ago=600)
        data = eta_mod.estimate(db.get_run(rid), log_lines=[])
        self.assertIsNotNone(data["remaining_p50_sec"])
        self.assertIn("历史", data["basis"])
        self.assertEqual(data["confidence"], "low")

    def test_alerts_once_and_switch(self):
        rid = self._running_run(ago=600, log_tail="step 30/100\n",
                                deadline_at=db.now() + 60)
        for step, ago in ((10, 540), (20, 480), (30, 420)):
            self._metric(rid, step, 0.5, ago)
        data = eta_mod.estimate(db.get_run(rid), log_lines=["step 30/100"])
        # 把预计完成时间推到最后期限之后，触发一次超期提醒
        data["finish_at_p90"] = db.now() + 3600
        fired = eta_mod.check_alerts(db.get_run(rid), data)
        self.assertIn("deadline", fired)
        fired2 = eta_mod.check_alerts(db.get_run(rid), data)
        self.assertNotIn("deadline", fired2)
        n = db.q1("SELECT COUNT(*) AS n FROM notifications WHERE user_id=? AND kind='eta'",
                  (UID,))
        self.assertGreaterEqual(int(n["n"]), 1)
        # 关掉项目提醒后不再发新的
        db.ex("UPDATE projects SET eta_alerts=0 WHERE id=?", (PID,))
        db.ex("DELETE FROM notifications WHERE user_id=?", (UID,))
        rid2 = self._running_run(ago=600, deadline_at=db.now() + 60)
        data2 = eta_mod.estimate(db.get_run(rid2), log_lines=[])
        data2["finish_at_p90"] = db.now() + 3600
        self.assertEqual(eta_mod.check_alerts(db.get_run(rid2), data2), [])
        self.assertEqual(db.q("SELECT * FROM notifications WHERE user_id=? AND kind='eta'",
                              (UID,)), [])

    def test_finalize_error(self):
        rid = self._running_run(ago=600)
        eta_mod.save(rid, {"elapsed_sec": 600, "remaining_p50_sec": 600})
        db.ex("UPDATE runs SET status='finished', finished_at=? WHERE id=?",
              (db.now(), rid))
        eta_mod.finalize(rid)
        data = json.loads((db.get_run(rid) or {}).get("eta_json") or "{}")
        self.assertTrue((data.get("final") or {}).get("available"))
        self.assertIn("error_ratio", data["final"])

    def test_api_eta_and_deadline(self):
        rid = self._running_run(ago=600)
        r = self.client.get("/api/runs/%s/eta" % rid)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["ok"])
        r = self.client.post("/api/runs/%s/deadline" % rid,
                             json={"deadline_at": "2035-01-01 10:00"})
        self.assertEqual(r.status_code, 200)
        self.assertGreater(r.get_json()["deadline_at"], time.time())
        r = self.client.post("/api/runs/%s/deadline" % rid,
                             json={"deadline_at": "不是时间"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/runs/%s/deadline" % rid,
                             json={"deadline_at": "2000-01-01 10:00"})
        self.assertEqual(r.status_code, 400)
        # 有已结束 run 时也要能算（sqlite3.Row 不能直接 .get）
        db.ex("UPDATE runs SET status='finished', finished_at=? WHERE id=?",
              (db.now(), rid))
        r = self.client.get("/api/projects/%s/eta-summary" % PID)
        self.assertEqual(r.status_code, 200)
        self.assertIn("note", r.get_json())


if __name__ == "__main__":
    unittest.main()
