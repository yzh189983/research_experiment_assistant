"""U4 叠加图「就地比较」：dry_run 必须只算不写，避免速看污染报告与审计。"""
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

UID = 9801
PID = 9802
EID = 9803
PW = "dryrunpw123"


class StatsDryRunTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role,profile_json,created_at)"
              " VALUES(?,?,?,?,?,?)",
              (UID, "stats_dryrun", auth.hash_password(PW), "user", "{}", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at)"
              " VALUES(?,?,?,?,?)", (PID, UID, "dry-run 统计", "", db.now()))
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("""INSERT INTO experiments(id,user_id,project_id,title,innovation,status,
                                        exec_target,code_json)
                 VALUES(?,?,?,?,?,?,?,?)""",
              (EID, UID, PID, "dry-run 实验", "U4", "draft", "local",
               json.dumps({"files": [{"path": "main.py", "content": "print(1)"}]})))
        cls.runs = []
        for i, acc in enumerate((0.70, 0.72, 0.71, 0.90, 0.91, 0.89)):
            rid = db.create_run(EID, 0, "", "/tmp/dryrun", uid=UID)
            db.update_run(rid, uid=UID, status="finished", exit_code=0)
            for step in range(3):
                db.add_metric(rid, "acc", acc + step * 0.001, step=step)
            cls.runs.append(rid)

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM metrics WHERE run_id IN (SELECT id FROM runs WHERE experiment_id=?)",
              (EID,))
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM audit_log WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("DELETE FROM users WHERE id=?", (UID,))

    def setUp(self):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def _stats(self, dry_run):
        body = {"metric": "acc",
                "groups": {"A": self.runs[:3], "B": self.runs[3:]},
                "method": "holm"}
        if dry_run:
            body["dry_run"] = True
        r = self.client.post(f"/api/experiments/{EID}/stats", json=body)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r.get_json()

    def test_dry_run_computes_but_writes_nothing(self):
        audit_before = db.q1("SELECT COUNT(*) AS n FROM audit_log WHERE experiment_id=?",
                             (EID,))["n"]
        body = self._stats(dry_run=True)
        self.assertTrue(body.get("dry_run"))
        self.assertTrue(body.get("comparisons"))
        self.assertEqual(
            db.q1("SELECT COUNT(*) AS n FROM audit_log WHERE experiment_id=?", (EID,))["n"],
            audit_before, "dry_run 不应写审计")
        stats_json = db.q1("SELECT stats_json FROM runs WHERE id=?", (self.runs[-1],))
        self.assertFalse((stats_json or {})["stats_json"], "dry_run 不应写 run.stats_json")

    def test_real_run_still_persists(self):
        body = self._stats(dry_run=False)
        self.assertFalse(body.get("dry_run"))
        stats_json = db.q1("SELECT stats_json FROM runs WHERE id=?", (self.runs[-1],))
        self.assertTrue((stats_json or {})["stats_json"], "非 dry_run 应照常写入")
        self.assertTrue(db.q1("SELECT COUNT(*) AS n FROM audit_log"
                              " WHERE experiment_id=? AND stage='stats'", (EID,))["n"])


if __name__ == "__main__":
    unittest.main()
