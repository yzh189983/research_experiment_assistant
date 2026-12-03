"""第十三版 N5：步骤流水线（run 依赖）。

验收要点：

- 校验：依赖不存在 / 成环 / 超过 5 步 → 400，不入库；
- 3 步链路按 prepare → train → eval 串行；
- 第 2 步失败：第 3 步 skipped，且不产生 run 记录；
- 取消：未开始步骤全部 cancelled，队列不残留 queued；
- 流水线队列项不会被通用队列调度器捡走（老矩阵行为不变）。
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
from core.execution import pipeline as pl  # noqa: E402
from web import runs as runs_mod  # noqa: E402

UID = 9801
PID = 9802
EID = 9803
CODE = {"entry": "main.py",
        "files": [{"path": "prepare.py", "content": "print('prep')"},
                  {"path": "train.py", "content": "print('train')"},
                  {"path": "eval.py", "content": "print('eval')"}]}
STEPS = [{"name": "prepare", "entry": "prepare.py"},
         {"name": "train", "entry": "train.py", "depends_on": ["prepare"]},
         {"name": "eval", "entry": "eval.py", "depends_on": ["train"]}]


class PipelineDefTest(unittest.TestCase):

    def test_order_and_defaults(self):
        steps = pl.normalize([{"name": "b"}, {"name": "a", "depends_on": ["b"]}])
        self.assertEqual([s["name"] for s in steps], ["b", "a"])
        self.assertEqual(steps[0]["entry"], "main.py")
        self.assertEqual([s["index"] for s in steps], [0, 1])
        self.assertTrue(all(s["status"] == pl.PENDING for s in steps))

    def test_missing_dependency(self):
        with self.assertRaises(pl.PipelineError) as ctx:
            pl.normalize([{"name": "train", "depends_on": ["prepare"]}])
        self.assertIn("不存在", str(ctx.exception))

    def test_cycle_rejected(self):
        with self.assertRaises(pl.PipelineError) as ctx:
            pl.normalize([{"name": "a", "depends_on": ["b"]},
                          {"name": "b", "depends_on": ["a"]}])
        self.assertIn("成环", str(ctx.exception))

    def test_self_dependency_rejected(self):
        with self.assertRaises(pl.PipelineError):
            pl.normalize([{"name": "a", "depends_on": ["a"]}])

    def test_too_many_steps(self):
        with self.assertRaises(pl.PipelineError):
            pl.normalize([{"name": "s%d" % i} for i in range(pl.MAX_STEPS + 1)])

    def test_status_helpers(self):
        steps = pl.normalize([{"name": "a"}, {"name": "b", "depends_on": ["a"]}])
        steps[0].update(status=pl.DONE, started_at=100.0, finished_at=160.0)
        self.assertEqual(pl.duration(steps[0]), 60.0)
        self.assertFalse(pl.is_finished(steps))
        steps[1].update(status=pl.SKIPPED)
        self.assertTrue(pl.is_finished(steps))
        self.assertEqual(pl.status_counts(steps)[pl.DONE], 1)


class PipelineApiTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role,profile_json,created_at)"
              " VALUES(?,?,?,?,?,?)",
              (UID, "pipe_user", "x", "user", "{}", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at)"
              " VALUES(?,?,?,?,?)", (PID, UID, "流水线", "", db.now()))
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("""INSERT INTO experiments(id,user_id,project_id,title,innovation,status,
                                        exec_target,code_json)
                 VALUES(?,?,?,?,?,?,?,?)""",
              (EID, UID, PID, "流水线实验", "N5", "draft", "local",
               json.dumps(CODE)))

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM run_queue WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM run_batches WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM audit_log WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("DELETE FROM users WHERE id=?", (UID,))

    def setUp(self):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM run_queue WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM run_batches WHERE experiment_id=?", (EID,))

    def _post(self, path, body):
        return self.client.post(path, json=body)

    def test_cycle_is_400_and_not_saved(self):
        before = db.q1("SELECT COUNT(*) AS n FROM run_batches WHERE experiment_id=?",
                       (EID,))["n"]
        r = self._post("/api/experiments/%d/pipelines" % EID, {
            "steps": [{"name": "a", "entry": "train.py", "depends_on": ["b"]},
                      {"name": "b", "entry": "eval.py", "depends_on": ["a"]}]})
        self.assertEqual(r.status_code, 400)
        self.assertIn("成环", r.get_json()["error"])
        after = db.q1("SELECT COUNT(*) AS n FROM run_batches WHERE experiment_id=?",
                      (EID,))["n"]
        self.assertEqual(before, after)
        self.assertFalse(db.q("SELECT 1 FROM run_queue WHERE experiment_id=?", (EID,)))

    def test_entry_missing_is_400(self):
        r = self._post("/api/experiments/%d/pipelines" % EID, {
            "steps": [{"name": "prepare", "entry": "nope.py"}]})
        self.assertEqual(r.status_code, 400)
        self.assertIn("入口文件", r.get_json()["error"])

    def test_create_binds_queue_rows(self):
        with mock.patch.object(runs_mod, "_pipeline_worker", lambda *a, **k: None):
            r = self._post("/api/experiments/%d/pipelines" % EID,
                           {"steps": STEPS, "note": "三步链路"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        bid = r.get_json()["batch_id"]
        batch = db.get_run_batch(bid)
        self.assertEqual(batch["kind"], "pipeline")
        self.assertEqual(batch["total"], 3)
        self.assertEqual([s["name"] for s in batch["steps"]], ["prepare", "train", "eval"])
        rows = db.q("SELECT * FROM run_queue WHERE batch_id=? ORDER BY step_index", (bid,))
        self.assertEqual([r["step_index"] for r in rows], [0, 1, 2])
        self.assertTrue(all(r["state"] == "queued" for r in rows))

        # 取消：未开始步骤全 cancelled，队列不残留 queued
        c = self._post("/api/experiments/%d/batches/%d/cancel" % (EID, bid), {})
        self.assertEqual(c.status_code, 200, c.get_data(as_text=True))
        steps = db.get_run_batch(bid, uid=UID)["steps"]
        self.assertEqual([s["status"] for s in steps], ["cancelled"] * 3)
        self.assertFalse(db.q(
            "SELECT 1 FROM run_queue WHERE batch_id=? AND state IN ('queued','blocked_budget')",
            (bid,)))

    def test_matrix_queue_head_skips_pipeline_rows(self):
        bid = db.create_run_batch(EID, 0, {}, 1, kind="pipeline", steps=STEPS)
        q_pipe = db.enqueue_run(EID, 0, [], uid=UID)
        db.queue_bind_batch(q_pipe, bid, 0)
        q_plain = db.enqueue_run(EID, 0, [], uid=UID)
        try:
            head = db.queue_head() or {}
            self.assertEqual(int(head.get("id") or 0), q_plain)
        finally:
            db.ex("DELETE FROM run_queue WHERE id IN (?,?)", (q_pipe, q_plain))


class PipelineWorkerTest(unittest.TestCase):
    """直接跑 worker：用假的建行 / 等待函数，验证依赖状态机。"""

    @classmethod
    def setUpClass(cls):
        cls.exp = {"id": EID, "title": "流水线实验", "project_id": PID}
        if not db.get_experiment(EID):
            db.ex("""INSERT INTO experiments(id,user_id,project_id,title,innovation,status,
                                            exec_target,code_json)
                     VALUES(?,?,?,?,?,?,?,?)""",
                  (EID, UID, PID, "流水线实验", "N5", "draft", "local",
                   json.dumps(CODE)))

    def setUp(self):
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM run_queue WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM run_batches WHERE experiment_id=?", (EID,))
        self.seen = []

    def _fake_create(self, eid, exp, host_id, code, ds_ids=None, params=None,
                     batch_id=0, code_sha=None):
        self.seen.append((code.get("entry"), (params or {}).get("step")))
        rid = db.create_run(eid, host_id, remote_dir="", local_dir="",
                            batch_id=batch_id, params=params, uid=UID)
        db.update_run(rid, uid=UID, status="running")
        return rid, 1, "sha", []

    def _run(self, steps, fail_step=""):
        def fake_wait(run_id, timeout=None):
            row = db.get_run(run_id) or {}
            try:
                step = (json.loads(row.get("params_json") or "{}")).get("step")
            except Exception:
                step = None
            if step == fail_step:
                db.update_run(run_id, uid=UID, status="failed", exit_code=2)
                return "failed"
            db.update_run(run_id, uid=UID, status="finished", exit_code=0)
            return "finished"

        bid = db.create_run_batch(EID, 0, {}, len(steps), uid=UID,
                                  kind="pipeline", steps=steps)
        with mock.patch.object(runs_mod, "_create_run_row", self._fake_create), \
             mock.patch.object(runs_mod, "_wait_run", fake_wait), \
             mock.patch.object(runs_mod.ssh_runner, "deploy_and_launch",
                               lambda *a, **k: None):
            runs_mod._pipeline_worker(EID, bid, 0, steps, UID, dict(CODE), [], dict(self.exp))
        return bid, db.get_run_batch(bid, uid=UID)

    def test_three_steps_run_in_order(self):
        bid, batch = self._run(pl.normalize(STEPS))
        self.assertEqual([x[0] for x in self.seen], ["prepare.py", "train.py", "eval.py"])
        self.assertEqual([s["status"] for s in batch["steps"]], ["done"] * 3)
        self.assertEqual(batch["started"], 2)
        runs = db.q("SELECT id FROM runs WHERE batch_id=? ORDER BY id", (bid,))
        self.assertEqual(len(runs), 3)
        self.assertTrue(all(pl.duration(s) is None or pl.duration(s) >= 0
                            for s in batch["steps"]))

    def test_failed_step_skips_downstream_without_run(self):
        bid, batch = self._run(pl.normalize(STEPS), fail_step="train")
        self.assertEqual([s["status"] for s in batch["steps"]],
                         ["done", "failed", "skipped"])
        self.assertIn("因 train", batch["steps"][2]["error"])
        # eval 没有产生 run
        self.assertEqual([x[1] for x in self.seen], ["prepare", "train"])
        runs = db.q("SELECT params_json FROM runs WHERE batch_id=? ORDER BY id", (bid,))
        steps_ran = [json.loads(r["params_json"]).get("step") for r in runs]
        self.assertEqual(steps_ran, ["prepare", "train"])

    def test_cancelled_before_start(self):
        steps = pl.normalize(STEPS)
        bid = db.create_run_batch(EID, 0, {}, len(steps), uid=UID,
                                  kind="pipeline", steps=steps)
        db.update_run_batch(bid, started=3)
        with mock.patch.object(runs_mod, "_create_run_row", self._fake_create), \
             mock.patch.object(runs_mod, "_wait_run", lambda *a, **k: "finished"), \
             mock.patch.object(runs_mod.ssh_runner, "deploy_and_launch",
                               lambda *a, **k: None):
            runs_mod._pipeline_worker(EID, bid, 0, steps, UID, dict(CODE), [], dict(self.exp))
        batch = db.get_run_batch(bid, uid=UID)
        self.assertEqual([s["status"] for s in batch["steps"]], ["cancelled"] * 3)
        self.assertEqual(self.seen, [])
        self.assertFalse(db.q("SELECT 1 FROM runs WHERE batch_id=?", (bid,)))


if __name__ == "__main__":
    unittest.main()
