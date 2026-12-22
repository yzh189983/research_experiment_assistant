"""文件助手：问答与任务合并（统一入口 / 意图路由 / 任务上下文与模型）。"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import auth, db  # noqa: E402
from core.agent import term_agent, term_assistant  # noqa: E402
from web import terminal as web_terminal  # noqa: E402

UID = 9811
HID = 9812
PW = "assistant-test-pw"


class TestAssistantCore(unittest.TestCase):
    def setUp(self):
        db.ex("DELETE FROM agent_steps WHERE task_id IN "
              "(SELECT id FROM agent_tasks WHERE user_id=?)", (UID,))
        db.ex("DELETE FROM agent_tasks WHERE user_id=?", (UID,))

    def tearDown(self):
        db.ex("DELETE FROM agent_steps WHERE task_id IN "
              "(SELECT id FROM agent_tasks WHERE user_id=?)", (UID,))
        db.ex("DELETE FROM agent_tasks WHERE user_id=?", (UID,))

    # ---------- 路由 ----------
    def test_heuristic_questions_go_to_answer(self):
        for msg in ("这个报错怎么修？", "总结这个文件", "这个函数是做什么的", "有什么风险"):
            self.assertEqual(term_assistant.heuristic_mode(msg), "answer", msg)

    def test_heuristic_operations_go_to_task(self):
        for msg in ("清理 /data 下的旧日志", "列出当前目录最大的文件", "看看 /data 还剩多少空间"):
            self.assertEqual(term_assistant.heuristic_mode(msg), "task", msg)

    def test_classify_prefers_model_json(self):
        with mock.patch.object(term_agent, "ready", return_value=True), \
             mock.patch.object(term_assistant.llm, "chat_json",
                               return_value={"mode": "task"}) as ask:
            self.assertEqual(term_assistant.classify("帮我把日志归一下档", cwd="/data"), "task")
        self.assertIn("/data", ask.call_args[0][0][0]["content"])

    def test_classify_falls_back_to_heuristic_on_error_or_bad_shape(self):
        with mock.patch.object(term_agent, "ready", return_value=True), \
             mock.patch.object(term_assistant.llm, "chat_json",
                               side_effect=RuntimeError("boom")):
            self.assertEqual(term_assistant.classify("清理旧日志"), "task")
        with mock.patch.object(term_agent, "ready", return_value=True), \
             mock.patch.object(term_assistant.llm, "chat_json",
                               return_value={"mode": "weird"}):
            self.assertEqual(term_assistant.classify("总结这个文件"), "answer")

    def test_no_llm_means_answer(self):
        with mock.patch.object(term_agent, "ready", return_value=False):
            self.assertEqual(term_assistant.classify("清理旧日志"), "answer")

    # ---------- 问答 ----------
    def test_answer_passes_context_and_model(self):
        fake = {"answer": "它在训练模型。", "source": "llm", "model": "m-pick",
                "tier": "unverified", "conversation_id": 7}
        with mock.patch.object(term_assistant, "classify", return_value="answer"), \
             mock.patch.object(term_assistant.kaka, "chat", return_value=fake) as chat:
            res = term_assistant.respond(
                UID, HID, "这个文件在做什么？", context="文件内容：import torch",
                cwd="/home/u/proj", file_path="/home/u/proj/train.py", model="m-pick")
        self.assertEqual(res["kind"], "answer")
        self.assertEqual(res["answer"], "它在训练模型。")
        kw = chat.call_args.kwargs
        self.assertEqual(kw["extra_context"], "文件内容：import torch")
        self.assertEqual(kw["model"], "m-pick")
        self.assertEqual(kw["scope"], "global")

    def test_force_answer_skips_router(self):
        with mock.patch.object(term_assistant, "classify",
                               side_effect=AssertionError("不该走路由")) as cls, \
             mock.patch.object(term_assistant.kaka, "chat",
                               return_value={"answer": "ok", "source": "rule"}):
            res = term_assistant.respond(UID, HID, "清理旧日志", force="answer")
        self.assertEqual(res["kind"], "answer")
        cls.assert_not_called()

    # ---------- 任务 ----------
    def test_task_route_stores_context_and_model(self):
        with mock.patch.object(term_assistant, "classify", return_value="task"), \
             mock.patch.object(term_agent, "ready", return_value=True), \
             mock.patch.object(term_agent, "_spawn", return_value=None):
            res = term_assistant.respond(
                UID, HID, "把这个文件里的 batch size 改成 64",
                cwd="/home/u/proj", file_path="/home/u/proj/train.py", model="m-pick")
        self.assertEqual(res["kind"], "task")
        task = db.get_agent_task(res["task"]["id"], UID)
        self.assertEqual(task["model"], "m-pick")
        self.assertIn("/home/u/proj/train.py", task["context"])
        self.assertIn("/home/u/proj", task["context"])

    def test_task_plan_receives_context_and_model(self):
        steps = [{"command": "ls", "intent": "看看目录"}]
        with mock.patch.object(term_agent, "ready", return_value=True), \
             mock.patch.object(term_agent, "_spawn",
                               side_effect=lambda fn, *a: None), \
             mock.patch.object(term_agent, "_ask_plan", return_value=steps) as plan:
            task = term_agent.create_task(UID, HID, "看看当前目录有什么", cwd="/data",
                                          context="用户正在查看的文件：/data/a.py",
                                          model="m-pick")
            # _spawn 被 mock 掉了，直接调用 _plan 验证参数透传
            term_agent._plan(task["id"], UID)
        self.assertEqual(plan.call_args.kwargs.get("context"), "用户正在查看的文件：/data/a.py")
        self.assertEqual(plan.call_args.kwargs.get("model"), "m-pick")
        self.assertEqual(plan.call_args[0][1], "/data")

    def test_read_only_refuses_task(self):
        with mock.patch.object(term_assistant, "classify", return_value="task"):
            with self.assertRaises(PermissionError):
                term_assistant.respond(UID, HID, "清理旧日志", read_only=True)
        self.assertEqual(db.list_agent_tasks(HID, UID), [])

    def test_agent_task_columns_exist(self):
        cols = {r[1] for r in db.q("PRAGMA table_info(agent_tasks)")}
        self.assertIn("context", cols)
        self.assertIn("model", cols)


class TestAssistantEndpoint(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role,created_at) "
              "VALUES(?,?,?,?,?)", (UID, "asst_user", auth.hash_password(PW), "member", db.now()))
        db.ex("DELETE FROM hosts WHERE id=?", (HID,))
        db.ex("INSERT INTO hosts(id,user_id,name,host,port,username,auth_type,password,"
              "workdir,python_bin,gpu,kind,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (HID, UID, "assistant-host", "127.0.0.1", 22, "u", "password", "", "/tmp",
               "python3", 0, "ssh", db.now()))

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM agent_steps WHERE task_id IN "
              "(SELECT id FROM agent_tasks WHERE user_id=?)", (UID,))
        db.ex("DELETE FROM agent_tasks WHERE user_id=?", (UID,))
        db.ex("DELETE FROM hosts WHERE id=?", (HID,))
        db.ex("DELETE FROM users WHERE id=?", (UID,))

    def setUp(self):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def _post(self, payload):
        return self.client.post("/api/terminal/%s/assistant" % HID, json=payload)

    def test_page_has_single_unified_panel(self):
        html = self.client.get("/terminal/%s" % HID).get_data(as_text=True)
        self.assertIn('id="fm-kaka-log"', html)
        self.assertIn('id="fm-kaka-input"', html)
        self.assertNotIn('id="fm-kaka-tabs"', html)
        self.assertNotIn('id="fm-kaka-agent"', html)
        # 单输入框 + 单一发送按钮
        self.assertEqual(html.count('id="fm-kaka-send"'), 1)
        # 文件模式：资源管理器（隐藏项 / 搜索 / 分隔条）与中间预览控件
        for marker in ('id="fm-hidden-toggle"', 'id="fm-search-input"', 'id="fm-resizer"',
                       'id="fm-view-toggle"', 'id="fm-load-more"'):
            self.assertIn(marker, html)
        js = open(os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "static", "js", "terminal.js"),
            encoding="utf-8").read()
        self.assertIn("/assistant", js)
        self.assertNotIn("setFmKakaTab", js)
        self.assertNotIn("fm-kaka-tabs", js)
        self.assertIn("/files/search", js)
        self.assertIn("/files/blob", js)

    def test_endpoint_rejects_empty_message(self):
        self.assertEqual(self._post({"message": "  "}).status_code, 400)

    def test_endpoint_returns_answer(self):
        fake = {"kind": "answer", "answer": "卡卡回答", "source": "llm",
                "model": "m1", "tier": "unverified", "conversation_id": 1}
        with mock.patch.object(web_terminal.term_assistant, "respond",
                               return_value=fake) as respond:
            r = self._post({"message": "这个文件在做什么？", "context": "上下文",
                            "cwd": "/tmp", "file": {"path": "/tmp/a.py"},
                            "model": "m1"})
        self.assertEqual(r.status_code, 200, r.data[:200])
        d = r.get_json()
        self.assertTrue(d["ok"])
        self.assertEqual(d["kind"], "answer")
        self.assertEqual(d["answer"], "卡卡回答")
        kw = respond.call_args.kwargs
        self.assertEqual(kw["file_path"], "/tmp/a.py")
        self.assertEqual(kw["cwd"], "/tmp")
        self.assertEqual(kw["context"], "上下文")

    def test_endpoint_maps_permission_to_403(self):
        with mock.patch.object(web_terminal.term_assistant, "respond",
                               side_effect=PermissionError("只读观察模式：不能派发任务")):
            r = self._post({"message": "清理旧日志", "read_only": True})
        self.assertEqual(r.status_code, 403)
        self.assertIn("只读观察模式", r.get_json()["error"])


if __name__ == "__main__":
    unittest.main()
