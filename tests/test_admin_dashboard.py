"""运营看板：/admin 页面、/api/admin/overview 数据接口、管理员代办改密。"""
import json
import os
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402
from core.infra import auth  # noqa: E402

ADMIN_U = 9401
MEMBER_U = 9402
ADMIN_PW = "adminpw123"
MEMBER_PW = "memberpw123"


class AdminDashboardTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        for uid, name, pw, role in ((ADMIN_U, "ops_admin", ADMIN_PW, "admin"),
                                    (MEMBER_U, "ops_member", MEMBER_PW, "member")):
            db.ex("DELETE FROM users WHERE id=?", (uid,))
            db.ex("INSERT INTO users(id,username,password_hash,role,profile_json,created_at)"
                  " VALUES(?,?,?,?,?,?)",
                  (uid, name, auth.hash_password(pw), role, "{}", db.now()))
        # 一台从没用过的服务器 + 一条模型调用记录，供看板统计
        db.ex("DELETE FROM hosts WHERE user_id IN (?,?)", (ADMIN_U, MEMBER_U))
        db.ex("DELETE FROM usage_log WHERE user_id IN (?,?)", (ADMIN_U, MEMBER_U))
        db.add_host({"name": "t-lab", "host": "10.1.2.3", "port": 2222, "username": "lab",
                     "gpu": 1, "gpu_price_per_hour": 5.5}, uid=MEMBER_U)
        db.add_usage("test", model="deepseek-flash", prompt_tokens=120,
                     completion_tokens=80, cost=0.02, uid=MEMBER_U)

    @classmethod
    def tearDownClass(cls):
        for uid in (ADMIN_U, MEMBER_U):
            db.ex("DELETE FROM users WHERE id=?", (uid,))
        db.ex("DELETE FROM hosts WHERE user_id IN (?,?)", (ADMIN_U, MEMBER_U))
        db.ex("DELETE FROM usage_log WHERE user_id IN (?,?)", (ADMIN_U, MEMBER_U))

    def setUp(self):
        db.ex("DELETE FROM audit_log WHERE action=?", ("重置用户密码",))
        for uid, pw in ((ADMIN_U, ADMIN_PW), (MEMBER_U, MEMBER_PW)):
            db.update_user(uid, password_hash=auth.hash_password(pw))

    def _login(self, uid):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = uid
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    # ---------- 鉴权 ----------
    def test_anonymous_redirected(self):
        with self.client.session_transaction() as sess:
            sess.clear()
        r = self.client.get("/admin")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login", r.headers["Location"])

    def test_member_forbidden(self):
        self._login(MEMBER_U)
        self.assertEqual(self.client.get("/admin").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/overview").status_code, 403)

    def test_admin_page_renders(self):
        self._login(ADMIN_U)
        r = self.client.get("/admin")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("运营看板", html)
        self.assertIn("ad-kpis", html)
        self.assertIn("__ADMIN__", html)

    # ---------- 数据接口 ----------
    def test_budget_in_first_paint(self):
        """E7：预算必须进页面首屏数据，否则要手点一次「刷新」警示带才出现。"""
        self._login(ADMIN_U)
        from unittest import mock
        with mock.patch.object(app_module.config, "load_config",
                               return_value={"limits": {"monthly_cost": 0.01}}):
            html = self.client.get("/admin").get_data(as_text=True)
            d = self.client.get("/api/admin/overview?days=14").get_json()
        block = html.split("window.__ADMIN__ = ", 1)[1].split(";</script>", 1)[0]
        first = json.loads(block)
        self.assertIn("budget", first)
        self.assertTrue(first["budget"]["over"])
        self.assertGreater(first["budget"]["pct"], 100)
        self.assertEqual(d["budget"]["limit"], 0.01)
        self.assertAlmostEqual(d["budget"]["limit"], first["budget"]["limit"])

    def test_budget_disabled_shows_nothing(self):
        """阈值 0 = 关闭，不产生 over / warn，前端据此隐藏警示带。"""
        self._login(ADMIN_U)
        from unittest import mock
        with mock.patch.object(app_module.config, "load_config",
                               return_value={"limits": {"monthly_cost": 0}}):
            d = self.client.get("/api/admin/overview").get_json()
        self.assertEqual(d["budget"]["limit"], 0)
        self.assertFalse(d["budget"]["over"])
        self.assertFalse(d["budget"]["warn"])
        self.assertEqual(d["budget"]["pct"], 0)

    def test_overview_shape(self):
        self._login(ADMIN_U)
        d = self.client.get("/api/admin/overview?days=7").get_json()
        self.assertEqual(d["days"], 7)
        for key in ("totals", "users", "trend", "generated_at", "since"):
            self.assertIn(key, d)
        for key in ("users", "projects", "experiments", "runs", "runs_running",
                    "runs_finished", "runs_failed", "tokens", "cost", "active_week"):
            self.assertIn(key, d["totals"])
        names = [u["username"] for u in d["users"]]
        self.assertIn("ops_admin", names)
        self.assertIn("ops_member", names)
        me = next(u for u in d["users"] if u["username"] == "ops_admin")
        for key in ("projects", "experiments", "runs", "conclusions", "tokens",
                    "cost", "last_active", "role"):
            self.assertIn(key, me)

    def test_servers_section(self):
        self._login(ADMIN_U)
        d = self.client.get("/api/admin/overview").get_json()
        self.assertIn("servers", d)
        s = next(x for x in d["servers"] if x["host"] == "10.1.2.3")
        self.assertEqual(s["owner"], "ops_member")
        self.assertEqual(s["port"], 2222)
        self.assertEqual(s["gpu"], 1)
        self.assertAlmostEqual(s["gpu_price_per_hour"], 5.5, places=2)
        # 凭据一律不外泄
        for key in ("password", "key_path", "auth_type"):
            self.assertNotIn(key, s)
        for key in ("last_seen", "last_run", "last_snapshot", "running", "never_used"):
            self.assertIn(key, s)
        # 这台没有任何 run / 快照 / 终端，应标记为从未连接
        self.assertEqual(s["never_used"], 1)
        self.assertEqual(d["totals"]["hosts"], len(d["servers"]))
        self.assertGreaterEqual(d["totals"]["hosts_never"], 1)

    def test_models_section(self):
        self._login(ADMIN_U)
        d = self.client.get("/api/admin/overview").get_json()
        self.assertIn("models", d)
        m = next(x for x in d["models"] if x["model"] == "deepseek-flash")
        self.assertGreaterEqual(m["calls"], 1)
        self.assertGreaterEqual(m["tokens"], 200)
        self.assertGreaterEqual(m["users"], 1)
        self.assertIn("last_at", m)
        u = next(x for x in d["users"] if x["username"] == "ops_member")
        self.assertEqual(u["main_model"], "deepseek-flash")
        self.assertTrue(u["models"])
        self.assertGreaterEqual(u["hosts"], 1)
        self.assertGreaterEqual(u["llm_calls"], 1)

    def test_overview_days_clamped(self):
        self._login(ADMIN_U)
        self.assertEqual(self.client.get("/api/admin/overview?days=999").get_json()["days"], 90)
        self.assertEqual(self.client.get("/api/admin/overview?days=1").get_json()["days"], 7)
        self.assertEqual(self.client.get("/api/admin/overview?days=abc").get_json()["days"], 14)

    # ---------- 代办改密 ----------
    def test_admin_resets_member_password(self):
        self._login(ADMIN_U)
        r = self.client.post("/api/users/%d/password" % MEMBER_U,
                             json={"password": "newpw456789"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(auth.verify_password(db.get_user(MEMBER_U), "newpw456789"))
        row = db.q1("SELECT user_id, detail_json FROM audit_log"
                    " WHERE action='重置用户密码' ORDER BY id DESC LIMIT 1")
        self.assertIsNotNone(row)
        self.assertEqual(row["user_id"], ADMIN_U)
        self.assertIn("ops_member", row["detail_json"])

    def test_member_cannot_reset_others(self):
        self._login(MEMBER_U)
        r = self.client.post("/api/users/%d/password" % ADMIN_U,
                             json={"password": "hacked12345"})
        self.assertEqual(r.status_code, 403)
        self.assertTrue(auth.verify_password(db.get_user(ADMIN_U), ADMIN_PW))

    def test_short_password_rejected(self):
        self._login(ADMIN_U)
        r = self.client.post("/api/users/%d/password" % MEMBER_U, json={"password": "123"})
        self.assertEqual(r.status_code, 400)

    def test_missing_user_404(self):
        self._login(ADMIN_U)
        r = self.client.post("/api/users/99999999/password", json={"password": "abcdef123"})
        self.assertEqual(r.status_code, 404)

    def test_admin_can_reset_own_password(self):
        self._login(ADMIN_U)
        r = self.client.post("/api/users/%d/password" % ADMIN_U, json={"password": "selfpw888888"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(auth.verify_password(db.get_user(ADMIN_U), "selfpw888888"))
        # 改自己不该记成「代办」
        row = db.q1("SELECT COUNT(*) AS n FROM audit_log WHERE action='重置用户密码'")
        self.assertEqual(row["n"], 0)

    # ---------- F14 成本总账 ----------
    def _mk_exp(self, title="成本用例"):
        eid = db.ex("INSERT INTO experiments(user_id,title,innovation,created_at)"
                    " VALUES(?,?,?,?)", (MEMBER_U, title, "x", db.now()))
        self.addCleanup(db.ex, "DELETE FROM experiments WHERE id=?", (eid,))
        return eid

    def _mk_run(self, eid, host_id, status, started_at, finished_at, heartbeat_at=None,
                diagnosis=None):
        if diagnosis is None:
            rid = db.ex("""INSERT INTO runs(user_id,experiment_id,host_id,status,started_at,
                           finished_at,heartbeat_at) VALUES(?,?,?,?,?,?,?)""",
                        (MEMBER_U, eid, host_id, status, started_at, finished_at, heartbeat_at))
        else:
            rid = db.ex("""INSERT INTO runs(user_id,experiment_id,host_id,status,started_at,
                           finished_at,heartbeat_at,diagnosis_json) VALUES(?,?,?,?,?,?,?,?)""",
                        (MEMBER_U, eid, host_id, status, started_at, finished_at, heartbeat_at,
                         json.dumps(diagnosis, ensure_ascii=False)))
        self.addCleanup(db.ex, "DELETE FROM runs WHERE id=?", (rid,))
        return rid

    def _host_id(self):
        return db.q1("SELECT id FROM hosts WHERE host='10.1.2.3'")["id"]

    def test_cost_section(self):
        self._login(ADMIN_U)
        base = self.client.get("/api/admin/overview?days=7").get_json()["cost"]
        t = db.now()
        eid = self._mk_exp()
        self._mk_run(eid, self._host_id(), "finished", t - 3600, t, t)
        c = self.client.get("/api/admin/overview?days=7").get_json()["cost"]
        for key in ("gpu", "llm", "total", "gpu_hours", "billable_ratio",
                    "unpriced_hosts", "by_user", "by_host", "llm_tokens"):
            self.assertIn(key, c)
        # 1 小时 × 1 卡 × 5.5 元/卡时
        self.assertAlmostEqual(c["gpu"] - base["gpu"], 5.5, places=2)
        self.assertAlmostEqual(c["gpu_hours"] - base["gpu_hours"], 1.0, places=2)
        self.assertAlmostEqual(c["total"], c["gpu"] + c["llm"], places=3)
        self.assertGreaterEqual(c["llm"], 0.02)       # setUpClass 里那条 usage
        h = next(x for x in c["by_host"] if x["host_id"] == self._host_id())
        self.assertAlmostEqual(h["price"], 5.5, places=2)
        self.assertGreaterEqual(h["runs"], 1)
        u = next(x for x in self.client.get("/api/admin/overview").get_json()["users"]
                 if x["username"] == "ops_member")
        self.assertAlmostEqual(u["gpu_cost"] - 0, 5.5, places=2)
        self.assertAlmostEqual(u["gpu_hours"], 1.0, places=2)
        self.assertGreaterEqual(u["llm_cost"], 0.02)

    def test_lost_run_uses_heartbeat(self):
        """lost 没有 finished_at 时用心跳兜底，卡时不该是 0。"""
        t = db.now()
        eid = self._mk_exp("lost 兜底")
        rid = self._mk_run(eid, self._host_id(), "lost", t - 3600, None, t - 1800)
        row = next(x for x in db.gpu_cost_rows(experiment_id=eid) if x["run_id"] == rid)
        self.assertTrue(row["estimated"])
        self.assertAlmostEqual(row["hours"], 0.5, places=2)
        self.assertAlmostEqual(row["gpu_hours"], 0.5, places=2)
        # 单价 5.5 × 0.5 小时
        self.assertAlmostEqual(row["cost"], 2.75, places=2)

    def test_stopped_run_stops_billing(self):
        """stopped 是已结束状态，不能按「现在」继续累计（否则成本会无限膨胀）。"""
        t = db.now()
        eid = self._mk_exp("stopped 计费")
        rid = self._mk_run(eid, self._host_id(), "stopped", t - 7200, t - 3600)
        row = next(x for x in db.gpu_cost_rows(experiment_id=eid) if x["run_id"] == rid)
        self.assertFalse(row["running"])
        self.assertAlmostEqual(row["hours"], 1.0, places=2)
        self.assertFalse(row["estimated"])

    def test_unpriced_host_reported(self):
        """单价为 0 的主机不计费，但要在 unpriced_hosts 里被数出来。"""
        self._login(ADMIN_U)
        db.ex("UPDATE hosts SET gpu_price_per_hour=0 WHERE id=?", (self._host_id(),))
        self.addCleanup(db.ex, "UPDATE hosts SET gpu_price_per_hour=5.5 WHERE id=?",
                        (self._host_id(),))
        t = db.now()
        eid = self._mk_exp("未填单价")
        self._mk_run(eid, self._host_id(), "finished", t - 3600, t, t)
        c = self.client.get("/api/admin/overview?days=7").get_json()["cost"]
        self.assertGreaterEqual(c["unpriced_hosts"], 1)
        self.assertLess(c["billable_ratio"], 1.0)

    # ---------- O2 卡点面板 ----------
    def test_alerts_section(self):
        self._login(ADMIN_U)
        t = db.now()
        hid = self._host_id()
        eid = self._mk_exp("卡点用例")
        stale_id = self._mk_run(eid, hid, "running", t - 3600, None, t - 600)
        qid = db.ex("""INSERT INTO run_queue(experiment_id,host_id,user_id,state,error,created_at)
                       VALUES(?,?,?,'queued','测试失败',?)""", (eid, hid, MEMBER_U, t - 4000))
        self.addCleanup(db.ex, "DELETE FROM run_queue WHERE id=?", (qid,))
        for i in range(3):
            self._mk_run(eid, hid, "failed", t - 300 - i, t - 290 - i)
        a = self.client.get("/api/admin/overview?days=7").get_json()["alerts"]
        for key in ("stale", "queue", "failing", "count"):
            self.assertIn(key, a)
        self.assertIn(stale_id, [x["id"] for x in a["stale"]])
        s = next(x for x in a["stale"] if x["id"] == stale_id)
        self.assertEqual(s["exp_title"], "卡点用例")
        self.assertEqual(s["username"], "ops_member")
        self.assertEqual(s["host_name"], "t-lab")
        self.assertIn(qid, [x["id"] for x in a["queue"]])
        self.assertEqual(next(x for x in a["queue"] if x["id"] == qid)["error"], "测试失败")
        f = next(x for x in a["failing"] if x["experiment_id"] == eid)
        self.assertEqual(f["failed"], 3)
        self.assertEqual(a["count"], len(a["stale"]) + len(a["queue"]) + len(a["failing"]))

    def test_alerts_ignore_stopped_runs(self):
        """stopped / cancelled 不算失败，不能进「连续失败」清单。"""
        self._login(ADMIN_U)
        t = db.now()
        eid = self._mk_exp("停止不算失败")
        for i, st in enumerate(("stopped", "cancelled", "canceled")):
            self._mk_run(eid, self._host_id(), st, t - 300 - i, t - 200 - i)
        a = self.client.get("/api/admin/overview?days=7").get_json()["alerts"]
        self.assertNotIn(eid, [x["experiment_id"] for x in a["failing"]])

    # ---------- O3 留存与分层 ----------
    def test_retention_section(self):
        self._login(ADMIN_U)
        t = db.now()
        uid = 9403
        db.ex("DELETE FROM users WHERE id=?", (uid,))
        db.ex("""INSERT INTO users(id,username,password_hash,role,profile_json,created_at,last_login)
                 VALUES(?,?,?,?,?,?,?)""",
              (uid, "ops_sleeping", auth.hash_password("sleeppw123"), "member", "{}",
               t - 200 * 86400, t - 100 * 86400))
        self.addCleanup(db.ex, "DELETE FROM users WHERE id=?", (uid,))
        d = self.client.get("/api/admin/overview?days=7").get_json()
        r = d["retention"]
        for key in ("dau", "wau", "mau", "activated", "activation_rate", "sleeping", "heat"):
            self.assertIn(key, r)
        # setUpClass 里那条 usage_log 是「现在」，三档都应数到这名成员
        self.assertGreaterEqual(r["dau"], 1)
        self.assertGreaterEqual(r["wau"], r["dau"])
        self.assertGreaterEqual(r["mau"], r["wau"])
        self.assertIn("ops_sleeping", [x["username"] for x in r["sleeping"]])
        self.assertEqual(len(r["heat"]["days"]), 30)
        for row in r["heat"]["rows"]:
            self.assertEqual(len(row["cells"]), 30)
            self.assertIn("uid", row)
        me = next(u for u in d["users"] if u["username"] == "ops_member")
        for key in ("streak", "active_days", "activate_hours"):
            self.assertIn(key, me)
        self.assertGreaterEqual(me["active_days"], 1)
        self.assertGreaterEqual(me["streak"], 1)
        # 注册 100 天后才有动作：不算「7 天内激活」
        sl = next(u for u in d["users"] if u["username"] == "ops_sleeping")
        self.assertIsNone(sl["activate_hours"])

    # ---------- O4 失败归因 ----------
    def test_failures_section(self):
        self._login(ADMIN_U)
        t = db.now()
        eid = self._mk_exp("失败归因")
        hid = self._host_id()
        self._mk_run(eid, hid, "failed", t - 300, t - 290,
                     diagnosis={"signature": "CUDA out of memory"})
        self._mk_run(eid, hid, "finished", t - 260, t - 240)      # OOM 之后跑通了
        self._mk_run(eid, hid, "failed", t - 200, t - 190,
                     diagnosis={"signature": "CUDA out of memory"})
        self._mk_run(eid, hid, "failed", t - 150, t - 140, diagnosis="")
        f = self.client.get("/api/admin/overview?days=7").get_json()["failures"]
        for key in ("top", "total", "median_hours", "by_exp"):
            self.assertIn(key, f)
        oom = next(x for x in f["top"] if x["sig"] == "CUDA out of memory")
        self.assertEqual(oom["n"], 2)
        self.assertEqual(oom["fixed"], 1)          # 后面第一个 run 跑通了
        self.assertAlmostEqual(oom["rate"], 0.5, places=3)
        self.assertIn("(未分类)", [x["sig"] for x in f["top"]])
        self.assertGreaterEqual(len(f["top"]), 2)
        self.assertLessEqual(len(f["top"]), 5)
        self.assertIn(eid, [x["experiment_id"] for x in f["by_exp"]])
        self.assertGreaterEqual(f["median_hours"], 0.0)
        # 合计 = 所有 failed / lost 的条数，包含「未分类」
        self.assertGreaterEqual(f["total"], 3)

    # ---------- O5 协作产出 / O6 安全概览 ----------
    def test_produce_section(self):
        self._login(ADMIN_U)
        t = db.now()
        base = self.client.get("/api/admin/overview?days=7").get_json()["produce"]
        eid = self._mk_exp("产出用例")
        cid = db.ex("""INSERT INTO conclusions(user_id,project_id,title,created_at,updated_at)
                       VALUES(?,0,'结论 A',?,?)""", (MEMBER_U, t, t))
        self.addCleanup(db.ex, "DELETE FROM conclusions WHERE id=?", (cid,))
        db.ex("""INSERT INTO conclusion_endorsements(conclusion_id,user_id,verdict,note,created_at)
                 VALUES(?,?,'agree','同意',?)""", (cid, ADMIN_U, t))
        self.addCleanup(db.ex, "DELETE FROM conclusion_endorsements WHERE conclusion_id=?", (cid,))
        rid = db.ex("""INSERT INTO review_requests(experiment_id,requester_id,reviewer_id,status,
                        requested_at,done_at) VALUES(?,?,?,'done',?,?)""",
                    (eid, MEMBER_U, ADMIN_U, t - 600, t))
        self.addCleanup(db.ex, "DELETE FROM review_requests WHERE id=?", (rid,))
        db.ex("""INSERT INTO repro_attempts(review_request_id,reviewer_id,status,created_at)
                 VALUES(?,?,'ok',?)""", (rid, ADMIN_U, t))
        self.addCleanup(db.ex, "DELETE FROM repro_attempts WHERE review_request_id=?", (rid,))
        db.ex("""INSERT INTO project_messages(user_id,project_id,kind,content,created_at)
                 VALUES(?,0,'user','你好',?)""", (MEMBER_U, t))
        self.addCleanup(db.ex, "DELETE FROM project_messages WHERE project_id=0 AND content='你好'")
        p = self.client.get("/api/admin/overview?days=7").get_json()["produce"]
        self.assertEqual(p["conclusions"] - base["conclusions"], 1)
        self.assertGreaterEqual(p["conclusions_week"] - base["conclusions_week"], 1)
        self.assertGreaterEqual(p["endorsements"] - base["endorsements"], 1)
        self.assertGreaterEqual(p["reviews"].get("done", 0) - base["reviews"].get("done", 0), 1)
        self.assertGreaterEqual(p["repro"]["n"] - base["repro"]["n"], 1)
        self.assertGreaterEqual(p["repro"]["ok"] - base["repro"]["ok"], 1)
        self.assertGreaterEqual(p["messages"] - base["messages"], 1)
        today = datetime.now().strftime("%Y-%m-%d")
        row = next((x for x in p["trend"] if x["d"] == today), None)
        self.assertIsNotNone(row)
        self.assertGreaterEqual(row["conclusions"], 1)
        self.assertGreaterEqual(row["reviews"], 1)

    def test_security_section(self):
        self._login(ADMIN_U)
        t = db.now()
        eid = self._mk_exp("分享用例")
        tok = "test-open-token-9401"
        db.ex("DELETE FROM share_links WHERE token=?", (tok,))
        db.ex("""INSERT INTO share_links(token,user_id,experiment_id,password_hash,views,
                 revoked,created_at) VALUES(?,?,?,'',7,0,?)""", (tok, MEMBER_U, eid, t))
        self.addCleanup(db.ex, "DELETE FROM share_links WHERE token=?", (tok,))
        db.ex("DELETE FROM audit_log WHERE action=?", ("看板测试动作",))
        db.ex("""INSERT INTO audit_log(user_id,action,actor,detail_json,ts)
                 VALUES(?,?,?,?,?)""",
              (ADMIN_U, "看板测试动作", "ops_admin", json.dumps({"target": "ops_member"}), t))
        self.addCleanup(db.ex, "DELETE FROM audit_log WHERE action=?", ("看板测试动作",))
        s = self.client.get("/api/admin/overview?days=7").get_json()["security"]
        for key in ("actions", "events", "resets", "open_links", "dormant"):
            self.assertIn(key, s)
        self.assertIn("看板测试动作", [x["action"] for x in s["actions"]])
        link = next(x for x in s["open_links"] if x["id"] == db.q1(
            "SELECT id FROM share_links WHERE token=?", (tok,))["id"])
        self.assertEqual(link["exp_title"], "分享用例")
        self.assertEqual(link["views"], 7)
        self.assertIn("ops_member", [x["username"] for x in s["open_links"]])
        self.assertEqual(s["events"], sum(int(x["n"] or 0) for x in s["actions"]))

    # ---------- O7 AI 用量细分 ----------
    def test_ai_section(self):
        self._login(ADMIN_U)
        db.add_usage("terminal_ask", model="ai-test-model", prompt_tokens=60,
                     completion_tokens=40, cost=0.01, uid=MEMBER_U)
        db.add_usage("", model="ai-test-blank", prompt_tokens=10, uid=MEMBER_U)
        self.addCleanup(db.ex, "DELETE FROM usage_log WHERE model LIKE 'ai-test-%'")
        d = self.client.get("/api/admin/overview").get_json()
        ai = d["ai"]
        for key in ("by_stage", "matrix", "main", "agent", "kaka"):
            self.assertIn(key, ai)
        stage = next(x for x in ai["by_stage"] if x["stage"] == "terminal_ask")
        self.assertGreaterEqual(stage["tokens"], 100)
        self.assertIn("terminal_ask", [x["stage"] for x in ai["by_stage"]])
        self.assertIn("(未标注)", [x["stage"] for x in ai["by_stage"]])   # 老数据空 stage 不消失
        m = next(x for x in ai["matrix"]
                 if x["model"] == "ai-test-model" and x["stage"] == "terminal_ask")
        self.assertGreaterEqual(m["calls"], 1)
        self.assertEqual(ai["main"]["ai-test-model"]["stage"], "terminal_ask")
        for key in ("n", "done", "failed", "steps", "minutes"):
            self.assertIn(key, ai["agent"])
        for key in ("convs", "msgs"):
            self.assertIn(key, ai["kaka"])

    # ---------- O8 每日快照环比 ----------
    def test_admin_stats_snapshot_compare(self):
        db.ex("DELETE FROM admin_stats_daily")
        self.addCleanup(db.ex, "DELETE FROM admin_stats_daily")
        self.assertEqual(db.admin_stats_compare()["delta"], {})   # 没有快照就不给环比
        prev = db.admin_stats_write("2000-01-01")
        t = db.now()
        eid = self._mk_exp("快照用例")
        self._mk_run(eid, self._host_id(), "finished", t - 60, t - 10)
        cur = db.admin_stats_write()
        cmp = db.admin_stats_compare()
        self.assertEqual(cmp["today"], cur["day"])
        self.assertEqual(cmp["prev_day"], "2000-01-01")
        self.assertEqual(cmp["delta"]["runs"], cur["runs"] - prev["runs"])
        self.assertGreaterEqual(cmp["delta"]["runs"], 1)
        self.assertIn("users", cmp["delta"])
        d = self.client.get("/api/admin/overview?days=7").get_json()
        self.assertIn("compare", d)
        self.assertEqual(d["today"], cur["day"])
        self.assertEqual(d["compare"]["prev_day"], "2000-01-01")
        self.assertEqual(d["compare"]["delta"]["runs"], cmp["delta"]["runs"])

    def test_snapshot_is_idempotent(self):
        db.ex("DELETE FROM admin_stats_daily")
        self.addCleanup(db.ex, "DELETE FROM admin_stats_daily")
        a = db.admin_stats_write("2000-01-02")
        b = db.admin_stats_write("2000-01-02")
        n = db.q1("SELECT COUNT(*) AS n FROM admin_stats_daily")["n"]
        self.assertEqual(n, 1)
        self.assertEqual(a["runs"], b["runs"])

    # ---------- O10 服务器利用率 ----------
    def test_server_utilization(self):
        self._login(ADMIN_U)
        t = db.now()
        eid = self._mk_exp("利用率")
        self._mk_run(eid, self._host_id(), "finished", t - 3600, t, t)
        d = self.client.get("/api/admin/overview?days=7").get_json()
        s = next(x for x in d["servers"] if x["host"] == "10.1.2.3")
        self.assertIn("util", s)
        self.assertEqual(s["util"], round(s["gpu_hours"] / (7 * 24), 3))
        # 服务器表 11 列：算力栏多一个卡时占比
        self.assertGreaterEqual(s["gpu_hours"], 1.0)


if __name__ == "__main__":
    unittest.main()
