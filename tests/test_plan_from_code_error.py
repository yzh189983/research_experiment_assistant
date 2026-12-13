"""代码生成失败 → 按报错重做实验方案。

代码写不出来，几乎都是方案里「指标 / 基线 / 实现细节」太空。
这条链路要求：报错原文与上一版方案一起进提示词，方案以旧稿为底稿补全，
并且页面刷新后还能从 /last-error 找回报错继续重做。
"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402
from core.ai import planner  # noqa: E402
import web.experiments as experiments_module  # noqa: E402
import web.jobs as jobs_module  # noqa: E402

U_OWNER, U_OUTSIDER = 9345, 9346
CODE_ERR = "code 失败：模型没有返回代码内容，通常是方案信息太少"


class TestPlanFromCodeError(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        for uid, name in ((U_OWNER, "planfix_owner"), (U_OUTSIDER, "planfix_out")):
            db.ex("DELETE FROM users WHERE id=?", (uid,))
            db.ex("INSERT INTO users(id,username,password_hash,role,created_at)"
                  " VALUES(?,?,?,?,?)", (uid, name, "x", "member", db.now()))
        cls.eid = db.create_experiment("报错重做方案", "用一致性正则提升配准精度", uid=U_OWNER)
        db.ex("UPDATE experiments SET plan_json=? WHERE id=?",
              (json.dumps({"title": "旧方案", "metrics": [{"name": "dice"}]}), cls.eid))

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM stream_events WHERE experiment_id=?", (cls.eid,))
        db.ex("DELETE FROM experiments WHERE id=?", (cls.eid,))
        for uid in (U_OWNER, U_OUTSIDER):
            db.ex("DELETE FROM users WHERE id=?", (uid,))

    def _login(self, uid):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = uid
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    # ---------- 提示词 ----------
    def test_prompt_carries_error_and_previous_plan(self):
        seen = {}

        def fake_chat(messages, **kw):
            seen["prompt"] = messages[0]["content"]
            return {"title": "补全后的方案", "metrics": [{"name": "dice"}]}

        with mock.patch.object(planner.llm, "chat_json", side_effect=fake_chat):
            out = planner.make_plan("用一致性正则提升配准精度",
                                    previous_plan={"title": "旧方案"},
                                    code_error=CODE_ERR)
        self.assertEqual(out["title"], "补全后的方案")
        self.assertIn(CODE_ERR, seen["prompt"])
        self.assertIn("<code_gen_error>", seen["prompt"])
        self.assertIn("<previous_plan>", seen["prompt"])
        self.assertIn("旧方案", seen["prompt"])

    def test_plain_plan_prompt_has_no_error_section(self):
        seen = {}

        def fake_chat(messages, **kw):
            seen["prompt"] = messages[0]["content"]
            return {"title": "普通方案"}

        with mock.patch.object(planner.llm, "chat_json", side_effect=fake_chat):
            planner.make_plan("随便一个创新点")
        self.assertNotIn("<code_gen_error>", seen["prompt"])
        self.assertNotIn("<previous_plan>", seen["prompt"])

    # ---------- 后台任务 ----------
    def test_job_plan_passes_previous_plan_and_error(self):
        captured = {}

        def fake_plan(innovation, feedback=None, baseline="", previous_plan=None, code_error=""):
            captured.update(previous_plan=previous_plan, code_error=code_error,
                            innovation=innovation)
            return {"title": "补全后的方案", "metrics": [{"name": "dice"}]}

        with mock.patch.object(jobs_module.planner, "make_plan", side_effect=fake_plan), \
                mock.patch.object(jobs_module, "_record_llm_usage", lambda *a, **k: None), \
                mock.patch.object(db, "add_audit", lambda *a, **k: None), \
                mock.patch.object(jobs_module.bus, "note", lambda *a, **k: None):
            app_module._job_plan(self.eid, None, CODE_ERR)

        self.assertEqual(captured["code_error"], CODE_ERR)
        self.assertEqual(captured["previous_plan"]["title"], "旧方案")
        self.assertIn("一致性正则", captured["innovation"])
        saved = json.loads(db.get_experiment(self.eid)["plan_json"])
        self.assertEqual(saved["title"], "补全后的方案")

    # ---------- 接口 ----------
    def test_api_plan_forwards_code_error(self):
        self._login(U_OWNER)
        captured = {}

        def fake_bg(exp_id, kind, fn, *args, **kw):
            captured.update(exp_id=exp_id, kind=kind, args=args, kw=kw)

        with mock.patch.object(experiments_module, "bg", side_effect=fake_bg):
            r = self.client.post("/api/experiments/%d/plan" % self.eid,
                                 json={"feedback": "补全指标", "code_error": CODE_ERR})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(captured["kind"], "plan")
        self.assertEqual(captured["args"][0], "补全指标")
        self.assertEqual(captured["args"][1], CODE_ERR)

    def test_api_plan_without_code_error_keeps_none(self):
        self._login(U_OWNER)
        captured = {}

        def fake_bg(exp_id, kind, fn, *args, **kw):
            captured.update(args=args)

        with mock.patch.object(experiments_module, "bg", side_effect=fake_bg):
            self.client.post("/api/experiments/%d/plan" % self.eid, json={"feedback": ""})
        self.assertIsNone(captured["args"][1])

    def test_last_error_returns_recent_code_failure(self):
        from core import bus
        bus.publish(self.eid, {"type": "job", "kind": "plan", "state": "error",
                               "error": "plan 失败：别的错"})
        bus.publish(self.eid, {"type": "job", "kind": "code", "state": "error",
                               "error": CODE_ERR})

        self._login(U_OWNER)
        r = self.client.get("/api/experiments/%d/last-error?kind=code" % self.eid)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIn("模型没有返回代码内容", r.get_json()["error"])

    def test_last_error_is_private(self):
        self._login(U_OUTSIDER)
        r = self.client.get("/api/experiments/%d/last-error?kind=code" % self.eid)
        self.assertIn(r.status_code, (403, 404))


if __name__ == "__main__":
    unittest.main()
