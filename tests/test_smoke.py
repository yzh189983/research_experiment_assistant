"""第二十版 H3：开跑前试跑。

覆盖：
- 没有 REKIT_SMOKE 分支的代码只做静态检查，不建 run，也不显示「通过」；
- 有契约时才创建 purpose='smoke' 的 run；
- 试跑 run 不进 list_runs / 最新运行 / 统计，指标不落 metrics 表；
- 收尾只写 smoke_json，不改实验状态、不发通知、不做总结；
- 项目开关 require_smoke 打开时拦下正式运行；
- 不带 purpose 的旧请求行为不变。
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
from core.execution import monitor, smoke, ssh_runner  # noqa: E402

UID, PID, EID = 862001, 862002, 862003
SMOKE_CODE = {
    "entry": "main.py",
    "files": [{"path": "main.py",
               "content": "import os\n"
                          "if os.environ.get('REKIT_SMOKE') == '1':\n"
                          "    print('@@SMOKE_OK')\n"}],
}
PLAIN_CODE = {"entry": "main.py",
              "files": [{"path": "main.py", "content": "print('baseline')\n"}]}


class SmokeTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        # 其他用例可能留下 running 状态的 run；并发槽会挡住试跑，这里放宽测试环境上限
        cls._old_active = os.environ.get("REKIT_MAX_ACTIVE_RUNS")
        os.environ["REKIT_MAX_ACTIVE_RUNS"] = "50"
        cls.client = app_module.app.test_client()
        db.ex("INSERT OR REPLACE INTO users(id,username,password_hash,role,created_at) "
              "VALUES(?,?,?,?,?)", (UID, "smoke_u", "x", "member", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
              "VALUES(?,?,?,?,?)", (PID, UID, "H3 测试项目", "", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, UID, "owner", db.now()))
        cls.host_id = db.ensure_local_host(UID)
        cls.eid = EID
        db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
              "exec_target,default_host_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
              (EID, UID, PID, "H3 试跑实验", "x" * 20, "coded", "local",
               cls.host_id, db.now()))
        cls._set_code(SMOKE_CODE)
        with cls.client.session_transaction() as sess:
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        cls.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    @classmethod
    def tearDownClass(cls):
        if cls._old_active is None:
            os.environ.pop("REKIT_MAX_ACTIVE_RUNS", None)
        else:
            os.environ["REKIT_MAX_ACTIVE_RUNS"] = cls._old_active

    @classmethod
    def _set_code(cls, code):
        db.ex("UPDATE experiments SET code_json=? WHERE id=?",
              (json.dumps(code), cls.eid))

    def setUp(self):
        # 只验证「建了 run、purpose 正确」，不真的部署：后台任务在测试里直接跳过，
        # 否则线程会跑到测试库关闭之后（pytest 会报 UnhandledThreadException）。
        self._bg_patch = mock.patch("web.runs.webdeps.bg", lambda *a, **k: None)
        self._bg_patch.start()
        db.ex("UPDATE projects SET require_smoke=0 WHERE id=?", (PID,))
        self._set_code(SMOKE_CODE)
        db.ex("DELETE FROM runs WHERE experiment_id=?", (self.eid,))

    def tearDown(self):
        self._bg_patch.stop()

    def test_supports_and_static_fallback(self):
        self.assertFalse(smoke.supports_smoke(PLAIN_CODE))
        self.assertTrue(smoke.supports_smoke(SMOKE_CODE))
        self._set_code(PLAIN_CODE)
        r = self.client.post("/api/experiments/%s/run" % self.eid,
                             json={"purpose": "smoke"})
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertTrue(body["static_only"])
        self.assertEqual(body["run_id"], 0)
        self.assertEqual(body["smoke"]["mode"], "static")
        self.assertEqual(body["smoke"]["started"], False)
        self.assertNotIn("通过", body["smoke"]["summary"])
        self.assertEqual(db.list_runs(self.eid, include_smoke=True), [])

    def test_smoke_run_created_and_excluded(self):
        r = self.client.post("/api/experiments/%s/run" % self.eid,
                             json={"purpose": "smoke"})
        self.assertEqual(r.status_code, 200)
        rid = r.get_json()["run_id"]
        self.assertTrue(rid)
        run = db.get_run(rid)
        self.assertEqual(run["purpose"], "smoke")
        # 默认列表 / 最新 run 都不包含试跑
        self.assertEqual(db.list_runs(self.eid), [])
        self.assertTrue(db.list_runs(self.eid, include_smoke=True))
        self.assertIsNone(db.latest_run(self.eid))
        self.assertIsNotNone(db.latest_smoke_run(self.eid))
        # 同一实验同时只允许一个试跑
        r2 = self.client.post("/api/experiments/%s/run" % self.eid,
                              json={"purpose": "smoke"})
        self.assertEqual(r2.status_code, 409)

    def test_smoke_metrics_not_persisted(self):
        rid = db.create_run(self.eid, self.host_id, remote_dir="", local_dir="",
                            purpose="smoke")
        ssh_runner._SMOKE_RUNS.clear()
        ssh_runner._maybe_metric(self.eid, rid, "@@METRIC name=val/acc value=0.5 step=1")
        self.assertEqual(db.q("SELECT * FROM metrics WHERE run_id=?", (rid,)), [])
        # 正式 run 照常落库
        rid2 = db.create_run(self.eid, self.host_id, remote_dir="", local_dir="")
        ssh_runner._maybe_metric(self.eid, rid2, "@@METRIC name=val/acc value=0.6 step=2")
        self.assertEqual(len(db.q("SELECT * FROM metrics WHERE run_id=?", (rid2,))), 1)

    def test_finish_writes_smoke_json(self):
        rid = db.create_run(self.eid, self.host_id, remote_dir="", local_dir="",
                            purpose="smoke")
        db.update_run(rid, log_tail="[stage] train\n@@METRIC name=val/acc value=0.7 step=1\n"
                                    "@@SMOKE_OK\n")
        before = (db.get_experiment(self.eid) or {}).get("status")
        with mock.patch("core.summarizer.summarize") as summ:
            monitor._finish(rid, self.eid, "finished", "进程退出，exit_code=0", exit_code="0")
        self.assertFalse(summ.called)
        run = db.get_run(rid)
        self.assertEqual(run["status"], "finished")
        data = json.loads(run["smoke_json"] or "{}")
        self.assertTrue(data["ok"])
        self.assertEqual(data["mode"], "run")
        self.assertIn("@@SMOKE_OK", data["log_tail"])
        # 试跑不改实验状态
        self.assertEqual((db.get_experiment(self.eid) or {}).get("status"), before)

    def test_result_from_log_failure(self):
        res = smoke.result_from_log(
            ["Traceback (most recent call last):",
             "ModuleNotFoundError: No module named 'torch'"], exit_code="1")
        self.assertFalse(res["ok"])
        self.assertIn("ModuleNotFoundError", res["error_line"])
        self.assertTrue(res["traceback_tail"])

    def test_require_smoke_gate(self):
        db.ex("UPDATE projects SET require_smoke=1 WHERE id=?", (PID,))
        r = self.client.post("/api/experiments/%s/run" % self.eid, json={})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["blocked"], "smoke_required")
        # 项目开关关掉后恢复原有行为（旧请求不带 purpose）
        db.ex("UPDATE projects SET require_smoke=0 WHERE id=?", (PID,))
        r = self.client.post("/api/experiments/%s/run" % self.eid, json={})
        self.assertEqual(r.status_code, 200)
        rid = r.get_json()["run_id"]
        self.assertEqual((db.get_run(rid) or {}).get("purpose"), "full")

    def test_exp_smoke_api(self):
        r = self.client.get("/api/experiments/%s/smoke" % self.eid)
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertTrue(body["supports"])
        self.assertEqual(body["timeout_sec"], 600)


if __name__ == "__main__":
    unittest.main()
