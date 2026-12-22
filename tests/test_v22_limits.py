"""第二十二版 J6：运行止损（guard_json.limits + 监控自动停）。

覆盖：
- 未设置 limits 时现有指标护栏 / ETA 提醒行为不变，默认不启用；
- max_runtime_sec / max_cost / max_deadline 触发与文案；主机单价为 0 时不生效并提示；
- 触发后走现有停止路径（本机 / SSH kill；Slurm cancel）；审计 / 事件 / 通知记录；
- 停止失败不误报「已停止」，事件可见，最多重试 3 次；
- 同一 run 每类上限不重复触发；重启后仍按 started_at 判断。
"""
import json
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
import config  # noqa: E402
from core import db  # noqa: E402
from core.analysis import guard  # noqa: E402
from core.execution import monitor, slurm  # noqa: E402

UID, PID, EID = 882001, 882002, 882003


class LimitsTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("INSERT OR REPLACE INTO users(id,username,password_hash,role,created_at) "
              "VALUES(?,?,?,?,?)", (UID, "lim_u", "x", "member", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
              "VALUES(?,?,?,?,?)", (PID, UID, "J6 止损项目", "", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, UID, "owner", db.now()))
        cls.host_id = db.ensure_local_host(UID)
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
              "exec_target,default_host_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
              (EID, UID, PID, "J6 止损实验", "x" * 20, "running", "local",
               cls.host_id, db.now()))
        with cls.client.session_transaction() as sess:
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        cls.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def setUp(self):
        self._ctx = config.as_user(UID)
        self._ctx.__enter__()
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM events WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM audit_log WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM notifications WHERE user_id=?", (UID,))
        db.ex("DELETE FROM metrics WHERE run_id NOT IN (SELECT id FROM runs)")
        db.ex("UPDATE experiments SET guard_json='', auto_heal=0 WHERE id=?", (EID,))
        db.ex("UPDATE hosts SET gpu_price_per_hour=2 WHERE id=?", (self.host_id,))

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def _run(self, ago=120, **fields):
        rid = db.create_run(EID, self.host_id, remote_dir="/tmp/rk_v22_lim",
                            local_dir="")
        vals = {"status": "running", "started_at": db.now() - ago}
        vals.update(fields)
        cols = ", ".join("%s=?" % k for k in vals)
        db.ex("UPDATE runs SET %s WHERE id=?" % cols, list(vals.values()) + [rid])
        return rid

    def _host(self):
        return db.get_host(self.host_id, include_secrets=True)

    def test_check_limits_pure(self):
        now = 1000000.0
        run = {"started_at": now - 61, "deadline_at": now + 10,
               "status": "running", "source": "native"}
        lim = {"max_runtime_sec": 60}
        res = guard.check_limits(lim, run, now_ts=now)
        self.assertTrue(res["triggered"])
        self.assertEqual(res["kind"], "runtime")
        self.assertEqual(res["message"], "达到运行上限：超时，已自动停止")
        res = guard.check_limits(lim, run, now_ts=now, fired={"runtime"})
        self.assertFalse(res["triggered"])
        # 默认关闭：空 limits 不触发
        self.assertFalse(guard.check_limits({}, run, now_ts=now)["triggered"])
        # 成本：主机单价为 0 时不启用并提示
        lim_c = {"max_cost": 1.0}
        res = guard.check_limits(lim_c, run, now_ts=now, cost=100, price=0)
        self.assertFalse(res["triggered"])
        self.assertTrue(any("max_cost" in x for x in res["skips"]))
        res = guard.check_limits(lim_c, run, now_ts=now, cost=1.5, price=2)
        self.assertTrue(res["triggered"])
        self.assertEqual(res["kind"], "cost")
        self.assertEqual(res["message"], "达到运行上限：超支，已自动停止")
        # 最晚跑完时间：只有 opt-in 才停
        run_dl = {"started_at": now - 10, "deadline_at": now - 1, "status": "running"}
        self.assertFalse(guard.check_limits({"max_deadline": False}, run_dl,
                                            now_ts=now)["triggered"])
        res = guard.check_limits({"max_deadline": True}, run_dl, now_ts=now)
        self.assertTrue(res["triggered"])
        self.assertEqual(res["kind"], "deadline")
        self.assertEqual(res["message"], "达到运行上限：到达最晚跑完时间，已自动停止")
        # 外部导入 run 不自动停止
        imp = dict(run, source="imported")
        self.assertFalse(guard.check_limits(lim, imp, now_ts=now)["triggered"])

    def test_guard_api_and_warning(self):
        r = self.client.get("/api/experiments/%s/guard" % EID)
        self.assertEqual(r.status_code, 200)
        g = r.get_json()
        self.assertIn("limits", g)
        self.assertEqual(g["limits"]["max_runtime_sec"], 0)
        self.assertFalse(g["limits"]["max_deadline"])
        # 保存规则 + 上限
        r = self.client.post("/api/experiments/%s/guard" % EID, json={
            "rules": [{"type": "threshold", "metric": "acc", "cmp": ">=",
                       "value": 0.9, "steps": 1}],
            "auto_heal": False,
            "limits": {"max_runtime_sec": 60, "max_cost": 10,
                       "max_deadline": True}})
        self.assertEqual(r.status_code, 200)
        g = r.get_json()["guard"]
        self.assertEqual(g["limits"], {"max_runtime_sec": 60, "max_cost": 10.0,
                                       "max_deadline": True})
        self.assertEqual(len(g["rules"]), 1)
        # 负值 / 非对象 → 400
        r = self.client.post("/api/experiments/%s/guard" % EID, json={
            "rules": [], "limits": {"max_runtime_sec": -5}})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/experiments/%s/guard" % EID, json={
            "rules": [], "limits": "bad"})
        self.assertEqual(r.status_code, 400)
        # 只更新 rules 不清掉 limits
        r = self.client.post("/api/experiments/%s/guard" % EID, json={"rules": []})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["guard"]["limits"]["max_runtime_sec"], 60)
        # 主机单价为 0 时保存 max_cost 返回提示
        db.ex("UPDATE hosts SET gpu_price_per_hour=0 WHERE id=?", (self.host_id,))
        r = self.client.post("/api/experiments/%s/guard" % EID, json={
            "rules": [], "limits": {"max_cost": 5}})
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data.get("warning"))
        self.assertIn("单价为 0", data["warning"])
        self.assertEqual(data["guard"]["limits"]["max_cost"], 5.0)

    def test_runtime_trigger_stops_and_records(self):
        rid = self._run(ago=120)
        db.set_guard_config(EID, [], limits={"max_runtime_sec": 60})
        host = self._host()
        with mock.patch.object(monitor, "_stop_run_process", return_value=(True, "")) as stop:
            msg = monitor._check_guards(rid, EID, host, "/tmp/rk_v22_lim")
            self.assertEqual(msg, "达到运行上限：超时，已自动停止")
            self.assertEqual(stop.call_count, 1)
            # 审计已记录
            aud = db.q1("SELECT * FROM audit_log WHERE experiment_id=? AND action='运行上限触发'",
                        (EID,))
            self.assertIsNotNone(aud)
            self.assertEqual(aud["run_id"], rid)
            detail = json.loads(aud["detail_json"])
            self.assertEqual(detail["kind"], "runtime")
            # _finish 写结束状态与事件 / 通知；文案与指标护栏区分
            monitor._finish(rid, EID, "stopped", msg, lease=None)
            run = db.q1("SELECT status FROM runs WHERE id=?", (rid,))
            self.assertEqual(run["status"], "stopped")
            ev = db.q("SELECT message FROM events WHERE run_id=?", (rid,))
            self.assertTrue(any("达到运行上限：超时" in x["message"] for x in ev))
            # 已停止，不会再次触发
            msg2 = monitor._check_guards(rid, EID, host, "/tmp/rk_v22_lim")
            self.assertIsNone(msg2)
            self.assertEqual(stop.call_count, 1)

    def test_cost_and_deadline_trigger(self):
        rid = self._run(ago=3600)
        host = self._host()
        db.set_guard_config(EID, [], limits={"max_cost": 1.0})
        with mock.patch.object(monitor, "_stop_run_process", return_value=(True, "")) as stop:
            msg = monitor._check_guards(rid, EID, host, "/tmp/rk_v22_lim")
            self.assertEqual(msg, "达到运行上限：超支，已自动停止")
            self.assertEqual(stop.call_count, 1)
        # 单价为 0：不触发、不停止
        db.ex("UPDATE hosts SET gpu_price_per_hour=0 WHERE id=?", (self.host_id,))
        rid2 = self._run(ago=3600)
        db.set_guard_config(EID, [], limits={"max_cost": 1.0})
        with mock.patch.object(monitor, "_stop_run_process", return_value=(True, "")) as stop:
            msg = monitor._check_guards(rid2, EID, self._host(), "/tmp/rk_v22_lim")
            self.assertIsNone(msg)
            self.assertEqual(stop.call_count, 0)
        # 最晚跑完时间 opt-in
        db.ex("UPDATE hosts SET gpu_price_per_hour=2 WHERE id=?", (self.host_id,))
        rid3 = self._run(ago=10, deadline_at=db.now() - 5)
        db.set_guard_config(EID, [], limits={"max_deadline": True})
        with mock.patch.object(monitor, "_stop_run_process", return_value=(True, "")) as stop:
            msg = monitor._check_guards(rid3, EID, self._host(), "/tmp/rk_v22_lim")
            self.assertEqual(msg, "达到运行上限：到达最晚跑完时间，已自动停止")
            self.assertEqual(stop.call_count, 1)

    def test_stop_failure_events_and_bounded_retry(self):
        rid = self._run(ago=120)
        db.set_guard_config(EID, [], limits={"max_runtime_sec": 60})
        host = self._host()
        with mock.patch.object(monitor, "_stop_run_process",
                               return_value=(False, "ssh down")):
            for i in range(3):
                msg = monitor._check_guards(rid, EID, host, "/tmp/rk_v22_lim")
                self.assertIsNone(msg)
            run = db.q1("SELECT status FROM runs WHERE id=?", (rid,))
            self.assertEqual(run["status"], "running")     # 不误报已停止
            fails = db.q("SELECT message FROM events WHERE run_id=? AND message LIKE "
                         "'运行上限停止失败%'", (rid,))
            self.assertEqual(len(fails), 3)
            # 第 4 次：达到重试上限，记一条事件后不再重试
            msg = monitor._check_guards(rid, EID, host, "/tmp/rk_v22_lim")
            self.assertIsNone(msg)
            ev_all = db.q("SELECT message FROM events WHERE run_id=?", (rid,))
            self.assertTrue(any("运行上限停止重试已达上限" in x["message"] for x in ev_all))
            n = len(ev_all)
            monitor._check_guards(rid, EID, host, "/tmp/rk_v22_lim")
            self.assertEqual(len(db.q("SELECT message FROM events WHERE run_id=?", (rid,))), n)
        # 失败后不记「达到运行上限…已自动停止」成功文案
        self.assertFalse(any("已自动停止" in x["message"] for x in ev_all))

    def test_stop_channels(self):
        # 本机 / SSH：现有 kill $(cat .run.pid)
        fake_client = object()
        with mock.patch("core.execution.backend.connect", return_value=fake_client), \
                mock.patch.object(monitor.ssh_runner, "run", return_value=(0, "", "")) as run_cmd:
            ok, detail = monitor._stop_run_process(
                {"scheduler": "none", "kind": "local"}, "/tmp/rk_v22_lim", 1)
            self.assertTrue(ok)
            cmd = run_cmd.call_args[0][1]
            self.assertIn("kill $(cat .run.pid)", cmd)
            self.assertIn("/tmp/rk_v22_lim", cmd)
        # Slurm 后端走 cancel
        with mock.patch("core.execution.backend.connect", return_value=fake_client), \
                mock.patch.object(slurm, "cancel", return_value=(True, "已提交取消请求")) as cancel:
            db.ex("UPDATE runs SET pid='12345' WHERE id=?", (self._run(),))
            ok, detail = monitor._stop_run_process(
                {"scheduler": "slurm", "kind": "ssh"}, "/tmp/rk_v22_lim", 1)
            self.assertTrue(ok)
            self.assertEqual(cancel.call_count, 1)

    def test_existing_guard_unchanged_without_limits(self):
        rid = self._run(ago=30)
        db.ex("INSERT INTO metrics(run_id,name,value,step,ts) VALUES(?,?,?,?,?)",
              (rid, "acc", 0.95, 1, db.now()))
        db.set_guard_config(EID, [{"type": "threshold", "metric": "acc",
                                   "cmp": ">=", "value": 0.9, "steps": 1}])
        host = self._host()
        with mock.patch.object(monitor, "_stop_run_process", return_value=(True, "")) as stop:
            msg = monitor._check_guards(rid, EID, host, "/tmp/rk_v22_lim")
            self.assertEqual(msg, "指标护栏触发，已自动停止")
            self.assertEqual(stop.call_count, 1)
            ev = db.q("SELECT message FROM events WHERE run_id=?", (rid,))
            self.assertTrue(any("护栏触发" in x["message"] for x in ev))
        # 未设置 limits 时运行上限检查不产生停止或事件
        rid2 = self._run(ago=100000)
        db.set_guard_config(EID, [], limits=None)
        with mock.patch.object(monitor, "_stop_run_process", return_value=(True, "")) as stop:
            self.assertIsNone(monitor._check_guards(rid2, EID, host, "/tmp/rk_v22_lim"))
            self.assertEqual(stop.call_count, 0)

    def test_restart_recovery_uses_started_at(self):
        rid = self._run(ago=3600)
        db.set_guard_config(EID, [], limits={"max_runtime_sec": 60})
        # 模拟 worker 重启：事件里已有已触发的成功记录 → 不重复触发
        db.add_event(EID, rid, "达到运行上限：超时，已自动停止", kind="stage", level="warn")
        with mock.patch.object(monitor, "_stop_run_process", return_value=(True, "")) as stop:
            self.assertIsNone(monitor._check_guards(rid, EID, self._host(), "/tmp/rk_v22_lim"))
            self.assertEqual(stop.call_count, 0)


if __name__ == "__main__":
    unittest.main()
