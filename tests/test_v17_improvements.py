"""R1–R9（第 17 版现有功能修改建议）的回归测试。

覆盖服务端筛选与计数、项目页去 N+1、回收站确认框迁移、通知分页、
服务器编辑、全局搜索结果页、首屏瘦身与失败统计口径。
"""
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestV17Improvements(unittest.TestCase):
    UID = 7801

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        cls.uid = cls.UID
        db.ex("DELETE FROM users WHERE id=?", (cls.uid,))
        db.ex("INSERT INTO users(id,username,password_hash,role,created_at) VALUES(?,?,?,?,?)",
              (cls.uid, "v17user", "x", "member", db.now()))
        cls.pid = db.create_project("V17 项目", uid=cls.uid)

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM runs WHERE experiment_id IN "
              "(SELECT id FROM experiments WHERE user_id=?)", (cls.uid,))
        db.ex("DELETE FROM audit_log WHERE experiment_id IN "
              "(SELECT id FROM experiments WHERE user_id=?)", (cls.uid,))
        db.ex("DELETE FROM ai_outputs WHERE user_id=?", (cls.uid,))
        db.ex("DELETE FROM notifications WHERE user_id=?", (cls.uid,))
        db.ex("DELETE FROM experiments WHERE user_id=?", (cls.uid,))
        db.ex("DELETE FROM project_members WHERE user_id=?", (cls.uid,))
        db.ex("DELETE FROM projects WHERE owner_id=?", (cls.uid,))
        db.ex("DELETE FROM hosts WHERE user_id=?", (cls.uid,))
        db.ex("DELETE FROM users WHERE id=?", (cls.uid,))

    def setUp(self):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = self.uid
            sess["_csrf"] = "v17-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "v17-csrf"

    def _exp(self, title, status="done"):
        eid = db.create_experiment(title, "创新点 " + title, uid=self.uid, project_id=self.pid)
        db.ex("UPDATE experiments SET status=? WHERE id=?", (status, eid))
        return eid

    # ---------- R1 ----------
    def test_r1_server_side_filter_and_slim_columns(self):
        exps = [self._exp("R1 实验 %02d" % i, "failed" if i == 0 else "done") for i in range(25)]
        html = self.client.get("/?status=failed").get_data(as_text=True)
        self.assertIn("R1 实验 00", html)
        self.assertNotIn("R1 实验 01", html)
        # 首页不再把 innovation / plan_json / code_json 读进列表结果
        rows = db.list_experiments(uid=self.uid, project_id=self.pid)
        for key in ("innovation", "plan_json", "code_json"):
            self.assertNotIn(key, rows[0])

        data = self.client.get(
            "/api/experiments?with_total=1&limit=20&offset=0&archived=0&status=failed"
        ).get_json()
        self.assertEqual(data["total"], 1)
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(data["items"][0]["status"], "failed")
        # 默认仍返回数组，旧调用方不回归
        self.assertIsInstance(self.client.get("/api/experiments").get_json(), list)
        # 25 个实验时第 21 条以后也能翻到
        page2 = self.client.get(
            "/api/experiments?with_total=1&limit=20&offset=20&archived=0").get_json()
        self.assertEqual(len(page2["items"]), len(rows) - 20)
        for eid in exps[-1:]:
            self.assertTrue(eid)

    def test_r1_home_query_count_does_not_scale(self):
        for i in range(3):
            self._exp("R1Q %d" % i)
        conn = db.get_conn()
        calls = []

        def trace(sql):
            if sql.strip().upper().startswith("SELECT"):
                calls.append(sql)

        conn.set_trace_callback(trace)
        try:
            self.client.get("/")
        finally:
            conn.set_trace_callback(None)
        exp_selects = [s for s in calls
                       if re.search(r"FROM experiments e[ \n]", s)
                       and "FROM projects p" not in s]
        self.assertLessEqual(len(exp_selects), 2, exp_selects)
        for sql in exp_selects:
            self.assertNotIn("e.plan_json", sql.split("WHERE")[0])
            self.assertNotIn("e.code_json", sql.split("WHERE")[0])

    # ---------- R2 ----------
    def test_r2_project_page_counts_without_detail_queries(self):
        for i in range(8):
            db.create_project("R2 项目 %d" % i, uid=self.uid)
        projects = db.list_projects(uid=self.uid)
        self.assertTrue(all("member_count" in p for p in projects))
        self.assertTrue(any(p["member_count"] >= 1 for p in projects))
        conn = db.get_conn()
        calls = []
        conn.set_trace_callback(lambda s: calls.append(s))
        try:
            html = self.client.get("/projects").get_data(as_text=True)
        finally:
            conn.set_trace_callback(None)
        self.assertIn("V17 项目", html)
        # 旧实现的逐项目查询：SELECT * FROM experiments WHERE project_id=? 不应再出现
        detail = [s for s in calls if "FROM experiments e" in s and "project_id=?" in s]
        self.assertEqual(detail, [])

    # ---------- R3 ----------
    def test_r3_trash_uses_confirm_danger(self):
        eid = self._exp("R3 待删实验")
        self.assertTrue(db.delete_experiment(eid, uid=self.uid))
        html = self.client.get("/trash").get_data(as_text=True)
        self.assertNotIn("confirm(", html)
        self.assertIn("js/trash.js", html)

    # ---------- R4 ----------
    def test_r4_notifications_pagination_and_filters(self):
        for i in range(45):
            db.add_notification(self.uid, "R4 通知 %02d" % i,
                                kind="project" if i % 2 else "system")
        page = self.client.get("/api/notifications?limit=20&offset=0").get_json()
        self.assertEqual(page["total"], 45)
        self.assertEqual(len(page["items"]), 20)
        last = self.client.get("/api/notifications?limit=20&offset=40").get_json()
        self.assertEqual(len(last["items"]), 5)
        unread = self.client.get("/api/notifications?unread=1").get_json()
        self.assertEqual(unread["total"], 45)
        kind = self.client.get("/api/notifications?kind=project").get_json()
        self.assertEqual(kind["total"], 22)
        html = self.client.get("/notifications?page=3").get_data(as_text=True)
        self.assertIn("第 3 / 3 页", html)

    # ---------- R5 ----------
    def test_r5_search_page_and_totals(self):
        for i in range(6):
            self._exp("R5 test 实验 %d" % i)
        api = self.client.get("/api/search?q=R5&limit=20&with_total=1").get_json()
        self.assertGreaterEqual(api["totals"]["experiments"], 6)
        self.assertGreaterEqual(len(api["items"]), 6)
        typed = self.client.get("/api/search?q=R5&type=project&with_total=1").get_json()
        self.assertTrue(all(x["type"] == "project" for x in typed["items"]))
        page = self.client.get("/search?q=R5&type=experiment").get_data(as_text=True)
        self.assertIn("R5 test 实验", page)
        self.assertIn("只看实验", page)
        empty = self.client.get("/search").get_data(as_text=True)
        self.assertIn("最近访问", empty)
        self.assertIn("最近实验", empty)

    # ---------- R6 ----------
    def test_r6_host_edit_keeps_blank_secret(self):
        hid = db.add_host({"name": "R6 机器", "host": "10.0.0.9", "username": "root",
                           "auth_type": "password", "password": "old-pass",
                           "workdir": "~/runs", "gpu": 0}, uid=self.uid)
        old = db.get_host(hid, uid=self.uid, include_secrets=True)
        self.assertEqual(old["password"], "old-pass")
        self.assertEqual(old["key_path"], "")
        r = self.client.post("/api/hosts/%d" % hid, json={
            "name": "R6 机器改", "host": "10.0.0.9", "username": "root",
            "auth_type": "password", "password": "", "workdir": "/data/runs",
            "python_bin": "python3.11", "gpu": 1, "gpu_price_per_hour": 2.5, "port": 22,
        })
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        new = db.get_host(hid, uid=self.uid, include_secrets=True)
        self.assertEqual(new["name"], "R6 机器改")
        self.assertEqual(new["workdir"], "/data/runs")
        self.assertEqual(new["python_bin"], "python3.11")
        self.assertEqual(int(new["gpu"]), 1)
        self.assertEqual(new["password"], "old-pass")   # 留空 = 不修改
        # 切到密钥登录：旧密码被清空，新私钥写入
        r = self.client.post("/api/hosts/%d" % hid, json={
            "name": "R6 机器改", "host": "10.0.0.9", "username": "root",
            "auth_type": "key", "key_path": "~/.ssh/id_ed25519", "workdir": "/data/runs",
            "python_bin": "python3.11", "gpu": 1, "gpu_price_per_hour": 2.5, "port": 22,
        })
        self.assertEqual(r.status_code, 200)
        switched = db.get_host(hid, uid=self.uid, include_secrets=True)
        self.assertEqual(switched["password"], "")
        self.assertEqual(switched["key_path"], "~/.ssh/id_ed25519")
        listed = self.client.get("/api/hosts").get_json()
        self.assertTrue(any(h["id"] == hid and h["workdir"] == "/data/runs" for h in listed))
        # 本机是内置执行位置，不可编辑
        local = db.ensure_local_host(uid=self.uid)
        r = self.client.post("/api/hosts/%d" % local, json={
            "name": "x", "host": "127.0.0.1", "username": "u",
            "auth_type": "password", "password": "x"})
        self.assertEqual(r.status_code, 400)

    # ---------- R7 ----------
    def test_r7_settings_has_dirty_guard(self):
        js = open(os.path.join(ROOT, "static/js/settings.js"), encoding="utf-8").read()
        self.assertIn("beforeunload", js)
        self.assertIn("settings-dirty", js)
        self.assertIn("is-dirty", js)

    # ---------- R8 ----------
    def test_r8_experiment_first_screen_is_slim(self):
        eid = self._exp("R8 大实验", "finished")
        host = db.ensure_local_host(uid=self.uid)
        marker = "R8-LOG-MARKER-" + ("x" * 20000)
        for i in range(30):
            rid = db.create_run(eid, host, "/tmp/r", "/tmp/l", uid=self.uid)
            db.ex("UPDATE runs SET log_tail=?, summary_json=?, finished_at=?, status='finished' "
                  "WHERE id=?", (marker, json.dumps({"big": "y" * 8000}), db.now(), rid))
        html = self.client.get("/exp/%d" % eid).get_data(as_text=True)
        self.assertNotIn("R8-LOG-MARKER", html)
        self.assertNotIn("log_tail", html)
        slim = db.list_runs(eid, slim=True)
        self.assertTrue(slim)
        for key in ("log_tail", "summary_json", "diagnosis_json", "review_json"):
            self.assertNotIn(key, slim[0])
        self.assertIn("dataset_json", slim[0])
        tail = self.client.get("/api/runs/%d/tail" % int(slim[0]["id"])).get_json()
        self.assertIn("R8-LOG-MARKER", tail["log_tail"])
        audits = self.client.get("/api/experiments/%d/audits" % eid)
        self.assertEqual(audits.status_code, 200)
        outputs = self.client.get("/api/experiments/%d/ai-outputs" % eid)
        self.assertEqual(outputs.status_code, 200)

    # ---------- R9 ----------
    def test_r9_recent_failed_window_and_all_runs_page(self):
        eid = self._exp("R9 失败统计", "failed")
        host = db.ensure_local_host(uid=self.uid)
        recent = []
        for status in ("failed", "failed", "lost"):
            rid = db.create_run(eid, host, "/tmp/r", "/tmp/l", uid=self.uid)
            db.ex("UPDATE runs SET status=?, started_at=?, finished_at=? WHERE id=?",
                  (status, db.now() - 3600, db.now() - 1800, rid))
            recent.append(rid)
        old = db.create_run(eid, host, "/tmp/r", "/tmp/l", uid=self.uid)
        db.ex("UPDATE runs SET status='failed', started_at=?, finished_at=? WHERE id=?",
              (db.now() - 8 * 86400, db.now() - 8 * 86400, old))
        self.assertEqual(db.count_recent_failed_runs(uid=self.uid, days=7), 3)
        self.assertEqual(db.count_recent_failed_runs(uid=self.uid, days=30), 4)
        home = self.client.get("/").get_data(as_text=True)
        self.assertIn("近 7 天有", home)
        all_runs = self.client.get("/runs").get_data(as_text=True)
        self.assertIn("R9 失败统计", all_runs)
        self.assertIn("run #%d" % recent[0], all_runs)
        self.assertIn("全部运行 →", home)
        # 列表列收口：最近运行不再读日志尾
        row = db.recent_runs(1, uid=self.uid)[0]
        self.assertNotIn("log_tail", row)


if __name__ == "__main__":
    unittest.main()
