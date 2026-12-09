"""第十九版 G1：自适应参数搜索与早停（HPO）。

覆盖：

- 参数空间（离散 / 连续 / log / 非法输入）与剪枝规则归一化；
- 采样可复现、排除已跑组合、离散空间耗尽返回 None；
- API：HPO 批次创建 / 取消 / 详情 / 最优组合重跑 / 写入结论库；
- 不提交 HPO 时矩阵批次的请求响应与排序不变；
- worker：剪枝连续 N 个即停、剩余 trial 全部 cancelled、取消与预算不足的降级。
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
from core.analysis import hpo  # noqa: E402
from web import runs as runs_mod  # noqa: E402

UID = 9701
PID = 9702
EID = 9703
CODE = {"entry": "main.py",
        "files": [{"path": "main.py", "content": "print('hi')\n"}]}
SPACE = {"lr": {"type": "float", "low": 1e-4, "high": 1e-2, "log": True},
         "batch_size": [32, 64, 128]}


def _experiment(eid=EID, uid=UID, pid=PID, criteria=None):
    db.purge_experiment(eid)
    db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
          "exec_target,code_json,plan_json,criteria_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
          (eid, uid, pid, "HPO 测试实验", "G1", "coded", "local",
           json.dumps(CODE), json.dumps({"metrics": [{"name": "val/acc"}]}),
           json.dumps(criteria or {"success": [{"metric": "val/acc"}]})))
    return eid


class HpoSpaceTest(unittest.TestCase):

    def test_normalize_discrete_and_continuous(self):
        space = hpo.normalize_space(SPACE)
        self.assertEqual(space["batch_size"]["kind"], "discrete")
        self.assertEqual(space["lr"]["kind"], "float")
        self.assertTrue(space["lr"]["log"])

    def test_normalize_rejects_bad_input(self):
        for bad in ({}, {"lr": []}, {"lr": {"type": "float", "low": 1, "high": 1}},
                    {"lr": {"type": "float", "low": -1, "high": 1, "log": True}},
                    {"x y": [1, 2]}, "not-a-dict"):
            with self.assertRaises(ValueError):
                hpo.normalize_space(bad)

    def test_pruner_short_form_becomes_guard_rule(self):
        rules = hpo.normalize_pruner({"metric": "val/acc", "steps": 5, "tol": 0.01},
                                     {"metric": "val/acc", "direction": "higher"})
        self.assertEqual(rules[0]["type"], "no_improve")
        self.assertEqual(rules[0]["steps"], 5)
        self.assertEqual(rules[0]["direction"], "max")

    def test_pruner_guard_rule_passthrough(self):
        rule = {"type": "threshold", "metric": "loss", "cmp": ">=", "value": 9}
        self.assertEqual(hpo.normalize_pruner(rule), [rule])
        self.assertEqual(hpo.normalize_pruner({}, {}), [])
        self.assertEqual(hpo.normalize_pruner({"type": "bogus"}, {}), [])

    def test_objective_direction_normalized(self):
        self.assertEqual(hpo.normalize_objective({"metric": "x", "direction": "min"})
                         ["direction"], "lower")
        self.assertEqual(hpo.normalize_objective({"metric": "x"})["direction"], "higher")

    def test_seed_is_stable(self):
        a = hpo.derive_seed(1, "space")
        b = hpo.derive_seed(1, "space")
        self.assertEqual(a, b)
        self.assertNotEqual(a, hpo.derive_seed(2, "space"))

    def test_sampling_deterministic_and_deduped(self):
        space = {"lr": [1e-3, 1e-4, 1e-5], "seed": [1, 2]}
        first = hpo.sample_next(space, [], seed=7)
        second = hpo.sample_next(space, [], seed=7)
        self.assertEqual(first, second)
        history = [{"params": first, "objective": 0.5}]
        nxt = hpo.sample_next(space, history, seed=7)
        self.assertNotEqual(first, nxt)

    def test_discrete_space_exhaustion(self):
        space = {"lr": [1e-3, 1e-4]}
        history = [{"params": {"lr": 1e-3}, "objective": 0.1},
                   {"params": {"lr": 1e-4}, "objective": 0.2}]
        self.assertIsNone(hpo.sample_next(space, history, seed=1))

    def test_pick_best_and_is_better(self):
        trials = [{"objective_value": 0.1}, {"objective_value": 0.2},
                  {"objective_value": None}]
        self.assertEqual(hpo.pick_best(trials, "higher")["objective_value"], 0.2)
        self.assertEqual(hpo.pick_best(trials, "lower")["objective_value"], 0.1)
        self.assertTrue(hpo.is_better(0.3, 0.2, "higher"))
        self.assertFalse(hpo.is_better(0.1, 0.2, "higher"))

    def test_optuna_optional_fallback(self):
        # 没装 optuna 时必须明确退回内置采样，而不是报错
        if not hpo.optuna_available():
            self.assertIsNone(hpo.suggest_optuna(SPACE, [], seed=1))


class HpoSchemaTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role,profile_json,created_at)"
              " VALUES(?,?,?,?,?,?)", (UID, "hpo_user", "x", "user", "{}", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at)"
              " VALUES(?,?,?,?,?)", (PID, UID, "HPO 项目", "", db.now()))
        _experiment()

    @classmethod
    def tearDownClass(cls):
        db.purge_experiment(EID)
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("DELETE FROM users WHERE id=?", (UID,))

    def test_batch_and_trial_roundtrip(self):
        bid = db.create_run_batch(EID, 0, {}, 3, kind="hpo",
                                  space=hpo.normalize_space(SPACE),
                                  objective={"metric": "val/acc", "direction": "higher"},
                                  pruner={"metric": "val/acc", "steps": 4},
                                  max_trials=3, seed=9, uid=UID)
        batch = db.get_run_batch(bid, uid=UID)
        self.assertEqual(batch["kind"], "hpo")
        self.assertEqual(batch["space"]["batch_size"]["kind"], "discrete")
        self.assertEqual(batch["objective"]["metric"], "val/acc")
        self.assertEqual(batch["max_trials"], 3)
        for i in range(1, 4):
            db.create_hpo_trial(bid, EID, i)
        trials = db.hpo_trials(bid)
        self.assertEqual([t["trial_index"] for t in trials], [1, 2, 3])
        db.update_hpo_trial(trials[1]["id"], state="finished", params={"lr": 0.01},
                            objective_value=0.9)
        best = db.best_hpo_trial(bid, "higher")
        self.assertEqual(best["trial_index"], 2)
        self.assertEqual(best["params"], {"lr": 0.01})
        db.cancel_pending_hpo_trials(bid, "测试取消")
        self.assertTrue(all(t["state"] == "cancelled"
                            for t in db.hpo_trials(bid) if t["trial_index"] != 2))

    def test_matrix_batch_response_unchanged(self):
        # 矩阵批次不带 HPO 键，保持老前端读取习惯
        bid = db.create_run_batch(EID, 0, {"lr": [1, 2]}, 2, uid=UID)
        batch = db.get_run_batch(bid, uid=UID)
        self.assertEqual(batch["kind"], "matrix")
        self.assertNotIn("space", batch)
        self.assertNotIn("objective", batch)


class HpoApiTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        HpoSchemaTest.setUpClass()

    @classmethod
    def tearDownClass(cls):
        try:
            HpoSchemaTest.tearDownClass()
        finally:
            db.ex("DELETE FROM hpo_trials WHERE experiment_id=?", (EID,))

    def setUp(self):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"
        db.purge_experiment(EID)
        _experiment()
        db.ex("DELETE FROM hpo_trials WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM run_batches WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM conclusions WHERE project_id=?", (PID,))

    def _post(self, path, body=None):
        return self.client.post(path, json=body or {})

    def _create_hpo(self, body=None, bid_worker=None):
        payload = {"kind": "hpo", "space": SPACE, "max_trials": 3,
                   "objective": {"metric": "val/acc", "direction": "higher"}}
        payload.update(body or {})
        with mock.patch.object(runs_mod, "_hpo_worker", bid_worker or (lambda *a, **k: None)):
            return self._post("/api/experiments/%d/batches" % EID, payload)

    def test_create_hpo_batch_and_trials(self):
        r = self._create_hpo()
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        data = r.get_json()
        self.assertEqual(data["kind"], "hpo")
        self.assertEqual(data["total"], 3)
        batch = db.get_run_batch(data["batch_id"], uid=UID)
        self.assertEqual(batch["kind"], "hpo")
        self.assertEqual(len(db.hpo_trials(data["batch_id"])), 3)
        self.assertTrue(all(t["state"] == "pending"
                            for t in db.hpo_trials(data["batch_id"])))

    def test_create_hpo_defaults_objective_from_criteria(self):
        with mock.patch.object(runs_mod, "_hpo_worker", lambda *a, **k: None):
            r = self._post("/api/experiments/%d/batches" % EID,
                           {"kind": "hpo", "space": {"lr": [1e-3, 1e-4]}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()["objective"]["metric"], "val/acc")

    def test_bad_space_is_400(self):
        r = self._create_hpo({"space": {"lr": []}})
        self.assertEqual(r.status_code, 400)
        self.assertIn("取值列表为空", r.get_json()["error"])
        self.assertFalse(db.q("SELECT 1 FROM run_batches WHERE experiment_id=?", (EID,)))

    def test_second_active_hpo_is_409(self):
        self.assertEqual(self._create_hpo().status_code, 200)
        r = self._create_hpo()
        self.assertEqual(r.status_code, 409)
        self.assertIn("进行中的 HPO", r.get_json()["error"])

    def test_cancel_marks_pending_trials_cancelled(self):
        bid = self._create_hpo().get_json()["batch_id"]
        r = self._post("/api/experiments/%d/batches/%d/cancel" % (EID, bid))
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()["kind"], "hpo")
        self.assertEqual(r.get_json()["cancelled"], 3)
        self.assertEqual(db.get_run_batch(bid, uid=UID)["started"], 3)
        self.assertTrue(all(t["state"] == "cancelled"
                            for t in db.hpo_trials(bid)))

    def test_detail_returns_trials_and_best(self):
        bid = self._create_hpo().get_json()["batch_id"]
        trials = db.hpo_trials(bid)
        db.update_hpo_trial(trials[0]["id"], state="finished",
                            params={"lr": 0.001}, objective_value=0.5)
        db.update_hpo_trial(trials[1]["id"], state="finished",
                            params={"lr": 0.002}, objective_value=0.9)
        db.update_hpo_trial(trials[2]["id"], state="pruned", reason="没提升")
        r = self.client.get("/api/experiments/%d/batches/%d" % (EID, bid))
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual(len(data["trials"]), 3)
        self.assertEqual(data["best_trial_id"], trials[1]["id"])
        self.assertEqual(data["progress"]["pruned"], 1)
        best_rows = [t for t in data["trials"] if t["best"]]
        self.assertEqual(best_rows[0]["trial_index"], 2)

    def test_best_rerun_uses_best_params(self):
        bid = self._create_hpo().get_json()["batch_id"]
        trials = db.hpo_trials(bid)
        db.update_hpo_trial(trials[0]["id"], state="finished",
                            params={"lr": 0.0005, "batch_size": 64},
                            objective_value=0.95)
        seen = {}

        def fake_launch(eid, exp, host_id, uid, code, ds_ids, params, note=""):
            seen.update(params=params, eid=eid)
            return 4321, None

        with mock.patch.object(runs_mod, "_launch_adhoc_run", fake_launch):
            r = self._post("/api/experiments/%d/batches/%d/best-rerun" % (EID, bid))
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()["run_id"], 4321)
        self.assertEqual(seen["params"], {"lr": 0.0005, "batch_size": 64})

    def test_conclude_writes_conclusion(self):
        bid = self._create_hpo().get_json()["batch_id"]
        rid = db.create_run(EID, 0, "", "", uid=UID)
        trial = db.hpo_trials(bid)[0]
        db.update_hpo_trial(trial["id"], state="finished", run_id=rid,
                            params={"lr": 0.001}, objective_value=0.93)
        r = self._post("/api/experiments/%d/batches/%d/conclude" % (EID, bid))
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        cid = r.get_json()["conclusion_id"]
        c = db.q1("SELECT * FROM conclusions WHERE id=?", (cid,))
        self.assertIn("HPO", c["title"])
        self.assertIn(str(rid), c["evidence_json"])

    def test_matrix_create_response_unchanged(self):
        with mock.patch.object(runs_mod, "_batch_worker", lambda *a, **k: None):
            r = self._post("/api/experiments/%d/batches" % EID,
                           {"matrix": {"lr": [1e-3, 1e-4]}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(set(r.get_json().keys()), {"ok", "batch_id", "total"})

    def test_matrix_cancel_stops_batch(self):
        with mock.patch.object(runs_mod, "_batch_worker", lambda *a, **k: None):
            r = self._post("/api/experiments/%d/batches" % EID,
                           {"matrix": {"lr": [1e-3, 1e-4]}})
        bid = r.get_json()["batch_id"]
        c = self._post("/api/experiments/%d/batches/%d/cancel" % (EID, bid))
        self.assertEqual(c.status_code, 200, c.get_data(as_text=True))
        self.assertEqual(c.get_json()["kind"], "matrix")
        self.assertEqual(c.get_json()["cancelled"], 2)
        self.assertEqual(db.get_run_batch(bid, uid=UID)["started"], 3)


class HpoWorkerTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role,profile_json,created_at)"
              " VALUES(?,?,?,?,?,?)", (UID, "hpo_worker", "x", "user", "{}", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at)"
              " VALUES(?,?,?,?,?)", (PID, UID, "HPO worker", "", db.now()))

    @classmethod
    def tearDownClass(cls):
        db.purge_experiment(EID)
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("DELETE FROM users WHERE id=?", (UID,))

    def setUp(self):
        db.purge_experiment(EID)
        _experiment()
        db.ex("DELETE FROM hpo_trials WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM run_batches WHERE experiment_id=?", (EID,))
        db.ex("UPDATE projects SET monthly_budget=0 WHERE id=?", (PID,))
        self.seen = []

    def _fake_create(self, eid, exp, host_id, code, ds_ids=None, params=None,
                     batch_id=0, code_sha=None):
        rid = db.create_run(eid, host_id, remote_dir="", local_dir="",
                            batch_id=batch_id, params=params, uid=UID)
        db.update_run(rid, uid=UID, status="running")
        self.seen.append(dict(params or {}))
        return rid, 7, "sha", []

    def _run(self, results, max_trials=5, space=None):
        exp = db.get_experiment(EID, uid=UID)
        bid = db.create_run_batch(EID, 0, {}, max_trials, uid=UID, kind="hpo",
                                  space=space or {"lr": [1e-4, 1e-3, 1e-2]},
                                  objective={"metric": "val/acc", "direction": "higher"},
                                  pruner={"metric": "val/acc", "steps": 3},
                                  max_trials=max_trials, seed=11)
        for idx in range(1, max_trials + 1):
            db.create_hpo_trial(bid, EID, idx)
        seq = list(results)

        def fake_wait(run_id, rules, objective, uid, **kw):
            return seq.pop(0) if seq else {"status": "finished", "objective": 0.1}

        with mock.patch.object(runs_mod, "_create_run_row", self._fake_create), \
             mock.patch.object(runs_mod, "_wait_trial", fake_wait), \
             mock.patch.object(runs_mod.ssh_runner, "deploy_and_launch",
                               lambda *a, **k: None):
            runs_mod._hpo_worker(EID, bid, 0, UID, dict(CODE), [], exp)
        return bid, db.get_run_batch(bid, uid=UID)

    def test_finished_trials_record_best(self):
        bid, batch = self._run([
            {"status": "finished", "objective": 0.7},
            {"status": "finished", "objective": 0.9},
            {"status": "finished", "objective": 0.8},
        ], max_trials=3)
        trials = db.hpo_trials(bid)
        self.assertEqual([t["state"] for t in trials], ["finished"] * 3)
        self.assertEqual(batch["started"], 2)
        self.assertEqual(batch["best_trial_id"], trials[1]["id"])

    def test_prune_streak_stops_remaining_trials(self):
        bid, batch = self._run([
            {"status": "pruned", "reason": "没提升", "objective": 0.2},
            {"status": "pruned", "reason": "没提升", "objective": 0.2},
            {"status": "pruned", "reason": "没提升", "objective": 0.2},
        ], max_trials=5)
        states = [t["state"] for t in db.hpo_trials(bid)]
        self.assertEqual(states[:3], ["pruned"] * 3)
        self.assertEqual(states[3:], ["cancelled", "cancelled"])
        self.assertIn("连续 3 个 trial 被剪枝", batch["stop_reason"])

    def test_failed_trial_does_not_stop_batch(self):
        bid, batch = self._run([
            {"status": "failed", "reason": "OOM"},
            {"status": "finished", "objective": 0.6},
        ], max_trials=2)
        self.assertEqual([t["state"] for t in db.hpo_trials(bid)],
                         ["failed", "finished"])
        self.assertEqual(batch["started"], 2)

    def test_cancelled_batch_makes_no_new_runs(self):
        bid = self._create_cancelled_batch()
        exp = db.get_experiment(EID, uid=UID)
        with mock.patch.object(runs_mod, "_create_run_row", self._fake_create), \
             mock.patch.object(runs_mod.ssh_runner, "deploy_and_launch",
                               lambda *a, **k: None):
            runs_mod._hpo_worker(EID, bid, 0, UID, dict(CODE), [], exp)
        self.assertEqual(self.seen, [])
        self.assertTrue(all(t["state"] == "cancelled" for t in db.hpo_trials(bid)))
        self.assertEqual(db.get_run_batch(bid, uid=UID)["started"], 3)

    def test_matrix_cancelled_before_worker_starts(self):
        exp = db.get_experiment(EID, uid=UID)
        bid = db.create_run_batch(EID, 0, {"lr": [1e-3, 1e-4]}, 2, uid=UID)
        db.update_run_batch(bid, started=3)
        with mock.patch.object(runs_mod, "_create_run_row", self._fake_create), \
             mock.patch.object(runs_mod.ssh_runner, "deploy_and_launch",
                               lambda *a, **k: None):
            runs_mod._batch_worker(EID, bid, 0,
                                   [{"lr": 1e-3}, {"lr": 1e-4}],
                                   UID, dict(CODE), [], exp)
        self.assertEqual(self.seen, [])
        self.assertEqual(db.get_run_batch(bid, uid=UID)["started"], 3)

    def _create_cancelled_batch(self):
        bid = db.create_run_batch(EID, 0, {}, 2, uid=UID, kind="hpo",
                                  space={"lr": [1e-4, 1e-3]},
                                  objective={"metric": "val/acc", "direction": "higher"},
                                  max_trials=2, seed=3)
        for idx in (1, 2):
            db.create_hpo_trial(bid, EID, idx)
        db.update_run_batch(bid, started=3)
        return bid

    def test_budget_exhausted_stops_sampling(self):
        db.ex("UPDATE projects SET monthly_budget=1 WHERE id=?", (PID,))
        exp = db.get_experiment(EID, uid=UID)
        bid = db.create_run_batch(EID, 0, {}, 2, uid=UID, kind="hpo",
                                  space=SPACE, objective={"metric": "val/acc"},
                                  max_trials=2, seed=5)
        for idx in (1, 2):
            db.create_hpo_trial(bid, EID, idx)
        deny = {"ok": False, "reason": "本月预算不足", "amount": 100, "used": 1,
                "available": 0, "budget": 1}
        with mock.patch.object(db, "estimate_run_budget",
                               lambda *a: {"amount": 100}), \
             mock.patch.object(db, "budget_reserve", lambda *a, **k: deny), \
             mock.patch.object(runs_mod, "_create_run_row", self._fake_create):
            runs_mod._hpo_worker(EID, bid, 0, UID, dict(CODE), [], exp)
        self.assertEqual(self.seen, [])
        self.assertTrue(all(t["state"] == "cancelled" for t in db.hpo_trials(bid)))
        self.assertIn("预算不足", db.get_run_batch(bid, uid=UID)["stop_reason"])
        self.assertEqual(db.get_run_batch(bid, uid=UID)["started"], 2)


class WaitTrialTest(unittest.TestCase):
    """直接验证剪枝轮询：命中 no_improve 就停进程并返回 pruned。"""

    @classmethod
    def setUpClass(cls):
        HpoWorkerTest.setUpClass()

    @classmethod
    def tearDownClass(cls):
        HpoWorkerTest.tearDownClass()

    def setUp(self):
        db.purge_experiment(EID)
        _experiment()
        self.rid = db.create_run(EID, 0, "", "", uid=UID)
        db.update_run(self.rid, uid=UID, status="running")

    def test_no_improve_prunes(self):
        for step, value in ((0, 0.9), (10, 0.9), (20, 0.9)):
            db.add_metric(self.rid, "val/acc", value, step)
        rule = {"type": "no_improve", "metric": "val/acc", "steps": 5,
                "tol": 0.0, "direction": "max"}
        with mock.patch.object(runs_mod, "_stop_run_for_prune",
                               lambda rid: None):
            res = runs_mod._wait_trial(self.rid, [rule],
                                       {"metric": "val/acc", "direction": "higher"},
                                       UID, poll=0)
        self.assertEqual(res["status"], "pruned")
        self.assertIn("没有优于", res["reason"])


if __name__ == "__main__":
    unittest.main()
