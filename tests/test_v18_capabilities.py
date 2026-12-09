"""第十八版实验能力扩展：E1 回归看护 / E2 外部导入 / E3 人工评估 /
E4 指标字典 / E5 环境体检 / E6 Slurm。

覆盖：默认关闭时行为不变、开关打开后的主路径、失败降级路径。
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
from core import auth, db  # noqa: E402
from core.analysis import comparability, metric_defs, regression, series  # noqa: E402
from core.execution import slurm  # noqa: E402
from core.integration import importers  # noqa: E402
from core.social import humaneval  # noqa: E402

U1, U2 = 9801, 9802
PW = "v18-pw-123"


def _user(uid, name):
    db.ex("DELETE FROM users WHERE id=?", (uid,))
    db.ex("INSERT INTO users(id,username,password_hash,role,profile_json,created_at)"
          " VALUES(?,?,?,?,?,?)", (uid, name, auth.hash_password(PW), "member", "{}", db.now()))


def _exp(eid, uid, pid, title="能力扩展测试"):
    db.purge_experiment(eid)
    db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
          "code_json,plan_json) VALUES(?,?,?,?,?,?,?,?)",
          (eid, uid, pid, title, "测试第十八版能力", "coded",
           json.dumps({"entry": "main.py", "files": [
               {"path": "main.py", "content": "print('hi')\n"}]}),
           json.dumps({"metrics": [{"name": "acc", "higher_better": True}]})))
    return eid


def _finished_run(eid, uid, metrics=None, datasets=None):
    rid = db.create_run(eid, 1, "/tmp/v18-remote", "/tmp/v18-local", uid=uid)
    db.ex("UPDATE runs SET status='finished', finished_at=?, started_at=?, "
          "env_json=?, dataset_json=? WHERE id=?",
          (db.now(), db.now(), json.dumps({"seed": 42, "python": "3.11.6"}),
           json.dumps(datasets or []), rid))
    for name, val in (metrics or {}).items():
        db.add_metric(rid, name, val, 1)
    return rid


class CapabilityBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        cls.pid = db.create_project("v18 项目", uid=U1)
        for uid, name in ((U1, "v18_u1"), (U2, "v18_u2")):
            _user(uid, name)
        db.set_project_member(cls.pid, U2, "viewer", uid=U1)
        _user(9900, "v18_other")
        cls.local_id = db.ensure_local_host(U1)
        cls.exp = _exp(9811, U1, cls.pid)
        cls.exp2 = _exp(9812, U1, cls.pid)
        for eid in (cls.exp, cls.exp2):
            db.update_experiment(eid, uid=U1, exec_target="local",
                                 default_host_id=cls.local_id)
        cls.base_run = _finished_run(cls.exp, U1, {"acc": 0.80, "loss": 0.50},
                                     [{"id": 1, "name": "cifar", "version": "v1"}])

    @classmethod
    def tearDownClass(cls):
        for eid in (cls.exp, cls.exp2):
            db.purge_experiment(eid)
        for uid in (U1, U2, 9900):
            db.ex("DELETE FROM users WHERE id=?", (uid,))
        db.ex("DELETE FROM projects WHERE id=?", (cls.pid,))

    def _login(self, uid=U1):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = uid
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def _logout(self):
        with self.client.session_transaction() as sess:
            sess.clear()
        self.client.environ_base.pop("HTTP_X_CSRF_TOKEN", None)


class TestMetricDict(CapabilityBase):
    def tearDown(self):
        db.ex("DELETE FROM metric_defs")

    def test_registry_and_alias_canonicalization(self):
        did = db.save_metric_def(self.pid, "acc", uid=U1, aliases=["accuracy", "top1"],
                                 unit="%", direction="higher", agg="best", decimals=1)
        self.assertTrue(did)
        metric_defs.invalidate()
        self.assertEqual(metric_defs.canonicalize_for_experiment(self.exp, "accuracy"), "acc")
        # 未登记的名字原样返回
        self.assertEqual(metric_defs.canonicalize_for_experiment(self.exp, "loss"), "loss")
        meta = metric_defs.meta(self.pid, ["acc", "accuracy"], experiment_id=self.exp)
        self.assertEqual(meta["accuracy"]["unit"], "%")
        self.assertEqual(meta["acc"]["direction"], "higher")

    def test_unknown_metric_behaviour_unchanged(self):
        # 字典为空时：方向默认 higher，名字与原来一致
        metric_defs.invalidate()
        self.assertEqual(metric_defs.direction(self.pid, "score", default="higher"), "higher")
        self.assertEqual(metric_defs.canonical_name(self.pid, "score"), "score")

    def test_series_carries_unit(self):
        db.save_metric_def(self.pid, "acc", uid=U1, unit="%", direction="higher",
                           decimals=1)
        metric_defs.invalidate()
        db.add_metric(self.base_run, "acc", 0.87, 2)
        payload = series.build(self.exp)
        acc = [m for m in payload["metrics"] if m["name"] == "acc"][0]
        self.assertEqual(acc["unit"], "%")
        self.assertEqual(acc["direction"], "higher")
        self.assertEqual(acc["decimals"], 1)

    def test_api_register_and_delete(self):
        self._login()
        r = self.client.post("/api/projects/%s/metric-defs" % self.pid, json={
            "name": "f1", "aliases": "f1_score", "unit": "", "direction": "higher",
            "agg": "best", "decimals": 3})
        self.assertEqual(r.status_code, 200, r.data[:200])
        did = r.get_json()["item"]["id"]
        self.assertEqual(self.client.get("/api/projects/%s/metric-defs" % self.pid)
                         .get_json()["items"][0]["name"], "f1")
        self.assertEqual(self.client.delete(
            "/api/projects/%s/metric-defs/%s" % (self.pid, did)).status_code, 200)

    def test_metric_semantics_warns_in_comparability(self):
        db.save_metric_def(self.pid, "score", uid=U1, direction="higher", unit="%")
        db.save_metric_def(self.pid, "score", uid=U1, experiment_id=self.exp2,
                           direction="lower", unit="%")
        metric_defs.invalidate()
        r1 = _finished_run(self.exp, U1, {"score": 0.8})
        r2 = _finished_run(self.exp2, U1, {"score": 0.2})
        comp = comparability.compare([db.get_run(r1), db.get_run(r2)])
        keys = [f["key"] for f in comp["factors"]]
        self.assertIn("metric:score", keys)


class TestImport(CapabilityBase):
    def test_csv_long_multiple_runs_and_dedupe(self):
        self._login()
        text = "run_id,step,metric,value\r\na,1,acc,0.7\r\na,2,acc,0.8\r\nb,1,acc,0.9\r\n"
        r = self.client.post("/api/experiments/%s/import/preview" % self.exp,
                             json={"source": "csv", "filename": "runs.csv", "text": text})
        self.assertEqual(r.status_code, 200, r.data[:300])
        pv = r.get_json()
        self.assertEqual(pv["run_count"], 2)
        r = self.client.post("/api/experiments/%s/import" % self.exp,
                             json={"source": "csv", "filename": "runs.csv", "text": text})
        self.assertEqual(r.status_code, 200, r.data[:300])
        created = r.get_json()["created"]
        self.assertEqual(len(created), 2)
        # 重复导入被拒绝，并给出旧 run
        r2 = self.client.post("/api/experiments/%s/import" % self.exp,
                              json={"source": "csv", "filename": "runs.csv", "text": text})
        self.assertEqual(len(r2.get_json()["duplicated"]), 2)
        self.assertEqual(len(r2.get_json()["created"]), 0)
        # 导入 run 固定 finished / host_id=0 / 只读
        run = db.get_run(created[0]["run_id"])
        self.assertEqual(run["source"], "imported")
        self.assertEqual(int(run["host_id"]), 0)
        self.assertEqual(run["status"], "finished")
        self.assertEqual(self.client.post("/api/runs/%s/stop" % run["id"]).status_code, 400)
        # 实验详情页与序列接口不因 host_id=0 报错
        self.assertEqual(self.client.get("/exp/%s" % self.exp).status_code, 200)
        self.assertEqual(self.client.get("/api/experiments/%s/series" % self.exp)
                         .status_code, 200)

    def test_json_manifest_dataset_env(self):
        self._login()
        manifest = {"run_id": "ext-1", "params": {"lr": 0.1},
                    "dataset": [{"name": "cifar", "version": "v2"}],
                    "env": {"seed": 7, "python": "3.11"},
                    "metrics": [{"name": "acc", "value": 0.9, "step": 3}]}
        r = self.client.post("/api/experiments/%s/import" % self.exp2, json={
            "source": "json", "filename": "m.json", "text": json.dumps(manifest)})
        self.assertEqual(r.status_code, 200, r.data[:300])
        rid = r.get_json()["created"][0]["run_id"]
        run = db.get_run(rid)
        self.assertEqual(json.loads(run["params_json"])["lr"], 0.1)
        self.assertEqual(json.loads(run["dataset_json"])[0]["version"], "v2")
        self.assertIn("ext-1", run["external_id"])

    def test_imported_comparability_downgraded(self):
        native = _finished_run(self.exp, U1, {"acc": 0.8},
                               [{"id": 1, "name": "cifar", "version": "v1"}])
        rid = db.create_imported_run(self.exp, "csv", "cmp-ext-1",
                                     metrics=[("acc", 0.9, 1)],
                                     params={}, dataset=[], env={})
        comp = comparability.compare([db.get_run(native), db.get_run(rid)])
        # 外部 run 缺数据快照：降级为 warn，不阻塞比较
        self.assertNotIn("dataset:cifar", comp["blockers"])
        self.assertIn("dataset:cifar", comp["warnings"])
        self.assertTrue(comp["comparable"])

    def test_importers_csv_wide(self):
        r = importers.parse("csv", "w.csv", text="step,acc,loss\n1,0.8,0.5\n")
        self.assertEqual(r["format"], "csv-wide")
        self.assertEqual(len(r["runs"][0]["metrics"]), 2)


class TestRegression(CapabilityBase):
    def tearDown(self):
        db.ex("DELETE FROM regression_watches")
        db.ex("DELETE FROM metrics WHERE run_id IN (SELECT id FROM runs WHERE tag='回归')")
        db.ex("DELETE FROM runs WHERE tag='回归'")
        db.ex("DELETE FROM notifications WHERE user_id=?", (U1,))

    def test_watch_crud_default_off(self):
        watch = db.get_regression_watch(self.exp, uid=U1)
        self.assertIsNone(watch)
        saved = db.upsert_regression_watch(self.exp, uid=U1, enabled=False,
                                           baseline_run_id=self.base_run,
                                           cadence="weekly", tolerance={"acc": 0.01})
        self.assertFalse(saved["enabled"])
        self.assertEqual(saved["tolerance"], {"acc": 0.01})
        self.assertEqual(db.due_regression_watches(), [])

    def test_evaluate_three_states(self):
        base = db.get_run(self.base_run)
        good = _finished_run(self.exp, U1, {"acc": 0.82})
        res = regression.evaluate(base, db.get_run(good),
                                  tolerance={"acc": 0.01}, exp=db.get_experiment(self.exp))
        self.assertIn(res["status"], ("pass", "improved"))
        bad = _finished_run(self.exp, U1, {"acc": 0.5})
        res = regression.evaluate(base, db.get_run(bad), exp=db.get_experiment(self.exp))
        self.assertEqual(res["status"], "regressed")
        self.assertIn("acc", [m["name"] for m in res["metrics"]])

    def test_incomparable_when_dataset_changed(self):
        base = db.get_run(self.base_run)
        changed = _finished_run(self.exp, U1, {"acc": 0.9},
                                [{"id": 1, "name": "cifar", "version": "v2"}])
        res = regression.evaluate(base, db.get_run(changed),
                                  exp=db.get_experiment(self.exp))
        self.assertEqual(res["status"], "incomparable")
        self.assertTrue(res["changes"])

    def test_patrol_creates_run_and_reports(self):
        from web import loops
        db.upsert_regression_watch(self.exp, uid=U1, enabled=True,
                                   baseline_run_id=self.base_run, cadence="weekly",
                                   next_run_at=time.time() - 1)
        with mock.patch.object(loops, "_launch_run", return_value=999) as launch:
            n = loops._regression_patrol_once(now_ts=time.time())
            self.assertEqual(n, 1)
            launch.assert_called_once()
        watch = db.get_regression_watch(self.exp, uid=U1)
        self.assertEqual(watch["last_status"], "running")
        self.assertEqual(watch["last_result"]["new_run_id"], 999)
        # 模拟这条回归 run 跑完，再扫一轮应当给出判定并排下一轮
        rid = db.create_run(self.exp, 1, "", "", uid=U1, tag="回归")
        db.ex("UPDATE runs SET status='finished', finished_at=? WHERE id=?",
              (db.now(), rid))
        db.add_metric(rid, "acc", 0.5, 1)
        with mock.patch.object(loops, "_launch_run") as launch2:
            n = loops._regression_patrol_once(now_ts=time.time())
            self.assertEqual(n, 1)
            launch2.assert_not_called()
        watch = db.get_regression_watch(self.exp, uid=U1)
        self.assertEqual(watch["last_status"], "regressed")
        self.assertTrue(db.list_notifications(uid=U1))

    def test_budget_blocked_defers(self):
        from web import loops
        db.upsert_regression_watch(self.exp, uid=U1, enabled=True,
                                   baseline_run_id=self.base_run,
                                   next_run_at=time.time() - 1)
        exc = db.BudgetExceeded("预算不足", {})
        with mock.patch.object(loops, "_launch_run", side_effect=exc):
            loops._regression_patrol_once(now_ts=time.time())
        watch = db.get_regression_watch(self.exp, uid=U1)
        self.assertEqual(watch["last_status"], "blocked_budget")
        self.assertGreater(watch["next_run_at"], time.time())


class TestHumanEval(CapabilityBase):
    def setUp(self):
        self._login()

    def tearDown(self):
        for tid in [r["id"] for r in db.list_eval_tasks(self.exp, uid=U1)]:
            db.delete_eval_task(tid, uid=U1)

    def test_create_rate_stats(self):
        r = self.client.post("/api/experiments/%s/eval-tasks" % self.exp, json={
            "title": "盲评甲", "blind": True,
            "rubric": [{"key": "quality", "label": "整体质量", "min": 1, "max": 5}],
            "items": [
                {"run_id": self.base_run, "arm": "A", "position": 0,
                 "payload": "结果 A 的描述"},
                {"run_id": self.base_run, "arm": "B", "position": 0,
                 "payload": "结果 B 的描述"},
            ],
            "rater_ids": [U1, U2],
        })
        self.assertEqual(r.status_code, 200, r.data[:300])
        tid = r.get_json()["task_id"]
        # 创建者不能被分派自己的题
        self.assertEqual(r.get_json()["assigned"], 2)  # U2 × 2，U1 被拒绝
        # 评者 U2 拿到 2 题
        self._login(U2)
        mine = self.client.get("/api/eval-tasks/%s/my-assignments" % tid).get_json()
        self.assertEqual(len(mine["mine"]), 2)
        # 盲化：不返回 run / arm
        for item in mine["items"].values():
            self.assertNotIn("arm", item)
        for a in mine["mine"]:
            self.assertNotIn("arm", a)
            self.assertNotIn("run_id", a)
        # 提交两题
        for a in mine["mine"]:
            rr = self.client.post("/api/eval-assignments/%s/rating" % a["id"],
                                  json={"scores": {"quality": 4}, "comment": "不错"})
            self.assertEqual(rr.status_code, 200, rr.data[:200])
        # 重复提交被锁定
        rr = self.client.post("/api/eval-assignments/%s/rating" % mine["mine"][0]["id"],
                              json={"scores": {"quality": 2}})
        self.assertEqual(rr.status_code, 400)
        # 创建者看结果
        self._login(U1)
        res = self.client.get("/api/eval-tasks/%s/results" % tid).get_json()
        self.assertEqual(res["stats"]["completed"], 2)
        self.assertEqual(res["stats"]["rater_count"], 1)
        csv_r = self.client.get("/api/eval-tasks/%s/ratings.csv" % tid)
        self.assertEqual(csv_r.status_code, 200)
        self.assertIn("评者", csv_r.data.decode("utf-8-sig"))
        page = self.client.get("/eval/%s" % tid)
        self.assertEqual(page.status_code, 200)
        self.assertIn("盲评", page.data.decode("utf-8"))
        # 报告导出包含「人工评估」章节与评分明细
        from core.analysis import report as report_mod
        data = report_mod.build(self.exp)
        self.assertTrue(data["human_eval"])
        self.assertTrue(data["human_eval"][0]["ratings"])
        md = report_mod.markdown(data)
        self.assertIn("人工评估", md)
        self.assertIn("评分明细", md)
        self.assertEqual(self.client.get("/report/%s" % self.exp).status_code, 200)

    def test_creator_cannot_rate_self(self):
        db.save_metric_def(self.pid, "acc", uid=U1)
        tid = db.create_eval_task(self.exp, "自评", items=[{"run_id": 1}], uid=U1)
        added, msg = db.assign_eval_raters(tid, [U1])
        self.assertEqual(added, 0)
        self.assertIn("创建者", msg)

    def test_kappa_and_icc_math(self):
        k = humaneval.cohen_kappa([(1, 1), (2, 2), (1, 1), (2, 3)])
        self.assertIsNotNone(k)
        icc = humaneval.icc_2_1([[4, 5], [3, 3], [5, 4], [2, 2]])
        self.assertIsNotNone(icc)
        self.assertTrue(-1 <= icc <= 1)


class TestEnvcheck(CapabilityBase):
    def test_local_envcheck_bounded_and_cached(self):
        self._login()
        r = self.client.post("/api/experiments/%s/envcheck" % self.exp,
                             json={"host_id": self.local_id})
        self.assertEqual(r.status_code, 200, r.data[:300])
        data = r.get_json()
        self.assertIn("checks", data)
        self.assertIn("summary", data)
        keys = [c["key"] for c in data["checks"]]
        self.assertIn("python", keys)
        self.assertIn("disk", keys)
        # 10 分钟缓存
        r2 = self.client.post("/api/experiments/%s/envcheck" % self.exp,
                              json={"host_id": self.local_id})
        self.assertTrue(r2.get_json().get("cached"))

    def test_fail_blocks_start_unless_forced(self):
        self._login()
        fake = {"ok": False, "checks": [{"key": "deps", "label": "依赖",
                                         "status": "fail", "detail": "缺 torch",
                                         "fix": "pip install torch"}],
                "summary": "有阻塞项", "fails": ["deps"], "warns": []}
        with mock.patch("core.execution.envcheck.run", return_value=fake):
            r = self.client.post("/api/experiments/%s/run" % self.exp,
                                 json={"envcheck": True})
        self.assertEqual(r.status_code, 409)
        self.assertIn("envcheck", r.get_json())

    def test_unreachable_host_degrades(self):
        self._login()
        hid = db.add_host({"name": "无网主机", "host": "127.0.0.1", "port": 1,
                           "username": "root", "password": "x"}, uid=U1)
        r = self.client.post("/api/experiments/%s/envcheck" % self.exp,
                             json={"host_id": hid, "refresh": True})
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertFalse(data["ok"])
        self.assertEqual(data["checks"][0]["status"], "fail")
        db.ex("DELETE FROM hosts WHERE id=?", (hid,))


class TestSlurm(CapabilityBase):
    def test_sbatch_template_and_status(self):
        host = {"id": 1, "name": "集群", "gpu": 1, "scheduler": "slurm",
                "slurm_json": json.dumps({"partition": "gpu", "time": "01:00:00",
                                          "extra": "--account=lab"})}
        self.assertTrue(slurm.is_slurm(host))
        script = slurm.sbatch_script(host, "/home/x/run", 3, 9)
        self.assertIn("--partition=gpu", script)
        self.assertIn("--gres=gpu:1", script)
        self.assertIn("--account=lab", script)
        self.assertIn("bash run.sh", script)
        with mock.patch("core.execution.slurm.ssh_runner.run",
                        return_value=(0, "RUNNING\n", "")):
            st = slurm.status(None, "123")
            self.assertTrue(st["alive"])
        with mock.patch("core.execution.slurm.ssh_runner.run",
                        side_effect=[(0, "", ""), (0, "COMPLETED|0:0\n", "")]):
            st = slurm.status(None, "123")
            self.assertTrue(st["finished"])
            self.assertEqual(st["exit_code"], "0")

    def test_host_scheduler_roundtrip(self):
        hid = db.add_host({"name": "slurm 机", "host": "10.0.0.9", "username": "u",
                           "password": "p", "scheduler": "slurm",
                           "slurm": {"partition": "gpu"}}, uid=U1)
        h = db.get_host(hid, uid=U1)
        self.assertEqual(h["scheduler"], "slurm")
        self.assertEqual(json.loads(h["slurm_json"])["partition"], "gpu")
        db.update_host(hid, {"scheduler": "none"}, uid=U1)
        self.assertEqual(db.get_host(hid, uid=U1)["scheduler"], "none")
        db.ex("DELETE FROM hosts WHERE id=?", (hid,))


class TestDefaultOffNoRegression(CapabilityBase):
    def test_default_behaviour_unchanged(self):
        # 没有看护、没有字典、没有评估任务时，实验页与关键接口照旧
        self._login()
        self.assertEqual(self.client.get("/exp/%s" % self.exp).status_code, 200)
        self.assertEqual(self.client.get("/api/experiments/%s/regression-watch"
                                         % self.exp).get_json()["watch"], None)
        self.assertEqual(self.client.get("/api/experiments/%s/eval-tasks"
                                         % self.exp).get_json()["items"], [])
        self.assertEqual(self.client.get("/api/experiments/%s/metric-defs"
                                         % self.exp).status_code, 200)
