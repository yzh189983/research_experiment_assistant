"""A2 跨 run 可比性：判定 / 分组 / 白名单 / 排除子集。"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

from core import db  # noqa: E402
from core.analysis import comparability  # noqa: E402

UID = 9521
EID = 9531
ENV = {"seed": 42, "python": "3.11.6", "gpu": "RTX 4090"}
DS = [{"name": "cifar10", "version": "v1", "hash": "aa11"}]


def _mk_run(params=None, env=None, datasets=None, sha="abcdef1234", status="finished"):
    rid = db.create_run(EID, 1, "/tmp/cmp-r", "/tmp/cmp-l", uid=UID, git_sha=sha)
    db.ex("UPDATE runs SET params_json=?, env_json=?, dataset_json=?, status=? WHERE id=?",
          (json.dumps(params or {"lr": 0.1, "batch_size": 64}),
           json.dumps(env or ENV), json.dumps(datasets if datasets is not None else DS),
           status, rid))
    return db.get_run(rid, uid=UID)


class ComparabilityTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role) VALUES(?,?,?,?)",
              (UID, "cmp_u", "x", "user"))
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("INSERT INTO experiments(id,user_id,title,innovation,criteria_locked)"
              " VALUES(?,?,?,?,?)", (EID, UID, "可比性测试", "A2", 1))

    def test_same_condition_is_comparable(self):
        runs = [_mk_run(), _mk_run()]
        out = comparability.compare(runs)
        self.assertEqual(out["level"], "ok")
        self.assertTrue(out["test_allowed"])
        self.assertEqual(out["blockers"], [])

    def test_param_diff_blocks_single_experiment_stats(self):
        runs = [_mk_run(), _mk_run(params={"lr": 0.1, "batch_size": 128})]
        out = comparability.compare(runs)
        self.assertEqual(out["level"], "blocker")
        self.assertFalse(out["test_allowed"])
        self.assertIn("param:batch_size", out["blockers"])

    def test_param_diff_only_warns_across_groups(self):
        groups = {"A": [_mk_run()], "B": [_mk_run(params={"lr": 0.1, "batch_size": 128})]}
        out = comparability.compare_groups(groups)
        self.assertEqual(out["level"], "warn")
        self.assertTrue(out["test_allowed"])
        self.assertIn("param:batch_size", out["warnings"])

    def test_whitelist_param_is_ignored(self):
        runs = [_mk_run(), _mk_run(params={"lr": 0.1, "batch_size": 128})]
        out = comparability.compare(runs, grid_whitelist={"batch_size"})
        self.assertEqual(out["level"], "ok")

    def test_seed_is_repeat_axis_not_blocker(self):
        """多 seed 重复是产品鼓励的做法，不该被判成「超参不同」而阻断比较/合并。"""
        runs = [_mk_run(params={"seed": 41}), _mk_run(params={"seed": 42}),
                _mk_run(params={"seed": 43})]
        out = comparability.compare(runs)
        self.assertEqual(out["level"], "ok")
        self.assertNotIn("param:seed", out["blockers"] + out["warnings"])

    def test_dataset_version_blocks(self):
        runs = [_mk_run(), _mk_run(datasets=[{"name": "cifar10", "version": "v2",
                                             "hash": "bb22"}])]
        out = comparability.compare(runs)
        self.assertEqual(out["level"], "blocker")
        self.assertIn("dataset:cifar10", out["blockers"])

    def test_gpu_diff_is_only_warning(self):
        runs = [_mk_run(), _mk_run(env={"seed": 42, "python": "3.11.6", "gpu": "A100"})]
        out = comparability.compare(runs)
        self.assertEqual(out["level"], "warn")
        self.assertTrue(out["test_allowed"])
        self.assertIn("gpu", out["warnings"])

    def test_within_group_mismatch_is_blocker(self):
        groups = {"A": [_mk_run(), _mk_run(params={"lr": 0.2, "batch_size": 64})],
                  "B": [_mk_run(params={"lr": 0.3, "batch_size": 64})]}
        out = comparability.compare_groups(groups)
        self.assertEqual(out["level"], "blocker")
        self.assertFalse(out["test_allowed"])

    def test_split_keeps_majority(self):
        a, b, c = _mk_run(), _mk_run(), _mk_run(params={"lr": 0.1, "batch_size": 256})
        out = comparability.split_comparable([a, b, c])
        kept = {r["id"] for r in out["kept"]}
        self.assertEqual(kept, {a["id"], b["id"]})
        self.assertEqual([e["run_id"] for e in out["excluded"]], [c["id"]])
        self.assertIn("超参", out["excluded"][0]["why"])

    def test_single_run_is_not_blocked(self):
        out = comparability.compare([_mk_run()])
        self.assertEqual(out["level"], "ok")


if __name__ == "__main__":
    unittest.main()
