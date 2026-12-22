"""第22版 J4 延伸：固定模版组会汇报的可编辑内容与 AI 侧边栏。

覆盖：
- 固定模版生成后，writer 在页面内拿到 contenteditable 标题 / 文本 / 要点 / 表格；
  viewer 与只读分享仍是纯只读视图（没有编辑控件与 AI 侧栏）；
- 保存覆盖层（按用户隔离）、重置回固定模版、未知 / 改结构的 payload 被拒绝；
- 离线 HTML 与（可选）PPTX 导出包含已保存修改；
- AI 优化接口：未配置提示、只读角色 403、模型建议校验（保持固定块结构）、
  模型返回坏结构 502、updated=false 不改内容；
- 分享链沿用；脱敏会作用于用户覆盖文本。
"""
import copy
import json
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
import config  # noqa: E402
from core import db  # noqa: E402
from core.ai import llm as llm_mod  # noqa: E402
from core.analysis import present, present_edit  # noqa: E402

UID, EDITOR, VIEWER, OTHER = 888001, 888002, 888003, 888004
PID, EID = 888010, 888011
CSRF = "test-csrf"


def _editable_blocks(slide):
    return [copy.deepcopy(b) for b in (slide.get("blocks") or [])
            if b.get("type") in present.EDITABLE_BLOCK_TYPES]


class PresentEditTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        for uid, name in ((UID, "pe_owner"), (EDITOR, "pe_editor"),
                          (VIEWER, "pe_viewer"), (OTHER, "pe_other")):
            db.ex("INSERT OR REPLACE INTO users(id,username,password_hash,role,created_at) "
                  "VALUES(?,?,?,?,?)", (uid, name, "x", "member", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
              "VALUES(?,?,?,?,?)", (PID, UID, "可编辑演示项目",
                                    "项目目标：验证方法 A；内网 10.0.0.7 仅测试", db.now()))
        for uid, role in ((UID, "owner"), (EDITOR, "editor"), (VIEWER, "viewer")):
            db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
                  "VALUES(?,?,?,?)", (PID, uid, role, db.now()))
        cls.host_id = db.ensure_local_host(UID)
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
              "exec_target,default_host_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
              (EID, UID, PID, "可编辑演示实验",
               "验证方法 A 是否优于基线 B（10.0.0.7 内网地址仅测试）", "done",
               "local", cls.host_id, db.now()))
        plan = {"core_claim": "方法 A 优于基线 B", "hypothesis": ["A 的准确率更高"],
                "metrics": [{"name": "val/acc"}], "method": "对比实验"}
        crit = {"success": [{"metric": "val/acc", "op": ">=", "threshold": 0.7}]}
        db.ex("UPDATE experiments SET plan_json=?, criteria_json=? WHERE id=?",
              (json.dumps(plan, ensure_ascii=False),
               json.dumps(crit, ensure_ascii=False), EID))
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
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
        with cls.client.session_transaction() as sess:
            sess["uid"] = UID
            sess["_csrf"] = CSRF
        cls.client.environ_base["HTTP_X_CSRF_TOKEN"] = CSRF

    def setUp(self):
        self._ctx = config.as_user(UID)
        self._ctx.__enter__()
        self._login(UID)
        db.ex("DELETE FROM present_decks WHERE kind='experiment' AND target_id=?", (EID,))
        db.ex("DELETE FROM present_decks WHERE kind='project' AND target_id=?", (PID,))
        db.ex("DELETE FROM share_links WHERE experiment_id=? OR project_id=?", (EID, PID))

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def _login(self, uid):
        with self.client.session_transaction() as sess:
            sess["uid"] = uid
            sess["_csrf"] = CSRF
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = CSRF

    def _base_slide(self, kind="experiment", index=0):
        with config.as_user(UID):
            data = (present.build_experiment(EID) if kind == "experiment"
                    else present.build_project(PID))
        return copy.deepcopy(data["slides"][index])

    def _cover_payload(self, title=None):
        slide = self._base_slide("experiment", 0)
        blocks = _editable_blocks(slide)
        for b in blocks:
            if b["type"] == "text":
                b["text"] = "这是我自己优化后的开场白。"
            elif b["type"] == "bullets":
                b["items"] = ["判定：支持（已人工复核）", "成员：我"]
        return slide["id"], {"title": title or "组会封面 · 自定义", "blocks": blocks}

    def test_writer_gets_editable_ui_viewer_and_share_readonly(self):
        html = self.client.get("/exp/%s/present" % EID).get_data(as_text=True)
        for needle in ('data-editable="1"', 'data-api="/api/experiments/%s/present"' % EID,
                       'id="p-ai"', 'contenteditable="true"', 'data-edit-block="bullets"',
                       'data-edit-block="table"', 'data-maxlen=', '固定模板', 'AI 优化',
                       'id="p-save"', 'id="p-ai-toggle"', 'id="p-reset"',
                       'id="p-fmtbar"', 'id="p-fmt-bold"', 'id="p-fmt-font"',
                       'id="p-fmt-size"', 'id="p-fmt-fore"', 'id="p-fmt-hilite"',
                       'id="p-fmt-align-center"', 'id="p-fmt-clear"',
                       'id="p-tab-anim"', 'id="p-anim-pane"',
                       'id="p-anim-add"', 'id="p-anim-play"', 'id="p-anim-effect"',
                       'id="p-anim-start"', 'id="p-anim-duration"', 'id="p-anim-list"',
                       'id="p-insert-text"', 'id="p-insert-image"', 'id="p-img-file"',
                       'type="number" id="p-fmt-size"', 'min="8" max="96"',
                       'aria-label="文字格式"', 'aria-label="侧边栏"',
                       'id="p-export-btn"', 'id="p-export-menu"', 'id="p-export-html"',
                       'id="p-export-print"', 'role="menu"', 'aria-haspopup="true"'):
            self.assertIn(needle, html)
        self.assertIn('name="csrf-token"', html)
        self.assertIn('data-edit="title"', html)
        # 完整的可编辑页仍然含固定模版内容
        self.assertIn("研究问题与假设", html)
        self.assertIn("方法 A 优于基线 B", html)

        # viewer 只读：不出现编辑入口 / AI 侧栏 / contenteditable
        self._login(VIEWER)
        r = self.client.get("/project/%s/present" % PID)
        self.assertEqual(r.status_code, 200)
        vhtml = r.get_data(as_text=True)
        self.assertIn('data-editable="0"', vhtml)
        self.assertIn("p-deck", vhtml)
        self.assertNotIn('id="p-ai"', vhtml)
        self.assertNotIn('id="p-fmtbar"', vhtml)
        self.assertNotIn('id="p-insert-text"', vhtml)
        self.assertNotIn('id="p-insert-image"', vhtml)
        self.assertNotIn('data-edit="title"', vhtml)
        self.assertNotIn('data-edit-block=', vhtml)
        self.assertNotIn("id=\"p-ai-toggle\"", vhtml)

        # 只读分享页同样没有编辑入口
        self._login(UID)
        r = self.client.post("/api/experiments/%s/shares" % EID, json={"ttl_hours": 2})
        token = r.get_json()["share"]["token"]
        anon = app_module.app.test_client()
        shtml = anon.get("/observe/%s/present" % token).get_data(as_text=True)
        self.assertIn("p-deck", shtml)
        self.assertNotIn('id="p-ai"', shtml)
        self.assertNotIn('id="p-fmtbar"', shtml)
        self.assertNotIn('id="p-insert-text"', shtml)
        self.assertNotIn('id="p-insert-image"', shtml)
        self.assertNotIn('data-edit="title"', shtml)
        self.assertNotIn('data-edit-block=', shtml)
        # 只读分享页也使用单一导出下拉按钮
        self.assertIn('id="p-export-btn"', shtml)
        self.assertIn('id="p-export-menu"', shtml)
        self.assertIn('/observe/%s/present/offline.html' % token, shtml)
        self.assertIn('id="p-export-print"', shtml)

    def test_save_override_persists_and_exports(self):
        sid, payload = self._cover_payload()
        r = self.client.put("/api/experiments/%s/present" % EID,
                            json={"slides": {sid: payload}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertIn("ok", r.get_json())
        row = db.q1("SELECT * FROM present_decks WHERE user_id=? AND kind='experiment' "
                    "AND target_id=?", (UID, EID))
        self.assertIsNotNone(row)
        # 刷新页面：编辑后的内容与可编辑标记仍在
        html = self.client.get("/exp/%s/present" % EID).get_data(as_text=True)
        self.assertIn("组会封面 · 自定义", html)
        self.assertIn("这是我自己优化后的开场白。", html)
        self.assertIn("已人工复核", html)
        # 离线 HTML 是只读的，但包含已保存的修改
        off = self.client.get("/exp/%s/present/offline.html" % EID).get_data(as_text=True)
        self.assertIn("组会封面 · 自定义", off)
        self.assertIn("这是我自己优化后的开场白。", off)
        self.assertNotIn('data-edit="title"', off)
        self.assertNotIn('data-edit-block=', off)
        self.assertNotIn('id="p-ai"', off)
        self.assertNotRegex(off, r"https?://")
        # 再次保存同一页：局部合并、不破坏另一页覆盖
        other = self._base_slide("experiment", 1)
        r = self.client.put("/api/experiments/%s/present" % EID, json={"slides": {
            other["id"]: {"title": "问题页新标题",
                          "blocks": _editable_blocks(other)}}})
        self.assertEqual(r.status_code, 200)
        rows = db.q1("SELECT data_json FROM present_decks WHERE user_id=? AND kind='experiment' "
                     "AND target_id=?", (UID, EID))
        saved = json.loads(rows["data_json"])["slides"]
        self.assertIn(sid, saved)
        self.assertIn(other["id"], saved)
        # 导出 PPTX（若环境有 python-pptx）走同一份覆盖层
        if present.pptx_available():
            r = self.client.get("/exp/%s/present.pptx" % EID)
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.data.startswith(b"PK"))
            from pptx import Presentation
            import io
            prs = Presentation(io.BytesIO(r.data))
            texts = []
            for s in prs.slides:
                for shape in s.shapes:
                    if getattr(shape, "has_text_frame", False):
                        texts.append(shape.text)
            self.assertTrue(any("组会封面 · 自定义" in t for t in texts))

        # 项目演示也支持保存（另一组 routes）
        pbase = self._base_slide("project", 0)
        pblocks = _editable_blocks(pbase)
        r = self.client.put("/api/projects/%s/present" % PID, json={"slides": {
            pbase["id"]: {"title": "项目封面 · 自定义", "blocks": pblocks}}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        phtml = self.client.get("/project/%s/present" % PID).get_data(as_text=True)
        self.assertIn("项目封面 · 自定义", phtml)

        # 覆盖层按用户隔离：viewer 看到的仍是基准内容
        self._login(VIEWER)
        vhtml = self.client.get("/exp/%s/present" % EID).get_data(as_text=True)
        self.assertNotIn("组会封面 · 自定义", vhtml)
        # 权限：viewer 不能保存 / 重置 / 调 AI；非成员 404
        self.assertEqual(self.client.put("/api/experiments/%s/present" % EID,
                                         json={"slides": {sid: payload}}).status_code, 403)
        self.assertEqual(self.client.delete("/api/experiments/%s/present" % EID).status_code, 403)
        self.assertEqual(self.client.post("/api/experiments/%s/present/ai" % EID,
                                          json={}).status_code, 403)
        self._login(OTHER)
        self.assertEqual(self.client.put("/api/experiments/%s/present" % EID,
                                         json={"slides": {sid: payload}}).status_code, 404)
        # editor 可以保存
        self._login(EDITOR)
        r = self.client.put("/api/experiments/%s/present" % EID,
                            json={"slides": {sid: payload}})
        self.assertEqual(r.status_code, 200)
        self._login(UID)

        # 恢复固定模版
        r = self.client.delete("/api/experiments/%s/present" % EID)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("组会封面 · 自定义",
                         self.client.get("/exp/%s/present" % EID).get_data(as_text=True))
        # 项目覆盖仍保留（只删了实验）
        self.assertIn("项目封面 · 自定义",
                      self.client.get("/project/%s/present" % PID).get_data(as_text=True))

    def test_save_validation_rejects_template_structure_changes(self):
        sid, payload = self._cover_payload()
        # 少一个块
        bad = copy.deepcopy(payload)
        bad["blocks"] = bad["blocks"][:-1]
        r = self.client.put("/api/experiments/%s/present" % EID,
                            json={"slides": {sid: bad}})
        self.assertEqual(r.status_code, 400)
        self.assertIn("内容块数量", r.get_json()["error"])
        # 改块类型
        bad = copy.deepcopy(payload)
        bad["blocks"][0]["type"] = "table"
        r = self.client.put("/api/experiments/%s/present" % EID,
                            json={"slides": {sid: bad}})
        self.assertEqual(r.status_code, 400)
        # 未知页
        r = self.client.put("/api/experiments/%s/present" % EID,
                            json={"slides": {"nope": payload}})
        self.assertEqual(r.status_code, 400)
        # 空 / 非对象
        r = self.client.put("/api/experiments/%s/present" % EID, json={})
        self.assertEqual(r.status_code, 400)
        # 固定模版表格结构：改列数 / 行数
        table_slide = next(s for s in [self._base_slide("experiment", i)
                                       for i in range(8)]
                           if any(b.get("type") == "table" for b in (s.get("blocks") or [])))
        tblocks = _editable_blocks(table_slide)
        tb = next(b for b in tblocks if b["type"] == "table")
        tb["rows"] = [row[:-1] for row in tb["rows"]]
        r = self.client.put("/api/experiments/%s/present" % EID,
                            json={"slides": {table_slide["id"]: {"title": "x",
                                                                 "blocks": tblocks}}})
        self.assertEqual(r.status_code, 400)
        self.assertIn("表格列数", r.get_json()["error"])

    def test_ai_endpoint_unconfigured_and_permissions(self):
        slide = self._base_slide("experiment", 0)
        body = {"slide_id": slide["id"],
                "slide": {"title": slide["title"],
                          "blocks": _editable_blocks(slide)},
                "instruction": "更简洁一点", "history": []}
        with patch.object(llm_mod, "is_configured", return_value=False):
            r = self.client.post("/api/experiments/%s/present/ai" % EID, json=body)
            self.assertEqual(r.status_code, 400)
            self.assertIn("还没有配置大模型", r.get_json()["error"])
        # 空指令
        with patch.object(llm_mod, "is_configured", return_value=True):
            r = self.client.post("/api/experiments/%s/present/ai" % EID,
                                 json=dict(body, instruction="  "))
            self.assertEqual(r.status_code, 400)
            self.assertIn("请先输入", r.get_json()["error"])
        # 请求里的当前页结构不合法
        with patch.object(llm_mod, "is_configured", return_value=True):
            r = self.client.post("/api/experiments/%s/present/ai" % EID,
                                 json=dict(body, slide={"title": "x", "blocks": []}))
            self.assertEqual(r.status_code, 400)
        # 非成员 / viewer 无权限
        self._login(VIEWER)
        r = self.client.post("/api/experiments/%s/present/ai" % EID, json=body)
        self.assertEqual(r.status_code, 403)
        self._login(OTHER)
        r = self.client.post("/api/experiments/%s/present/ai" % EID, json=body)
        self.assertEqual(r.status_code, 404)

    def test_ai_optimization_proposal_and_fixed_template_guard(self):
        slide = self._base_slide("experiment", 0)
        blocks = _editable_blocks(slide)
        current = {"title": slide["title"], "blocks": blocks}
        body = {"slide_id": slide["id"], "slide": current,
                "instruction": "更简洁，突出结论", "history": []}
        proposed_blocks = copy.deepcopy(blocks)
        for b in proposed_blocks:
            if b["type"] == "text":
                b["text"] = "方法 A 在验证集上表现更好。"
        calls = {}

        def fake_chat_json(messages, system=None, **kw):
            calls["messages"] = messages
            calls["system"] = system
            calls["kw"] = kw
            return {"reply": "已压缩表述，保留原有数字。", "updated": True,
                    "slide": {"title": "方法 A 优于基线 B", "blocks": proposed_blocks}}

        with patch.object(llm_mod, "is_configured", return_value=True), \
                patch.object(llm_mod, "chat_json", side_effect=fake_chat_json):
            r = self.client.post("/api/experiments/%s/present/ai" % EID, json=body)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        data = r.get_json()
        self.assertEqual(data["reply"], "已压缩表述，保留原有数字。")
        self.assertTrue(data["updated"])
        prop = data["proposal"]
        self.assertEqual(prop["slide_id"], slide["id"])
        self.assertEqual(prop["title"], "方法 A 优于基线 B")
        self.assertIn('contenteditable="true"', prop["content_html"])
        self.assertIn("方法 A 在验证集上表现更好。", prop["content_html"])
        self.assertNotIn('contenteditable="true"', prop["preview_html"])
        # 提示词带当前页数据与固定模版约束
        self.assertIn("当前页数据", calls["messages"][-1]["content"])
        self.assertIn("绝不编造", calls["system"])
        self.assertIn("table", calls["system"])
        # 用户确认后可以应用并保存（服务端接住同样的结构）
        r = self.client.put("/api/experiments/%s/present" % EID, json={"slides": {
            slide["id"]: {"title": prop["title"], "blocks": prop["blocks"]}}})
        self.assertEqual(r.status_code, 200)
        self.assertIn("方法 A 在验证集上表现更好。",
                      self.client.get("/exp/%s/present" % EID).get_data(as_text=True))

        # 模型返回破坏固定模版的内容（块数变化）→ 502，不生成建议
        bad = {"reply": "改了", "updated": True,
               "slide": {"title": "x", "blocks": []}}
        with patch.object(llm_mod, "is_configured", return_value=True), \
                patch.object(llm_mod, "chat_json", return_value=bad):
            r = self.client.post("/api/experiments/%s/present/ai" % EID, json=body)
        self.assertEqual(r.status_code, 502)
        self.assertIn("固定模板", r.get_json()["error"])
        # 只是提问：updated=false，不改内容
        with patch.object(llm_mod, "is_configured", return_value=True), \
                patch.object(llm_mod, "chat_json",
                             return_value={"reply": "这一页在讲方法对比。",
                                           "updated": False}):
            r = self.client.post("/api/experiments/%s/present/ai" % EID, json=body)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.get_json()["updated"])
        self.assertIsNone(r.get_json()["proposal"])

    def test_rich_text_formatting_sanitized_persisted_and_exported(self):
        slide = self._base_slide("experiment", 0)
        blocks = _editable_blocks(slide)
        for b in blocks:
            if b["type"] == "text":
                b["text"] = "正文强调链接"
                b["html"] = (
                    "<b>正文</b>"
                    '<span style="color: #ff0000; background-color: #ffff00; '
                    'font-size: 24px; position: fixed; font-family: KaiTi;">强调</span>'
                    '<a href="javascript:alert(1)">链接</a>'
                    '<img src=x onerror=alert(1)>'
                    "<script>alert(1)</script>")
                b["align"] = "center"
            elif b["type"] == "bullets":
                b["items"] = ["第一点", "第二点"]
                b["items_html"] = [
                    '<span style="font-weight: bold; color: rgb(15, 95, 70);">第一点</span>',
                    "第二点",
                ]
                b["align"] = "right"
        payload = {
            "title": "组会封面",
            "title_html": (
                '<span style="font-weight: bold; font-size: 28px; color: rgb(15, 95, 70); '
                'font-family: KaiTi; text-shadow: 0 0 2px red;">组会封面</span>'
                '<script>alert(1)</script>'),
            "title_align": "center",
            "blocks": blocks,
        }
        r = self.client.put("/api/experiments/%s/present" % EID,
                            json={"slides": {slide["id"]: payload}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        row = db.q1("SELECT data_json FROM present_decks WHERE user_id=? AND kind='experiment' "
                    "AND target_id=?", (UID, EID))
        clean = json.loads(row["data_json"])["slides"][slide["id"]]
        self.assertEqual(clean["title"], "组会封面")
        self.assertEqual(clean["title_align"], "center")
        self.assertIn("font-size: 28px", clean["title_html"])
        self.assertIn("font-weight: bold", clean["title_html"])
        self.assertNotIn("script", clean["title_html"].lower())
        self.assertNotIn("text-shadow", clean["title_html"])
        text_b = next(b for b in clean["blocks"] if b["type"] == "text")
        self.assertEqual(text_b["text"], "正文强调链接")
        self.assertEqual(text_b["align"], "center")
        self.assertIn("<b>正文</b>", text_b["html"])
        self.assertIn("background-color: #ffff00", text_b["html"])
        self.assertIn("font-size: 24px", text_b["html"])
        self.assertNotIn("position", text_b["html"])
        self.assertNotIn("<a", text_b["html"])
        self.assertNotIn("<img", text_b["html"])
        self.assertNotIn("alert", text_b["html"])
        self.assertNotIn("javascript:", text_b["html"])
        bullet_b = next(b for b in clean["blocks"] if b["type"] == "bullets")
        self.assertEqual(bullet_b["align"], "right")
        self.assertEqual(bullet_b["items"], ["第一点", "第二点"])
        self.assertIn("font-weight: bold", bullet_b["items_html"][0])
        self.assertEqual(bullet_b["items_html"][1], "")
        # 页面与离线 HTML 都带格式；恶意内容不会回来
        html = self.client.get("/exp/%s/present" % EID).get_data(as_text=True)
        off = self.client.get("/exp/%s/present/offline.html" % EID).get_data(as_text=True)
        for body in (html, off):
            self.assertIn("font-size: 28px", body)
            self.assertIn("background-color: #ffff00", body)
            self.assertIn('style="text-align:center"', body)
            self.assertIn('style="text-align:right"', body)
            self.assertNotIn("alert(1)", body)
            self.assertNotIn("onerror=", body)
            self.assertNotIn("javascript:", body)
            self.assertNotIn("text-shadow", body)
        self.assertNotIn('data-edit="title"', off)
        self.assertNotIn('id="p-fmtbar"', off)
        self.assertIn('data-align="center"', html)
        # 可选 PPTX 导出保留内联格式（环境装了 python-pptx 时才跑）
        if present.pptx_available():
            import io
            from pptx import Presentation
            r = self.client.get("/exp/%s/present.pptx" % EID)
            self.assertEqual(r.status_code, 200)
            prs = Presentation(io.BytesIO(r.data))
            cover = prs.slides[0]
            title_runs = [run for shape in cover.shapes
                          if getattr(shape, "has_text_frame", False)
                          for p in shape.text_frame.paragraphs for run in p.runs
                          if "组会封面" in run.text]
            self.assertTrue(title_runs)
            self.assertTrue(title_runs[0].font.bold)
            self.assertEqual(title_runs[0].font.size.pt, 21.0)
            rich_runs = [run for shape in cover.shapes
                         if getattr(shape, "has_text_frame", False)
                         for p in shape.text_frame.paragraphs for run in p.runs
                         if "正文" in run.text]
            self.assertTrue(rich_runs)
            self.assertTrue(rich_runs[0].font.bold)
        # 表格单元格的富文本与居中对齐
        table_slide = next(s for s in [self._base_slide("experiment", i) for i in range(8)]
                           if any(b.get("type") == "table" for b in (s.get("blocks") or [])))
        tblocks = _editable_blocks(table_slide)
        tb = next(b for b in tblocks if b["type"] == "table")
        tb["rows_html"] = [[(
            '<span style="color: rgb(15, 95, 70); font-weight: bold;">%s</span>' % c
            if ri == 0 and ci == 0 else c)
            for ci, c in enumerate(row)] for ri, row in enumerate(tb["rows"])]
        tb["rows_align"] = [["center" if ri == 0 and ci == 0 else "left"
                            for ci in range(len(row))] for ri, row in enumerate(tb["rows"])]
        r = self.client.put("/api/experiments/%s/present" % EID, json={"slides": {
            table_slide["id"]: {"title": table_slide["title"], "blocks": tblocks}}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        html2 = self.client.get("/exp/%s/present" % EID).get_data(as_text=True)
        self.assertIn('color: rgb(15, 95, 70)', html2)
        self.assertIn('data-align="center"', html2)
        self.assertIn('text-align:center', html2)

    def test_rich_runs_parser_for_optional_pptx(self):
        html = ('<b>粗</b><span style="font-style: italic; color: rgb(192, 57, 43); '
                'font-size: 24px; font-family: KaiTi;">斜</span>'
                '<span style="text-decoration-line: underline;">下划线</span>')
        runs = present._rich_runs(html, "fallback")
        self.assertEqual("".join(r["text"] for r in runs), "粗斜下划线")
        self.assertTrue(runs[0]["state"]["bold"])
        self.assertTrue(runs[1]["state"]["italic"])
        self.assertEqual(runs[1]["state"]["color"], (192, 57, 43))
        self.assertEqual(runs[1]["state"]["size"], 18.0)
        self.assertEqual(runs[1]["state"]["font"], "KaiTi")
        self.assertTrue(runs[2]["state"]["underline"])
        # 无富文本时退回纯文本
        plain = present._rich_runs(None, "纯文本")
        self.assertEqual(plain[0]["text"], "纯文本")

    def test_rich_text_truncation_and_ai_plain_view(self):
        base = self._base_slide("experiment", 0)
        clean, err = present_edit.validate_slide_override(base, {
            "title": "x",
            "title_html": "<b>" + ("长" * 400) + "</b>",
            "blocks": _editable_blocks(base)})
        self.assertEqual(err, "")
        self.assertEqual(len(clean["title"]), present.EDIT_LIMITS["title"])
        self.assertTrue(clean["title_html"].startswith("<b>"))
        self.assertTrue(clean["title_html"].endswith("</b>"))
        # 传给模型的当前页是纯文本，不含内联 HTML / 对齐字段
        plain = present_edit._plain_slide(clean)
        self.assertNotIn("title_html", json.dumps(plain, ensure_ascii=False))
        self.assertNotIn("html", json.dumps(plain, ensure_ascii=False))
        self.assertEqual(set(plain.keys()), {"title", "blocks"})

    def test_custom_font_size_animation_and_inserted_elements(self):
        png_b64 = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
                   "+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        data_url = "data:image/png;base64," + png_b64
        slide = self._base_slide("experiment", 0)
        blocks = _editable_blocks(slide)
        for b in blocks:
            if b["type"] == "text":
                b["text"] = "大字号正文"
                b["html"] = ('<span style="font-size: 88px; font-weight: bold;">'
                             '大字号正文</span>')
        payload = {
            "title": slide["title"], "title_html": "",
            "blocks": blocks,
            "animation": "fade",
            "elements": [
                {"id": "el_tb1", "type": "textbox", "x": 12, "y": 20, "w": 38, "h": 16,
                 "text": "旁注文本",
                 "html": ('<span style="font-size: 30px; font-weight: bold;">'
                          '旁注文本</span>'),
                 "align": "center"},
                {"id": "el_img1", "type": "image", "x": 55, "y": 18, "w": 30, "h": 25,
                 "src": data_url, "name": "demo.png"},
            ],
        }
        r = self.client.put("/api/experiments/%s/present" % EID,
                            json={"slides": {slide["id"]: payload}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        row = db.q1("SELECT data_json FROM present_decks WHERE user_id=? AND kind='experiment' "
                    "AND target_id=?", (UID, EID))
        clean = json.loads(row["data_json"])["slides"][slide["id"]]
        self.assertEqual(clean["animation"], "fade")
        self.assertEqual(len(clean["elements"]), 2)
        tb = next(e for e in clean["elements"] if e["type"] == "textbox")
        img = next(e for e in clean["elements"] if e["type"] == "image")
        self.assertEqual(tb["text"], "旁注文本")
        self.assertEqual(tb["align"], "center")
        self.assertIn("font-size: 30px", tb["html"])
        self.assertEqual(img["src"], data_url)
        self.assertEqual(img["name"], "demo.png")
        text_b = next(b for b in clean["blocks"] if b["type"] == "text")
        self.assertIn("font-size: 88px", text_b["html"])

        html = self.client.get("/exp/%s/present" % EID).get_data(as_text=True)
        self.assertIn('data-anim="fade"', html)
        self.assertIn('data-el-type="textbox"', html)
        self.assertIn('data-el-type="image"', html)
        self.assertIn('data-x="12" data-y="20" data-w="38" data-h="16"', html)
        self.assertIn('class="p-extra-move"', html)
        self.assertIn('class="p-extra-del"', html)
        self.assertIn('class="p-extra-resize"', html)
        self.assertIn('src="' + data_url + '"', html)
        self.assertIn("旁注文本", html)
        self.assertIn("font-size: 88px", html)
        self.assertIn("font-size: 30px", html)
        self.assertIn('id="p-fmt-size"', html)
        self.assertIn('data-act="replace-extra"', html)
        # 右键菜单/脚本注入不进入输出
        self.assertNotIn("javascript:", html)

        off = self.client.get("/exp/%s/present/offline.html" % EID).get_data(as_text=True)
        self.assertIn('data-anim="fade"', off)
        self.assertIn(data_url, off)
        self.assertIn("旁注文本", off)
        self.assertNotIn('class="p-extra-move"', off)
        self.assertNotIn('class="p-extra-del"', off)
        self.assertNotIn('class="p-extra-resize"', off)
        self.assertNotIn('data-act="del-extra"', off)
        self.assertNotIn('data-act="replace-extra"', off)
        self.assertNotRegex(off, r"https?://")

        # 可选 PPTX：插入的文本框和图片出现在导出文件中
        if present.pptx_available():
            import io
            from pptx import Presentation
            from pptx.enum.shapes import MSO_SHAPE_TYPE
            r = self.client.get("/exp/%s/present.pptx" % EID)
            self.assertEqual(r.status_code, 200)
            prs = Presentation(io.BytesIO(r.data))
            cover = prs.slides[0]
            texts = [sh.text for sh in cover.shapes
                     if getattr(sh, "has_text_frame", False)]
            self.assertTrue(any("旁注文本" in t for t in texts))
            self.assertTrue(any(sh.shape_type == MSO_SHAPE_TYPE.PICTURE
                                for sh in cover.shapes))

    def test_per_element_animations_validation_and_render(self):
        png_b64 = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
                   "+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        base = self._base_slide("experiment", 0)
        sid = base["id"]
        payload = {
            "title": base["title"], "blocks": _editable_blocks(base),
            "elements": [
                {"id": "el_tb1", "type": "textbox", "text": "文本框动画"},
                {"id": "el_img1", "type": "image",
                 "src": "data:image/png;base64," + png_b64, "name": "a.png"},
            ],
            "animations": [
                {"target": "title", "effect": "fade", "start": "onClick",
                 "duration": 0.5},
                {"target": "block:0", "effect": "up", "start": "afterPrevious",
                 "duration": 0.8},
                {"target": "extra:el_tb1", "effect": "zoom", "start": "withPrevious",
                 "duration": 1.2},
                {"target": "extra:el_img1", "effect": "wipe", "start": "bogus",
                 "duration": 9},
            ],
        }
        r = self.client.put("/api/experiments/%s/present" % EID,
                            json={"slides": {sid: payload}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        row = db.q1("SELECT data_json FROM present_decks WHERE user_id=? AND kind='experiment' "
                    "AND target_id=?", (UID, EID))
        clean = json.loads(row["data_json"])["slides"][sid]
        self.assertEqual(len(clean["animations"]), 4)
        self.assertEqual(clean["animations"][0]["target"], "title")
        self.assertEqual(clean["animations"][1]["start"], "afterPrevious")
        self.assertEqual(clean["animations"][2]["effect"], "zoom")
        self.assertEqual(clean["animations"][3]["start"], "onClick")
        self.assertEqual(clean["animations"][3]["duration"], 5.0)
        html = self.client.get("/exp/%s/present" % EID).get_data(as_text=True)
        self.assertIn("data-animations=", html)
        for target in ('data-anim-target="title"', 'data-anim-target="block:0"',
                       'data-anim-target="extra:el_tb1"', 'data-anim-target="extra:el_img1"'):
            self.assertIn(target, html)
        off = self.client.get("/exp/%s/present/offline.html" % EID).get_data(as_text=True)
        self.assertIn("data-animations=", off)
        self.assertIn('data-anim-target="extra:el_img1"', off)
        self.assertNotIn('id="p-anim-pane"', off)

        # 不存在的目标 / 重复目标 / 未知效果 / 超过数量上限
        r = self.client.put("/api/experiments/%s/present" % EID, json={"slides": {sid: {
            "title": "x", "blocks": _editable_blocks(base),
            "animations": [{"target": "title", "effect": "fade"}]}}})
        self.assertEqual(r.status_code, 200)
        r = self.client.put("/api/experiments/%s/present" % EID, json={"slides": {sid: {
            "title": "x", "blocks": _editable_blocks(base),
            "animations": [{"target": "block:99", "effect": "fade"}]}}})
        self.assertEqual(r.status_code, 400)
        self.assertIn("不存在", r.get_json()["error"])
        r = self.client.put("/api/experiments/%s/present" % EID, json={"slides": {sid: {
            "title": "x", "blocks": _editable_blocks(base),
            "animations": [{"target": "title", "effect": "fade"},
                           {"target": "title", "effect": "zoom"}]}}})
        self.assertEqual(r.status_code, 400)
        self.assertIn("一个动画", r.get_json()["error"])
        r = self.client.put("/api/experiments/%s/present" % EID, json={"slides": {sid: {
            "title": "x", "blocks": _editable_blocks(base),
            "animations": [{"target": "title", "effect": "spin"}]}}})
        self.assertEqual(r.status_code, 400)
        self.assertIn("不支持", r.get_json()["error"])
        r = self.client.put("/api/experiments/%s/present" % EID, json={"slides": {sid: {
            "title": "x", "blocks": _editable_blocks(base),
            "animations": [{"target": "title", "effect": "fade"}] * 21}}})
        self.assertEqual(r.status_code, 400)
        self.assertIn("最多设置", r.get_json()["error"])

    def test_insert_and_animation_validation(self):
        base_payload = {"title": "封面", "blocks": _editable_blocks(self._base_slide())}
        sid = self._base_slide()["id"]

        def put(elements=None, animation=None, title_html=None):
            payload = copy.deepcopy(base_payload)
            if elements is not None:
                payload["elements"] = elements
            if animation is not None:
                payload["animation"] = animation
            if title_html is not None:
                payload["title_html"] = title_html
            return self.client.put("/api/experiments/%s/present" % EID,
                                   json={"slides": {sid: payload}})

        # 不支持的类型 / 伪造格式 / 坏 magic / 非 data URL
        r = put(elements=[{"type": "video", "src": "x"}])
        self.assertEqual(r.status_code, 400)
        self.assertIn("不支持", r.get_json()["error"])
        r = put(elements=[{"type": "image", "src": "javascript:alert(1)"}])
        self.assertEqual(r.status_code, 400)
        self.assertIn("仅支持", r.get_json()["error"])
        r = put(elements=[{"type": "image", "src": "data:image/png;base64,AAAA"}])
        self.assertEqual(r.status_code, 400)
        self.assertIn("不匹配", r.get_json()["error"])
        r = put(elements=[{"type": "image", "src": "data:image/svg+xml;base64,PHN2Zz4="}])
        self.assertEqual(r.status_code, 400)
        # 超过每页上限
        r = put(elements=[{"type": "textbox", "text": str(i)} for i in range(9)])
        self.assertEqual(r.status_code, 400)
        self.assertIn("最多插入 8", r.get_json()["error"])
        # 文本 XSS 清洗 + 越界坐标收敛 + 非法动画归一为无 + 字号范围
        r = put(elements=[{
            "id": "bad id!", "type": "textbox", "x": 96, "y": 98, "w": 40, "h": 30,
            "text": "安全文本", "align": "justify",
            "html": ('<span style="font-size: 120px; position: fixed;">安全文本</span>'
                     '<script>alert(1)</script>')}],
            animation="bounce", title_html="<span>x</span>")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        row = db.q1("SELECT data_json FROM present_decks WHERE user_id=? AND kind='experiment' "
                    "AND target_id=?", (UID, EID))
        clean = json.loads(row["data_json"])["slides"][sid]
        self.assertNotIn("animation", clean)
        el = clean["elements"][0]
        self.assertRegex(el["id"], r"^el_[0-9a-f]{10}$")
        self.assertEqual(el["text"], "安全文本")
        self.assertNotIn("align", el)
        self.assertNotIn("position", el.get("html", ""))
        self.assertNotIn("<script", el.get("html", ""))
        self.assertNotIn("120px", el.get("html", ""))
        self.assertLessEqual(el["x"] + el["w"], 100.01)
        self.assertLessEqual(el["y"] + el["h"], 100.01)
        # 字号边界：8 / 96 保留，7.5 / 97 丢弃
        for size, expected in (("8px", True), ("96px", True), ("7.5px", False), ("97px", False)):
            clean2, err = present_edit.validate_slide_override(
                self._base_slide(), {
                    "title": "x",
                    "title_html": '<span style="font-size: %s;">标题</span>' % size,
                    "blocks": _editable_blocks(self._base_slide())})
            self.assertEqual(err, "")
            self.assertEqual("font-size: %s" % size in clean2.get("title_html", ""),
                             expected, size)

    def test_share_uses_owner_edits_and_redacts(self):
        sid, payload = self._cover_payload(title="内网 10.0.0.7 组会封面")
        r = self.client.put("/api/experiments/%s/present" % EID,
                            json={"slides": {sid: payload}})
        self.assertEqual(r.status_code, 200)
        r = self.client.post("/api/experiments/%s/shares" % EID,
                             json={"ttl_hours": 2})
        token = r.get_json()["share"]["token"]
        anon = app_module.app.test_client()
        html = anon.get("/observe/%s/present" % token).get_data(as_text=True)
        self.assertIn("内网 10.0.0.7 组会封面", html)
        self.assertNotIn('id="p-ai"', html)
        # 脱敏分享：覆盖层文本同样被脱敏
        r = self.client.post("/api/experiments/%s/shares" % EID,
                             json={"ttl_hours": 2, "redact": True})
        rtoken = r.get_json()["share"]["token"]
        rhtml = anon.get("/observe/%s/present" % rtoken).get_data(as_text=True)
        self.assertNotIn("10.0.0.7", rhtml)
        self.assertIn("[IP]", rhtml)


    def test_export_dropdown_single_button_formats(self):
        html = self.client.get("/exp/%s/present" % EID).get_data(as_text=True)
        self.assertEqual(html.count('id="p-export-btn"'), 1)
        self.assertIn('id="p-export-menu"', html)
        self.assertIn('role="menu"', html)
        self.assertIn('aria-label="导出格式"', html)
        self.assertIn('href="/exp/%s/present/offline.html" download' % EID, html)
        self.assertIn('id="p-export-html"', html)
        self.assertIn('id="p-export-print"', html)
        self.assertIn("PDF / 打印", html)
        # 旧版两个并列导出按钮 / 独立打印按钮已收进下拉菜单
        self.assertNotIn('id="p-print"', html)
        if present.pptx_available():
            self.assertIn('id="p-export-pptx"', html)
            self.assertIn('href="/exp/%s/present.pptx"' % EID, html)
        else:
            self.assertIn("PPTX 不可用（未安装 python-pptx）", html)
        # 项目页也用同一导出下拉，链接指向项目接口
        phtml = self.client.get("/project/%s/present" % PID).get_data(as_text=True)
        self.assertEqual(phtml.count('id="p-export-btn"'), 1)
        self.assertIn('href="/project/%s/present/offline.html" download' % PID, phtml)
        self.assertIn('id="p-export-menu"', phtml)
        # 分享页链接保留 token 与访问密码参数
        r = self.client.post("/api/experiments/%s/shares" % EID,
                             json={"ttl_hours": 2, "password": "pw123"})
        token = r.get_json()["share"]["token"]
        anon = app_module.app.test_client()
        shtml = anon.get("/observe/%s/present?p=pw123" % token).get_data(as_text=True)
        self.assertIn('id="p-export-btn"', shtml)
        self.assertIn('href="/observe/%s/present/offline.html?p=pw123" download' % token, shtml)
        if present.pptx_available():
            self.assertIn('href="/observe/%s/present.pptx?p=pw123"' % token, shtml)
        self.assertIn("PDF / 打印", shtml)
        # 离线 HTML 是最终播放文件，不包含导出菜单与编辑控件
        off = self.client.get("/exp/%s/present/offline.html" % EID).get_data(as_text=True)
        self.assertNotIn('id="p-export-btn"', off)
        self.assertNotIn('id="p-export-menu"', off)
        self.assertNotIn('id="p-export-print"', off)

    def test_reset_single_page_keeps_other_overrides(self):
        """仅重置本页：只移除该页覆盖，其余页保留，并返回可编辑的基准页载荷。"""
        sid0, payload0 = self._cover_payload(title="整份重置测试封面")
        other = self._base_slide("experiment", 1)
        other_blocks = _editable_blocks(other)
        self.assertGreaterEqual(len(other_blocks), 2)
        for b in other_blocks:
            if b["type"] == "bullets":
                b["items"] = ["第二页自定义要点"]
            elif b["type"] == "text":
                b["text"] = "第二页自定义正文"
        other_sid = other["id"]
        r = self.client.put("/api/experiments/%s/present" % EID, json={"slides": {
            sid0: payload0,
            other_sid: {"title": "第二页标题", "blocks": other_blocks}}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))

        # 仅重置封面：响应包含该页可编辑的基准内容
        r = self.client.delete("/api/experiments/%s/present" % EID,
                               json={"slide_id": sid0})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        data = r.get_json()
        self.assertEqual(data.get("slide_id"), sid0)
        slide_payload = data.get("slide") or {}
        self.assertIn('contenteditable="true"', slide_payload.get("content_html", ""))
        self.assertNotIn("整份重置测试封面", slide_payload.get("content_html", ""))
        self.assertIn("extras_html", slide_payload)
        self.assertIn("animation", slide_payload)
        # 数据库里只剩另一页覆盖
        row = db.q1("SELECT data_json FROM present_decks WHERE user_id=? AND kind='experiment' "
                    "AND target_id=?", (UID, EID))
        saved = json.loads(row["data_json"])["slides"]
        self.assertNotIn(sid0, saved)
        self.assertIn(other_sid, saved)
        html = self.client.get("/exp/%s/present" % EID).get_data(as_text=True)
        self.assertNotIn("整份重置测试封面", html)
        self.assertIn("第二页自定义要点", html)
        # 未知页 / 空 slide_id 被拒绝；viewer 不能单页重置
        r = self.client.delete("/api/experiments/%s/present" % EID,
                               json={"slide_id": "no-such-slide"})
        self.assertEqual(r.status_code, 404)
        r = self.client.delete("/api/experiments/%s/present" % EID,
                               json={"slide_id": "  "})
        self.assertEqual(r.status_code, 400)
        self._login(VIEWER)
        r = self.client.delete("/api/experiments/%s/present" % EID,
                               json={"slide_id": sid0})
        self.assertEqual(r.status_code, 403)
        self._login(UID)
        # 最后整份重置清空剩余覆盖
        r = self.client.delete("/api/experiments/%s/present" % EID)
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(db.q1("SELECT 1 FROM present_decks WHERE user_id=? AND kind='experiment' "
                                "AND target_id=?", (UID, EID)))

    def test_generated_template_cleans_title_status_and_metric_labels(self):
        self.assertEqual(present._clean_title("演示 · 基线：逻辑回归（已完成）"),
                         "基线：逻辑回归")
        self.assertEqual(present._clean_title("演示 · 第19版效率与交付"), "第19版效率与交付")
        self.assertEqual(present._clean_title("J4 演示实验"), "J4 演示实验")
        self.assertEqual(present._status_label("done"), "已完成")
        self.assertEqual(present._status_label("running"), "运行中")
        self.assertEqual(present._status_label("failed"), "失败")
        self.assertEqual(present._metric_label("val/acc"), "验证集准确率（val/acc）")
        self.assertEqual(present._metric_label("val_acc"), "验证集准确率（val_acc）")
        self.assertEqual(present._metric_label("valacc"), "验证集准确率（val_acc）")
        self.assertEqual(present._metric_label("custom_metric"), "custom_metric")

        base = self._base_slide("experiment", 0)
        self.assertNotIn("演示 · ", base["title"])
        self.assertNotIn("已完成）", base["title"])
        bullets = next((b.get("items") or [] for b in base["blocks"]
                        if b.get("type") == "bullets"), [])
        self.assertIn("状态：已完成", bullets)
        self.assertFalse(any(x.startswith("判定：done") for x in bullets))
        self.assertTrue(any(x.startswith("判定：支持") for x in bullets))
        metrics = next((b.get("items") or [] for b in base["blocks"]
                        if b.get("type") == "metrics"), [])
        self.assertTrue(metrics)
        self.assertTrue(any("验证集准确率（val/acc）" in m.get("label", "") for m in metrics))
        # 主结果表的指标也使用中文全称
        results = next(s for s in [self._base_slide("experiment", i) for i in range(8)]
                       if s["id"] == "results")
        table = next(b for b in results["blocks"] if b["type"] == "table")
        self.assertTrue(any("验证集准确率（val/acc）" in row[0] for row in table["rows"]))

    def test_ux_optimizations_static_contract(self):
        html = self.client.get("/exp/%s/present" % EID).get_data(as_text=True)
        # 1. 顶部格式栏不再有常驻长提示，显隐按编辑区容器查询；单行不换行
        self.assertNotIn("选中文字后设置格式 · 拖动元素可移动/缩放", html)
        self.assertIn("@container pdeck", html)
        self.assertIn("container-type:inline-size", html)
        self.assertIn("id=\"p-fmt-tip\"", html)
        # 2. 翻页控件成对出现
        self.assertIn('id="p-next"', html)
        self.assertIn("下一页 ›", html)
        # 3. 重置在演示级「更多」菜单，自定义确认框说明页数，支持仅重置本页
        self.assertIn("重置整份演示模板", html)
        self.assertIn("仅重置本页", html)
        self.assertIn('id="p-reset-modal"', html)
        self.assertIn("重置整份演示模板…", html)
        self.assertNotIn("恢复模版", html)
        # 4. 入口收敛：格式栏不再有动画窗格按钮；命名统一
        self.assertNotIn('id="p-anim-toggle"', html)
        self.assertNotIn("AI 助手", html)
        self.assertNotIn("模版", html)
        self.assertIn("固定模板", html)
        # 5. 未选中文字时格式控件禁用；选中后启用（脚本控制）
        self.assertRegex(html, r'id="p-fmt-bold"[^>]*disabled')
        self.assertRegex(html, r'id="p-fmt-font"[^>]*disabled')
        self.assertIn("先选中文字后可设置格式", html)
        # 6/15. AI 空态与数据范围说明
        self.assertIn("点击建议会填入输入框，可修改后再发送", html)
        self.assertIn("不会发送其他页面、图片、图表、页脚或账号信息", html)
        self.assertNotIn("AI 仅基于当前页已有内容改写；应用前可预览，应用后可撤销。修改只保存到你的演示。", html)
        # 10. 保存状态安静展示；退出为次级；备注/帮助/全屏收进「更多」
        self.assertIn('class="p-save-wrap" role="status" aria-live="polite"', html)
        self.assertRegex(html, r'id="p-exit"[^>]*>(?:退出)</button>')
        self.assertNotIn('id="p-exit" class="primary"', html)
        self.assertIn('id="p-more-menu"', html)
        # 11. 撤销 / 重做与快捷键帮助
        self.assertIn('id="p-undo"', html)
        self.assertIn('id="p-redo"', html)
        self.assertIn("Ctrl/⌘+Shift+Z", html)
        self.assertIn("pushHistory", html)
        # 13. 页面目录与长演示紧凑指示器
        self.assertIn('id="p-toc-btn"', html)
        self.assertIn('id="p-toc-menu"', html)
        self.assertIn("slides.length > 10", html)
        # 14. 可访问性：动态状态播报、tab 键盘导航、统一 focus-visible
        self.assertIn('id="p-counter" class="p-counter" role="status" aria-live="polite"', html)
        self.assertIn(":focus-visible", html)
        self.assertIn("ArrowRight", html)
        # 16. 建议胶囊点击只填入输入框，不直接发送
        self.assertIn("aiInput.value = prompt;", html)
        chip_js = present.PRESENT_JS[present.PRESENT_JS.index("var chip ="):]
        chip_js = chip_js[:chip_js.index("});")]
        self.assertNotIn("aiSubmit()", chip_js)
        # 17. 底栏菜单不被裁切；深蓝学术风、封面/主结果双栏与页脚页码
        self.assertIn("flex-wrap:nowrap!important;overflow:visible", html)
        self.assertIn("#101D2B", html)
        self.assertIn('class="s-foot-page">01</span>', html)
        self.assertIn('grid-template-areas:"title metrics"', html)
        self.assertIn('grid-template-areas:"title title" "table figure"', html)


    def test_free_layout_metrics_and_kicker_persist(self):
        base = self._base_slide("experiment", 0)
        sid = base["id"]
        blocks = _editable_blocks(base)
        metrics = []
        for b in base["blocks"]:
            if b["type"] == "metrics":
                metrics.append([dict(it) for it in (b.get("items") or [])])
        self.assertTrue(metrics)
        metrics[0][0]["label"] = "验证准确率（自定义）"
        metrics[0][0]["value"] = "0.9999"
        payload = {
            "title": base["title"] + " · 新",
            "blocks": blocks,
            "kicker": "新章节标签",
            "metrics": metrics,
            "layout": {
                "title": {"dx": 5, "dy": -3},
                "block:0": {"dx": 1.5, "dy": 2},
                "block:1": {"dx": -20, "dy": 200},
                "block:2": {"dx": 0.5, "dy": 0},
                "eyebrow": {"dx": 1, "dy": 0},
                "foot": {"dx": 0, "dy": 1},
                "unknown-key": {"dx": 99, "dy": 99},
            },
        }
        r = self.client.put("/api/experiments/%s/present" % EID,
                            json={"slides": {sid: payload}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        row = db.q1("SELECT data_json FROM present_decks WHERE user_id=? AND kind='experiment' "
                    "AND target_id=?", (UID, EID))
        clean = json.loads(row["data_json"])["slides"][sid]
        self.assertEqual(clean["kicker"], "新章节标签")
        self.assertEqual(clean["metrics"][0][0]["label"], "验证准确率（自定义）")
        self.assertEqual(clean["metrics"][0][0]["value"], "0.9999")
        self.assertEqual(clean["layout"]["title"], {"dx": 5.0, "dy": -3.0})
        self.assertEqual(clean["layout"]["block:1"], {"dx": -20.0, "dy": 100.0})
        self.assertNotIn("unknown-key", clean["layout"])
        html = self.client.get("/exp/%s/present" % EID).get_data(as_text=True)
        self.assertIn('data-layout-key="title"', html)
        self.assertIn('data-layout-key="block:2"', html)
        self.assertIn('data-edit-metrics="1"', html)
        self.assertIn("--pdx:5;--pdy:-3", html)
        self.assertIn("--pdx:1.5;--pdy:2", html)
        self.assertIn("新章节标签", html)
        self.assertIn("0.9999", html)
        off = self.client.get("/exp/%s/present/offline.html" % EID).get_data(as_text=True)
        self.assertIn("--pdx:5;--pdy:-3", off)
        self.assertIn("0.9999", off)
        self.assertNotIn('data-edit-metrics="1"', off)

        # 非法布局 / 指标卡结构被拒绝
        bad = dict(payload, layout={"title": {"dx": "abc", "dy": 0}})
        r = self.client.put("/api/experiments/%s/present" % EID,
                            json={"slides": {sid: bad}})
        self.assertEqual(r.status_code, 400)
        r = self.client.put("/api/experiments/%s/present" % EID,
                            json={"slides": {sid: dict(payload, layout=[])}})
        self.assertEqual(r.status_code, 400)
        r = self.client.put("/api/experiments/%s/present" % EID,
                            json={"slides": {sid: dict(payload, metrics=[[]])}})
        self.assertEqual(r.status_code, 400)
        # 旧覆盖层（没有 metrics / kicker / layout）仍可读取并保留基准指标卡
        legacy = {"title": "旧覆盖层标题", "blocks": _editable_blocks(base)}
        r = self.client.put("/api/experiments/%s/present" % EID,
                            json={"slides": {sid: legacy}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        page = self.client.get("/exp/%s/present" % EID).get_data(as_text=True)
        self.assertIn("旧覆盖层标题", page)
        self.assertIn("验证集准确率（val/acc）", page)
        self.assertIn("组会汇报 · 实验", page)

    def test_table_headers_and_footer_are_editable(self):
        results = self._base_slide("experiment", 3)
        blocks = _editable_blocks(results)
        table_b = next(b for b in blocks if b["type"] == "table")
        table_b["rows"] = [[str(c) for c in row] for row in table_b["rows"]]
        old_header = table_b["headers"][0]
        table_b["headers"][0] = "自定义表头"
        payload = {"title": results["title"], "blocks": blocks,
                   "foot": "自定义页脚文字"}
        r = self.client.put("/api/experiments/%s/present" % EID,
                            json={"slides": {results["id"]: payload}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        html = self.client.get("/exp/%s/present" % EID).get_data(as_text=True)
        self.assertIn("自定义表头", html)
        self.assertIn("自定义页脚文字", html)
        self.assertIn('data-foot-override="1"', html)
        self.assertIn('data-edit-block="table"', html)
        self.assertRegex(html, r'<th[^>]*contenteditable="true"')
        off = self.client.get("/exp/%s/present/offline.html" % EID).get_data(as_text=True)
        self.assertIn("自定义表头", off)
        self.assertIn("自定义页脚文字", off)
        self.assertNotIn('data-edit-block=', off)
        self.assertNotRegex(off, r'<th[^>]*contenteditable="true"')
        self.assertNotRegex(off, r'class="s-foot-main"[^>]*contenteditable')
        # 改表头列数仍被拒绝
        bad_blocks = copy.deepcopy(blocks)
        tb = next(b for b in bad_blocks if b["type"] == "table")
        tb["headers"] = tb["headers"][:-1]
        r = self.client.put("/api/experiments/%s/present" % EID,
                            json={"slides": {results["id"]: {
                                "title": results["title"], "blocks": bad_blocks}}})
        self.assertEqual(r.status_code, 400)
        self.assertIn("列数", r.get_json()["error"])
        self.assertNotEqual(old_header, "自定义表头")

    def test_ai_proposal_preserves_layout_metrics_and_kicker(self):
        slide = self._base_slide("experiment", 0)
        blocks = _editable_blocks(slide)
        metrics = []
        for b in slide["blocks"]:
            if b["type"] == "metrics":
                metrics.append([dict(it) for it in (b.get("items") or [])])
        metrics[0][0]["value"] = "0.9999"
        current = {
            "title": slide["title"], "blocks": blocks, "kicker": "AI 前标签",
            "metrics": metrics,
            "layout": {"title": {"dx": 5, "dy": -3},
                       "block:0": {"dx": 1.5, "dy": 2}},
        }
        proposed = copy.deepcopy(blocks)
        for b in proposed:
            if b["type"] == "text":
                b["text"] = "AI 改写后的正文"
        calls = {}

        def fake_chat_json(messages, system=None, **kw):
            calls["messages"] = messages
            return {"reply": "已润色。", "updated": True,
                    "slide": {"title": "AI 新标题", "blocks": proposed}}

        with patch.object(llm_mod, "is_configured", return_value=True), \
                patch.object(llm_mod, "chat_json", side_effect=fake_chat_json):
            r = self.client.post("/api/experiments/%s/present/ai" % EID, json={
                "slide_id": slide["id"], "slide": current,
                "instruction": "润色一下", "history": []})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        prop = r.get_json()["proposal"]
        self.assertIn("AI 改写后的正文", prop["content_html"])
        self.assertIn("--pdx:5;--pdy:-3", prop["content_html"])
        self.assertIn("--pdx:1.5;--pdy:2", prop["content_html"])
        self.assertIn("0.9999", prop["content_html"])
        self.assertIn("0.9999", prop["preview_html"])


if __name__ == "__main__":
    unittest.main()
