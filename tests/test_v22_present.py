"""第二十二版 J4：组会汇报模式（一页页演示 / 离线 HTML / 可选 PPTX）。

覆盖：
- 有已完成实验的项目打开演示：页数与内容来自已有报告数据；没有实验 / 没有完成 run 不 500；
- 键盘翻页 / 退出脚本、打印样式、减少动效、全屏 API 与页码点；
- 离线单文件 HTML 无外链资源（内联 CSS / SVG / JS）；
- viewer 可看、非成员 404、未登录不可访问；只读分享链（密码 / 撤销 / 脱敏）可用；
- 缺图 / 缺结论 / 缺消融时页面仍有表或标「暂无」；
- 不改变 /report/<eid> 与现有导出接口；PPTX 可选（未安装时隐藏入口并给出提示）。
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
import config  # noqa: E402
from core import db  # noqa: E402
from core.analysis import present  # noqa: E402

UID, PID, EID = 886001, 886002, 886003
VIEWER, OTHER = 886004, 886005
EMPTY_PID, EMPTY_EID, RUNLESS_EID, METRICLESS_EID = 886006, 886007, 886008, 886009


class PresentTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        for uid, name in ((UID, "pr_owner"), (VIEWER, "pr_viewer"), (OTHER, "pr_other")):
            db.ex("INSERT OR REPLACE INTO users(id,username,password_hash,role,created_at) "
                  "VALUES(?,?,?,?,?)", (uid, name, "x", "member", db.now()))
        for pid, owner in ((PID, UID), (EMPTY_PID, UID)):
            db.ex("DELETE FROM projects WHERE id=?", (pid,))
            db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
                  "VALUES(?,?,?,?,?)", (pid, owner, "J4 演示项目 %s" % pid,
                                      "研究目标说明", db.now()))
            db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
                  "VALUES(?,?,?,?)", (pid, owner, "owner", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, VIEWER, "viewer", db.now()))
        cls.host_id = db.ensure_local_host(UID)
        for eid, title in ((EID, "J4 演示实验"), (EMPTY_EID, "空实验"),
                           (RUNLESS_EID, "没有完成的 run"),
                           (METRICLESS_EID, "没有指标的完成 run")):
            db.ex("DELETE FROM experiments WHERE id=?", (eid,))
            db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
                  "exec_target,default_host_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                  (eid, UID, PID if eid == EID else 0, title,
                   "验证方法 A 是否优于基线 B（10.0.0.7 内网地址仅测试）", "done",
                   "local", cls.host_id, db.now()))
        plan = {"core_claim": "方法 A 优于基线 B", "hypothesis": ["A 的准确率更高"],
                "metrics": [{"name": "val/acc"}], "method": "对比实验"}
        crit = {"success": [{"metric": "val/acc", "op": ">=", "threshold": 0.7}]}
        db.ex("UPDATE experiments SET plan_json=?, criteria_json=? WHERE id=?",
              (json.dumps(plan, ensure_ascii=False),
               json.dumps(crit, ensure_ascii=False), EID))
        db.ex("DELETE FROM runs WHERE experiment_id IN (?,?,?)",
              (EID, RUNLESS_EID, METRICLESS_EID))
        rid = db.create_run(EID, cls.host_id, remote_dir="", local_dir="")
        summary = {
            "verdict": "支持", "one_liner": "方法 A 在验证集上优于基线 B。",
            "key_findings": ["A 的 val/acc 达到 0.82"], "next_steps": ["换更大数据集验证"],
            "limitations": ["只跑了一次"], "anomalies": [],
            "metrics_stats": [{"name": "val/acc", "points": 3, "first": 0.7,
                               "last": 0.82, "best": 0.82}],
            "verification": {"criteria": {"checks": [
                {"kind": "success", "criterion": "val/acc >= 0.7",
                 "observed": 0.82, "status": "pass"}]}},
        }
        db.ex("UPDATE runs SET status='finished', started_at=?, finished_at=?, "
              "metrics_json=?, summary_json=?, env_json=? WHERE id=?",
              (db.now() - 600, db.now(),
               json.dumps([{"name": "val/acc", "last": 0.82, "best": 0.82, "points": 3}]),
               json.dumps(summary, ensure_ascii=False),
               json.dumps({"seed": 42, "python": "3.11"}), rid))
        for i, v in enumerate((0.7, 0.8, 0.82)):
            db.ex("INSERT INTO metrics(run_id,name,value,step,ts) VALUES(?,?,?,?,?)",
                  (rid, "val/acc", v, i + 1, db.now() - 300 + i * 30))
        # 没有完成的 run（只有 pending）
        rid2 = db.create_run(RUNLESS_EID, cls.host_id, remote_dir="", local_dir="")
        db.ex("UPDATE runs SET status='pending' WHERE id=?", (rid2,))
        # 有完成的 run，但没有指标 / 结论（缺图场景）
        rid3 = db.create_run(METRICLESS_EID, cls.host_id, remote_dir="", local_dir="")
        db.ex("UPDATE runs SET status='finished', started_at=?, finished_at=?, "
              "metrics_json='[]' WHERE id=?", (db.now() - 60, db.now(), rid3))
        with cls.client.session_transaction() as sess:
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        cls.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def setUp(self):
        self._ctx = config.as_user(UID)
        self._ctx.__enter__()
        self._login(UID)

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def _login(self, uid):
        with self.client.session_transaction() as sess:
            sess["uid"] = uid
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def _anon(self):
        c = app_module.app.test_client()
        return c

    def test_experiment_present_content_and_interactions(self):
        r = self.client.get("/exp/%s/present" % EID)
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        # 来自已有报告的数据
        self.assertIn("J4 演示实验", html)
        self.assertIn("研究问题与假设", html)
        self.assertIn("方法 A 优于基线 B", html)
        self.assertIn("主结果", html)
        self.assertIn("0.82", html)
        self.assertIn("val/acc", html)
        self.assertIn("结论与证据", html)
        self.assertIn("下一步与风险", html)
        self.assertIn("换更大数据集验证", html)
        # 交互：键盘 / 全屏 / 打印 / 减少动效 / 页码点
        for key in ("ArrowRight", "ArrowLeft", "Home", "End", "requestFullscreen",
                    "window.print", "p-dots", "p-counter", "p-fullscreen"):
            self.assertIn(key, html)
        self.assertIn("prefers-reduced-motion", html)
        self.assertIn("@media print", html)
        # 缺消融：对应页标「暂无」/ 空状态，不 500
        self.assertIn("暂无消融", html)
        # 不改变原有打印页 / 导出接口
        self.assertEqual(self.client.get("/report/%s" % EID).status_code, 200)
        md = self.client.get("/api/experiments/%s/report.md" % EID)
        self.assertEqual(md.status_code, 200)
        self.assertIn("# J4 演示实验", md.get_data(as_text=True))
        # 附录可选开关
        full = self.client.get("/exp/%s/present" % EID).get_data(as_text=True)
        noapp = self.client.get("/exp/%s/present?appendix=0" % EID).get_data(as_text=True)
        self.assertIn("附录：复现配置与审计", full)
        self.assertNotIn("附录：复现配置与审计", noapp)

    def test_empty_and_no_finished_run(self):
        r = self.client.get("/exp/%s/present" % EMPTY_EID)
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("还没有可演示的数据", html)
        r = self.client.get("/exp/%s/present" % RUNLESS_EID)
        self.assertEqual(r.status_code, 200)
        self.assertIn("还没有可演示的数据", r.get_data(as_text=True))
        # 空项目
        r = self.client.get("/project/%s/present" % EMPTY_PID)
        self.assertEqual(r.status_code, 200)
        self.assertIn("还没有可演示的数据", r.get_data(as_text=True))
        # 有完成 run 但没有指标 / 结论：主结果页仍有表 + 缺图替代文字
        r = self.client.get("/exp/%s/present" % METRICLESS_EID)
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("暂无统计", html)
        self.assertIn("暂无曲线数据", html)

    def test_project_present_and_offline_html(self):
        r = self.client.get("/project/%s/present" % PID)
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("J4 演示项目 %s" % PID, html)
        self.assertIn("主结果", html)
        self.assertIn("J4 演示实验", html)
        self.assertIn("对比 / 消融", html)
        # 离线单文件 HTML：内联 CSS / SVG / JS，无外链请求
        off = self.client.get("/project/%s/present/offline.html" % PID)
        self.assertEqual(off.status_code, 200)
        body = off.get_data(as_text=True)
        self.assertIn("<style>", body)
        self.assertIn("<script>", body)
        self.assertIn("p-deck", body)
        self.assertIn("ArrowRight", body)
        self.assertNotRegex(body, r"https?://")
        self.assertNotIn("<link", body)
        self.assertNotIn("@import", body)
        self.assertNotIn("src=\"http", body)
        self.assertNotIn("href=\"http", body)
        # 实验离线 HTML 也含内联 SVG 图
        off2 = self.client.get("/exp/%s/present/offline.html" % EID)
        self.assertEqual(off2.status_code, 200)
        body2 = off2.get_data(as_text=True)
        self.assertIn("<svg", body2)
        self.assertNotRegex(body2, r"https?://")
        self.assertNotIn("src=\"/static", body2)
        # 缺图（没有指标）时主结果页仍有表 / 替代文字
        r = self.client.get("/exp/%s/present" % METRICLESS_EID)
        self.assertIn("暂无曲线数据", r.get_data(as_text=True))

    def test_permissions_and_share(self):
        # 未登录不可访问
        anon = self._anon()
        r = anon.get("/exp/%s/present" % EID)
        self.assertIn(r.status_code, (302, 401))
        r = anon.get("/project/%s/present" % PID)
        self.assertIn(r.status_code, (302, 401))
        # viewer 可看（只读）
        self._login(VIEWER)
        self.assertEqual(self.client.get("/project/%s/present" % PID).status_code, 200)
        self.assertEqual(self.client.get("/exp/%s/present" % EID).status_code, 200)
        # 非成员 404
        self._login(OTHER)
        self.assertIn(self.client.get("/project/%s/present" % PID).status_code, (403, 404))
        self.assertEqual(self.client.get("/exp/%s/present" % EID).status_code, 404)
        # 只读分享链：无需登录可看演示 / 离线 HTML
        self._login(UID)
        r = self.client.post("/api/experiments/%s/shares" % EID,
                             json={"ttl_hours": 2})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        token = r.get_json()["share"]["token"]
        share_id = r.get_json()["share"]["id"]
        anon = self._anon()
        r = anon.get("/observe/%s/present" % token)
        self.assertEqual(r.status_code, 200)
        self.assertIn("J4 演示实验", r.get_data(as_text=True))
        self.assertIn("p-deck", r.get_data(as_text=True))
        page = r.get_data(as_text=True)
        self.assertIn("/observe/%s/present/offline.html" % token, page)
        off = anon.get("/observe/%s/present/offline.html" % token)
        self.assertEqual(off.status_code, 200)
        self.assertNotRegex(off.get_data(as_text=True), r"https?://")
        # 项目分享也能看演示
        r = self.client.post("/api/projects/%s/shares" % PID, json={"ttl_hours": 2})
        ptoken = r.get_json()["share"]["token"]
        r = anon.get("/observe/%s/present" % ptoken)
        self.assertEqual(r.status_code, 200)
        self.assertIn("J4 演示项目 %s" % PID, r.get_data(as_text=True))
        # 密码保护：无密码 → 提示页；带密码 → 可看
        r = self.client.post("/api/experiments/%s/shares" % EID,
                             json={"ttl_hours": 2, "password": "pw123"})
        pshare = r.get_json()["share"]
        r = anon.get("/observe/%s/present" % pshare["token"])
        self.assertIn("访问密码", r.get_data(as_text=True))
        self.assertNotIn("p-deck", r.get_data(as_text=True))
        r = anon.get("/observe/%s/present?p=pw123" % pshare["token"])
        self.assertEqual(r.status_code, 200)
        self.assertIn("p-deck", r.get_data(as_text=True))
        # 脱敏分享：IP 不进入公开演示
        r = self.client.post("/api/experiments/%s/shares" % EID,
                             json={"ttl_hours": 2, "redact": True})
        rtoken = r.get_json()["share"]["token"]
        html = anon.get("/observe/%s/present" % rtoken).get_data(as_text=True)
        self.assertNotIn("10.0.0.7", html)
        self.assertIn("[IP]", html)
        # 撤销后不可看
        db.revoke_share_link(share_id, uid=UID)
        self.assertEqual(anon.get("/observe/%s/present" % token).status_code, 404)
        # 老的只读观察 token 也可进演示（兼容已有分享链）
        from core import auth
        obs = auth.make_observe_token(UID, EID)
        r = anon.get("/observe/%s/present" % obs)
        self.assertEqual(r.status_code, 200)
        self.assertIn("p-deck", r.get_data(as_text=True))

    def test_pptx_optional(self):
        html = self.client.get("/exp/%s/present" % EID).get_data(as_text=True)
        if present.pptx_available():
            self.assertIn("/exp/%s/present.pptx" % EID, html)
            r = self.client.get("/exp/%s/present.pptx" % EID)
            self.assertEqual(r.status_code, 200)
            self.assertIn("presentationml", r.mimetype)
            self.assertTrue(r.data.startswith(b"PK"))
        else:
            # 未安装时隐藏入口并提示，演示视图不受影响
            self.assertNotIn("/exp/%s/present.pptx" % EID, html)
            self.assertIn("PPTX 不可用", html)
            r = self.client.get("/exp/%s/present.pptx" % EID)
            self.assertEqual(r.status_code, 501)
            self.assertIn("python-pptx", r.get_json()["error"])
            self.assertEqual(self.client.get("/exp/%s/present" % EID).status_code, 200)

    def test_deleted_or_unknown(self):
        self.assertEqual(self.client.get("/exp/999999/present").status_code, 404)
        self.assertEqual(self.client.get("/project/999999/present").status_code, 404)
        self.assertEqual(self.client.get("/exp/%s/present/offline.html" % EMPTY_EID).status_code, 200)


if __name__ == "__main__":
    unittest.main()
