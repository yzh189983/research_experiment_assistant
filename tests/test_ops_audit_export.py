"""A8 / E2 / 附录：进程心跳与 /healthz、项目级审计、run 明细 CSV、结论 FTS 检索。

这几项的共同风险是「看起来有，实际没接上」：
- healthz 只有在 REKIT_EXPECT_WORKER=1 时才该因为心跳缺失 503，纯 web 部署不能被自己探死；
- 项目审计必须只出本项目的账（含项目级动作），不能把别人项目/实验的审计混进来；
- runs.csv 的列要稳定，参数/种子/花费/产物数各就各位；
- 结论检索换 FTS 后，标题/正文/条件/标签都还得能搜到。
"""
import csv
import io
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402

U_OWNER, U_OUTSIDER = 9401, 9402


class OpsBase(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        for uid, name in ((U_OWNER, "ops_owner"), (U_OUTSIDER, "ops_outsider")):
            db.ex("DELETE FROM users WHERE id=?", (uid,))
            db.ex("INSERT INTO users(id,username,password_hash,role,profile_json,created_at)"
                  " VALUES(?,?,?,?,?,?)", (uid, name, "x", "member", "{}", db.now()))
        cls.pid = db.create_project("ops-audit-proj", uid=U_OWNER)
        cls.other_pid = db.create_project("ops-audit-other", uid=U_OUTSIDER)

    @classmethod
    def tearDownClass(cls):
        for pid in (getattr(cls, "pid", None), getattr(cls, "other_pid", None)):
            if pid:
                db.ex("DELETE FROM experiments WHERE project_id=?", (int(pid),))
                db.ex("DELETE FROM project_members WHERE project_id=?", (int(pid),))
                db.ex("DELETE FROM projects WHERE id=?", (int(pid),))
        db.ex("DELETE FROM process_beats WHERE name=?", ("executor",))
        for uid in (U_OWNER, U_OUTSIDER):
            db.ex("DELETE FROM users WHERE id=?", (uid,))

    def setUp(self):
        db.ex("DELETE FROM audit_log WHERE project_id=? OR stage IN ('policy','budget','gpu')",
              (int(self.pid),))
        db.ex("DELETE FROM process_beats WHERE name=?", ("executor",))

    def login(self, uid):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = uid
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"


class TestHealthzBeat(OpsBase):

    def test_default_healthz_is_cheap_and_ok(self):
        r = self.client.get("/healthz")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual(body["db"], "ok")
        self.assertNotIn("worker", body)
        self.assertNotIn("leases", body)

    def test_verbose_reports_beat_and_schema(self):
        db.beat("executor", role="worker")
        r = self.client.get("/healthz?verbose=1")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        for key in ("role", "leases", "queue", "schema_version", "disk_free_gb", "worker"):
            self.assertIn(key, body)
        self.assertLessEqual(body["worker"]["beat_age_sec"], 5)
        from core.storage import migrations
        self.assertEqual(body["schema_version"]["code"], migrations.CURRENT_VERSION)

    def test_expect_worker_without_beat_is_503(self):
        with mock.patch.dict(os.environ, {"REKIT_EXPECT_WORKER": "1"}):
            r = self.client.get("/healthz?verbose=1")
            self.assertEqual(r.status_code, 503)
            self.assertEqual(r.get_json()["worker"]["state"], "stale")
            db.beat("executor", role="worker")
            r = self.client.get("/healthz?verbose=1")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.get_json()["worker"]["state"], "ok")

    def test_stale_beat_is_reported(self):
        db.beat("executor", role="worker")
        db.ex("UPDATE process_beats SET beat_at=? WHERE name=?", (time.time() - 600, "executor"))
        with mock.patch.dict(os.environ, {"REKIT_EXPECT_WORKER": "1"}):
            r = self.client.get("/healthz?verbose=1")
        self.assertEqual(r.status_code, 503)
        self.assertGreater(r.get_json()["worker"]["beat_age_sec"], 90)


class TestProjectAudit(OpsBase):

    def test_project_audit_only_returns_own_project_rows(self):
        owner_exp = db.create_experiment("ops-audit-exp", "", uid=U_OWNER,
                                         project_id=self.pid)
        other_exp = db.create_experiment("ops-audit-other-exp", "", uid=U_OUTSIDER,
                                         project_id=self.other_pid)
        db.add_audit(0, "policy", "本项目的命令策略", project_id=self.pid)
        db.add_audit(int(owner_exp), "plan", "本项目实验的动作")
        db.add_audit(int(other_exp), "plan", "别人项目的动作")
        try:
            rows = db.list_audit(project_id=self.pid)["items"]
            actions = [r["action"] for r in rows]
            self.assertIn("本项目的命令策略", actions)
            self.assertIn("本项目实验的动作", actions)
            self.assertNotIn("别人项目的动作", actions)
        finally:
            db.ex("DELETE FROM audit_log WHERE experiment_id IN (?,?)",
                  (int(owner_exp), int(other_exp)))
            db.ex("DELETE FROM experiments WHERE id IN (?,?)",
                  (int(owner_exp), int(other_exp)))

    def test_endpoint_requires_manage_and_supports_csv(self):
        db.add_audit(0, "policy", "导出用审计行", project_id=self.pid, actor="tester")
        self.login(U_OUTSIDER)
        self.assertEqual(self.client.get("/api/projects/%d/audit" % self.pid).status_code, 403)

        self.login(U_OWNER)
        r = self.client.get("/api/projects/%d/audit" % self.pid)
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual(body["project_id"], self.pid)
        self.assertIn("facets", body)
        self.assertTrue(any(x["action"] == "导出用审计行" for x in body["items"]))

        r = self.client.get("/api/projects/%d/audit?format=csv" % self.pid)
        self.assertEqual(r.status_code, 200)
        self.assertIn("attachment", r.headers.get("Content-Disposition", ""))
        text = r.data.decode("utf-8-sig")
        self.assertIn("导出用审计行", text)
        self.assertEqual(next(csv.reader(io.StringIO(text)))[0], "时间")

    def test_days_param_hides_rows_older_than_window(self):
        db.add_audit(0, "policy", "窗口内的动作", project_id=self.pid)
        db.add_audit(0, "policy", "很久以前的动作", project_id=self.pid)
        row = db.q1("SELECT id FROM audit_log WHERE project_id=? AND action=?",
                    (self.pid, "很久以前的动作"))
        db.ex("UPDATE audit_log SET ts=? WHERE id=?",
              (db.now() - 40 * 86400, int(row["id"])))
        self.login(U_OWNER)
        text = self.client.get(
            "/api/projects/%d/audit?format=csv&days=7" % self.pid).data.decode("utf-8-sig")
        self.assertIn("窗口内的动作", text)
        self.assertNotIn("很久以前的动作", text)


class TestRunsCsv(OpsBase):

    def test_runs_csv_has_stable_columns_and_rows(self):
        exp = db.create_experiment("ops-runs-csv", "", uid=U_OWNER, project_id=self.pid)
        try:
            run = db.create_run(int(exp), 0, "/tmp/r1", "/tmp/l1", uid=U_OWNER)
            self.assertTrue(run)
            runs = db.list_runs(int(exp))
            rid = int(runs[0]["id"])
            db.ex("UPDATE runs SET status='finished', started_at=?, finished_at=?,"
                  " env_json=?, summary_json=? WHERE id=?",
                  (time.time() - 600, time.time(), '{"seed": 42}',
                   '{"verdict": "支持", "duration": 600, "verification": {"criteria": {"summary": "通过"}}}',
                   rid))
            self.login(U_OWNER)
            r = self.client.get("/api/experiments/%d/runs.csv" % int(exp))
            self.assertEqual(r.status_code, 200)
            text = r.data.decode("utf-8-sig")
            rows = list(csv.reader(io.StringIO(text)))
            self.assertEqual(rows[0][:6],
                             ["run_id", "status", "exit_code", "started_at", "finished_at",
                              "duration_min"])
            self.assertEqual(len(rows), 2)
            row = rows[1]
            self.assertEqual(row[0], str(rid))
            self.assertEqual(row[1], "finished")
            self.assertEqual(row[6], "42")
            self.assertEqual(row[8], "通过")
            self.assertEqual(row[9], "支持")
        finally:
            db.ex("DELETE FROM runs WHERE experiment_id=?", (int(exp),))
            db.ex("DELETE FROM experiments WHERE id=?", (int(exp),))

    def test_runs_csv_requires_experiment_access(self):
        exp = db.create_experiment("ops-runs-csv-private", "", uid=U_OWNER, project_id=self.pid)
        try:
            self.login(U_OUTSIDER)
            self.assertIn(self.client.get("/api/experiments/%d/runs.csv" % int(exp)).status_code,
                          (403, 404))
        finally:
            db.ex("DELETE FROM experiments WHERE id=?", (int(exp),))


class TestConclusionSearch(OpsBase):

    def test_search_hits_title_body_conditions_tags(self):
        exp = db.create_experiment("ops-concl", "", uid=U_OWNER, project_id=self.pid)
        try:
            for title, body, cond, tags in (
                    ("配准一致性提升", "正文无关", "", ""),
                    ("另一个结论", "正文里提到 zyxq-body-token", "", ""),
                    ("第三个结论", "", "条件：zyxq-cond-token", ""),
                    ("第四个结论", "", "", "zyxq-tag-token")):
                db.ex("INSERT INTO conclusions(user_id,project_id,source_experiment_id,"
                      "title,body,conditions,counterexamples,tags,created_at)"
                      " VALUES(?,?,?,?,?,?,?,?,?)",
                      (U_OWNER, int(self.pid), int(exp), title, body, cond, "", tags, db.now()))
            for token in ("配准一致性", "zyxq-body-token", "zyxq-cond-token", "zyxq-tag-token"):
                hits = db.list_conclusions(self.pid, token)
                self.assertTrue(hits, token)
            got = db.search_conclusions(U_OWNER, "zyxq-body-token", limit=10)
            self.assertTrue(got)
        finally:
            db.ex("DELETE FROM conclusions WHERE project_id=?", (int(self.pid),))
            db.ex("DELETE FROM experiments WHERE id=?", (int(exp),))


if __name__ == "__main__":
    unittest.main()
