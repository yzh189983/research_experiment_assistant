"""设置页「拉取模型列表 + 勾选启用」：解析、错误提示、保存一致性。"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
import config  # noqa: E402
from core import db  # noqa: E402
from core.agent import kaka  # noqa: E402
from core.ai import llm, term_ask  # noqa: E402
from core.infra import auth  # noqa: E402

UID = 9711
PW = "models-pw-123"


class _Resp:
    def __init__(self, status=200, payload=None, text=None):
        self.status_code = status
        self._payload = payload
        self.text = text if text is not None else json.dumps(payload or {})

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class ListModelsTest(unittest.TestCase):
    """一个地址下常有几十个模型，拉出来才知道能用哪些。"""

    def _patch(self, resp):
        holder = {}

        def fake(url, **kw):
            holder["url"] = url
            holder["headers"] = kw.get("headers") or {}
            return resp

        p = mock.patch.object(llm.requests, "get", fake)
        p.start()
        self.addCleanup(p.stop)
        return holder

    def test_openai_shape_sorted_and_deduped(self):
        holder = self._patch(_Resp(payload={"data": [
            {"id": "glm-4-flash", "owned_by": "zhipu"},
            {"id": "glm-4-plus", "owned_by": "zhipu"},
            {"id": "glm-4-flash"},
        ]}))
        r = llm.list_models(base_url="https://x.test/api/paas/v4/", api_key="k")
        self.assertEqual([m["id"] for m in r["models"]], ["glm-4-flash", "glm-4-plus"])
        self.assertEqual(holder["url"], "https://x.test/api/paas/v4/models")
        self.assertEqual(holder["headers"].get("Authorization"), "Bearer k")

    def test_strips_chat_path_and_accepts_ollama_shape(self):
        holder = self._patch(_Resp(payload={"models": [{"name": "qwen2.5:7b"}]}))
        r = llm.list_models(base_url="http://127.0.0.1:11434/v1/chat/completions")
        self.assertEqual(r["models"][0]["id"], "qwen2.5:7b")
        self.assertEqual(holder["url"], "http://127.0.0.1:11434/v1/models")
        self.assertNotIn("Authorization", holder["headers"])

    def test_error_messages_say_what_to_check(self):
        self._patch(_Resp(status=401, payload={"error": "bad key"}))
        with self.assertRaises(llm.LLMError) as ctx:
            llm.list_models(base_url="https://x.test/v1", api_key="k")
        self.assertIn("Key 无效", str(ctx.exception))

        self._patch(_Resp(status=404, text="not found"))
        with self.assertRaises(llm.LLMError) as ctx:
            llm.list_models(base_url="https://x.test/v1", api_key="k")
        self.assertIn("/models", str(ctx.exception))

    def test_non_json_rejected(self):
        self._patch(_Resp(text="<html>portal</html>"))
        with self.assertRaises(llm.LLMError) as ctx:
            llm.list_models(base_url="https://x.test/v1")
        self.assertIn("不是 JSON", str(ctx.exception))

    def test_bad_url_rejected_before_request(self):
        with self.assertRaises(llm.LLMError) as ctx:
            llm.list_models(base_url="open.bigmodel.cn/v4")
        self.assertIn("http", str(ctx.exception))


class SettingsModelsTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role,profile_json,created_at)"
              " VALUES(?,?,?,?,?,?)",
              (UID, "models_api", auth.hash_password(PW), "user", "{}", db.now()))

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM users WHERE id=?", (UID,))

    def setUp(self):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"
        self._drop_user_config()

    def _drop_user_config(self):
        path = config.user_config_path(UID)
        if os.path.exists(path):
            os.remove(path)

    def test_api_lists_models_with_enabled_and_current(self):
        config.save_user_config(UID, {"llm": {"model": "glm-4-plus",
                                              "enabled_models": ["glm-4-plus"]}})
        fake = {"models": [{"id": "glm-4-plus", "owned_by": "zhipu"}],
                "url": "https://x.test/v4/models"}
        with mock.patch.object(llm, "list_models", return_value=fake) as m:
            r = self.client.get("/api/llm/models?base_url=https://x.test/v4&api_key=abc")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual(body["models"][0]["id"], "glm-4-plus")
        self.assertEqual(body["url"], "https://x.test/v4/models")
        self.assertEqual(body["enabled"], ["glm-4-plus"])
        self.assertEqual(body["current"], "glm-4-plus")
        self.assertEqual(m.call_args.kwargs.get("api_key"), "abc")

    def test_api_masks_old_key(self):
        with mock.patch.object(llm, "list_models", return_value={"models": [], "url": "u"}) as m:
            self.client.get("/api/llm/models?base_url=https://x.test/v4&api_key=sk-****")
        self.assertIsNone(m.call_args.kwargs.get("api_key"))

    def test_api_reports_error(self):
        with mock.patch.object(llm, "list_models", side_effect=llm.LLMError("Key 无效或没有列模型的权限")):
            r = self.client.get("/api/llm/models?base_url=https://x.test/v4")
        self.assertEqual(r.status_code, 502)
        self.assertIn("Key 无效", r.get_json()["error"])

    def test_save_keeps_order_and_filters_fallbacks(self):
        r = self.client.post("/api/settings", json={"llm": {
            "model": "glm-4-air",
            "enabled_models": ["glm-4-plus", "glm-4-air", "glm-4-plus", " "],
            "fallback_models": ["glm-4-flash", "glm-4-air"],
        }})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        cfg = config.load_config(UID)["llm"]
        self.assertEqual(cfg["enabled_models"], ["glm-4-plus", "glm-4-air"])
        # 备用模型必须来自已启用集合：glm-4-flash 没勾选，应被剔掉
        self.assertEqual(cfg["fallback_models"], ["glm-4-air"])

    def test_main_model_is_added_to_enabled(self):
        self.client.post("/api/settings", json={"llm": {
            "model": "glm-4-plus", "enabled_models": ["glm-4-flash"]}})
        cfg = config.load_config(UID)["llm"]
        self.assertEqual(cfg["enabled_models"][0], "glm-4-plus")
        self.assertEqual(cfg["model"], "glm-4-plus")

    def test_chat_models_endpoint(self):
        config.save_user_config(UID, {"llm": {"model": "glm-4-plus",
                                              "enabled_models": ["glm-4-plus", "glm-4-flash"]}})
        body = self.client.get("/api/llm/chat-models").get_json()
        self.assertEqual(body["models"], ["glm-4-plus", "glm-4-flash"])
        self.assertEqual(body["default"], "glm-4-plus")

    def test_main_model_always_selectable(self):
        config.save_user_config(UID, {"llm": {"model": "glm-4-plus", "enabled_models": []}})
        body = self.client.get("/api/llm/chat-models").get_json()
        self.assertEqual(body["models"], ["glm-4-plus"])

    def test_pick_model_falls_back_to_main(self):
        config.save_user_config(UID, {"llm": {"model": "glm-4-plus",
                                              "enabled_models": ["glm-4-plus", "glm-4-air"]}})
        self.assertEqual(llm.pick_model("glm-4-air"), "glm-4-air")
        self.assertEqual(llm.pick_model("gpt-4o"), "glm-4-plus")
        self.assertEqual(llm.pick_model(""), "glm-4-plus")

    def test_kaka_chat_uses_selected_model(self):
        config.save_user_config(UID, {"llm": {"model": "glm-4-plus",
                                              "enabled_models": ["glm-4-plus", "glm-4-air"]}})
        with mock.patch.object(kaka, "chat", return_value={"answer": "ok"}) as m:
            self.client.post("/api/kaka/chat", json={"message": "hi", "model": "glm-4-air"})
        self.assertEqual(m.call_args.kwargs.get("model"), "glm-4-air")

    def test_kaka_chat_ignores_unknown_model(self):
        config.save_user_config(UID, {"llm": {"model": "glm-4-plus",
                                              "enabled_models": ["glm-4-plus"]}})
        with mock.patch.object(kaka, "chat", return_value={"answer": "ok"}) as m:
            self.client.post("/api/kaka/chat", json={"message": "hi", "model": "gpt-4o"})
        self.assertEqual(m.call_args.kwargs.get("model"), "glm-4-plus")

    def test_terminal_ask_uses_selected_model(self):
        config.save_user_config(UID, {"llm": {"model": "glm-4-plus",
                                              "enabled_models": ["glm-4-plus", "glm-4-air"]}})
        with mock.patch.object(term_ask, "ask", return_value={"ok": True}) as m, \
             mock.patch.object(term_ask, "ready", return_value=True), \
             mock.patch("web.terminal.own_host_or_404"), \
             mock.patch("web.terminal._record_llm_usage"):
            self.client.post("/api/terminal/9999/ask-command",
                             json={"question": "df?", "model": "glm-4-air"})
        self.assertEqual(m.call_args.kwargs.get("model"), "glm-4-air")

    def test_settings_page_renders_picker(self):
        r = self.client.get("/settings")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn('id="btn-fetch-models"', html)
        self.assertIn('id="model-choices"', html)
        # 卡卡不再有独立的模型配置卡片，改为跟随大模型
        self.assertNotIn('id="k-model"', html)
        self.assertIn('data-work-card="llm"', html)


if __name__ == "__main__":
    unittest.main()
