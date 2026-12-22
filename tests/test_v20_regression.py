"""第二十版回归：不启用 H1–H6 时不改变现有运行 / 对比 / 报告接口。

只断言「默认路径仍然可用、返回结构没有因为新功能多出必填字段」，
不重复各功能自己的验收（见 test_ideas / test_data_sync / test_smoke /
test_run_eta / test_checkpoints / test_replication）。
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import config  # noqa: E402
import app as app_module  # noqa: E402
from core import db  # noqa: E402
from core.analysis import report  # noqa: E402

UID, PID, EID = 867001, 867002, 867003


class V20RegressionTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("INSERT OR REPLACE INTO users(id,username,password_hash,role,created_at) "
              "VALUES(?,?,?,?,?)", (UID, "v20_reg", "x", "member", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
              "VALUES(?,?,?,?,?)", (PID, UID, "V20 回归项目", "", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, UID, "owner", db.now()))
        cls.host_id = db.ensure_local_host(UID)
        db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
              "exec_target,default_host_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
              (EID, UID, PID, "V20 回归实验", "x" * 20, "done", "local",
               cls.host_id, db.now()))
        db.ex("UPDATE experiments SET code_json=? WHERE id=?",
              (json.dumps({"entry": "main.py",
                           "files": [{"path": "main.py", "content": "print(1)\n"}]}), EID))
        with cls.client.session_transaction() as sess:
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        cls.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def setUp(self):
        self._ctx = config.as_user(UID)
        self._ctx.__enter__()
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
        rid = db.create_run(EID, self.host_id, remote_dir="", local_dir="")
        db.update_run(rid, status="finished", started_at=db.now() - 600,
                      finished_at=db.now(),
                      metrics_json=json.dumps([{"name": "val/acc", "last": 0.8,
                                                "best": 0.8, "points": 3}]))
        self.rid = rid

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def test_runs_api_shape(self):
        r = self.client.get("/api/experiments/%s/runs" % EID)
        self.assertEqual(r.status_code, 200)
        rows = r.get_json()
        self.assertIsInstance(rows, list)
        self.assertEqual(rows[0]["id"], self.rid)
        self.assertEqual(rows[0].get("purpose", "full"), "full")

    def test_compare_and_queue_api(self):
        r = self.client.get("/api/batch/compare?ids=%s" % EID)
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertIn("rows", body)
        self.assertIn("metric_names", body)
        self.assertEqual(body["rows"][0]["id"], EID)
        r = self.client.get("/api/run-queue")
        self.assertEqual(r.status_code, 200)
        self.assertIn("items", r.get_json())

    def test_report_unchanged_without_new_features(self):
        data = report.build(EID)
        self.assertIn("一、创新点", report.markdown(data))
        self.assertIn("四、实验结果", report.markdown(data))
        # 没有重复批次 → 不出现新章节
        self.assertNotIn("重复与不确定性", report.markdown(data))
        self.assertEqual(data.get("replication"), [])
        # 报告页仍能渲染
        r = self.client.get("/report/%s" % EID)
        self.assertEqual(r.status_code, 200)

    def test_new_endpoints_are_additive(self):
        r = self.client.get("/api/projects/%s/ideas" % PID)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["total"], 0)
        r = self.client.get("/api/projects/%s/transfers" % PID)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["items"], [])
        r = self.client.get("/api/runs/%s/checkpoints" % self.rid)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.get_json()["enabled"])
        r = self.client.get("/api/experiments/%s/smoke" % EID)
        self.assertEqual(r.status_code, 200)
        # 现有实验页仍可打开
        r = self.client.get("/exp/%s" % EID)
        self.assertEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main()
