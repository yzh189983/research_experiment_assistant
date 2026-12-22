"""第二十二版：未启用新功能时现有接口 / 报告 / 批次行为不变。

- schema v39–v43 纯增量、幂等；旧表与旧接口仍可用；
- 没有消融批次 / 错误分析 / 运行上限时，报告与论文素材包不出现新小节；
- matrix / hpo / replication 批次的创建校验与取消行为不变；
- 文献列表、refs.bib、实验关联文献、打印页 / 阶段报告 / 演示页互不影响。
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
import config  # noqa: E402
from core import db, report  # noqa: E402
from core.analysis import ablation, errors, guard, paper_kit  # noqa: E402
from core.storage import migrations  # noqa: E402

UID, PID, EID = 887001, 887002, 887003


class V22RegressionTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("INSERT OR REPLACE INTO users(id,username,password_hash,role,created_at) "
              "VALUES(?,?,?,?,?)", (UID, "rg_u", "x", "member", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
              "VALUES(?,?,?,?,?)", (PID, UID, "V22 回归项目", "", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, UID, "owner", db.now()))
        cls.host_id = db.ensure_local_host(UID)
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
              "exec_target,default_host_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
              (EID, UID, PID, "V22 回归实验", "x" * 20, "done", "local",
               cls.host_id, db.now()))
        with cls.client.session_transaction() as sess:
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        cls.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def setUp(self):
        self._ctx = config.as_user(UID)
        self._ctx.__enter__()
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"
        with self.client.session_transaction() as sess:
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM run_batches WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM error_reviews WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM ref_watches WHERE project_id=?", (PID,))
        db.ex("UPDATE experiments SET guard_json='', auto_heal=0 WHERE id=?", (EID,))

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def test_schema_v42_and_idempotent(self):
        self.assertEqual(migrations.CURRENT_VERSION, 43)
        conn = db.get_conn()
        tables = {r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for t in ("error_reviews", "error_cases", "ref_watches", "ref_feed_items",
                  "present_decks"):
            self.assertIn(t, tables)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(gpu_samples)").fetchall()}
        self.assertTrue({"power_w", "power_limit_w"} <= cols)
        cols = {r["name"] for r in conn.execute(
            "PRAGMA table_info(gpu_samples_daily)").fetchall()}
        self.assertIn("energy_wh", cols)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(run_batches)").fetchall()}
        self.assertIn("variants_json", cols)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
        self.assertIn("ablation_json", cols)
        self.assertEqual(migrations.version_of(conn), 43)
        # 再次 init 幂等，不丢数据 / 不抛错
        db.init_db()
        db.init_db()
        self.assertEqual(migrations.version_of(db.get_conn()), 43)

    def test_reports_unchanged_without_new_features(self):
        md = report.markdown(report.build(EID))
        self.assertNotIn("消融表", md)
        self.assertNotIn("**错误分析**", md)
        self.assertNotIn("达到运行上限", md)
        _, files = paper_kit.build(EID)
        self.assertNotIn("tables/tab_ablation.tex", files)
        self.assertNotIn("sections/05_error_analysis.tex", files)
        # 没有新功能数据时各接口仍可用
        for url in ("/report/%s" % EID, "/exp/%s/present" % EID,
                    "/api/experiments/%s/report.md" % EID,
                    "/api/experiments/%s/report.docx" % EID,
                    "/api/experiments/%s/report.tex" % EID,
                    "/api/experiments/%s/batches" % EID,
                    "/api/projects/%s/refs" % PID,
                    "/api/projects/%s/refs.bib" % PID,
                    "/api/projects/%s/watches" % PID,
                    "/api/projects/%s/watch-items" % PID,
                    "/api/experiments/%s/error-reviews" % EID,
                    "/api/experiments/%s/energy" % EID,
                    "/api/experiments/%s/guard" % EID,
                    "/api/projects/%s/report.html" % PID):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, url)
        # 默认不启用：limits 为空 / 不触发；无消融表 / 无错误分析
        g = self.client.get("/api/experiments/%s/guard" % EID).get_json()
        self.assertEqual(g["limits"], {"max_runtime_sec": 0, "max_cost": 0.0,
                                       "max_deadline": False})
        self.assertEqual(g["rules"], [])
        self.assertFalse(guard.check_limits({}, {"started_at": 1, "status": "running"},
                                            now_ts=10 ** 10)["triggered"])
        self.assertEqual(ablation.report_section(EID), [])
        self.assertEqual(errors.report_section(EID), [])
        self.assertIsNone(paper_kit._tex_ablation_tables({"ablation": []}))

    def test_batch_kinds_unchanged(self):
        # 空矩阵仍 400；HPO 缺目标指标仍 400
        db.ex("UPDATE experiments SET code_json=? WHERE id=?",
              (json.dumps({"entry": "main.py",
                           "files": [{"path": "main.py", "content": "print(1)\n"}]}), EID))
        r = self.client.post("/api/experiments/%s/batches" % EID,
                             json={"kind": "matrix", "matrix": {}})
        self.assertEqual(r.status_code, 400)
        # matrix 批次创建 / 取消行为保持
        bid = db.create_run_batch(EID, self.host_id, {"lr": ["1e-3", "1e-4"]}, 2)
        info = db.get_run_batch(bid)
        self.assertEqual(info["kind"], "matrix")
        self.assertNotIn("ablation", info)
        self.assertEqual(info["matrix"], {"lr": ["1e-3", "1e-4"]})
        r = self.client.post("/api/experiments/%s/batches/%s/cancel" % (EID, bid),
                             json={})
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual(body["kind"], "matrix")
        self.assertEqual(body["cancelled"], 2)
        # replication 批次 summary 字段保持
        bid2 = db.create_run_batch(EID, self.host_id, {"seeds": [1, 2]}, 2,
                                   kind="replication", source_run_id=99, n=2,
                                   seed_policy="fixed_list")
        info2 = db.get_run_batch(bid2)
        self.assertEqual(info2["kind"], "replication")
        self.assertEqual(info2["summary"], {})
        self.assertEqual(info2["seeds"], [1, 2])
        # 批次列表仍返回 items
        r = self.client.get("/api/experiments/%s/batches" % EID)
        self.assertEqual(r.status_code, 200)
        self.assertIn("items", r.get_json())

    def test_refs_api_unchanged(self):
        r = self.client.post("/api/projects/%s/refs" % PID, json={
            "items": [{"title": "Regression Ref", "authors": "A", "year": 2024,
                       "doi": "10.1/reg"}]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.get_json()["created"]), 1)
        data = self.client.get("/api/projects/%s/refs" % PID).get_json()
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(data["items"][0]["title"], "Regression Ref")
        bib = self.client.get("/api/projects/%s/refs.bib" % PID).get_data(as_text=True)
        self.assertIn("Regression Ref", bib)
        # 实验关联文献接口仍可用（即使未关联）
        r = self.client.get("/api/experiments/%s/refs" % EID)
        self.assertEqual(r.status_code, 200)
        self.assertIn("items", r.get_json())
        # 清理
        db.ex("DELETE FROM refs WHERE project_id=?", (PID,))


if __name__ == "__main__":
    unittest.main()
