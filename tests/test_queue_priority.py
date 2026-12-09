"""第十九版 G6：队列优先级与运行时间窗。

覆盖：
- 优先级排序（高 → 普通 → 低）与位置计算；
- not_before 未到期的任务不启动，到点后可取；
- 项目公平：同项目并发到上限时先让别的项目，全挡住且全局有空位时放开；
- 时间窗换算（窗内立即、窗外等到下一次开始）；
- 提交接口把优先级 / 时间窗写入队列，队列接口给出「为什么还没跑」。
"""
import json
import os
import sys
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402
from web import loops as loops_mod  # noqa: E402
from web import runs as runs_mod  # noqa: E402

UID = 860401
PID = 860402
EID = 860403
OTHER_EID = 860404
CODE = {"entry": "main.py", "files": [{"path": "main.py", "content": "print('ok')\n"}]}


class QueueUnitTest(unittest.TestCase):

    def test_window_start_inside_and_outside(self):
        now = datetime(2026, 12, 9, 23, 30).timestamp()
        self.assertEqual(runs_mod.queue_window_start(
            {"start": "22:00", "end": "08:00"}, now), 0.0)
        # 白天提交夜间窗口：等到今天 22:00
        day = datetime(2026, 12, 9, 12, 0).timestamp()
        nxt = runs_mod.queue_window_start({"start": "22:00"}, day)
        self.assertEqual(datetime.fromtimestamp(nxt).hour, 22)
        # 无窗口 / 非法窗口 → 立即
        self.assertEqual(runs_mod.queue_window_start({}, now), 0.0)
        self.assertEqual(runs_mod.queue_window_start({"start": "bad"}, now), 0.0)

    def test_priority_order_and_position(self):
        db.ex("DELETE FROM run_queue WHERE user_id=?", (UID,))
        low = db.enqueue_run(EID, 1, [], uid=UID, priority=-1)
        high = db.enqueue_run(EID, 1, [], uid=UID, priority=1)
        normal = db.enqueue_run(EID, 1, [], uid=UID, priority=0)
        candidates = db.queue_candidates(limit=10)
        self.assertEqual([c["id"] for c in candidates][:3], [high, normal, low])
        self.assertEqual(db.queue_position(high), 1)
        self.assertEqual(db.queue_position(low), 3)

    def test_not_before_gates_start(self):
        db.ex("DELETE FROM run_queue WHERE user_id=?", (UID,))
        now = time.time()
        qid = db.enqueue_run(EID, 1, [], uid=UID, not_before=now + 600)
        self.assertIsNone(db.queue_head(now_ts=now))
        head = db.queue_head(now_ts=now + 900)
        self.assertEqual(head["id"], qid)

    def test_project_fairness_and_idle_release(self):
        cands = [{"id": 1, "project_id": PID}, {"id": 2, "project_id": PID}]
        with mock.patch.object(loops_mod.db, "queue_candidates", return_value=cands), \
                mock.patch.object(loops_mod.db, "active_project_run_count",
                                  side_effect=lambda pid: 1 if pid == PID else 0), \
                mock.patch.dict(os.environ, {"REKIT_MAX_PROJECT_RUNS": "1"}):
            self.assertEqual(loops_mod._next_queue_entry()["id"], 1)
        other = [{"id": 3, "project_id": 777}]
        with mock.patch.object(loops_mod.db, "queue_candidates",
                               return_value=other + cands), \
                mock.patch.object(loops_mod.db, "active_project_run_count",
                                  side_effect=lambda pid: 1 if pid == PID else 0), \
                mock.patch.dict(os.environ, {"REKIT_MAX_PROJECT_RUNS": "1"}):
            self.assertEqual(loops_mod._next_queue_entry()["id"], 3)


class QueueApiTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role,created_at) VALUES(?,?,?,?,?)",
              (UID, "queue_u", "x", "member", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
              "VALUES(?,?,?,?,?)", (PID, UID, "G6 项目", "", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, UID, "owner", db.now()))
        db.ensure_local_host(UID)

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM run_queue WHERE user_id=?", (UID,))
        for eid in (EID, OTHER_EID):
            db.purge_experiment(eid)
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("DELETE FROM users WHERE id=?", (UID,))

    def setUp(self):
        db.ex("DELETE FROM run_queue WHERE user_id=?", (UID,))
        for eid in (EID, OTHER_EID):
            db.purge_experiment(eid)
        for eid in (EID, OTHER_EID):
            db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
                  "exec_target,code_json,plan_json,criteria_json) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?)",
                  (eid, UID, PID, "G6 实验 %d" % eid, "排队", "coded", "local",
                   json.dumps(CODE), "{}", "{}"))
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def test_queue_submission_records_priority_and_window(self):
        start = (datetime.now() + timedelta(hours=3)).strftime("%H:%M")
        with mock.patch.object(runs_mod.db, "active_run_count", return_value=2), \
                mock.patch.object(runs_mod, "_max_active_runs", return_value=2):
            r = self.client.post("/api/experiments/%d/run" % EID,
                                 json={"queue": True, "priority": 1,
                                       "window": {"start": start}})
        self.assertEqual(r.status_code, 200, r.data[:300])
        d = r.get_json()
        self.assertTrue(d["queued"])
        row = db.q1("SELECT * FROM run_queue WHERE id=?", (d["queue_id"],))
        self.assertEqual(int(row["priority"]), 1)
        self.assertGreater(float(row["not_before"]), time.time())
        self.assertIn(start, row["window_json"])

        r = self.client.get("/api/run-queue?project_id=%d" % PID)
        self.assertEqual(r.status_code, 200)
        items = r.get_json()["items"]
        self.assertTrue(any(int(x["id"]) == int(d["queue_id"]) for x in items))
        item = next(x for x in items if int(x["id"]) == int(d["queue_id"]))
        self.assertEqual(int(item["priority"]), 1)
        self.assertIn("时间窗", item["wait_reason"])

    def test_default_submission_keeps_fifo(self):
        """不设优先级 / 窗口时排序仍按 id 升序。"""
        a = db.enqueue_run(EID, 1, [], uid=UID)
        b = db.enqueue_run(OTHER_EID, 1, [], uid=UID)
        self.assertEqual(db.queue_head()["id"], a)
        self.assertLess(db.queue_position(a), db.queue_position(b))
        db.cancel_queued_run(a, UID)
        self.assertEqual(db.queue_head()["id"], b)

    def test_cancel_still_works(self):
        qid = db.enqueue_run(EID, 1, [], uid=UID)
        self.assertTrue(db.cancel_queued_run(qid, UID))
        self.assertEqual(db.q1("SELECT state FROM run_queue WHERE id=?", (qid,))["state"],
                         "cancelled")


if __name__ == "__main__":
    unittest.main()
