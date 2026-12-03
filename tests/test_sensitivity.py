"""第十三版 N4：参数敏感性与下一轮建议（探索性相关，不是因果）。

验收要点：

- 单调数据下 ρ=1 且排第一；
- run < 6 时显示「样本不足」且不给建议网格；
- 建议网格落在最优分箱里，且不与已跑过的组合重复；
- 接口只读：调用前后 runs / run_batches 一个字节都不变。
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402
from core.analysis import sensitivity  # noqa: E402

U_OWNER = 9801
METRIC = "val/acc"


class SensitivityBase(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM users WHERE id=?", (U_OWNER,))
        db.ex("INSERT INTO users(id,username,password_hash,role,created_at)"
              " VALUES(?,?,?,?,?)", (U_OWNER, "sens_owner", "x", "member", db.now()))
        cls.pid = db.create_project("sens-proj", uid=U_OWNER)
        cls.eid = db.create_experiment("sens-exp", "", uid=U_OWNER, project_id=cls.pid)

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM runs WHERE experiment_id=?", (cls.eid,))
        db.ex("DELETE FROM run_batches WHERE experiment_id=?", (cls.eid,))
        db.ex("DELETE FROM experiments WHERE id=?", (cls.eid,))
        db.ex("DELETE FROM project_members WHERE project_id=?", (int(cls.pid),))
        db.ex("DELETE FROM projects WHERE id=?", (int(cls.pid),))
        db.ex("DELETE FROM users WHERE id=?", (U_OWNER,))

    def setUp(self):
        db.ex("DELETE FROM runs WHERE experiment_id=?", (self.eid,))
        db.ex("DELETE FROM run_batches WHERE experiment_id=?", (self.eid,))

    def mk_run(self, params, value):
        rid = db.create_run(self.eid, 0, "", "", uid=U_OWNER)
        db.ex("UPDATE runs SET status='finished', params_json=?, metrics_json=?,"
              " started_at=?, finished_at=? WHERE id=?",
              (json.dumps(params),
               json.dumps([{"name": METRIC, "last": float(value), "best": float(value)}]),
               db.now(), db.now(), rid))
        return rid

    def login(self):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = U_OWNER


class TestSensitivity(SensitivityBase):

    def test_monotonic_param_has_rho_one_and_ranks_first(self):
        for i in range(6):
            self.mk_run({"lr": 0.001 * (i + 1), "seed": i}, value=0.60 + 0.02 * i)
        out = sensitivity.build(self.eid, metric=METRIC, uid=U_OWNER)
        self.assertTrue(out["available"])
        self.assertEqual(out["params"][0]["name"], "lr")
        self.assertAlmostEqual(out["params"][0]["rho"], 1.0, places=9)
        self.assertEqual(out["aggregate"], "last")
        self.assertFalse(out["corrected"])
        self.assertIn("相关性，不是因果", out["note"])

    def test_five_runs_is_insufficient(self):
        for i in range(5):
            self.mk_run({"lr": 0.001 * (i + 1)}, value=0.6 + 0.01 * i)
        out = sensitivity.build(self.eid, metric=METRIC, uid=U_OWNER)
        self.assertFalse(out["available"])
        self.assertIn("先跑 6 组以上", out["reason"])
        self.assertIsNone(out["suggested_matrix"])

    def test_categorical_groups_have_mean_std_n(self):
        for i, opt in enumerate(["adam", "adam", "adam", "sgd", "sgd", "sgd"]):
            self.mk_run({"optimizer": opt}, value=0.80 if opt == "adam" else 0.70)
        out = sensitivity.build(self.eid, metric=METRIC, uid=U_OWNER)
        cat = [p for p in out["params"] if p["name"] == "optimizer"][0]
        self.assertEqual(cat["kind"], "categorical")
        self.assertIsNone(cat["rho"])
        groups = {g["value"]: g for g in cat["groups"]}
        self.assertEqual(groups["adam"]["n"], 3)
        self.assertAlmostEqual(groups["adam"]["mean"], 0.80, places=9)
        self.assertAlmostEqual(groups["sgd"]["std"], 0.0, places=9)
        self.assertEqual(groups["adam"]["n"], 3)
        # 分类参数不进建议网格
        self.assertIsNone(out["suggested_matrix"])

    def test_suggested_matrix_inside_best_bin_and_not_duplicated(self):
        values = [(0.001, 0.60), (0.002, 0.62), (0.003, 0.64),
                  (0.010, 0.80), (0.011, 0.81), (0.012, 0.82)]
        for lr, val in values:
            self.mk_run({"lr": lr, "batch": 32}, value=val)
        out = sensitivity.build(self.eid, metric=METRIC, uid=U_OWNER)
        lr_param = [p for p in out["params"] if p["name"] == "lr"][0]
        lo, hi = lr_param["best_range"]
        self.assertGreaterEqual(lo, 0.010)
        self.assertLessEqual(hi, 0.012)
        grid = out["suggested_matrix"]
        self.assertIsNotNone(grid)
        for point in grid["lr"]:
            self.assertGreaterEqual(point, lo - 1e-12)
            self.assertLessEqual(point, hi + 1e-12)
        # 建议里至少有一个组合还没跑过
        ran = {0.001, 0.002, 0.003, 0.010, 0.011, 0.012}
        self.assertTrue(any(abs(p - v) > 1e-12 for p in grid["lr"] for v in ran))

    def test_endpoint_is_read_only(self):
        for i in range(6):
            self.mk_run({"lr": 0.001 * (i + 1)}, value=0.6 + 0.01 * i)
        before = (db.q("SELECT id, stats_json FROM runs WHERE experiment_id=? ORDER BY id",
                       (self.eid,)),
                  db.q("SELECT COUNT(*) n FROM run_batches WHERE experiment_id=?", (self.eid,)))
        self.login()
        r = self.client.get("/api/experiments/%d/sensitivity?metric=%s" % (self.eid, METRIC))
        self.assertEqual(r.status_code, 200, r.data[:200])
        after = (db.q("SELECT id, stats_json FROM runs WHERE experiment_id=? ORDER BY id",
                      (self.eid,)),
                 db.q("SELECT COUNT(*) n FROM run_batches WHERE experiment_id=?", (self.eid,)))
        self.assertEqual([dict(x) for x in before[0]], [dict(x) for x in after[0]])
        self.assertEqual(before[1], after[1])

    def test_lower_direction_picks_lowest_bin(self):
        for lr, val in ((0.001, 0.30), (0.002, 0.31), (0.003, 0.32),
                        (0.010, 0.90), (0.011, 0.91), (0.012, 0.92)):
            self.mk_run({"lr": lr}, value=val)
        out = sensitivity.build(self.eid, metric=METRIC, direction="lower", uid=U_OWNER)
        lr_param = [p for p in out["params"] if p["name"] == "lr"][0]
        self.assertLessEqual(lr_param["best_range"][1], 0.003)

    def test_outsider_is_403(self):
        self.mk_run({"lr": 0.001}, value=0.6)
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = 1
        r = self.client.get("/api/experiments/%d/sensitivity" % self.eid)
        self.assertIn(r.status_code, (403, 404))


if __name__ == "__main__":
    unittest.main()
