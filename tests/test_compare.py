"""E8 跨实验对比：聚合 / 可比性检查 / 接口 / CSV / 页面 / 权限。"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402
from core.infra import auth  # noqa: E402

U1 = 9421                 # 实验主人
U2 = 9422                 # 另一个账号（私有实验的主人）
E1 = 9431                 # seed 42 / 数据集 v1 / 2 个 finished run
E6 = 9432                 # 与 E1 完全同环境 → 应当「可以直接比较」
E2 = 9433                 # seed 7 / 数据集 v2 / 缺 acc 指标
E3 = 9434                 # 属于 U2，U1 无权访问
E7 = 9435                 # 与 E8 同环境，但 env 里没记 GPU（不该因此判不可比）
E8 = 9436
PW = "cmp-pw-123"
ENV_SAME = {"seed": 42, "python": "3.11.6", "gpu": "RTX 4090"}
ENV_NOGPU = {"seed": 42, "python": "3.11.6"}


def _mk_exp(eid, uid, title):
    db.ex("DELETE FROM experiments WHERE id=?", (eid,))
    db.ex("INSERT INTO experiments(id,user_id,title,innovation) VALUES(?,?,?,?)",
          (eid, uid, title, "对比测试"))


def _mk_run(eid, uid, env, sha="abcdef1234", datasets=None, finished=True):
    rid = db.create_run(eid, 1, "/tmp/cmp-remote", "/tmp/cmp-local", uid=uid, git_sha=sha)
    db.ex("UPDATE runs SET env_json=?, dataset_json=?, status=?, finished_at=? WHERE id=?",
          (json.dumps(env), json.dumps(datasets or []),
           "finished" if finished else "failed", db.now(), rid))
    return rid


class CompareExperimentsTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        for uid, name in ((U1, "cmp_u1"), (U2, "cmp_u2")):
            db.ex("DELETE FROM users WHERE id=?", (uid,))
            db.ex("INSERT INTO users(id,username,password_hash,role,profile_json,created_at)"
                  " VALUES(?,?,?,?,?,?)",
                  (uid, name, auth.hash_password(PW), "member", "{}", db.now()))
        for eid in (E1, E6, E2, E3, E7, E8):
            db.purge_experiment(eid)
        _mk_exp(E1, U1, "对比甲")
        _mk_exp(E6, U1, "对比乙")
        _mk_exp(E2, U1, "对比丙")
        _mk_exp(E3, U2, "别人的私有实验")
        _mk_exp(E7, U1, "未记录 GPU 甲")
        _mk_exp(E8, U1, "未记录 GPU 乙")

        ds1 = [{"name": "cifar10", "version": "v1", "hash": "h1"}]
        ds2 = [{"name": "cifar10", "version": "v2", "hash": "h2"}]
        # E1：两个 finished run，loss 1.0 / 0.8，acc 0.70 / 0.80
        r1 = _mk_run(E1, U1, ENV_SAME, datasets=ds1)
        db.add_metric(r1, "loss", 1.0, step=1)
        db.add_metric(r1, "loss", 0.9, step=2)
        db.add_metric(r1, "acc", 0.70, step=2)
        r2 = _mk_run(E1, U1, ENV_SAME, datasets=ds1)
        db.add_metric(r2, "loss", 0.8, step=1)
        db.add_metric(r2, "acc", 0.80, step=1)
        # E6：同环境同数据，只有 loss
        r3 = _mk_run(E6, U1, ENV_SAME, datasets=ds1)
        db.add_metric(r3, "loss", 1.2, step=1)
        db.add_metric(r3, "acc", 0.60, step=1)
        r4 = _mk_run(E6, U1, ENV_SAME, datasets=ds1)
        db.add_metric(r4, "loss", 1.1, step=1)
        db.add_metric(r4, "acc", 0.65, step=1)
        # E2：seed / 数据版本都不同，且只有 loss
        r5 = _mk_run(E2, U1, {"seed": 7, "python": "3.11.6", "gpu": "RTX 4090"},
                     sha="ffff999999", datasets=ds2)
        db.add_metric(r5, "loss", 0.6, step=1)
        # E7 / E8：环境字段里没有 gpu，其余一致
        r7 = _mk_run(E7, U1, ENV_NOGPU, datasets=ds1)
        db.add_metric(r7, "loss", 0.50, step=1)
        r8 = _mk_run(E8, U1, ENV_NOGPU, datasets=ds1)
        db.add_metric(r8, "loss", 0.40, step=1)
        # E3：别人的实验，带一组更低的指标（越权访问时不能出现）
        r6 = _mk_run(E3, U2, ENV_SAME, datasets=ds1)
        db.add_metric(r6, "loss", 0.1, step=1)

        cls.client.post("/login", data={"username": "cmp_u1", "password": PW},
                        headers={"Origin": "https://localhost"})

    @classmethod
    def tearDownClass(cls):
        for eid in (E1, E6, E2, E3, E7, E8):
            db.purge_experiment(eid)
        for uid in (U1, U2):
            db.ex("DELETE FROM users WHERE id=?", (uid,))

    # ---------- 聚合 ----------
    def test_aggregate_mean_std(self):
        cmp = db.compare_experiments([E1, E6], uid=U1)
        a = cmp["experiments"][0]["metrics"]["loss"]
        self.assertEqual(a["n"], 2)
        # r1 的最终值取最后一次写入的 0.9（step=2），r2 是 0.8
        self.assertAlmostEqual(a["mean"], 0.85, places=6)
        self.assertAlmostEqual(a["std"], 0.070711, places=5)
        self.assertAlmostEqual(a["median"], 0.85, places=6)
        self.assertAlmostEqual(a["max"], 0.9, places=6)
        self.assertAlmostEqual(a["min"], 0.8, places=6)

    def test_single_run_has_no_std(self):
        cmp = db.compare_experiments([E1, E2], uid=U1)
        c = [it for it in cmp["experiments"] if it["id"] == E2][0]
        self.assertEqual(c["metrics"]["loss"]["n"], 1)
        self.assertEqual(c["metrics"]["loss"]["std"], 0)

    def test_metric_union_and_missing(self):
        cmp = db.compare_experiments([E1, E2], uid=U1)
        self.assertEqual(sorted(cmp["metric_names"]), ["acc", "loss"])
        self.assertIn("acc", cmp["missing"])
        self.assertEqual(cmp["missing"]["acc"], [E2])
        self.assertTrue(any("只在部分实验里出现" in w for w in cmp["warnings"]))

    def test_series_comes_from_rep_run(self):
        cmp = db.compare_experiments([E1, E6], uid=U1)
        first = cmp["experiments"][0]
        self.assertEqual(first["rep_run_id"], max(
            r["id"] for r in db.q("SELECT id FROM runs WHERE experiment_id=?", (E1,))))
        self.assertEqual(len(first["series"]["loss"]), 1)   # 代表 run 只有 1 个点

    # ---------- 可比性 ----------
    def test_same_env_is_comparable(self):
        cmp = db.compare_experiments([E1, E6], uid=U1)
        self.assertTrue(cmp["comparable"], cmp["warnings"])
        self.assertEqual(cmp["warnings"], [])
        self.assertTrue(all(c["ok"] for c in cmp["checks"]))

    def test_seed_and_dataset_mismatch_block(self):
        cmp = db.compare_experiments([E1, E2], uid=U1)
        self.assertFalse(cmp["comparable"])
        checks = {c["key"]: c for c in cmp["checks"]}
        self.assertFalse(checks["seed"]["ok"])
        self.assertIn("seed 不同", checks["seed"]["note"])
        self.assertFalse(checks["dataset"]["ok"])
        self.assertIn("cifar10", checks["dataset"]["detail"])
        self.assertFalse(checks["git_sha"]["ok"])
        self.assertEqual(checks["git_sha"]["severity"], "info")   # 代码不同不算阻断

    def test_missing_env_field_does_not_block(self):
        """两边都没记 GPU 时，这一项应标「未记录」而不是「不可比」。"""
        cmp = db.compare_experiments([E7, E8], uid=U1)
        self.assertTrue(cmp["comparable"], cmp["warnings"])
        checks = {c["key"]: c for c in cmp["checks"]}
        self.assertTrue(checks["gpu"]["ok"])
        self.assertTrue(checks["gpu"]["unchecked"])
        self.assertEqual(checks["gpu"]["detail"][str(E7)], "")
        # 有值但不同仍然阻断
        mism = db.compare_experiments([E1, E2], uid=U1)
        self.assertFalse({c["key"]: c for c in mism["checks"]}["gpu"]["unchecked"])

    # ---------- 参数与权限 ----------
    def test_rejects_wrong_count(self):
        self.assertIsNone(db.compare_experiments([E1], uid=U1))
        self.assertIsNone(db.compare_experiments([], uid=U1))
        self.assertIsNone(db.compare_experiments([E1, E6, E2, E3, E1, E6], uid=U1))

    def test_foreign_experiment_looks_missing(self):
        self.assertIsNone(db.compare_experiments([E1, E3], uid=U1))

    # ---------- 接口 ----------
    def test_api_json(self):
        r = self.client.get("/api/experiments/compare?ids=%d,%d" % (E1, E6))
        self.assertEqual(r.status_code, 200)
        j = r.get_json()
        self.assertEqual([it["id"] for it in j["experiments"]], [E1, E6])
        self.assertTrue(j["comparable"])
        self.assertIn("loss", j["metric_names"])

    def test_api_rejects_single_id(self):
        r = self.client.get("/api/experiments/compare?ids=%d" % E1)
        self.assertEqual(r.status_code, 400)
        self.assertIn("2–5", r.get_json()["error"])

    def test_api_hides_foreign_experiment(self):
        r = self.client.get("/api/experiments/compare?ids=%d,%d" % (E1, E3))
        self.assertEqual(r.status_code, 400)

    def test_csv_export(self):
        r = self.client.get("/api/experiments/compare.csv?ids=%d,%d" % (E1, E2))
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/csv", r.headers["Content-Type"])
        text = r.data.decode("utf-8-sig")
        lines = [ln for ln in text.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 3)            # 表头 + 2 行
        self.assertIn("loss 均值", lines[0])
        self.assertIn("acc run 数", lines[0])
        self.assertIn("对比甲", lines[1])
        self.assertIn("compare-", r.headers["Content-Disposition"])

    def test_csv_requires_login(self):
        anon = app_module.app.test_client()
        r = anon.get("/api/experiments/compare.csv?ids=%d,%d" % (E1, E6))
        self.assertIn(r.status_code, (301, 302, 401, 403))

    # ---------- 页面 ----------
    def test_page_renders(self):
        r = self.client.get("/compare?ids=%d,%d" % (E1, E6))
        self.assertEqual(r.status_code, 200)
        body = r.data.decode("utf-8")
        self.assertIn("跨实验对比", body)
        self.assertIn("可以直接比较", body)
        self.assertIn("/api/experiments/compare.csv?ids=%d,%d" % (E1, E6), body)

    def test_page_marks_unrecorded_check(self):
        r = self.client.get("/compare?ids=%d,%d" % (E7, E8))
        self.assertEqual(r.status_code, 200)
        body = r.data.decode("utf-8")
        self.assertIn("可以直接比较", body)
        self.assertIn("未记录", body)

    def test_page_picker_without_ids(self):
        r = self.client.get("/compare")
        self.assertEqual(r.status_code, 200)
        self.assertIn("开始对比", r.data.decode("utf-8"))

    def test_page_hides_foreign_experiment(self):
        r = self.client.get("/compare?ids=%d,%d" % (E1, E3))
        self.assertEqual(r.status_code, 404)
        self.assertNotIn("别人的私有实验".encode(), r.data)


if __name__ == "__main__":
    unittest.main()
