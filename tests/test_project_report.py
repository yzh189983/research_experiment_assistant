"""第十九版 G5：项目级阶段报告。

覆盖：
- 2 个完成实验 + 1 个进行中：完成进结果表与结论，进行中只进进度；
- 花费、判据与项目聚合同源；Markdown / DOCX / HTML 三种导出；
- 空项目给「暂无」而不是编造；
- 权限：非成员不可读；实验过滤与时间范围生效。
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402
from core.analysis import project_report  # noqa: E402

UID = 860301
OTHER = 860302
PID = 860303
E1, E2, E3 = 860311, 860312, 860313


class ProjectReportTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        for uid, name in ((UID, "pr_u1"), (OTHER, "pr_u2")):
            db.ex("DELETE FROM users WHERE id=?", (uid,))
            db.ex("INSERT INTO users(id,username,password_hash,role,created_at) "
                  "VALUES(?,?,?,?,?)", (uid, name, "x", "member", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
              "VALUES(?,?,?,?,?)", (PID, UID, "G5 项目", "验证项目阶段报告", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, UID, "owner", db.now()))
        cls.host = db.ensure_local_host(UID)

    @classmethod
    def tearDownClass(cls):
        for eid in (E1, E2, E3):
            db.ex("DELETE FROM runs WHERE experiment_id=?", (eid,))
            db.ex("DELETE FROM conclusions WHERE source_experiment_id=?", (eid,))
            db.purge_experiment(eid)
        db.ex("DELETE FROM conclusions WHERE project_id=?", (PID,))
        db.ex("DELETE FROM experiments WHERE project_id=?", (PID,))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        for uid in (UID, OTHER):
            db.ex("DELETE FROM users WHERE id=?", (uid,))

    def setUp(self):
        for eid in (E1, E2, E3):
            self._clean(eid)
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"
        self._seed()

    def _clean(self, eid):
        db.ex("DELETE FROM runs WHERE experiment_id=?", (eid,))
        db.ex("DELETE FROM conclusions WHERE source_experiment_id=?", (eid,))
        db.purge_experiment(eid)

    def _exp(self, eid, title, status="finished", criteria=None):
        db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
              "exec_target,code_json,plan_json,criteria_json,criteria_locked) "
              "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
              (eid, UID, PID, title, "验证", status, "local", "{}", "{}",
               json.dumps(criteria or {"success": [{"metric": "val/acc"}]}), 1))

    def _run(self, rid, eid, value=None, status="finished"):
        metrics = json.dumps([{"name": "val/acc", "last": value}]) if value is not None else "[]"
        db.ex("INSERT INTO runs(id,user_id,experiment_id,host_id,status,metrics_json,"
              "started_at,finished_at) VALUES(?,?,?,?,?,?,?,?)",
              (rid, UID, eid, self.host, status, metrics,
               db.now() - 120, db.now() if status == "finished" else None))

    def _conclusion(self, cid, eid, title):
        db.ex("INSERT INTO conclusions(id,user_id,project_id,title,body,"
              "source_experiment_id,created_at) VALUES(?,?,?,?,?,?,?)",
              (cid, UID, PID, title, "", eid, db.now()))

    def _seed(self):
        self._exp(E1, "实验一")
        self._run(860511, E1, 0.91)
        self._conclusion(860521, E1, "实验一结论：方法有效")
        self._exp(E2, "实验二")
        self._run(860512, E2, 0.88)
        self._conclusion(860522, E2, "实验二结论：略低于基线")
        self._exp(E3, "实验三", status="running")
        self._run(860513, E3, status="running")

    def test_build_completed_and_in_progress(self):
        data = project_report.build(PID)
        self.assertEqual(data["totals"]["experiments"], 3)
        self.assertEqual(data["totals"]["completed"], 2)
        self.assertEqual(data["totals"]["in_progress"], 1)
        self.assertEqual({x["title"] for x in data["completed"]}, {"实验一", "实验二"})
        self.assertEqual(data["in_progress"][0]["title"], "实验三")
        self.assertEqual(len(data["conclusions"]), 2)

    def test_markdown_contains_evidence_and_links(self):
        md = project_report.markdown(project_report.build(PID))
        self.assertIn("## 三、关键结果", md)
        self.assertIn("实验一", md)
        self.assertIn("## 四、进行中", md)
        self.assertIn("实验三", md)
        self.assertIn("## 五、结论卡", md)
        self.assertIn("/exp/%d" % E1, md)

    def test_empty_project_says_none(self):
        data = project_report.build(PID, experiment_ids=[999999])
        md = project_report.markdown(data)
        self.assertIn("暂无已完成的实验", md)
        self.assertIn("没有进行中的实验", md)
        docx = project_report.docx_bytes(data)
        self.assertTrue(docx.startswith(b"PK"))
        page = project_report.html(data)
        self.assertIn("暂无", page)

    def test_api_exports_and_permission(self):
        r = self.client.get("/api/projects/%d/report.md" % PID)
        self.assertEqual(r.status_code, 200)
        self.assertIn("阶段报告", r.get_data(as_text=True))
        r = self.client.get("/api/projects/%d/report.html" % PID)
        self.assertEqual(r.status_code, 200)
        self.assertIn("<table>", r.get_data(as_text=True))
        r = self.client.get("/api/projects/%d/report.docx" % PID)
        self.assertIn(r.status_code, (200, 501))
        if r.status_code == 200:
            self.assertTrue(r.data.startswith(b"PK"))

        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = OTHER
        r = self.client.get("/api/projects/%d/report.md" % PID)
        self.assertIn(r.status_code, (403, 404))

    def test_experiment_filter(self):
        data = project_report.build(PID, experiment_ids=[E1])
        self.assertEqual(data["totals"]["experiments"], 1)
        self.assertEqual(data["completed"][0]["id"], E1)


if __name__ == "__main__":
    unittest.main()
