"""U3 提交前可比性预检：只读、只回传涉及待提交组的差异。"""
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

UID = 9701
PID = 9702
EID = 9703
PW = "precheckpw123"


class PrecheckApiTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role,profile_json,created_at)"
              " VALUES(?,?,?,?,?,?)",
              (UID, "precheck_api", auth.hash_password(PW), "user", "{}", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at)"
              " VALUES(?,?,?,?,?)", (PID, UID, "预检接口", "", db.now()))
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("""INSERT INTO experiments(id,user_id,project_id,title,innovation,status,
                                        exec_target,code_json)
                 VALUES(?,?,?,?,?,?,?,?)""",
              (EID, UID, PID, "预检接口实验", "U3", "draft", "local",
               json.dumps({"files": [{"path": "main.py", "content": "print(1)"}]})))
        cls.ds_v3 = db.add_project_dataset(PID, "imagenet", uid=UID, version="v3")
        cls.ds_v4 = db.add_project_dataset(PID, "imagenet", uid=UID, version="v4")
        cls.run_id = db.create_run(EID, 0, "", "/tmp/precheck", uid=UID, git_sha="abc123")
        db.update_run(cls.run_id, uid=UID, status="finished", exit_code=0,
                      dataset_json=json.dumps(db.dataset_snapshot(PID, [cls.ds_v3]),
                                              ensure_ascii=False),
                      env_json=json.dumps({"seed": 1, "python": "3.11.4"}))

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM run_queue WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM audit_log WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("DELETE FROM project_datasets WHERE project_id=?", (PID,))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("DELETE FROM users WHERE id=?", (UID,))

    def setUp(self):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def _pre(self, body):
        r = self.client.post(f"/api/experiments/{EID}/precheck", json=body)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r.get_json()

    def test_same_dataset_is_ok(self):
        body = self._pre({"dataset_ids": [self.ds_v3]})
        self.assertTrue(body["compared"])
        self.assertEqual(body["level"], "ok", body)
        self.assertEqual(body["factors"], [])
        self.assertEqual(body["base_run_id"], self.run_id)

    def test_dataset_version_change_is_blocker(self):
        body = self._pre({"dataset_ids": [self.ds_v4]})
        self.assertEqual(body["level"], "blocker", body)
        self.assertTrue(any(f["key"].startswith("dataset:") for f in body["factors"]))
        self.assertIn("dataset:imagenet", body["blockers"])
        # 「统一为上次版本」要用到基线数据集
        self.assertEqual([d["id"] for d in body["base_datasets"]], [self.ds_v3])

    def test_matrix_param_diff_is_warn_not_blocker(self):
        body = self._pre({"dataset_ids": [self.ds_v3],
                          "matrix": {"lr": ["1e-3", "1e-4"]}})
        self.assertEqual(body["level"], "warn", body)
        self.assertEqual(body["pending"], 2)
        self.assertTrue(any(f["key"] == "param:lr" for f in body["factors"]))
        self.assertNotIn("lr", body["blockers"])

    def test_precheck_writes_nothing(self):
        runs_before = db.q1("SELECT COUNT(*) AS n FROM runs WHERE experiment_id=?",
                            (EID,))["n"]
        queue_before = db.q1("SELECT COUNT(*) AS n FROM run_queue WHERE experiment_id=?",
                             (EID,))["n"]
        audit_before = db.q1("SELECT COUNT(*) AS n FROM audit_log WHERE experiment_id=?",
                             (EID,))["n"]
        self._pre({"dataset_ids": [self.ds_v4]})
        self._pre({"dataset_ids": [self.ds_v3], "matrix": {"seed": [1, 2, 3]}})
        self.assertEqual(db.q1("SELECT COUNT(*) AS n FROM runs WHERE experiment_id=?",
                               (EID,))["n"], runs_before)
        self.assertEqual(db.q1("SELECT COUNT(*) AS n FROM run_queue WHERE experiment_id=?",
                               (EID,))["n"], queue_before)
        self.assertEqual(db.q1("SELECT COUNT(*) AS n FROM audit_log WHERE experiment_id=?",
                               (EID,))["n"], audit_before)


if __name__ == "__main__":
    unittest.main()
