"""第十三版 N7：跨实验合并（meta）。

验收要点：

- 至少 2 个实验才能合并，k=1 直接 400；
- 合并前强制可比性检查，不可比时 409 + 具体差异因素，不给合并数字；
- 单个实验样本不足时跳过并在结果里说明，不静默丢；
- 只读：合并前后 runs 不变化。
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
from core.analysis import meta  # noqa: E402

U_OWNER = 9901
METRIC = "val/acc"
DS = [{"name": "coco", "version": "v1", "hash": "h1"}]


class MetaBase(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM users WHERE id=?", (U_OWNER,))
        db.ex("INSERT INTO users(id,username,password_hash,role,created_at)"
              " VALUES(?,?,?,?,?)", (U_OWNER, "meta_owner", "x", "member", db.now()))
        cls.pid = db.create_project("meta-proj", uid=U_OWNER)
        cls.other_pid = db.create_project("meta-other", uid=U_OWNER)
        cls.e1 = db.create_experiment("meta-a", "", uid=U_OWNER, project_id=cls.pid)
        cls.e2 = db.create_experiment("meta-b", "", uid=U_OWNER, project_id=cls.pid)
        cls.e3 = db.create_experiment("meta-c", "", uid=U_OWNER, project_id=cls.pid)
        cls.e_out = db.create_experiment("meta-out", "", uid=U_OWNER, project_id=cls.other_pid)

    @classmethod
    def tearDownClass(cls):
        for eid in (cls.e1, cls.e2, cls.e3, cls.e_out):
            db.ex("DELETE FROM runs WHERE experiment_id=?", (eid,))
            db.ex("DELETE FROM experiments WHERE id=?", (eid,))
        for pid in (cls.pid, cls.other_pid):
            db.ex("DELETE FROM project_members WHERE project_id=?", (int(pid),))
            db.ex("DELETE FROM projects WHERE id=?", (int(pid),))
        db.ex("DELETE FROM users WHERE id=?", (U_OWNER,))

    def setUp(self):
        for eid in (self.e1, self.e2, self.e3, self.e_out):
            db.ex("DELETE FROM runs WHERE experiment_id=?", (eid,))

    def mk(self, eid, values, params=None, datasets=None, env=None):
        out = []
        for v in values:
            rid = db.create_run(eid, 0, "", "", uid=U_OWNER)
            db.ex("UPDATE runs SET status='finished', params_json=?, dataset_json=?,"
                  " env_json=?, metrics_json=?, started_at=?, finished_at=? WHERE id=?",
                  (json.dumps(params or {"lr": 0.01}), json.dumps(datasets or DS),
                   json.dumps(env or {"python": "3.10", "torch": "2.1", "gpu": "A100"}),
                   json.dumps([{"name": METRIC, "last": v, "best": v}]),
                   db.now(), db.now(), rid))
            out.append(rid)
        return out

    def ids(self, eid):
        return sorted(r["id"] for r in db.list_runs(eid, uid=U_OWNER))

    def login(self):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = U_OWNER
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"


class TestMetaMerge(MetaBase):

    def test_two_experiments_merge(self):
        self.mk(self.e1, [0.70, 0.72, 0.71, 0.73, 0.80, 0.82, 0.81, 0.83])
        self.mk(self.e2, [0.60, 0.62, 0.61, 0.70, 0.72, 0.71])
        ids1, ids2 = self.ids(self.e1), self.ids(self.e2)
        a1, b1 = ids1[:4], ids1[4:]
        a2, b2 = ids2[:3], ids2[3:]
        groups = {"A": [{"experiment_id": self.e1, "run_ids": a1},
                        {"experiment_id": self.e2, "run_ids": a2}],
                  "B": [{"experiment_id": self.e1, "run_ids": b1},
                        {"experiment_id": self.e2, "run_ids": b2}]}
        out = meta.merge(self.pid, METRIC, groups, uid=U_OWNER)
        self.assertEqual(out["status"], 200, out)
        self.assertTrue(out["available"], out.get("reason"))
        self.assertEqual(out["k"], 2)
        self.assertGreater(out["d"], 0)
        self.assertLess(out["ci"][0], out["d"])
        self.assertGreaterEqual(out["i2"], 0.0)
        self.assertEqual(out["method"], "fixed-effect")
        self.assertEqual([x["id"] for x in out["experiments"]], [self.e1, self.e2])
        self.assertIn("comparability", out)

    def test_single_experiment_rejected(self):
        ids = self.mk(self.e1, [0.70, 0.72, 0.80, 0.82])
        out = meta.merge(self.pid, METRIC,
                         {"A": [{"experiment_id": self.e1, "run_ids": ids[:2]}],
                          "B": [{"experiment_id": self.e1, "run_ids": ids[2:]}]},
                         uid=U_OWNER)
        self.assertEqual(out["status"], 400)
        self.assertIn("至少需要 2 个实验", out["error"])

    def test_incomparable_returns_409_with_factors(self):
        self.mk(self.e1, [0.70, 0.72, 0.80, 0.82])
        self.mk(self.e2, [0.60, 0.62, 0.70, 0.72],
                datasets=[{"name": "coco", "version": "v2", "hash": "h2"}])
        ids1, ids2 = self.ids(self.e1), self.ids(self.e2)
        a1, b1 = ids1[:2], ids1[2:]
        a2, b2 = ids2[:2], ids2[2:]
        out = meta.merge(self.pid, METRIC,
                         {"A": [{"experiment_id": self.e1, "run_ids": a1},
                                {"experiment_id": self.e2, "run_ids": a2}],
                          "B": [{"experiment_id": self.e1, "run_ids": b1},
                                {"experiment_id": self.e2, "run_ids": b2}]},
                         uid=U_OWNER)
        self.assertEqual(out["status"], 409)
        keys = [f["key"] for f in out["comparability"]["factors"] if not f["ok"]]
        self.assertIn("dataset:coco", keys)
        self.assertNotIn("d", out)          # 不给合并数字

    def test_small_experiment_is_skipped_not_dropped(self):
        self.mk(self.e1, [0.70, 0.72, 0.80, 0.82])
        self.mk(self.e2, [0.75])            # 只有 1 个 run
        ids1 = self.ids(self.e1)
        a1, b1 = ids1[:2], ids1[2:]
        only = self.ids(self.e2)
        out = meta.merge(self.pid, METRIC,
                         {"A": [{"experiment_id": self.e1, "run_ids": a1},
                                {"experiment_id": self.e2, "run_ids": only}],
                          "B": [{"experiment_id": self.e1, "run_ids": b1},
                                {"experiment_id": self.e2, "run_ids": only}]},
                         uid=U_OWNER)
        self.assertEqual(out["status"], 200)
        self.assertFalse(out["available"])
        self.assertEqual([x["id"] for x in out["skipped"]], [self.e2])

    def test_foreign_experiment_is_400(self):
        ids = self.mk(self.e_out, [0.7, 0.8])
        out = meta.merge(self.pid, METRIC,
                         {"A": [{"experiment_id": self.e_out, "run_ids": ids}],
                          "B": [{"experiment_id": self.e1}]}, uid=U_OWNER)
        self.assertEqual(out["status"], 400)

    def test_direction_lower_flips_sign(self):
        self.mk(self.e1, [0.70, 0.72, 0.80, 0.82])
        self.mk(self.e2, [0.60, 0.62, 0.70, 0.72])
        ids1, ids2 = self.ids(self.e1), self.ids(self.e2)
        a1, b1 = ids1[:2], ids1[2:]
        a2, b2 = ids2[:2], ids2[2:]
        groups = {"A": [{"experiment_id": self.e1, "run_ids": a1},
                        {"experiment_id": self.e2, "run_ids": a2}],
                  "B": [{"experiment_id": self.e1, "run_ids": b1},
                        {"experiment_id": self.e2, "run_ids": b2}]}
        up = meta.merge(self.pid, METRIC, groups, uid=U_OWNER)
        down = meta.merge(self.pid, METRIC, groups, direction="lower", uid=U_OWNER)
        self.assertLess(down["d"], 0)
        self.assertAlmostEqual(up["d"], -down["d"], places=9)

    def test_merge_does_not_write(self):
        self.mk(self.e1, [0.70, 0.72, 0.80, 0.82])
        self.mk(self.e2, [0.60, 0.62, 0.70, 0.72])
        before = [dict(r) for r in db.q(
            "SELECT id, stats_json, status FROM runs WHERE experiment_id IN (?,?) ORDER BY id",
            (self.e1, self.e2))]
        ids1, ids2 = self.ids(self.e1), self.ids(self.e2)
        a1, b1 = ids1[:2], ids1[2:]
        a2, b2 = ids2[:2], ids2[2:]
        meta.merge(self.pid, METRIC,
                   {"A": [{"experiment_id": self.e1, "run_ids": a1},
                          {"experiment_id": self.e2, "run_ids": a2}],
                    "B": [{"experiment_id": self.e1, "run_ids": b1},
                          {"experiment_id": self.e2, "run_ids": b2}]}, uid=U_OWNER)
        after = [dict(r) for r in db.q(
            "SELECT id, stats_json, status FROM runs WHERE experiment_id IN (?,?) ORDER BY id",
            (self.e1, self.e2))]
        self.assertEqual(before, after)


class TestMetaApi(MetaBase):

    def test_api_409_returns_comparability(self):
        self.mk(self.e1, [0.70, 0.72, 0.80, 0.82])
        self.mk(self.e2, [0.60, 0.62, 0.70, 0.72],
                datasets=[{"name": "coco", "version": "v2", "hash": "h2"}])
        ids1, ids2 = self.ids(self.e1), self.ids(self.e2)
        a1, b1 = ids1[:2], ids1[2:]
        a2, b2 = ids2[:2], ids2[2:]
        self.login()
        r = self.client.post("/api/projects/%d/meta" % self.pid, json={
            "metric": METRIC,
            "groups": {"A": [{"experiment_id": self.e1, "run_ids": a1},
                             {"experiment_id": self.e2, "run_ids": a2}],
                       "B": [{"experiment_id": self.e1, "run_ids": b1},
                             {"experiment_id": self.e2, "run_ids": b2}]},
        })
        self.assertEqual(r.status_code, 409)
        body = r.get_json()
        self.assertIn("comparability", body)
        self.assertNotIn("d", body)


if __name__ == "__main__":
    unittest.main()
