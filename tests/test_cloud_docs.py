"""云文档导出：凭据脱敏 / 四平台请求构造 / 失败提示（全部离线，不碰真实平台）。"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import config  # noqa: E402
from core import db  # noqa: E402
from core.integration import cloud_docs  # noqa: E402

UID = 9401


class _Resp:
    def __init__(self, data=None, status=200, text=None):
        self._data = data if data is not None else {}
        self.status_code = status
        self.text = text if text is not None else json.dumps(self._data)

    def json(self):
        return self._data


class _Routes:
    """按 URL 返回预置响应，并记录请求，方便断言参数。"""

    def __init__(self, handlers):
        self.handlers = handlers
        self.calls = []

    def __call__(self, method, url, timeout=None, **kw):
        self.calls.append({"method": method, "url": url, "timeout": timeout, **kw})
        for suffix, handler in self.handlers:
            if url.endswith(suffix) or suffix in url:
                return handler(method, url, kw) if callable(handler) else handler
        raise AssertionError("未预期的请求：" + url)


def _save(provider, values):
    db.ex("DELETE FROM users WHERE id=?", (UID,))
    db.ex("INSERT INTO users(id,username,password_hash,role,created_at) VALUES(?,?,?,?,?)",
          (UID, "clouddoc_u", "x", "member", db.now()))
    payload = {provider: dict(values, enabled=True)}
    cloud_docs.save_config(UID, payload)


class TestCloudDocsConfig(unittest.TestCase):
    def setUp(self):
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role,created_at) VALUES(?,?,?,?,?)",
              (UID, "clouddoc_u", "x", "member", db.now()))
        path = config.user_config_path(UID)
        if os.path.exists(path):
            os.remove(path)

    def tearDown(self):
        db.ex("DELETE FROM users WHERE id=?", (UID,))

    def test_secret_is_encrypted_and_masked(self):
        cloud_docs.save_config(UID, {"feishu": {
            "enabled": True, "app_id": "cli_abc", "app_secret": "very-secret",
            "folder_token": "fld-test"}})
        raw = config._read_json(config.user_config_path(UID))
        stored = raw["cloud_docs"]["feishu"]["app_secret"]
        self.assertTrue(stored.startswith("enc:v1:"))
        self.assertNotIn("very-secret", json.dumps(raw))
        status = cloud_docs.status(UID)
        feishu = [x for x in status if x["id"] == "feishu"][0]
        self.assertTrue(feishu["enabled"])
        self.assertTrue(feishu["configured"])
        secret = [f for f in feishu["fields"] if f["key"] == "app_secret"][0]
        self.assertNotIn("very-secret", secret["value"])

    def test_masked_secret_keeps_old_value(self):
        cloud_docs.save_config(UID, {"feishu": {
            "enabled": True, "app_id": "cli_abc", "app_secret": "secret-one",
            "folder_token": "fld-test"}})
        masked = [f for f in cloud_docs.status(UID)[0]["fields"]
                  if f["key"] == "app_secret"][0]["value"]
        cloud_docs.save_config(UID, {"feishu": {
            "enabled": True, "app_id": "cli_abc", "app_secret": masked}})
        self.assertEqual(cloud_docs._cfg(UID)["feishu"]["app_secret"], "secret-one")

    def test_save_full_ui_payload_with_numeric_field(self):
        """设置页保存会一次性提交四个平台（含企业微信的数字 doc_type），不能崩。"""
        payload = {
            "feishu": {"enabled": False, "app_id": "", "app_secret": "", "folder_token": ""},
            "tencent": {"enabled": False, "client_id": "", "access_token": "",
                        "open_id": "", "folder_id": ""},
            "wecom": {"enabled": True, "corp_id": "ww1", "corp_secret": "s", "doc_type": 3},
            "dingtalk": {"enabled": False, "app_key": "", "app_secret": "",
                         "workspace_id": "", "operator_id": ""},
        }
        status = cloud_docs.save_config(UID, payload)
        wecom = [x for x in status if x["id"] == "wecom"][0]
        self.assertTrue(wecom["enabled"])
        self.assertTrue(wecom["configured"])
        self.assertEqual(cloud_docs._cfg(UID)["wecom"]["doc_type"], 3)
        with self.assertRaises(cloud_docs.CloudDocError):
            cloud_docs.save_config(UID, {"wecom": {"enabled": False, "doc_type": "abc"}})

    def test_feishu_scope_error_is_actionable(self):
        body = {"code": 99991672,
                "msg": "Access denied. One of the following scopes is required: [drive:drive]"}
        resp = _Resp(body, status=400)
        with self.assertRaises(cloud_docs.CloudDocError) as ctx:
            cloud_docs._json_response(resp, "feishu", "上传文件")
        message = str(ctx.exception)
        self.assertIn("drive:drive", message)
        self.assertIn("发布", message)
        self.assertIn("权限管理", message)
        # HTTP 200 但业务码是权限错误时也要转成同一份指引
        with self.assertRaises(cloud_docs.CloudDocError) as ctx2:
            cloud_docs._feishu_guard(body, "上传文件")
        self.assertIn("drive:drive", str(ctx2.exception))

    def test_feishu_requires_folder_and_accepts_url(self):
        with self.assertRaises(cloud_docs.CloudDocError):
            cloud_docs.save_config(UID, {"feishu": {
                "enabled": True, "app_id": "cli_abc", "app_secret": "s"}})
        cloud_docs.save_config(UID, {"feishu": {
            "enabled": True, "app_id": "cli_abc", "app_secret": "s",
            "folder_token": "https://acme.feishu.cn/drive/folder/fldcnABC123?from=share"}})
        self.assertEqual(cloud_docs._cfg(UID)["feishu"]["folder_token"], "fldcnABC123")

    def test_enable_incomplete_rejected(self):
        with self.assertRaises(cloud_docs.CloudDocError):
            cloud_docs.save_config(UID, {"wecom": {"enabled": True, "corp_id": "ww"}})

    def test_publish_disabled_rejected(self):
        db.ex("DELETE FROM experiments WHERE user_id=?", (UID,))
        eid = db.create_experiment("导出测试", "验证未启用的平台会被拒绝", uid=UID)
        with self.assertRaises(cloud_docs.CloudDocError) as ctx:
            cloud_docs.publish(eid, "feishu", uid=UID)
        self.assertIn("未启用", str(ctx.exception))
        db.ex("DELETE FROM experiments WHERE user_id=?", (UID,))


def _publish(provider, handlers, cfg):
    _save(provider, cfg)
    exp = {"id": 9, "title": "对比实验 A", "user_id": UID}
    routes = _Routes(handlers)
    with mock.patch.object(cloud_docs.requests, "request", routes), \
            mock.patch.object(cloud_docs.db, "get_experiment", return_value=exp), \
            mock.patch.object(cloud_docs.report, "build", return_value={"id": 9}), \
            mock.patch.object(cloud_docs.report, "markdown", return_value="# 报告\n\n正文"), \
            mock.patch.object(cloud_docs.db, "add_audit") as audit:
        result = cloud_docs.publish(9, provider, uid=UID)
    return result, routes, audit


class TestCloudDocsPublish(unittest.TestCase):
    def setUp(self):
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role,created_at) VALUES(?,?,?,?,?)",
              (UID, "clouddoc_u", "x", "member", db.now()))
        path = config.user_config_path(UID)
        if os.path.exists(path):
            os.remove(path)

    def tearDown(self):
        db.ex("DELETE FROM users WHERE id=?", (UID,))

    def test_feishu_import_flow(self):
        def upload(method, url, kw):
            self.assertEqual(kw["data"]["parent_type"], "ccm_import_open")
            self.assertTrue(kw["data"]["file_name"].endswith(".md"))
            # 导入场景必须带 extra，否则飞书会返回 1061004
            extra = json.loads(kw["data"]["extra"])
            self.assertEqual(extra, {"obj_type": "docx", "file_extension": "md"})
            return _Resp({"code": 0, "data": {"file_token": "file-1"}})

        def create(method, url, kw):
            self.assertEqual(kw["json"]["file_extension"], "md")
            self.assertEqual(kw["json"]["type"], "docx")
            self.assertEqual(kw["json"]["point"]["mount_key"], "fld-1")
            return _Resp({"code": 0, "data": {"ticket": "t-1"}})

        polls = {"n": 0}

        def poll(method, url, kw):
            polls["n"] += 1
            if polls["n"] == 1:          # 真实接口会先返回 2=处理中
                return _Resp({"code": 0, "data": {"result": {"job_status": 2}}})
            return _Resp({"code": 0, "data": {"result": {
                "job_status": 0, "token": "docx1",
                "url": "https://feishu.cn/docx/docx1"}}})

        with mock.patch.object(cloud_docs, "_POLL_INTERVAL", 0):
            result, routes, audit = _publish("feishu", [
                ("/auth/v3/tenant_access_token/internal", _Resp({"code": 0, "tenant_access_token": "t"})),
                ("/drive/explorer/v2/folder/fld-1/meta", _Resp({"code": 0, "data": {"token": "fld-1"}})),
                ("/medias/upload_all", upload),
                ("/import_tasks/t-1", poll),
                ("/import_tasks", create),
            ], {"app_id": "cli_x", "app_secret": "s", "folder_token": "fld-1"})
        self.assertEqual(result["url"], "https://feishu.cn/docx/docx1")
        self.assertEqual(result["title"], "对比实验 A")
        audit.assert_called_once()

    def test_tencent_create_then_insert(self):
        def create(method, url, kw):
            self.assertEqual(kw["data"]["type"], "doc")
            self.assertLessEqual(len(kw["data"]["title"]), 36)
            return _Resp({"ret": 0, "data": {"ID": "file-9", "url": "https://docs.qq.com/doc/file-9"}})

        def update(method, url, kw):
            self.assertIn(":batchUpdate", url)
            self.assertEqual(kw["json"]["requests"][0]["insertText"]["text"], "报告\n\n正文")
            return _Resp({})

        result, _, _ = _publish("tencent", [
            ("/openapi/drive/v2/files", create),
            (":batchUpdate", update),
        ], {"client_id": "c", "access_token": "t", "open_id": "o"})
        self.assertEqual(result["url"], "https://docs.qq.com/doc/file-9")

    def test_wecom_create_then_batch_update(self):
        def create(method, url, kw):
            self.assertEqual(kw["json"]["doc_type"], 3)
            return _Resp({"errcode": 0, "docid": "doc-1", "url": "https://doc.weixin.qq.com/doc/doc-1"})

        def update(method, url, kw):
            self.assertEqual(kw["json"]["requests"][0]["insert_text"]["location"]["index"], 1)
            return _Resp({"errcode": 0})

        result, _, _ = _publish("wecom", [
            ("/cgi-bin/gettoken", _Resp({"errcode": 0, "access_token": "at"})),
            ("/cgi-bin/wedoc/create_doc", create),
            ("/cgi-bin/wedoc/document/batch_update", update),
        ], {"corp_id": "ww", "corp_secret": "s"})
        self.assertEqual(result["url"], "https://doc.weixin.qq.com/doc/doc-1")

    def test_dingtalk_create_then_overwrite(self):
        def create(method, url, kw):
            self.assertEqual(kw["json"]["name"], "对比实验 A")
            self.assertEqual(kw["json"]["operatorId"], "u1")
            return _Resp({"docKey": "dk-1", "url": "https://docs.dingtalk.com/i/nodes/dk-1"})

        def update(method, url, kw):
            self.assertIn("/overwriteContent", url)
            self.assertEqual(kw["json"]["content"], "# 报告\n\n正文")
            return _Resp({"success": True})

        result, _, _ = _publish("dingtalk", [
            ("/v1.0/oauth2/accessToken", _Resp({"accessToken": "at"})),
            ("/v1.0/doc/suites/documents/dk-1/overwriteContent", update),
            ("/v1.0/doc/workspaces/ws-1/docs", create),
        ], {"app_key": "k", "app_secret": "s", "workspace_id": "ws-1", "operator_id": "u1"})
        self.assertEqual(result["url"], "https://docs.dingtalk.com/i/nodes/dk-1")


if __name__ == "__main__":
    unittest.main()


class TestCloudDocsRoute(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role,created_at) VALUES(?,?,?,?,?)",
              (UID, "cloud_route_u", "x", "member", db.now()))
        cls.eid = db.create_experiment("导出路由测试", "验证云文档导出接口", uid=UID)
        with cls.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        cls.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM experiments WHERE user_id=?", (UID,))
        db.ex("DELETE FROM users WHERE id=?", (UID,))

    def test_save_route_accepts_full_ui_payload(self):
        """回归：设置页一次提交四个平台，企业微信 doc_type 为数字时返回 200。"""
        payload = {
            "feishu": {"enabled": False, "app_id": "", "app_secret": "", "folder_token": ""},
            "tencent": {"enabled": False, "client_id": "", "access_token": "",
                        "open_id": "", "folder_id": ""},
            "wecom": {"enabled": True, "corp_id": "ww1", "corp_secret": "s", "doc_type": 3},
            "dingtalk": {"enabled": False, "app_key": "", "app_secret": "",
                         "workspace_id": "", "operator_id": ""},
        }
        r = self.client.post("/api/cloud-docs", json=payload)
        self.assertEqual(r.status_code, 200, r.data[:300])
        wecom = [x for x in r.get_json()["providers"] if x["id"] == "wecom"][0]
        self.assertTrue(wecom["configured"])
        # 还原，避免影响同一数据目录下的其他用例
        self.client.post("/api/cloud-docs", json={"wecom": {"enabled": False}})

    def test_export_route_returns_link(self):
        from web import reports as reports_mod
        result = {"provider": "feishu", "label": "飞书云文档",
                  "title": "导出路由测试", "url": "https://feishu.cn/docx/x"}
        with mock.patch.object(reports_mod.cloud_docs, "publish",
                               return_value=result) as publish:
            r = self.client.post("/api/experiments/%d/export/cloud" % self.eid,
                                 json={"provider": "feishu"})
        self.assertEqual(r.status_code, 200, r.data[:300])
        self.assertEqual(r.get_json()["url"], result["url"])
        publish.assert_called_once()

    def test_export_route_maps_error_to_400(self):
        from web import reports as reports_mod
        with mock.patch.object(reports_mod.cloud_docs, "publish",
                               side_effect=cloud_docs.CloudDocError("飞书云文档未启用")):
            r = self.client.post("/api/experiments/%d/export/cloud" % self.eid,
                                 json={"provider": "feishu"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("未启用", r.get_json()["error"])
