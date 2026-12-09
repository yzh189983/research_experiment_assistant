"""流式响应 UTF-8 解码 + 历史乱码还原。"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

from core.ai import llm  # noqa: E402
from core.infra import textfix  # noqa: E402

CORRECT = "单文件实现主流水线(jieba+停用词+word 1-2gram TF-IDF+MultinomialNB)"
MOJIBAKE = CORRECT.encode("utf-8").decode("latin-1")


class TestTextFix(unittest.TestCase):
    def test_fix_latin1_mojibake(self):
        self.assertEqual(textfix.fix_str(MOJIBAKE), CORRECT)

    def test_normal_text_untouched(self):
        self.assertEqual(textfix.fix_str(CORRECT), CORRECT)
        self.assertEqual(textfix.fix_str("plain english"), "plain english")
        self.assertEqual(textfix.fix_str("café"), "café")   # 正常西欧字符不误伤
        self.assertEqual(textfix.fix_str(""), "")

    def test_fix_tree(self):
        fixed = textfix.fix_tree({"a": MOJIBAKE, "list": [MOJIBAKE], "n": 1})
        self.assertEqual(fixed["a"], CORRECT)
        self.assertEqual(fixed["list"][0], CORRECT)
        self.assertEqual(fixed["n"], 1)


class _FakeStream:
    """模拟 requests 的流式响应：iter_lines 用 self.encoding 解码。"""

    def __init__(self, chunks):
        self.headers = {}
        self.encoding = "ISO-8859-1"     # 没有 charset 时 requests 的默认值
        self._chunks = chunks

    def iter_lines(self, decode_unicode=True):
        for chunk in self._chunks:
            yield chunk.decode(self.encoding)


class TestStreamDecode(unittest.TestCase):
    def test_stream_is_decoded_as_utf8(self):
        payload = json.dumps({"choices": [{"delta": {"content": "单文件"},
                                           "finish_reason": "stop"}]},
                             ensure_ascii=False).encode("utf-8")
        resp = _FakeStream(['data: '.encode("utf-8") + payload, b"data: [DONE]"])
        full, usage, req_id, finish = llm._parse_stream(resp, None, "m")
        self.assertEqual(full, "单文件")
        self.assertEqual(finish, "stop")
        self.assertEqual(usage, {})

    def test_stream_repairs_double_encoded_text(self):
        # 有些上游本身就把 mojibake 当正文返回：整流修复一次
        content = MOJIBAKE
        payload = json.dumps({"choices": [{"delta": {"content": content}}]},
                             ensure_ascii=False).encode("utf-8")
        resp = _FakeStream(['data: '.encode("utf-8") + payload])
        full, _u, _r, _f = llm._parse_stream(resp, None, "m")
        self.assertEqual(full, CORRECT)


if __name__ == "__main__":
    unittest.main()
