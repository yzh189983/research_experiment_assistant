"""E2 审计日志：管理员页面 / 检索接口 / 筛选 / 分页 / CSV 导出 / 鉴权。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402
from core.infra import auth  # noqa: E402

ADMIN_U = 9411
MEMBER_U = 9412
EXP_ID = 9413
ADMIN_PW = "audit-admin-pw"
MEMBER_PW = "audit-member-pw"
TAG = "审计测试"


class AdminAuditTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        for uid, name, pw, role in ((ADMIN_U, "au_admin", ADMIN_PW, "admin"),
                                    (MEMBER_U, "au_member", MEMBER_PW, "member")):
            db.ex("DELETE FROM users WHERE id=?", (uid,))
            db.ex("INSERT INTO users(id,username,password_hash,role,profile_json,created_at)"
                  " VALUES(?,?,?,?,?,?)",
                  (uid, name, auth.hash_password(pw), role, "{}", db.now()))
        db.ex("DELETE FROM experiments WHERE id=?", (EXP_ID,))
        db.ex("INSERT INTO experiments(id,user_id,title,innovation) VALUES(?,?,?,?)",
              (EXP_ID, MEMBER_U, "审计测试实验", "test"))
        db.ex("DELETE FROM audit_log WHERE action LIKE ?", (TAG + "%",))
        db.add_audit(EXP_ID, "实验", TAG + "-动作A", decision="pass",
                     detail={"seed": 7}, uid=MEMBER_U)
        db.add_audit(EXP_ID, "复核", TAG + "-动作B", decision="fail",
                     detail={"reason": "指标不达标", "note": "审计关键词XYZ"},
                     uid=ADMIN_U)
        db.add_audit(0, "账号", TAG + "-动作C", detail={"target": "bob"},
                     uid=ADMIN_U)
        db.add_audit(0, "账号", TAG + "-动作D", detail={"formula": "=1+1"},
                     uid=ADMIN_U)

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM audit_log WHERE action LIKE ?", (TAG + "%",))
        db.ex("DELETE FROM experiments WHERE id=?", (EXP_ID,))
        for uid in (ADMIN_U, MEMBER_U):
            db.ex("DELETE FROM users WHERE id=?", (uid,))

    def setUp(self):
        for uid, pw in ((ADMIN_U, ADMIN_PW), (MEMBER_U, MEMBER_PW)):
            db.update_user(uid, password_hash=auth.hash_password(pw))

    def _login(self, uid):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = uid
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def _api(self, **params):
        from urllib.parse import urlencode
        return self.client.get("/api/admin/audit?" + urlencode(params))

    # ---------- 鉴权 ----------
    def test_anonymous_redirected(self):
        with self.client.session_transaction() as sess:
            sess.clear()
        r = self.client.get("/admin/audit")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login", r.headers["Location"])

    def test_member_forbidden(self):
        self._login(MEMBER_U)
        self.assertEqual(self.client.get("/admin/audit").status_code, 403)
        self.assertEqual(self._api(days=7).status_code, 403)
        self.assertEqual(self._api(format="csv").status_code, 403)

    # ---------- 页面 ----------
    def test_admin_page_renders(self):
        self._login(ADMIN_U)
        r = self.client.get("/admin/audit")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("审计日志", html)
        self.assertIn("au-form", html)
        self.assertIn("au_admin", html)          # 账号下拉来自 users

    # ---------- 检索 ----------
    def test_default_list_has_join_fields(self):
        self._login(ADMIN_U)
        d = self._api(days=7).get_json()
        self.assertGreaterEqual(d["total"], 4)
        hit = [x for x in d["items"] if x["action"] == TAG + "-动作A"][0]
        self.assertEqual(hit["username"], "au_member")
        self.assertEqual(hit["experiment_title"], "审计测试实验")
        self.assertEqual(hit["detail"]["seed"], 7)

    def test_filter_by_action_and_user(self):
        self._login(ADMIN_U)
        d = self._api(days=7, action=TAG + "-动作B").get_json()
        self.assertEqual(d["total"], 1)
        self.assertEqual(d["items"][0]["user_id"], ADMIN_U)

        d = self._api(days=7, user_id=MEMBER_U).get_json()
        self.assertTrue(all(x["user_id"] == MEMBER_U for x in d["items"]))

    def test_filter_by_stage_and_experiment(self):
        self._login(ADMIN_U)
        d = self._api(days=7, stage="复核", action=TAG + "-动作B").get_json()
        self.assertEqual(d["total"], 1)
        d = self._api(days=7, experiment_id=EXP_ID).get_json()
        self.assertEqual(d["total"], 2)
        self.assertTrue(all(x["experiment_id"] == EXP_ID for x in d["items"]))

    def test_keyword_matches_detail_and_title(self):
        self._login(ADMIN_U)
        d = self._api(days=7, q="审计关键词XYZ").get_json()
        self.assertEqual(d["total"], 1)
        self.assertEqual(d["items"][0]["action"], TAG + "-动作B")
        d = self._api(days=7, q="审计测试实验").get_json()
        self.assertEqual(d["total"], 2)          # 按实验名也能命中

    def test_time_filter(self):
        self._login(ADMIN_U)
        d = self._api(days=7).get_json()
        self.assertGreater(d["total"], 0)
        future = self.client.get("/api/admin/audit?from=2999-01-01&days=0").get_json()
        self.assertEqual(future["total"], 0)
        # 非法日期不应 500，只是忽略该条件
        r = self.client.get("/api/admin/audit?from=not-a-date&days=7")
        self.assertEqual(r.status_code, 200)

    def test_pagination(self):
        self._login(ADMIN_U)
        first = self._api(days=7, action=TAG + "-动作A", size=1, page=1).get_json()
        self.assertEqual(first["pages"], 1)
        all_rows = self._api(days=7, size=2, page=1).get_json()
        self.assertGreaterEqual(all_rows["pages"], 2)
        second = self._api(days=7, size=2, page=2).get_json()
        ids_1 = {x["id"] for x in all_rows["items"]}
        ids_2 = {x["id"] for x in second["items"]}
        self.assertFalse(ids_1 & ids_2)

    # ---------- CSV ----------
    def test_csv_export(self):
        self._login(ADMIN_U)
        r = self._api(format="csv", days=7, action=TAG + "-动作A")
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/csv", r.headers["Content-Type"])
        self.assertIn("attachment", r.headers["Content-Disposition"])
        text = r.data.decode("utf-8-sig")
        self.assertTrue(r.data.startswith(b"\xef\xbb\xbf"))
        lines = [ln for ln in text.splitlines() if ln.strip()]
        self.assertIn("时间", lines[0])
        self.assertEqual(len(lines), 2)          # 表头 + 1 条

    def test_csv_escapes_formula_injection(self):
        from web.settings import _audit_csv
        raw = _audit_csv([{
            "ts": 0, "username": "au_admin", "action": "=cmd|' /C calc'!A0",
            "decision": "+1", "detail": {},
        }]).decode("utf-8-sig")
        self.assertIn("\"'=cmd|", raw)
        self.assertIn("\"'+1\"", raw)

    # ---------- 索引 ----------
    def test_audit_time_index_exists(self):
        rows = db.q("PRAGMA index_list(audit_log)")
        names = {r["name"] for r in rows}
        self.assertIn("idx_audit_ts", names)
        self.assertIn("idx_audit_user_ts", names)


if __name__ == "__main__":
    unittest.main()
