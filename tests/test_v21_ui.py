"""第 21 版界面与体验打磨（I1 / F1 / F2 / F3 / I4 / I5 / I8 / CSS）回归。

这些断言只读取当前实现（模板渲染结果 + 前端静态文件）验证验收点，
不改动任何产品代码。首页实验卡的“最近一次正式 run”后端语义、F2 搜索
接口与 I18N 翻译分别由 test_v21_f1 / test_v21_f2 / test_v21_i18n 覆盖，
这里只验证与界面直接相关的部分。

测试库通过 tests._env 隔离到临时目录，使用唯一 uid / pid / eid，结束后清理。
"""
import glob
import json
import os
import re
import sys
import unittest
from collections import Counter
from html.parser import HTMLParser

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
import config  # noqa: E402
from core import db  # noqa: E402
from core.analysis import report  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

UID = 873101
PID = 873102
E_FORMAL = 873111
E_EMPTY = 873112
E_SMOKE_ONLY = 873113
ALL_EIDS = (E_FORMAL, E_EMPTY, E_SMOKE_ONLY)
NEW_RUN_FIELDS = ("last_run_at", "last_run_status", "last_run_id",
                  "last_metric_name", "last_metric_value")


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _rel(path):
    return os.path.relpath(path, ROOT)


def _files(pattern):
    return sorted(glob.glob(os.path.join(ROOT, pattern), recursive=True))


class _IdCollector(HTMLParser):
    """只收集真实标签上的 id，不被内联脚本 / 文本里的 id= 干扰。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ids = []

    def handle_starttag(self, tag, attrs):
        for key, value in attrs:
            if key == "id" and value is not None:
                self.ids.append(value)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)


def _html_ids(html):
    parser = _IdCollector()
    parser.feed(html)
    parser.close()
    return parser.ids


def _tag_with_id(html, wanted):
    m = re.search(r'<[^>]*\bid="%s"[^>]*>' % re.escape(wanted), html, re.S)
    return m.group(0) if m else None


class _DetailsInfo(HTMLParser):
    """解析指定 id 的 <details>：是否 open，以及它内部包含哪些 id。"""

    def __init__(self, target_id):
        super().__init__(convert_charrefs=True)
        self.target_id = target_id
        self.found = False
        self.attrs = {}
        self.ids_inside = []
        self._depth = 0
        self._inside = False

    def _enter(self, tag, attrs):
        if not self.found and tag == "details" and attrs.get("id") == self.target_id:
            self.found = True
            self.attrs = attrs
            self._inside = True
            self._depth = 1
            return
        if self._inside:
            if tag == "details":
                self._depth += 1
            if attrs.get("id"):
                self.ids_inside.append(attrs["id"])

    def handle_starttag(self, tag, attrs):
        self._enter(tag, dict(attrs))

    def handle_startendtag(self, tag, attrs):
        self._enter(tag, dict(attrs))

    def handle_endtag(self, tag):
        if self._inside and tag == "details":
            self._depth -= 1
            if self._depth == 0:
                self._inside = False


def _details_info(html, target_id):
    parser = _DetailsInfo(target_id)
    parser.feed(html)
    parser.close()
    return parser


def _extract_home_card(html, eid):
    """按 data-id 取出一个首页实验卡的完整 HTML 片段。"""
    open_re = re.compile(r'<div\b[^>]*\bclass="home-exp-card"[^>]*>', re.S)
    for m in open_re.finditer(html):
        if re.search(r'\bdata-id="%s"' % re.escape(str(eid)), m.group(0)):
            depth = 1
            pos = m.end()
            start = m.start()
            for token in re.finditer(r'<(/?)div\b[^>]*>', html[pos:]):
                depth += -1 if token.group(1) else 1
                if depth == 0:
                    return html[start:pos + token.end()]
    raise AssertionError("首页找不到实验卡 data-id=%s" % eid)


def _run_meta_of_card(card):
    m = re.search(r'<div class="home-exp-run"[^>]*>.*?</div>', card, re.S)
    if not m:
        raise AssertionError("实验卡里找不到 .home-exp-run")
    return m.group(0)


def _media_blocks(css, marker):
    """取出 @media 条件包含 marker 的完整块（花括号配对，支持嵌套）。"""
    out = []
    for m in re.finditer(r'@media[^{]+\{', css):
        if marker not in m.group(0):
            continue
        depth = 1
        i = m.end()
        while i < len(css) and depth:
            if css[i] == "{":
                depth += 1
            elif css[i] == "}":
                depth -= 1
            i += 1
        if depth == 0:
            out.append(css[m.end():i - 1])
    return out


def _rule_bodies(css, selector):
    """返回某个选择器（精确匹配，后接 {）的全部声明体。"""
    return re.findall(re.escape(selector) + r"\s*\{([^{}]*)\}", css)


def _root_blocks(css):
    return re.findall(r":root\s*\{([^{}]*)\}", css)


class V21UIPageTest(unittest.TestCase):
    """首页 / 项目 / 设置 / 服务器 / 实验页渲染与 F1 / F3 界面。"""

    @classmethod
    def setUpClass(cls):
        bootstrap_test_env()
        cls.client = app_module.app.test_client()
        cls._cleanup()
        db.ex("INSERT OR REPLACE INTO users(id,username,password_hash,role,created_at) "
              "VALUES(?,?,?,?,?)", (UID, "v21_ui", "x", "member", db.now()))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
              "VALUES(?,?,?,?,?)", (PID, UID, "V21 UI 项目", "I1 重复 id 检查项目", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, UID, "owner", db.now()))
        cls.host_id = db.ensure_local_host(UID)
        for eid, title in ((E_FORMAL, "UI 正式运行实验"),
                           (E_EMPTY, "UI 无运行实验"),
                           (E_SMOKE_ONLY, "UI 只有试跑实验")):
            db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
                  "exec_target,default_host_id,created_at,updated_at) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?)",
                  (eid, UID, PID, title, "x" * 20, "done", "local",
                   cls.host_id, db.now(), db.now()))
        criteria = {"success": [{"metric": "val/acc", "op": ">=", "threshold": 0.8}],
                    "failure": []}
        db.ex("UPDATE experiments SET criteria_json=? WHERE id=?",
              (json.dumps(criteria), E_FORMAL))
        t = db.now()
        cls.formal_started = t - 200
        cls.formal_run = db.create_run(E_FORMAL, cls.host_id, remote_dir="", local_dir="",
                                       uid=UID, purpose="full")
        db.update_run(cls.formal_run, uid=UID, status="finished",
                      started_at=cls.formal_started, finished_at=t - 100,
                      metrics_json=json.dumps([
                          {"name": "val/acc", "last": 0.8, "best": 0.8, "points": 2}]))
        cls.smoke_run = db.create_run(E_SMOKE_ONLY, cls.host_id, remote_dir="",
                                      local_dir="", uid=UID, purpose="smoke")
        db.update_run(cls.smoke_run, uid=UID, status="finished",
                      started_at=t - 50, finished_at=t - 40,
                      metrics_json=json.dumps([
                          {"name": "val/acc", "last": 0.9, "best": 0.9, "points": 1}]))
        with cls.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = UID
            sess["_csrf"] = "v21-ui-csrf"
        cls.client.environ_base["HTTP_X_CSRF_TOKEN"] = "v21-ui-csrf"

    @classmethod
    def tearDownClass(cls):
        cls._cleanup()

    @classmethod
    def _cleanup(cls):
        ph = ",".join("?" * len(ALL_EIDS))
        db.ex("DELETE FROM runs WHERE experiment_id IN (%s)" % ph, ALL_EIDS)
        db.ex("DELETE FROM experiments WHERE id IN (%s)" % ph, ALL_EIDS)
        db.ex("DELETE FROM project_members WHERE project_id=?", (PID,))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("DELETE FROM hosts WHERE user_id=?", (UID,))
        db.ex("DELETE FROM users WHERE id=?", (UID,))

    def setUp(self):
        self._ctx = config.as_user(UID)
        self._ctx.__enter__()

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    # ---------- I1：重复 id ----------
    def test_rendered_pages_have_unique_ids(self):
        paths = ("/", "/project/%s" % PID, "/settings", "/hosts",
                 "/exp/%s" % E_FORMAL)
        for path in paths:
            with self.subTest(path=path):
                r = self.client.get(path)
                self.assertEqual(r.status_code, 200, path)
                ids = _html_ids(r.get_data(as_text=True))
                self.assertTrue(ids, path)
                dup = {k: v for k, v in Counter(ids).items() if v > 1}
                self.assertEqual(dup, {}, "%s 存在重复 id: %s" % (path, dup))

    def test_review_entry_ids_are_split(self):
        r = self.client.get("/exp/%s" % E_FORMAL)
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        for wanted in ("btn-self-review", "btn-go-review"):
            self.assertIn('id="%s"' % wanted, html)
        self.assertNotIn('id="btn-review"', html)
        # 指向 /review/new?exp= 的链接只有“请好友复核”，且只带 btn-go-review
        anchors = re.findall(
            r'<a\b[^>]*href="/review/new\?exp=[^"]*"[^>]*>', html, re.S)
        self.assertEqual(len(anchors), 1)
        self.assertIn('id="btn-go-review"', anchors[0])
        self.assertNotIn("btn-self-review", anchors[0])

    # ---------- F1：首页卡片最近运行 ----------
    def test_home_cards_show_latest_formal_run(self):
        html = self.client.get("/").get_data(as_text=True)

        formal = _run_meta_of_card(_extract_home_card(html, E_FORMAL))
        self.assertIn('class="home-exp-run"', formal)
        self.assertIn('data-last-run="%s"' % self.formal_run, formal)
        self.assertIn("home-exp-run-time", formal)
        self.assertIn("home-exp-run-status st-finished", formal)
        self.assertIn("已完成", formal)
        self.assertIn("home-exp-metric mono", formal)
        self.assertIn("val/acc 0.800", formal)
        self.assertIn(report.db_time(self.formal_started), formal)
        self.assertNotIn("还没有运行", formal)

        for eid in (E_EMPTY, E_SMOKE_ONLY):
            with self.subTest(eid=eid):
                card = _extract_home_card(html, eid)
                meta = _run_meta_of_card(card)
                self.assertIn('class="home-exp-run"', meta)
                self.assertIn('data-last-run=""', meta)
                self.assertIn("还没有运行", meta)
                self.assertNotIn("home-exp-metric", meta)
                self.assertNotIn("home-exp-run-status", meta)
        # 只有 smoke 的实验不得把试跑指标冒充成最近正式运行
        self.assertNotIn("val/acc 0.900", html)

    def test_home_experiments_api_exposes_run_fields(self):
        r = self.client.get("/api/experiments?project_id=%s&all=1" % PID)
        self.assertEqual(r.status_code, 200)
        rows = {x["id"]: x for x in r.get_json()}
        for eid in ALL_EIDS:
            self.assertIn(eid, rows)
            for field in NEW_RUN_FIELDS:
                self.assertIn(field, rows[eid], (eid, field))
        formal = rows[E_FORMAL]
        self.assertEqual(formal["last_run_id"], self.formal_run)
        self.assertEqual(formal["last_run_status"], "finished")
        self.assertEqual(formal["last_run_at"], self.formal_started)
        self.assertEqual(formal["last_metric_name"], "val/acc")
        self.assertEqual(formal["last_metric_value"], 0.8)
        for eid in (E_EMPTY, E_SMOKE_ONLY):
            row = rows[eid]
            self.assertIsNone(row["last_run_id"], eid)
            self.assertIsNone(row["last_run_at"], eid)
            self.assertIsNone(row["last_run_status"], eid)
            self.assertEqual(row["last_metric_name"], "", eid)
            self.assertIsNone(row["last_metric_value"], eid)

    def test_home_load_more_structure_matches_cards(self):
        html = self.client.get("/").get_data(as_text=True)
        list_tag = _tag_with_id(html, "exp-list")
        self.assertIsNotNone(list_tag)
        self.assertIn("data-page-size=", list_tag)
        more = _tag_with_id(html, "exp-load-more")
        self.assertIsNotNone(more)
        for attr in ("data-offset=", "data-limit=", "data-total="):
            self.assertIn(attr, more)
        # 加载更多用同一份 JS 结构渲染最近运行
        js = _read("static/js/index.js")
        self.assertIn("function homeRunMeta", js)
        self.assertIn("homeRunMeta(e)", js)
        self.assertIn("home-exp-run", js)
        for field in NEW_RUN_FIELDS:
            self.assertIn(field, js, field)
        self.assertIn("getElementById('exp-load-more')", js)

    # ---------- F3：新建实验分层表单 ----------
    def test_create_form_is_layered_with_existing_ids(self):
        html = self.client.get("/").get_data(as_text=True)
        info = _details_info(html, "create-advanced")
        self.assertTrue(info.found, "首页找不到 #create-advanced <details>")
        # 默认必须折叠；HTMLParser 中布尔属性 open 的值为 None
        self.assertNotIn("open", info.attrs)
        required = {
            "project-select", "template-select", "new-title", "new-innovation",
            "btn-pick-code", "exec-local", "exec-ssh", "remote-subdir",
            "download-source", "btn-check-gpu", "batch-panel", "btn-create",
            "btn-save-draft", "btn-toggle-batch",
        }
        all_ids = set(_html_ids(html))
        self.assertTrue(required <= all_ids, sorted(required - all_ids))
        # 高级区里保留原有 id（至少覆盖 baseline / 执行 / 下载 / 批量）
        for eid in ("btn-pick-code", "exec-local", "exec-ssh", "remote-subdir",
                    "download-source", "btn-check-gpu", "batch-panel"):
            self.assertIn(eid, info.ids_inside, eid)
        self.assertIn("btn-create", all_ids)
        self.assertNotIn("btn-create", info.ids_inside,
                         "#btn-create 必须位于高级 <details> 之外")


class V21UIStaticTest(unittest.TestCase):
    """模板 / JS / CSS 静态契约。"""

    # ---------- I1：模板重复 id / 旧 btn-review ----------
    def test_templates_have_no_duplicate_ids(self):
        for path in _files("templates/**/*.html"):
            with self.subTest(template=_rel(path)):
                ids = _html_ids(_read(_rel(path)))
                dup = {k: v for k, v in Counter(ids).items() if v > 1}
                self.assertEqual(dup, {}, "%s 存在重复 id: %s" % (_rel(path), dup))

    def test_review_button_ids_and_legacy_refs(self):
        exp_tpl = _read("templates/experiment/experiment.html")
        self.assertIn('id="btn-self-review"', exp_tpl)
        self.assertIn('id="btn-go-review"', exp_tpl)
        self.assertIn('href="/review/new?exp=', exp_tpl)

        sources = (_files("templates/**/*.html") + _files("static/js/*.js"))
        for path in sources:
            src = _read(_rel(path))
            with self.subTest(file=_rel(path)):
                self.assertIsNone(re.search(r'\bid=["\']btn-review["\']', src))
                self.assertNotIn("$('btn-review')", src)
                self.assertNotIn('$("btn-review")', src)
                self.assertNotIn("getElementById('btn-review')", src)
                self.assertNotIn('getElementById("btn-review")', src)

        # 所有指向 /review/new?exp= 的静态链接都只带 btn-go-review
        links = []
        for path in _files("templates/**/*.html"):
            links += re.findall(
                r'<a\b[^>]*href="/review/new\?exp=[^"]*"[^>]*>',
                _read(_rel(path)), re.S)
        self.assertTrue(links)
        for tag in links:
            self.assertIn('id="btn-go-review"', tag)

    # ---------- F2：搜索静态动作 / 焦点 / 最近访问 ----------
    def test_search_static_actions_and_admin_gate(self):
        shell = _read("static/js/shell.js")
        for text in ("新建实验", "href: '/?new=1'", "href: '/settings'",
                     "href: '/hosts'", "href: '/projects'", "href: '/trash'",
                     "href: '/notifications'", "href: '/security'",
                     "href: '/docs/使用指南.html'"):
            self.assertIn(text, shell, text)
        # admin 动作按账号菜单是否渲染判断，普通用户拿不到入口
        self.assertIn("function isAdmin()", shell)
        self.assertIn('document.querySelector(\'#account-menu a[href="/admin"]\')', shell)
        self.assertIn("if (isAdmin())", shell)
        self.assertIn("href: '/admin'", shell)

    def test_search_focus_trap_and_focus_return(self):
        shell = _read("static/js/shell.js")
        # I4：⌘K 的 Tab 复用全站抽屉焦点陷阱
        self.assertIn("trapDrawerFocus(cmdBox(), e)", shell)
        # 打开时记下触发元素，关闭时归还焦点
        self.assertIn("lastTrigger = trigger || document.activeElement", shell)
        self.assertIn("function closeCmd(restoreFocus)", shell)
        self.assertIn("restoreFocus !== false", shell)
        self.assertIn("t.focus()", shell)

    def test_notify_panel_markup(self):
        base = _read("templates/layouts/base.html")
        bell = _tag_with_id(base, "nav-bell")
        self.assertIsNotNone(bell)
        self.assertIn('aria-controls="notify-panel"', bell)
        panel = _tag_with_id(base, "notify-panel")
        self.assertIsNotNone(panel)
        self.assertIn('role="dialog"', panel)
        self.assertIn("aria-label=", panel)
        cmdk_input = _tag_with_id(base, "cmdk-input")
        self.assertIsNotNone(cmdk_input)
        m = re.search(r'placeholder="([^"]*)"', cmdk_input)
        self.assertIsNotNone(m)
        self.assertTrue("页面" in m.group(1) or "动作" in m.group(1),
                        "⌘K 占位符应提示页面 / 动作: %r" % m.group(1))

    def test_notify_keyboard_and_focus_return(self):
        shell = _read("static/js/shell.js")
        # 通知区是 shell.js 的最后一段
        notify = shell.split("E6 通知中心", 1)[1]
        self.assertIn("panel.addEventListener('keydown'", notify)
        self.assertIn("if (e.key === 'Escape')", notify)
        self.assertIn("togglePanel(false, true)", notify)
        self.assertIn("e.key === 'ArrowDown'", notify)
        self.assertIn("e.key === 'ArrowUp'", notify)
        self.assertIn("document.addEventListener('focusin'", notify)
        self.assertIn("!e.target.closest('#nav-notify')", notify)
        self.assertIn("togglePanel(false)", notify)
        # Esc / 外部焦点 / Tab 离开后关闭，焦点回到铃铛
        self.assertIn("else if (restore && bell) bell.focus();", notify)
        self.assertIn("bell.addEventListener('keydown'", notify)

    def test_recent_visit_hooks(self):
        shell = _read("static/js/shell.js")
        self.assertIn("window.rekitRecordVisit = recordVisit", shell)
        for path in ("static/js/project.js", "static/js/settings.js"):
            src = _read(path)
            with self.subTest(script=path):
                self.assertIn("window.rekitRecordVisit(", src)

    # ---------- I5：项目标签滚动箭头 / 键盘 ----------
    def test_project_tabs_scroll_arrows_and_keyboard(self):
        js = _read("static/js/project.js")
        for token in ("function syncProjectTabNav()",
                      "function centerCurrentProjectTab(tab)",
                      "scrollIntoView(",
                      "document.getElementById('project-tabs-wrap')",
                      "'project-tabs-prev'", "'project-tabs-next'",
                      "e.key === 'ArrowRight'", "e.key === 'End'"):
            self.assertIn(token, js, token)
        tpl = _read("templates/workspace/project.html")
        self.assertIn('id="project-tabs-wrap"', tpl)
        self.assertIn('id="project-tabs-prev"', tpl)
        self.assertIn('id="project-tabs-next"', tpl)

    # ---------- F3 / I8 / F4：首页脚本与实验页聚焦 / 自动保存 ----------
    def test_create_form_helpers(self):
        js = _read("static/js/index.js")
        self.assertIn("function updateCreateSummary()", js)
        self.assertIn("function validateCreateFields(showErrors)", js)
        self.assertIn("validateCreateFields(true)", js)
        self.assertIn("updateCreateSummary()", js)

    def test_experiment_focus_mode_and_autosave(self):
        js = _read("static/js/experiment.js")
        self.assertIn("const FOCUS_KEY = 'rekit.expFocus'", js)
        self.assertIn("function applyFocusMode()", js)
        self.assertIn("$('btn-focus-mode')", js)
        self.assertIn("window.addEventListener('beforeunload'", js)
        self.assertIn("const AUTO_SAVE_MS = 1600", js)
        self.assertIn("let saveCodePromise = null", js)
        # 已有保存在途时先 await 再写最新内容，避免并发写乱序
        self.assertRegex(
            js,
            r"if\s*\(\s*saveCodePromise\s*\)\s*\{\s*try\s*\{\s*await\s+saveCodePromise")
        self.assertRegex(js, r"saveCodePromise\s*=\s*api\(")
        self.assertIn("saveCodePromise = null", js)
        tpl = _read("templates/experiment/experiment.html")
        self.assertIn('id="btn-focus-mode"', tpl)

    # ---------- CSS：设计 token / 基础控件 / 响应式 ----------
    def test_css_tokens_buttons_and_placeholder(self):
        app_css = _read("static/css/app.css")
        pages_css = _read("static/css/pages.css")
        root = "\n".join(_root_blocks(app_css))
        for var in ("--text-meta", "--text-subtle", "--text-dim",
                    "--radius-sm", "--radius-md", "--radius-lg",
                    "--shadow-1", "--shadow-2"):
            self.assertRegex(root, re.escape(var) + r"\s*:", var)

        # 主按钮文字对比度：底色用 --accent（而非 --accent-bright）
        for selector in (".btn.primary", ".btn.bright"):
            bodies = _rule_bodies(app_css, selector)
            self.assertTrue(bodies, selector)
            body = "\n".join(bodies)
            self.assertIn("var(--accent)", body, selector)
            self.assertNotIn("var(--accent-bright)", body, selector)

        self.assertNotIn("#adadad", app_css.lower())
        self.assertIn("input::placeholder,textarea::placeholder", app_css)
        self.assertIn("color:var(--text-meta)", app_css)

        # V5：中文衬线回退覆盖 Windows（SimSun）与 Linux（Source Han Serif SC）
        m = re.search(r"--serif:\s*([^;]+);", app_css)
        self.assertIsNotNone(m)
        self.assertIn("SimSun", m.group(1))
        self.assertIn("Source Han Serif SC", m.group(1))

        # V4：浅色页面不再出现裸蓝 / 裸红 / 旧兜底色
        for pattern in (r"#2563eb", r"#e5484d",
                        r"var\(\s*--text-dim\s*,\s*#9ca3af\s*\)"):
            self.assertIsNone(re.search(pattern, pages_css, re.I), pattern)

    def test_css_reduced_motion_and_responsive_rules(self):
        pages_css = _read("static/css/pages.css")

        # I6：全局 reduced-motion 块覆盖卡卡 / SuperAgent / 运行中圆点
        blocks = _media_blocks(pages_css, "prefers-reduced-motion")
        self.assertTrue(blocks)
        self.assertTrue(
            any(".badge.run .dot" in b and ".kaka-" in b and ".sa-av-" in b
                for b in blocks),
            "reduced-motion 全局块应覆盖 .badge.run .dot / .kaka- / .sa-av-")

        # I5 / V3：窄屏 work-grid 单列、host-card 换行、首页删除按钮焦点可见
        narrow = _media_blocks(pages_css, "max-width")
        self.assertTrue(any(".work-grid" in b and "minmax(0,1fr)" in b
                            for b in narrow))
        host_bodies = _rule_bodies(pages_css, ".host-card")
        self.assertTrue(any("flex-wrap:wrap" in b for b in host_bodies))
        self.assertIn(".home-exp-card:focus-within .home-exp-delete", pages_css)

        # 触摸设备热区 ≥44px
        coarse = _media_blocks(pages_css, "pointer:coarse")
        self.assertTrue(any(".home-exp-delete" in b and "44px" in b for b in coarse))

        # I2：页面级横向滚动用 clip，而不是 body overflow-x:hidden 兜底
        self.assertRegex(pages_css, r"html\s*\{\s*overflow-x:\s*clip\s*\}")

        # 项目标签栏：sticky + 左右箭头
        tab_wrap = _rule_bodies(pages_css, ".project-tabs-wrap")
        self.assertTrue(any("position:sticky" in b for b in tab_wrap))
        self.assertTrue(_rule_bodies(pages_css, ".project-tabs-nav"))

        # F3：高级设置折叠样式 + 移动端操作条 sticky
        self.assertTrue(_rule_bodies(pages_css, ".create-advanced"))
        action_bodies = _rule_bodies(pages_css, ".create-actions")
        self.assertTrue(action_bodies)
        self.assertTrue(any("position:sticky" in b for b in action_bodies))

        # I8：精简模式规则
        self.assertIn("body.exp-focus", pages_css)

    def test_css_form_controls_toolbar_and_meta_sizes(self):
        pages_css = _read("static/css/pages.css")
        # V2：search / date / time / datetime-local 等原生控件已补齐基础样式
        for typ in ("search", "date", "time", "datetime-local"):
            self.assertIn("input[type=%s]" % typ, pages_css, typ)

        # V2：工具栏控件统一到 32px 基线（后置规则覆盖旧 22px 定义）
        tool_bodies = _rule_bodies(pages_css, ".log-tool")
        self.assertTrue(tool_bodies)
        self.assertTrue(any(re.search(r"height:\s*32px", b) for b in tool_bodies))

        # V3：首页卡片元信息提升到 12px
        self.assertRegex(
            pages_css,
            r"\.home-exp-tags[^{}]*\{[^{}]*font-size:\s*12px")


if __name__ == "__main__":
    unittest.main()
