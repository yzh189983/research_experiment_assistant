"""第二十版 H6：多种子重复。

覆盖：
- n / seed 策略校验，seed 不重复；
- 复用源 run 的代码 / 数据版本 / 参数 / 主机，run 之间用不同 seed 并串到源 run；
- 汇总：n、均值、标准差、95% 区间；样本 < 3 不给区间；
- 与对照 run 比较：差值落在种子噪声内标「不结论」；
- 预算不足直接拒绝；
- 外部导入 run 不能作源、viewer 不能提交；
- 报告出现「重复与不确定性」；不提交重复时报告不变。
"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import config  # noqa: E402
import app as app_module  # noqa: E402
from core import db  # noqa: E402
from core.analysis import replication as repl  # noqa: E402
from core.execution import ssh_runner  # noqa: E402
from web import runs as runs_mod  # noqa: E402

UID, PID, EID = 866001, 866002, 866003
VIEWER = 866004


class ReplicationTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        for uid, name in ((UID, "repl_u"), (VIEWER, "repl_viewer")):
            db.ex("INSERT OR REPLACE INTO users(id,username,password_hash,role,created_at) "
                  "VALUES(?,?,?,?,?)", (uid, name, "x", "member", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
              "VALUES(?,?,?,?,?)", (PID, UID, "H6 测试项目", "", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, UID, "owner", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, VIEWER, "viewer", db.now()))
        cls.host_id = db.ensure_local_host(UID)
        db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
              "exec_target,default_host_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
              (EID, UID, PID, "H6 重复实验", "x" * 20, "done", "local",
               cls.host_id, db.now()))
        db.ex("UPDATE experiments SET code_json=? WHERE id=?",
              (json.dumps({"entry": "main.py",
                           "files": [{"path": "main.py", "content": "print(1)\n"}]}), EID))
        with cls.client.session_transaction() as sess:
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        cls.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def setUp(self):
        self._login(UID)
        self._ctx = config.as_user(UID)
        self._ctx.__enter__()
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM run_batches WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM budget_ledger WHERE project_id=?", (PID,))
        db.ex("UPDATE projects SET monthly_budget=0 WHERE id=?", (PID,))

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def _login(self, uid):
        with self.client.session_transaction() as sess:
            sess["uid"] = uid
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def _source_run(self, metrics=None, **fields):
        rid = db.create_run(EID, self.host_id, remote_dir="", local_dir="",
                            params={"lr": "1e-3"})
        db.update_run(rid, status="finished", started_at=db.now() - 600,
                      finished_at=db.now(), git_sha="",
                      env_json=json.dumps({"seed": 1}),
                      dataset_json=json.dumps([{"id": 5, "name": "ds", "version": "v1"}]),
                      metrics_json=json.dumps(metrics or [
                          {"name": "val/acc", "last": 0.8, "best": 0.8, "points": 5}]))
        if fields:
            db.update_run(rid, **fields)
        return rid

    def test_seeds_and_n(self):
        self.assertEqual(repl.normalize_n(0), 3)
        self.assertEqual(repl.normalize_n(100), 9)
        self.assertEqual(repl.normalize_n(2), 2)
        seeds = repl.seeds_for(4, "random")
        self.assertEqual(len(seeds), 4)
        self.assertEqual(len(set(seeds)), 4)
        with self.assertRaises(ValueError):
            repl.seeds_for(2, "fixed_list", [7, 7])
        with self.assertRaises(ValueError):
            repl.seeds_for(3, "fixed_list", [1, 2])

    def test_stats_ci(self):
        st = repl._stats([0.8, 0.82, 0.84])
        self.assertEqual(st["n"], 3)
        self.assertAlmostEqual(st["mean"], 0.82, places=4)
        self.assertGreater(st["std"], 0)
        self.assertIsNotNone(st["ci95"])
        st2 = repl._stats([0.8])
        self.assertIsNone(st2["ci95"])
        self.assertIn("样本", st2["note"])

    def test_worker_creates_distinct_seed_runs(self):
        src = self._source_run()
        bid = db.create_run_batch(EID, self.host_id, {"seeds": [11, 22, 33]}, 3,
                                  kind="replication", note="t", source_run_id=src,
                                  n=3, seed_policy="fixed_list")
        exp = dict(db.q1("SELECT * FROM experiments WHERE id=?", (EID,)))
        source = dict(db.q1("SELECT * FROM runs WHERE id=?", (src,)))
        code = json.loads(exp["code_json"])
        stage = runs_mod._stage_code(EID, bid, code)

        def fake_deploy(run_id, host_id, eid, code, seed=None, params=None,
                        purpose="full", files_dir=None):
            db.update_run(run_id, status="finished", finished_at=db.now(),
                          metrics_json=json.dumps([{"name": "val/acc",
                                                    "last": 0.78 + (seed % 7) / 100.0,
                                                    "best": 0.9, "points": 5}]))

        with mock.patch.object(ssh_runner, "deploy_and_launch", fake_deploy):
            runs_mod._replication_worker(EID, bid, self.host_id, UID, [11, 22, 33],
                                         source, source["dataset_json"], exp, code, stage)
        rows = db.q("SELECT * FROM runs WHERE batch_id=? ORDER BY id", (bid,))
        self.assertEqual(len(rows), 3)
        seeds = {json.loads(r["env_json"]).get("seed") for r in rows}
        self.assertEqual(seeds, {11, 22, 33})
        for r in rows:
            self.assertEqual(r["replicate_of_run_id"], src)
            self.assertEqual(r["dataset_json"], source["dataset_json"])
            self.assertEqual(json.loads(r["params_json"]).get("lr"), "1e-3")
            self.assertEqual(r["git_sha"], source["git_sha"])
        data = repl.summary(bid)
        self.assertEqual(data["finished_n"], 3)
        self.assertIn("val/acc", data["metrics"])
        # 源 run 不被修改
        self.assertEqual(db.get_run(src)["status"], "finished")

    def test_compare_within_noise(self):
        src = self._source_run(metrics=[{"name": "val/acc", "last": 0.8,
                                         "best": 0.8, "points": 5}])
        bid = db.create_run_batch(EID, self.host_id, {}, 3, kind="replication",
                                  source_run_id=src, n=3)
        for i, val in enumerate((0.79, 0.80, 0.81)):
            rid = db.create_run(EID, self.host_id, remote_dir="", local_dir="",
                                batch_id=bid)
            db.update_run(rid, status="finished", started_at=db.now() - 60,
                          finished_at=db.now(),
                          metrics_json=json.dumps([{"name": "val/acc", "last": val,
                                                    "best": val, "points": 5}]),
                          env_json=json.dumps({"seed": i}))
        cmp = repl.compare_to_baseline(bid, src)
        item = cmp["items"][0]
        self.assertTrue(item["within_noise"])
        self.assertEqual(item["verdict"], "inconclusive")
        self.assertIn("不结论", item["text"])

    def test_compare_beyond_noise(self):
        src = self._source_run(metrics=[{"name": "val/acc", "last": 0.8,
                                         "best": 0.8, "points": 5}])
        bid = db.create_run_batch(EID, self.host_id, {}, 3, kind="replication",
                                  source_run_id=src, n=3)
        for i, val in enumerate((0.9, 0.91, 0.92)):
            rid = db.create_run(EID, self.host_id, remote_dir="", local_dir="",
                                batch_id=bid)
            db.update_run(rid, status="finished", started_at=db.now() - 60,
                          finished_at=db.now(),
                          metrics_json=json.dumps([{"name": "val/acc", "last": val,
                                                    "best": val, "points": 5}]),
                          env_json=json.dumps({"seed": i}))
        cmp = repl.compare_to_baseline(bid, src)
        self.assertEqual(cmp["items"][0]["verdict"], "better")
        self.assertFalse(cmp["items"][0]["within_noise"])

    def test_api_submit_budget_and_permissions(self):
        src = self._source_run()
        db.ex("UPDATE projects SET monthly_budget=0.01 WHERE id=?", (PID,))
        with mock.patch("web.runs.db.estimate_run_budget",
                        lambda eid, hid: {"amount": 5.0}):
            r = self.client.post("/api/runs/%s/replicate" % src, json={"n": 3})
        self.assertEqual(r.status_code, 402)
        self.assertEqual(r.get_json()["blocked"], "budget")
        db.ex("UPDATE projects SET monthly_budget=0 WHERE id=?", (PID,))
        # 外部导入 run 不能作源
        imported = db.create_run(EID, self.host_id, remote_dir="", local_dir="")
        db.update_run(imported, status="finished", source="imported")
        r = self.client.post("/api/runs/%s/replicate" % imported, json={"n": 3})
        self.assertEqual(r.status_code, 400)
        # 未完成的 run 不能作源
        running = db.create_run(EID, self.host_id, remote_dir="", local_dir="")
        db.update_run(running, status="running")
        r = self.client.post("/api/runs/%s/replicate" % running, json={"n": 3})
        self.assertEqual(r.status_code, 400)
        # viewer 不能提交
        self._login(VIEWER)
        r = self.client.post("/api/runs/%s/replicate" % src, json={"n": 3})
        self.assertIn(r.status_code, (403, 404))
        # 重复 seed 列表被拒
        self._login(UID)
        r = self.client.post("/api/runs/%s/replicate" % src,
                             json={"n": 2, "seed_policy": "fixed_list",
                                   "seeds": [5, 5]})
        self.assertEqual(r.status_code, 400)

    def test_report_section_and_unchanged_without_replication(self):
        from core.analysis import report
        data = report.build(EID)
        self.assertEqual(data.get("replication"), [])
        md = report.markdown(data)
        self.assertNotIn("重复与不确定性", md)
        src = self._source_run()
        bid = db.create_run_batch(EID, self.host_id, {}, 2, kind="replication",
                                  source_run_id=src, n=2)
        for i, val in enumerate((0.8, 0.82)):
            rid = db.create_run(EID, self.host_id, remote_dir="", local_dir="",
                                batch_id=bid)
            db.update_run(rid, status="finished", started_at=db.now() - 60,
                          finished_at=db.now(),
                          metrics_json=json.dumps([{"name": "val/acc", "last": val,
                                                    "best": val, "points": 5}]),
                          env_json=json.dumps({"seed": i}))
        data = report.build(EID)
        self.assertTrue(data.get("replication"))
        md = report.markdown(data)
        self.assertIn("重复与不确定性", md)
        self.assertIn("均值", md)


if __name__ == "__main__":
    unittest.main()
