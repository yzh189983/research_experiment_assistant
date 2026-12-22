"""第 21 版 I7：英文界面覆盖回归的守卫。

覆盖三件事：
1. i18n.map.js 已补齐本轮明确缺失的界面文案；i18n.js 的英文 DICT 仍含状态文案；
2. scripts/check_i18n.py 能静态扫描模板 / JS，并在白名单（存量基线）之外无新增遗漏；
3. 八个主要页面在 Flask test_client 下可渲染（200），关键文案存在且已在 map 中。

页面标题的英文翻译在 i18n.js 中做的是运行时逻辑（静态测试无法执行 JS），
这里断言实现入口存在；真实浏览器下的英文页面人工验收见需求文档 I7。
"""
import importlib.util
import os
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
MAP_JS = ROOT / "static" / "js" / "i18n.map.js"
I18N_JS = ROOT / "static" / "js" / "i18n.js"


def _load_checker():
    spec = importlib.util.spec_from_file_location(
        "check_i18n", ROOT / "scripts" / "check_i18n.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_map():
    src = MAP_JS.read_text(encoding="utf-8")
    pairs = re.findall(r'^ "((?:[^"\\]|\\.)*)": "((?:[^"\\]|\\.)*)",?$', src, re.M)
    import json
    return {json.loads('"' + k + '"'): json.loads('"' + v + '"') for k, v in pairs}


class MapCoverageTest(unittest.TestCase):
    """关键缺失文案必须已在 i18n.map.js 中。"""

    REQUIRED = [
        "设单价", "观察", "编辑", "取消编辑", "环境自检", "调度器",
        "GPU 单价（元/卡·时）",
        "拉取模型列表", "定时邮件提醒", "数据与迁移",
        "先试跑", "排队中", "失败诊断", "可能原因", "建议动作",
        "阶段报告", "指标口径", "GPU 花费（近 30 天）", "运行设置",
        "全部运行 →", "对比…", "高级设置", "精简模式", "完整模式",
        "还没有运行", "云文档", "提醒",
    ]

    @classmethod
    def setUpClass(cls):
        cls.map = _load_map()
        cls.i18n = I18N_JS.read_text(encoding="utf-8")

    def test_required_ui_strings_are_translated(self):
        for key in self.REQUIRED:
            self.assertIn(key, self.map, "i18n.map.js 缺少 %r" % key)
            self.assertTrue(self.map[key].strip(), "i18n.map.js 中 %r 的英文为空" % key)
            self.assertNotRegex(self.map[key], r"[\u4e00-\u9fff]",
                                "i18n.map.js 中 %r 的英文仍含中文" % key)

    def test_dynamic_patterns_cover_known_shapes(self):
        # 这些串是动态拼接的，必须由 i18n.js 的 PATTERNS 兜底，而不是写成固定 key。
        for fragment in ("分钟前", "条未读", "条结果", "加载更多（还有",
                         "没有找到「", "条邮件提醒", "第 ", "页"):
            self.assertIn(fragment, self.i18n, "i18n.js 缺少动态兜底规则: %s" % fragment)

    def test_english_dict_status_keys(self):
        # 只断言 en 字典区块，避免把 zh-CN 的中文值当成英文文案。
        start = self.i18n.index("en: {")
        end = self.i18n.index("var KEY = 'rekit-lang';", start)
        en_block = self.i18n[start:end]
        for key, value in (("status.running", "Running"), ("status.failed", "Failed"),
                           ("status.done", "Done"), ("status.pending", "Pending")):
            m = re.search(r"'%s': '([^']*)'" % re.escape(key), en_block)
            self.assertIsNotNone(m, "英文 DICT 缺少 %s" % key)
            self.assertEqual(m.group(1), value)

    def test_title_translation_hooks_exist(self):
        self.assertIn("TITLE_FIXED", self.i18n)
        self.assertIn("function translateTitle", self.i18n)
        self.assertIn("function applyTitle", self.i18n)
        # applyTitle 必须在 apply() 里被调用，否则切语言不会更新 document.title。
        self.assertRegex(self.i18n, r"function apply\(\) \{[\s\S]{0,200}applyTitle\(\);")
        # 原 title 要被保留 / 还原，不能只写死英文。
        self.assertIn("titleOrig = document.title", self.i18n)


class StaticCheckerTest(unittest.TestCase):
    """check_i18n.py：白名单（存量基线）之外不能有新增未覆盖中文。"""

    @classmethod
    def setUpClass(cls):
        cls.mod = _load_checker()
        cls.map = cls.mod.load_map()
        cls.zh, cls.en = cls.mod.load_dict()

    def test_no_new_uncovered_strings(self):
        uncovered, _total, _covered = self.mod.collect(self.map, self.zh)
        baseline = self.mod.load_baseline()
        new = sorted(set(uncovered) - baseline)
        self.assertEqual(new, [], "发现基线外未覆盖中文（补 map 或更新基线）: %r" % new[:20])

    def test_required_strings_are_not_reported(self):
        uncovered, _total, _covered = self.mod.collect(self.map, self.zh)
        for key in ("设单价", "拉取模型列表", "先试跑", "阶段报告",
                    "全部运行 →", "定时邮件提醒", "数据与迁移", "取消编辑"):
            self.assertNotIn(key, uncovered, "%r 仍被静态检查判为未覆盖" % key)

    def test_checker_detects_new_hardcoded_chinese(self):
        hits = self.mod.scan_template_text(
            '<div class="card"><p>这是一条新增的界面中文文案</p></div>')
        self.assertIn(("text", "这是一条新增的界面中文文案"), hits)
        js_hits = self.mod.scan_js_text("el.textContent = '这是一条新增的界面中文文案';")
        self.assertIn(("text", "这是一条新增的界面中文文案"), js_hits)

    def test_checker_skips_keyed_and_raw_content(self):
        self.assertEqual(
            self.mod.scan_template_text('<span data-i18n="x">已 key 化</span>'), [])
        self.assertEqual(
            self.mod.scan_template_text('<div data-i18n-raw>用户自己的项目名</div>'), [])
        self.assertEqual(
            self.mod.scan_template_text('<div data-i18n-raw><b>用户标题</b></div>'), [])


class PageRenderTest(unittest.TestCase):
    """Flask test_client 渲染八个页面，确认关键文案存在于模板且已进 map。"""

    UID = 9781
    PID = 9782
    EID = 9783

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        cls.map = _load_map()
        db.ex("DELETE FROM runs WHERE experiment_id=?", (cls.EID,))
        db.ex("DELETE FROM experiments WHERE id=?", (cls.EID,))
        db.ex("DELETE FROM project_members WHERE project_id=?", (cls.PID,))
        db.ex("DELETE FROM projects WHERE id=?", (cls.PID,))
        db.ex("DELETE FROM users WHERE id=?", (cls.UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role,created_at)"
              " VALUES(?,?,?,?,?)", (cls.UID, "v21_i18n", "x", "admin", db.now()))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at)"
              " VALUES(?,?,?,?,?)", (cls.PID, cls.UID, "I7 测试项目", "", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at)"
              " VALUES(?,?,?,?)", (cls.PID, cls.UID, "owner", db.now()))
        cls.host_id = db.ensure_local_host(cls.UID)
        db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
              "exec_target,default_host_id,created_at,updated_at)"
              " VALUES(?,?,?,?,?,?,?,?,?,?)",
              (cls.EID, cls.UID, cls.PID, "I7 测试实验", "x" * 20, "draft",
               "local", cls.host_id, db.now(), db.now()))

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM runs WHERE experiment_id=?", (cls.EID,))
        db.ex("DELETE FROM experiments WHERE id=?", (cls.EID,))
        db.ex("DELETE FROM project_members WHERE project_id=?", (cls.PID,))
        db.ex("DELETE FROM projects WHERE id=?", (cls.PID,))
        db.ex("DELETE FROM users WHERE id=?", (cls.UID,))

    def _get(self, path):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = self.UID
            sess["_csrf"] = "test-csrf"
        return self.client.get(path)

    def test_target_pages_render_with_map_covered_labels(self):
        checks = {
            "/": ["对比…", "全部运行 →", "高级设置"],
            "/project/%d" % self.PID: ["阶段报告", "指标口径", "项目概览"],
            "/exp/%d" % self.EID: ["先试跑", "精简模式"],
            "/settings": ["拉取模型列表", "定时邮件提醒", "数据与迁移"],
            "/hosts": ["调度器", "GPU 单价（元/卡·小时）", "取消编辑", "添加服务器"],
            "/admin": ["运营看板", "审计日志"],
            "/notifications": ["全部通知"],
            "/search": ["搜索关键词", "最近访问"],
        }
        for path, labels in checks.items():
            r = self._get(path)
            self.assertEqual(r.status_code, 200, path)
            html = r.get_data(as_text=True)
            for label in labels:
                self.assertIn(label, html, "%s 页面缺少关键文案 %r" % (path, label))
                self.assertIn(label, self.map, "关键文案 %r 未进 i18n.map.js" % label)


if __name__ == "__main__":
    unittest.main()
