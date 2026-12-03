"""API 集成测试：鉴权、越权隔离、实验链路与导出端点。"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import auth, db  # noqa: E402


class TestApi(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        # 建立两个用户：u1 拥有实验，u2 尝试越权
        cls.u1, cls.u2 = 9101, 9102
        for uid, name in ((cls.u1, "apitest_u1"), (cls.u2, "apitest_u2")):
            db.ex("DELETE FROM users WHERE id=?", (uid,))
            db.ex("INSERT INTO users(id,username,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                  (uid, name, "x", "member", db.now()))
        # 重试接口需要主机归属校验，给 u1 建一台测试主机
        db.ex("DELETE FROM hosts WHERE user_id=?", (cls.u1,))
        cls.host_id = db.add_host(
            {"name": "测试机", "host": "127.0.0.1", "username": "root"},
            uid=cls.u1)

    @classmethod
    def tearDownClass(cls):
        for uid in (cls.u1, cls.u2):
            db.ex("DELETE FROM experiments WHERE user_id=?", (uid,))
            db.ex("DELETE FROM hosts WHERE user_id=?", (uid,))
            db.ex("DELETE FROM users WHERE id=?", (uid,))

    def _login(self, uid):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = uid
            sess["_csrf"] = "test-csrf"
        # T22：浏览器由页面 meta 注入 CSRF token，测试统一带上，避免写请求 403
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def _logout(self):
        with self.client.session_transaction() as sess:
            sess.clear()
        self.client.environ_base.pop("HTTP_X_CSRF_TOKEN", None)

    def test_unauthenticated_api_blocked(self):
        self._logout()
        r = self.client.get("/api/experiments")
        self.assertEqual(r.status_code, 401)

    def test_templates_and_usage(self):
        self._login(self.u1)
        self.assertEqual(self.client.get("/api/templates").status_code, 200)
        self.assertEqual(self.client.get("/api/usage").status_code, 200)

    def test_create_with_template_and_batch(self):
        self._login(self.u1)
        r = self.client.post("/api/experiments", json={
            "title": "API测试", "innovation": "验证模板字段正确写入数据库",
            "template_id": "grid"})
        self.assertEqual(r.status_code, 200, r.data[:200])
        eid = r.get_json()["id"]
        exp = db.get_experiment(eid, uid=self.u1)
        self.assertEqual(exp["template_id"], "grid")

        r = self.client.post("/api/experiments/batch", json={
            "template_id": "grid", "innovation": "验证参数矩阵批量创建",
            "params": {"lr": [0.1, 0.01]}, "title_prefix": "API批量"})
        self.assertEqual(r.status_code, 200, r.data[:200])
        self.assertEqual(len(r.get_json()["ids"]), 2)

        for x in [eid] + r.get_json()["ids"]:
            db.ex("DELETE FROM experiments WHERE id=?", (x,))

    def test_cross_user_isolation(self):
        self._login(self.u1)
        r = self.client.post("/api/experiments", json={
            "title": "私有实验", "innovation": "这是只有用户一可见的创新点描述"})
        eid = r.get_json()["id"]
        self._login(self.u2)
        self.assertEqual(self.client.get(f"/api/experiments/{eid}").status_code, 404)
        self.assertEqual(self.client.get(f"/api/experiments/{eid}/report.md").status_code, 404)
        self._login(self.u1)
        db.ex("DELETE FROM experiments WHERE id=?", (eid,))

    def test_project_roles_enforced(self):
        self._login(self.u1)
        pid = self.client.post("/api/projects", json={
            "name": "API角色项目", "description": "验证细粒度角色"}).get_json()["id"]
        self.assertEqual(self.client.post(f"/api/projects/{pid}/members", json={
            "username": "apitest_u2", "role": "editor"}).status_code, 200)
        eid = self.client.post("/api/experiments", json={
            "title": "项目协作实验", "innovation": "验证 editor 能改不能删",
            "project_id": pid}).get_json()["id"]
        self.assertEqual(self.client.get("/projects").status_code, 200)
        self.assertEqual(self.client.get(f"/project/{pid}").status_code, 200)

        self._login(self.u2)
        self.assertEqual(self.client.get(f"/project/{pid}").status_code, 200)
        self.assertEqual(self.client.get(f"/api/experiments/{eid}").status_code, 200)
        self.assertEqual(self.client.post(f"/api/experiments/{eid}/tags",
                                          json={"tags": "协作"}).status_code, 200)
        self.assertEqual(self.client.delete(f"/api/experiments/{eid}").status_code, 403)

        self._login(self.u1)
        self.assertEqual(self.client.post(f"/api/projects/{pid}/members", json={
            "username": "apitest_u2", "role": "viewer"}).status_code, 200)
        self._login(self.u2)
        self.assertEqual(self.client.post(f"/api/experiments/{eid}/tags",
                                          json={"tags": "只读"}).status_code, 403)
        self.assertEqual(self.client.put(f"/api/projects/{pid}", json={
            "name": "越权改名", "description": "不应成功"}).status_code, 403)
        self.assertEqual(self.client.delete(f"/api/projects/{pid}").status_code, 403)

        self._login(self.u1)
        self.assertEqual(self.client.put(f"/api/projects/{pid}", json={
            "name": "API项目已改名", "description": "已更新"}).status_code, 200)
        personal = db.ensure_personal_project(self.u1)
        self.assertEqual(self.client.post(f"/api/experiments/{eid}/project", json={
            "project_id": personal}).status_code, 200)
        self.assertEqual(self.client.delete(f"/api/projects/{pid}").status_code, 200)
        self.assertIsNone(db.get_project(pid))

    def test_feature_layer_endpoints(self):
        """F1–F12 关键端点：看板 / 结论库 / 血缘 / 模板 / 对账 / 订阅一致性。"""
        self._login(self.u1)
        pid = self.client.post("/api/projects", json={
            "name": "API功能层", "description": "验证功能层端点"}).get_json()["id"]
        eid = self.client.post("/api/experiments", json={
            "title": "功能层实验", "innovation": "足够长的创新点描述用于功能层 API 冒烟",
            "project_id": pid}).get_json()["id"]

        self.assertEqual(self.client.get(f"/api/projects/{pid}/board").status_code, 200)
        self.assertEqual(self.client.get(f"/api/projects/{pid}/lineage").status_code, 200)
        self.assertEqual(self.client.get(f"/api/projects/{pid}/gpu/reconcile").status_code, 200)

        r = self.client.post(f"/api/projects/{pid}/conclusions", json={
            "title": "测试结论卡", "body": "内容", "conditions": "条件",
            "evidence": [{"run_id": 1, "metric": "acc", "value": 0.9}],
            "source_experiment_id": eid})
        self.assertEqual(r.status_code, 200, r.data[:200])
        cid = r.get_json()["id"]
        items = self.client.get(f"/api/projects/{pid}/conclusions?q=结论").get_json()["items"]
        self.assertEqual(len(items), 1)

        r = self.client.post(f"/api/projects/{pid}/templates", json={
            "experiment_id": eid, "name": "API 模板"})
        self.assertEqual(r.status_code, 200, r.data[:200])
        tid = r.get_json()["id"]
        names = [t["name"] for t in self.client.get(
            f"/api/templates?project_id={pid}").get_json() if t.get("custom")]
        self.assertIn("API 模板", names)

        # F10：GET 必须读回本账号刚保存的订阅（曾因 uid 未解析而永远返回默认值）
        self.assertEqual(self.client.post("/api/profile/notify", json={
            "on_finish": False, "on_guard": False, "email": False,
            "webhook": "https://hook.test/x"}).status_code, 200)
        sub = self.client.get("/api/profile/notify").get_json()
        self.assertFalse(sub["on_finish"])
        self.assertTrue(sub["on_fail"])
        self.assertEqual(sub["webhook"], "https://hook.test/x")
        self.assertEqual(self.client.post("/api/profile/notify",
                                          json={"webhook": "ftp://x"}).status_code, 400)

        self.assertEqual(self.client.delete(f"/api/projects/{pid}/templates/{tid}").status_code, 200)
        self.assertEqual(self.client.delete(f"/api/projects/{pid}/conclusions/{cid}").status_code, 200)
        db.ex("DELETE FROM experiments WHERE id=?", (eid,))
        db.ex("DELETE FROM projects WHERE id=?", (pid,))

    def test_mode_and_criteria_lock(self):
        self._login(self.u1)
        eid = self.client.post("/api/experiments", json={
            "title": "模式测试", "innovation": "验证副驾驶与判据锁定"}).get_json()["id"]
        r = self.client.post(f"/api/experiments/{eid}/mode", json={"mode": "copilot"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["checkpoint"], "plan")
        # 首次保存并锁定
        r = self.client.post(f"/api/experiments/{eid}/criteria", json={
            "criteria": {"success": [{"metric": "acc", "op": ">=", "threshold": 0.8}],
                         "failure": []},
            "lock": True})
        self.assertEqual(r.status_code, 200)
        exp = db.get_experiment(eid, uid=self.u1)
        self.assertTrue(exp["criteria_locked"])
        # 锁定后修改必须写原因，且原因进入历史
        r = self.client.post(f"/api/experiments/{eid}/criteria", json={
            "criteria": {"success": [{"metric": "acc", "op": ">=", "threshold": 0.85}],
                         "failure": []},
            "reason": "预注册后更正笔误"})
        self.assertEqual(r.status_code, 200)
        exp = db.get_experiment(eid, uid=self.u1)
        self.assertIn("更正笔误", exp["criteria_history_json"])
        # 锁定后无原因的修改应被拒绝
        r = self.client.post(f"/api/experiments/{eid}/criteria", json={
            "criteria": {"success": [{"metric": "acc", "op": ">=", "threshold": 0.9}],
                         "failure": []}})
        self.assertEqual(r.status_code, 400)
        self.assertTrue(db.list_audits(eid, uid=self.u1))
        db.ex("DELETE FROM experiments WHERE id=?", (eid,))

    def test_report_endpoints(self):
        self._login(self.u1)
        eid = self.client.post("/api/experiments", json={
            "title": "报告测试", "innovation": "验证三种报告导出端点是否可用"}).get_json()["id"]
        for path, code in (
            (f"/api/experiments/{eid}/report.md", 200),
            (f"/api/experiments/{eid}/report.docx", 200),
            (f"/api/experiments/{eid}/report/print", 200),
            (f"/api/experiments/{eid}/audits", 200),
            (f"/report/{eid}", 200),
        ):
            self.assertEqual(self.client.get(path).status_code, code, path)
        db.ex("DELETE FROM experiments WHERE id=?", (eid,))

    def test_sse_event_replay(self):
        self._login(self.u1)
        eid = self.client.post("/api/experiments", json={
            "title": "事件流测试", "innovation": "验证 SSE 事件日志补发机制"}).get_json()["id"]
        i1 = db.add_stream_event(eid, "log", {"line": "first"}, uid=self.u1)
        db.add_stream_event(eid, "log", {"line": "second"}, uid=self.u1)
        # 校验落库事件可按游标补发（SSE 生成器据此工作）
        rows = db.stream_events_after(eid, i1, uid=self.u1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]["payload"])["line"], "second")
        # 端点存在且返回 event-stream 类型（用 buffered 生成器，取首帧后关闭）
        r = self.client.get(f"/api/experiments/{eid}/stream",
                            headers={"Last-Event-ID": str(i1)})
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/event-stream", r.headers.get("Content-Type", ""))
        db.ex("DELETE FROM stream_events WHERE experiment_id=?", (eid,))
        db.ex("DELETE FROM experiments WHERE id=?", (eid,))

    def test_sse_picks_up_events_published_by_other_process(self):
        """A1：web/worker 分离后，worker 只写库不进本进程内存队列，SSE 要按 seq 补齐。"""
        import time
        self._login(self.u1)
        eid = self.client.post("/api/experiments", json={
            "title": "跨进程事件流", "innovation": "验证 worker 进程发布的事件也能推到浏览器"}).get_json()["id"]
        base = db.add_stream_event(eid, "log", {"line": "before"}, uid=self.u1)
        r = self.client.get(f"/api/experiments/{eid}/stream?last_id={base}", buffered=False)
        it = iter(r.response)
        next(it)                                  # retry 帧：游标已从 last_id 取定
        seq = db.add_stream_event(eid, "log", {"line": "from-worker"}, uid=self.u1)
        got, deadline = "", time.time() + 5
        while time.time() < deadline:
            try:
                chunk = next(it)
            except StopIteration:
                break
            got += chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
            if "from-worker" in got:
                break
        r.close()
        self.assertIn("from-worker", got)
        self.assertIn(f"id: {seq}", got)
        db.ex("DELETE FROM stream_events WHERE experiment_id=?", (eid,))
        db.ex("DELETE FROM experiments WHERE id=?", (eid,))

    def test_batch_compare_and_retry(self):
        self._login(self.u1)
        ids = [self.client.post("/api/experiments", json={
            "title": f"对比{i}", "innovation": "验证批量实验对比功能正确性",
            "template_id": "grid"}).get_json()["id"] for i in range(2)]
        r = self.client.get("/api/batch/compare?ids=" + ",".join(map(str, ids)))
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual(len(data["rows"]), 2)
        # A2：批量对比也要带可比性结论（没有可比 run 时默认放行，字段始终存在）
        self.assertIn("comparability", data)
        self.assertIn("blocked", data)
        self.assertIsInstance(data["comparability"], dict)
        # 无失败 run 时重试应跳过
        r = self.client.post("/api/batch/retry-failed", json={"ids": ids, "host_id": self.host_id})
        self.assertEqual(r.status_code, 200, r.data[:200])
        for x in ids:
            db.ex("DELETE FROM experiments WHERE id=?", (x,))


if __name__ == "__main__":
    unittest.main()
