"""A5 预算接口：启动预扣拦截（402）、预算状态与对账接口。"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402
from core.infra import auth  # noqa: E402

UID = 9631
PID = 9641
EID = 9651
PW = "budgetpw123"


class BudgetApiTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role,profile_json,created_at)"
              " VALUES(?,?,?,?,?,?)",
              (UID, "budget_api", auth.hash_password(PW), "user", "{}", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at)"
              " VALUES(?,?,?,?,?)", (PID, UID, "预算接口", "", db.now()))
        db.ex("DELETE FROM hosts WHERE user_id=?", (UID,))
        cls.host_id = db.add_host({"name": "budget-host", "host": "10.9.9.9",
                                   "username": "u", "gpu": 1,
                                   "gpu_price_per_hour": 5.0}, uid=UID)
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        code = json.dumps({"files": [{"path": "main.py", "content": "print(1)"}]})
        db.ex("""INSERT INTO experiments(id,user_id,project_id,title,innovation,status,
                                        exec_target,default_host_id,code_json)
                 VALUES(?,?,?,?,?,?,?,?,?)""",
              (EID, UID, PID, "预算接口实验", "A5", "draft", "ssh",
               cls.host_id, code))

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM run_queue WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM audit_log WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("DELETE FROM budget_ledger WHERE project_id=?", (PID,))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("DELETE FROM hosts WHERE user_id=?", (UID,))
        db.ex("DELETE FROM users WHERE id=?", (UID,))

    def setUp(self):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"
        db.ex("UPDATE projects SET monthly_budget=0 WHERE id=?", (PID,))
        db.ex("DELETE FROM budget_ledger WHERE project_id=?", (PID,))
        db.ex("DELETE FROM run_queue WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))

    def test_budget_status_endpoint(self):
        db.ex("UPDATE projects SET monthly_budget=? WHERE id=?", (33.0, PID))
        db.budget_reserve(PID, 12.5)
        r = self.client.get(f"/api/projects/{PID}/budget")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual(body["budget"], 33.0)
        self.assertAlmostEqual(body["used"], 12.5, places=6)
        self.assertAlmostEqual(body["available"], 20.5, places=6)
        self.assertEqual(len(body["entries"]), 1)
        self.assertEqual(body["entries"][0]["entry_kind"], "reserve")

    def test_reconcile_endpoint(self):
        r = self.client.get(f"/api/projects/{PID}/budget/reconcile")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["project_id"], PID)

    def test_run_blocked_by_budget(self):
        # 预估 = 1 小时 × 1 卡 × 5 元 = 5 元，预算 1 元必然拦下
        db.ex("UPDATE projects SET monthly_budget=? WHERE id=?", (1.0, PID))
        r = self.client.post(f"/api/experiments/{EID}/run", json={})
        self.assertEqual(r.status_code, 402, r.get_data(as_text=True))
        body = r.get_json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["blocked"], "budget")
        self.assertGreater(body["estimate"]["amount"], 1.0)
        q = db.q1("SELECT state, error FROM run_queue WHERE experiment_id=?", (EID,))
        self.assertEqual(q["state"], "blocked_budget")
        self.assertIn("预算不足", q["error"])
        self.assertEqual(db.latest_run(EID), None)


if __name__ == "__main__":
    unittest.main()
