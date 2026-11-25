"""F24 实验日历：计划 CRUD、按月过滤与跨用户隔离。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402


class TestPlans(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        cls.u1, cls.u2 = 9201, 9202
        for uid, name in ((cls.u1, "plantest_u1"), (cls.u2, "plantest_u2")):
            db.ex("DELETE FROM users WHERE id=?", (uid,))
            db.ex("INSERT INTO users(id,username,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                  (uid, name, "x", "member", db.now()))

    @classmethod
    def tearDownClass(cls):
        for uid in (cls.u1, cls.u2):
            db.ex("DELETE FROM exp_plans WHERE user_id=?", (uid,))
            db.ex("DELETE FROM users WHERE id=?", (uid,))

    def setUp(self):
        for uid in (self.u1, self.u2):
            db.ex("DELETE FROM exp_plans WHERE user_id=?", (uid,))

    def _login(self, uid):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = uid
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def _create(self, **data):
        body = {"plan_date": "2026-11-25", "title": "跑通 baseline"}
        body.update(data)
        return self.client.post("/api/plans", json=body)

    # ---------- 页面与鉴权 ----------
    def test_page_renders(self):
        self._login(self.u1)
        r = self.client.get("/calendar")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"cal-grid", r.data)

    def test_api_requires_login(self):
        with self.client.session_transaction() as sess:
            sess.clear()
        self.client.environ_base.pop("HTTP_X_CSRF_TOKEN", None)
        self.assertEqual(self.client.get("/api/plans").status_code, 401)

    def test_write_requires_csrf(self):
        self._login(self.u1)
        self.client.environ_base.pop("HTTP_X_CSRF_TOKEN", None)
        r = self.client.post("/api/plans", json={"plan_date": "2026-11-25", "title": "x"})
        self.assertEqual(r.status_code, 403)

    # ---------- 增删改 ----------
    def test_create_and_list_by_month(self):
        self._login(self.u1)
        r = self._create()
        self.assertEqual(r.status_code, 200, r.data)
        item = r.get_json()["item"]
        self.assertEqual(item["status"], "planned")
        self.assertEqual(item["plan_date"], "2026-11-25")

        self._create(plan_date="2026-12-02", title="下月的事")
        nov = self.client.get("/api/plans?month=2026-11").get_json()
        self.assertEqual(len(nov["items"]), 1)
        self.assertEqual(nov["month"], "2026-11")
        dec = self.client.get("/api/plans?month=2026-12").get_json()
        self.assertEqual(len(dec["items"]), 1)

    def test_invalid_input_rejected(self):
        self._login(self.u1)
        self.assertEqual(self._create(title="").status_code, 400)
        self.assertEqual(self._create(plan_date="2026-02-30").status_code, 400)
        self.assertEqual(self._create(plan_date="11-25").status_code, 400)

    def test_update_status_note_and_date(self):
        self._login(self.u1)
        pid = self._create().get_json()["item"]["id"]

        r = self.client.post("/api/plans/%d" % pid,
                             json={"status": "done", "note": "跑出 0.82"})
        self.assertEqual(r.status_code, 200, r.data)
        item = r.get_json()["item"]
        self.assertEqual(item["status"], "done")
        self.assertEqual(item["note"], "跑出 0.82")

        # 顺延到第二天
        r = self.client.post("/api/plans/%d" % pid, json={"plan_date": "2026-11-26"})
        self.assertEqual(r.get_json()["item"]["plan_date"], "2026-11-26")

        stats = self.client.get("/api/plans?month=2026-11").get_json()["stats"]
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["done"], 1)
        self.assertEqual(stats["rate"], 100.0)

    def test_delete(self):
        self._login(self.u1)
        pid = self._create().get_json()["item"]["id"]
        self.assertEqual(self.client.post("/api/plans/%d/delete" % pid).status_code, 200)
        self.assertEqual(self.client.get("/api/plans?month=2026-11").get_json()["items"], [])
        # 重复删除应为 404
        self.assertEqual(self.client.post("/api/plans/%d/delete" % pid).status_code, 404)

    def test_unknown_field_is_ignored(self):
        self._login(self.u1)
        pid = self._create().get_json()["item"]["id"]
        r = self.client.post("/api/plans/%d" % pid, json={"user_id": self.u2})
        self.assertEqual(r.status_code, 400)  # 无合法字段

    # ---------- 隔离 ----------
    def test_cross_user_isolation(self):
        self._login(self.u1)
        pid = self._create(title="u1 的私有计划").get_json()["item"]["id"]

        self._login(self.u2)
        self.assertEqual(self.client.get("/api/plans?month=2026-11").get_json()["items"], [])
        self.assertEqual(self.client.post("/api/plans/%d" % pid, json={"status": "done"}).status_code, 404)
        self.assertEqual(self.client.post("/api/plans/%d/delete" % pid).status_code, 404)

        self._login(self.u1)
        self.assertEqual(db.get_exp_plan(pid, uid=self.u1)["title"], "u1 的私有计划")

    def test_foreign_project_reference_dropped(self):
        self._login(self.u1)
        r = self._create(project_id=999999, experiment_id=999998)
        self.assertEqual(r.status_code, 200)
        item = r.get_json()["item"]
        self.assertEqual(item["project_id"], 0)
        self.assertEqual(item["experiment_id"], 0)


if __name__ == "__main__":
    unittest.main()
