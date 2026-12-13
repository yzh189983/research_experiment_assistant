"""代码生成的输出预算问题。

推理模型（deepseek-v4 / reasoner 一类）把思考链也算进 max_tokens：
给 8000 时整份预算都被 reasoning 吃掉，正文一个字符都没有，
而后端却报「方案信息太少」，用户照着补方案只会越来越长、永远写不出来。

这里锁住四条：
1. 正文为空 + 思考很长 → 报「输出预算被思考吃光」，而不是甩锅方案；
2. 撞上限截断时，能从半截 JSON 里救出已经写完整的文件对象；
3. 救不出来就续写一轮，把 assistant 已输出内容带上；
4. max_tokens 走配置 code_max_tokens，默认 32000。
"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

from core.ai import coder  # noqa: E402
from core import llm  # noqa: E402

PLAN = {
    "title": "TF-IDF + 朴素贝叶斯中文新闻分类",
    "metrics": [{"name": "macro_f1"}, {"name": "accuracy"}],
}

MAIN_PY = "import os\n\nprint('@@METRIC name=macro_f1 value=0.8 step=1')\n"

# 模型写到 requirements.txt 一半就被长度上限切断：main.py 已经完整
TRUNCATED = (
    '{"files": ['
    '{"path": "main.py", "content": ' + json.dumps(MAIN_PY, ensure_ascii=False) + '}, '
    '{"path": "requirements.txt", "content": "scikit-learn==1.4.2\\njieba==0.42'
)


def _fake_chat(text, finish="stop", reasoning=0):
    """构造一次 llm.chat 的返回，并把 thread-local 的 finish / reasoning 一起打好。"""
    def chat(messages, **kw):
        chat.calls.append({"messages": messages, "kw": kw})
        llm._local.last_finish_reason = finish
        llm._local.last_reasoning_chars = reasoning
        return text
    chat.calls = []
    return chat


class TestOutputBudget(unittest.TestCase):
    def test_empty_content_with_long_reasoning_blames_budget(self):
        chat = _fake_chat("", finish="length", reasoning=27785)
        with mock.patch.object(coder.llm, "chat", side_effect=chat):
            with self.assertRaises(llm.LLMError) as ctx:
                coder.generate_code(PLAN)
        msg = str(ctx.exception)
        self.assertIn("输出预算", msg)
        self.assertIn("思考", msg)
        # 不能再说「方案信息太少」，那是把用户往错方向带
        self.assertNotIn("方案信息太少", msg)

    def test_empty_content_without_reasoning_reports_empty(self):
        chat = _fake_chat("", finish="stop", reasoning=0)
        with mock.patch.object(coder.llm, "chat", side_effect=chat):
            with self.assertRaises(llm.LLMError) as ctx:
                coder.generate_code(PLAN)
        self.assertIn("空内容", str(ctx.exception))

    def test_max_tokens_comes_from_config(self):
        chat = _fake_chat(json.dumps({"files": [{"path": "main.py", "content": MAIN_PY}]}))
        cfg = {"llm": {"code_max_tokens": 12345}}
        with mock.patch.object(coder.llm, "chat", side_effect=chat), \
                mock.patch.object(coder.config, "load_config", return_value=cfg):
            coder.generate_code(PLAN)
        self.assertEqual(chat.calls[0]["kw"]["max_tokens"], 12345)

    def test_default_max_tokens_is_32000(self):
        chat = _fake_chat(json.dumps({"files": [{"path": "main.py", "content": MAIN_PY}]}))
        with mock.patch.object(coder.llm, "chat", side_effect=chat), \
                mock.patch.object(coder.config, "load_config", return_value={"llm": {}}):
            coder.generate_code(PLAN)
        self.assertEqual(chat.calls[0]["kw"]["max_tokens"], 32000)


class TestSalvageTruncatedJson(unittest.TestCase):
    def test_complete_objects_are_recovered(self):
        files = coder._complete_files(TRUNCATED)
        self.assertEqual([f["path"] for f in files], ["main.py"])
        self.assertEqual(files[0]["content"], MAIN_PY)

    def test_parse_lenient_accepts_truncated_tail(self):
        data = coder._parse_lenient(TRUNCATED)
        self.assertIsNotNone(data)
        self.assertEqual(data["files"][0]["path"], "main.py")
        self.assertEqual(data["entry"], "main.py")

    def test_parse_lenient_rejects_when_main_py_itself_cut(self):
        cut = '{"files": [{"path": "main.py", "content": "import os\\n\\nprint('
        self.assertIsNone(coder._parse_lenient(cut))

    def test_parse_lenient_keeps_normal_json(self):
        good = json.dumps({"files": [{"path": "main.py", "content": MAIN_PY}], "notes": "ok"})
        self.assertEqual(coder._parse_lenient(good)["notes"], "ok")


class TestContinueAfterTruncation(unittest.TestCase):
    def test_second_turn_continues_from_breakpoint(self):
        # 第一轮：只剩半截 requirements，main.py 已在里面但末尾字符串未闭合
        cut = ('{"files": [{"path": "main.py", "content": ' +
               json.dumps(MAIN_PY + "x = 1", ensure_ascii=False)[:-1])
        chat = mock.Mock()
        chat.side_effect = [cut, '"}], "entry": "main.py"}']
        with mock.patch.object(coder.llm, "chat", side_effect=chat), \
                mock.patch.object(coder.llm, "last_finish_reason", return_value="length"):
            code = coder.generate_code(PLAN)
        self.assertEqual(code["entry"], "main.py")
        paths = [f["path"] for f in code["files"]]
        self.assertIn("main.py", paths)
        main = next(f["content"] for f in code["files"] if f["path"] == "main.py")
        self.assertTrue(main.startswith("import os"))
        self.assertTrue(main.rstrip().endswith("x = 1"))
        # 第二轮要把上一轮已输出的内容作为 assistant 带上，模型才知道从哪接着写
        msgs = chat.call_args_list[1].args[0]
        self.assertEqual(msgs[1]["role"], "assistant")
        self.assertTrue(msgs[1]["content"].startswith('{"files"'))
        self.assertIn("接着", msgs[2]["content"])

    def test_gives_up_with_actionable_message(self):
        chat = mock.Mock(return_value='{"files": [{"path": "main.py", "content": "import os')
        with mock.patch.object(coder.llm, "chat", side_effect=chat), \
                mock.patch.object(coder.llm, "last_finish_reason", return_value="length"):
            with self.assertRaises(llm.LLMError) as ctx:
                coder.generate_code(PLAN)
        self.assertIn("截断", str(ctx.exception))
        self.assertEqual(chat.call_count, coder.MAX_TURNS)

    def test_broken_json_without_truncation_does_not_loop(self):
        chat = mock.Mock(return_value="sorry, I cannot")
        with mock.patch.object(coder.llm, "chat", side_effect=chat), \
                mock.patch.object(coder.llm, "last_finish_reason", return_value="stop"):
            with self.assertRaises(llm.LLMError):
                coder.generate_code(PLAN)
        self.assertEqual(chat.call_count, 1)


class _Resp:
    def __init__(self, status, body=None, text=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.text = text if text is not None else json.dumps(self._body)
        self.headers = {}

    def json(self):
        return self._body


class TestMaxTokensDowngrade(unittest.TestCase):
    """glm 系输出上限只有 4k：请求 32000 时不能被 400 直接打死。"""

    CFG = {"api_key": "k", "base_url": "http://127.0.0.1:9/v1", "model": "m",
           "timeout": 5, "max_retries": 0, "stream": False, "temperature": 0.2}

    def test_lower_max_tokens_and_retry(self):
        seen = []

        def fake_post(url, headers, payload, timeout, stream=False):
            seen.append(dict(payload))
            if len(seen) == 1:
                return _Resp(400, text='{"error":"max_tokens too large, maximum is 4096"}'), None
            return _Resp(200, body={"choices": [
                {"message": {"content": "hi"}, "finish_reason": "stop"}], "usage": {}}), None

        with mock.patch.object(llm, "_cfg", return_value=dict(self.CFG)), \
                mock.patch.object(llm, "_post_once", side_effect=fake_post):
            self.assertEqual(llm.chat([{"role": "user", "content": "x"}], max_tokens=32000), "hi")
        self.assertEqual(seen[0]["max_tokens"], 32000)
        self.assertEqual(seen[1]["max_tokens"], 8000)

    def test_unrelated_400_is_not_retried(self):
        seen = []

        def fake_post(url, headers, payload, timeout, stream=False):
            seen.append(dict(payload))
            return _Resp(400, text='{"error":"invalid api key"}'), None

        with mock.patch.object(llm, "_cfg", return_value=dict(self.CFG)), \
                mock.patch.object(llm, "_post_once", side_effect=fake_post):
            with self.assertRaises(llm.LLMError):
                llm.chat([{"role": "user", "content": "x"}], max_tokens=32000)
        self.assertEqual(len(seen), 1)


if __name__ == "__main__":
    unittest.main()
