"""第二十二版 J3：消融批次与消融表。

覆盖：
- base / variants / seeds 校验（未给 base、变体重名、变体为空 → 400）；
- 1 基线 + 3 变体 × 2 seed → 8 个 run，params 合并、同组 seed 一致；
- 消融表固定列 / Δ（按主指标方向）/ n=1 不给 CI；失败 / 缺失 / 无基线行仍保留；
- 取消未启动 run 与 matrix 一致；
- 报告 / 论文素材包带消融表；没有消融批次时输出不变。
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
from core.analysis import ablation, paper_kit, report  # noqa: E402
from web import runs as runs_mod  # noqa: E402

UID, PID, EID = 881001, 881002, 881003


class AblationTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("INSERT OR REPLACE INTO users(id,username,password_hash,role,created_at) "
              "VALUES(?,?,?,?,?)", (UID, "abl_u", "x", "member", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
              "VALUES(?,?,?,?,?)", (PID, UID, "J3 消融项目", "", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, UID, "owner", db.now()))
        cls.host_id = db.ensure_local_host(UID)
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
              "exec_target,default_host_id,created_at,criteria_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
              (EID, UID, PID, "J3 消融实验", "x" * 20, "done", "local",
               cls.host_id, db.now(),
               json.dumps({"success": [{"metric": "val/acc", "op": ">=",
                                        "threshold": 0.7}]})))
        db.ex("UPDATE experiments SET code_json=? WHERE id=?",
              (json.dumps({"entry": "main.py",
                           "files": [{"path": "main.py", "content": "print(1)\n"}]}), EID))
        with cls.client.session_transaction() as sess:
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        cls.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def setUp(self):
        self._ctx = config_ctx()
        self._ctx.__enter__()
        self._cleanup()

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def _cleanup(self):
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM run_batches WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM metrics WHERE run_id NOT IN (SELECT id FROM runs)")
        db.ex("DELETE FROM events WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM audit_log WHERE experiment_id=?", (EID,))

    def _cfg(self, seeds=1):
        return {
            "base": {"USE_STANDARDIZE": True, "USE_CLASS_WEIGHT": True},
            "variants": [
                {"name": "w/o 特征标准化", "params": {"USE_STANDARDIZE": False}},
                {"name": "w/o 类别加权", "params": {"USE_CLASS_WEIGHT": False}},
                {"name": "w/o 两者", "params": {"USE_STANDARDIZE": False,
                                             "USE_CLASS_WEIGHT": False}},
            ],
            "seeds": seeds,
        }

    def _fake_deploy(self, run_id, host_id, eid, code, seed=None, params=None,
                     purpose="full", files_dir=None):
        params = params or {}
        acc = 0.80
        if not str(params.get("USE_STANDARDIZE", True)).lower() in ("1", "true", "yes"):
            acc -= 0.03
        if not str(params.get("USE_CLASS_WEIGHT", True)).lower() in ("1", "true", "yes"):
            acc += 0.02
        db.update_run(run_id, status="finished", started_at=db.now() - 12,
                      finished_at=db.now(),
                      env_json=json.dumps({"seed": int(seed)}),
                      metrics_json=json.dumps([
                          {"name": "val/acc", "last": round(acc, 4),
                           "best": round(acc, 4), "points": 5}]))

    def _create_via_api(self, payload):
        calls = []

        class FakeThread:
            def __init__(self, target=None, args=(), kwargs=None, **kw):
                calls.append((target, args, kwargs or {}))

            def start(self):
                pass

        with mock.patch.object(runs_mod.threading, "Thread", FakeThread), \
                mock.patch.object(runs_mod.ssh_runner, "deploy_and_launch",
                                  side_effect=self._fake_deploy):
            r = self.client.post("/api/experiments/%s/batches" % EID, json=payload)
            if r.status_code == 200 and calls:
                target, args, kwargs = calls[-1]
                target(*args, **kwargs)
            return r

    def test_validation(self):
        bad = [
            {"kind": "ablation", "variants": [{"name": "a", "params": {}}]},
            {"kind": "ablation", "base": {}, "variants": [{"name": "a", "params": {}}]},
            {"kind": "ablation", "base": {"x": 1}, "variants": []},
            {"kind": "ablation", "base": {"x": 1},
             "variants": [{"name": "dup", "params": {"x": 2}},
                          {"name": "dup", "params": {"x": 3}}]},
            {"kind": "ablation", "base": {"x": 1}, "seeds": 10,
             "variants": [{"name": "a", "params": {"x": 2}}]},
        ]
        for payload in bad:
            r = self._create_via_api(payload)
            self.assertEqual(r.status_code, 400, payload)
        # 变体太多 / seeds 太大超过 24
        many = {"kind": "ablation", "base": {"x": 1}, "seeds": 9,
                "variants": [{"name": "v%d" % i, "params": {"x": i}} for i in range(3)]}
        r = self._create_via_api(many)
        self.assertEqual(r.status_code, 400)

    def test_expand_contract(self):
        cfg = ablation.normalize_config(self._cfg(seeds=2))
        self.assertEqual(cfg["size"], 2)
        self.assertEqual(len(cfg["seeds"]), 2)
        self.assertEqual(len(set(cfg["seeds"])), 2)
        combos = ablation.expand(cfg)
        self.assertEqual(len(combos), 8)
        by_name = {}
        for c in combos:
            by_name.setdefault(c["name"], []).append(c)
        self.assertEqual(len(by_name["完整模型"]), 2)
        for c in combos:
            if c["name"] == "w/o 特征标准化":
                self.assertFalse(c["params"]["USE_STANDARDIZE"])
                self.assertTrue(c["params"]["USE_CLASS_WEIGHT"])
            if c["name"] == "w/o 两者":
                self.assertFalse(c["params"]["USE_STANDARDIZE"])
                self.assertFalse(c["params"]["USE_CLASS_WEIGHT"])
        # 同一组 seeds 被所有变体共用
        self.assertEqual(sorted(x["seed"] for x in by_name["完整模型"]),
                         sorted(x["seed"] for x in by_name["w/o 类别加权"]))

    def test_batch_creates_8_runs_and_table(self):
        r = self._create_via_api({"kind": "ablation", "host_id": self.host_id,
                                  **self._cfg(seeds=2)})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        data = r.get_json()
        self.assertEqual(data["kind"], "ablation")
        self.assertEqual(data["total"], 8)
        bid = data["batch_id"]
        runs = [dict(x) for x in db.q(
            "SELECT * FROM runs WHERE batch_id=? ORDER BY id", (bid,))]
        self.assertEqual(len(runs), 8)
        self.assertEqual(len({x["id"] for x in runs}), 8)
        for run in runs:
            meta = json.loads(run["ablation_json"] or "{}")
            self.assertIn(meta.get("variant"), ("完整模型", "w/o 特征标准化",
                                                "w/o 类别加权", "w/o 两者"))
            self.assertIn(meta.get("role"), ("base", "variant"))
            params = json.loads(run["params_json"] or "{}")
            if meta["variant"] == "w/o 两者":
                self.assertIs(params["USE_STANDARDIZE"], False)
                self.assertIs(params["USE_CLASS_WEIGHT"], False)
        # 同 seed 约束：每个 seed 组里 4 个 run 用同一个 seed
        envs = [json.loads(x["env_json"] or "{}").get("seed") for x in runs]
        self.assertEqual(len(set(envs)), 2)
        seeds = set(envs)
        self.assertEqual(len(ablation.normalize_config(
            self._cfg(seeds=2))["seeds"]), len(seeds))

        table = ablation.table_for_batch(bid)
        self.assertEqual(len(table["rows"]), 4)
        self.assertTrue(table["has_base"])
        self.assertEqual(table["metric"], "val/acc")
        rows = {x["variant"]: x for x in table["rows"]}
        base = rows["完整模型"]
        self.assertAlmostEqual(base["mean"], 0.8, places=4)
        self.assertEqual(base["delta"], 0.0)
        self.assertIsNone(base["ci95"])       # n=2 < 3 不给 CI
        self.assertAlmostEqual(rows["w/o 特征标准化"]["delta"], -0.03, places=4)
        self.assertAlmostEqual(rows["w/o 类别加权"]["delta"], 0.02, places=4)
        self.assertAlmostEqual(rows["w/o 两者"]["delta"], -0.01, places=4)
        self.assertIsNotNone(rows["w/o 类别加权"]["within_noise"])
        # 固定列都在
        for row in table["rows"]:
            for key in ("variant", "n", "mean", "std", "delta", "ci95", "cost",
                        "status", "status_label"):
                if key == "cost":
                    self.assertTrue("cost_delta" in row)
                else:
                    self.assertIn(key, row)

        # 报告 / 素材包带消融表
        rep = report.build(EID)
        md = report.markdown(rep)
        self.assertIn("消融表", md)
        self.assertIn("w/o 特征标准化", md)
        self.assertIn("相对完整模型的 Δ", md)
        _, files = paper_kit.build(EID)
        self.assertIn("tables/tab_ablation.tex", files)
        tex = files["tables/tab_ablation.tex"].decode("utf-8")
        self.assertIn("w/o 特征标准化", tex)
        self.assertIn("Ablation batch", tex)

    def test_missing_failed_and_no_baseline_rows(self):
        r = self._create_via_api({"kind": "ablation", "host_id": self.host_id,
                                  **self._cfg(seeds=1)})
        bid = r.get_json()["batch_id"]
        runs = [dict(x) for x in db.q(
            "SELECT * FROM runs WHERE batch_id=? ORDER BY id", (bid,))]
        by_var = {}
        for x in runs:
            by_var[json.loads(x["ablation_json"])["variant"]] = x
        # 删除一个变体 run（缺失），失败一个变体 run
        db.ex("DELETE FROM runs WHERE id=?", (by_var["w/o 两者"]["id"],))
        db.ex("UPDATE runs SET status='failed' WHERE id=?",
              (by_var["w/o 特征标准化"]["id"],))
        table = ablation.table_for_batch(bid)
        rows = {x["variant"]: x for x in table["rows"]}
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows["w/o 两者"]["status"], "missing")
        self.assertEqual(rows["w/o 两者"]["n"], 0)
        self.assertIsNone(rows["w/o 两者"]["delta"])
        self.assertEqual(rows["w/o 特征标准化"]["status"], "failed")
        self.assertIsNone(rows["w/o 特征标准化"]["delta"])
        self.assertIn("缺失", rows["w/o 两者"]["status_label"])
        self.assertIn("失败", rows["w/o 特征标准化"]["status_label"])

        # 基线失败 → Δ 不计算并明确「无基线，不计算 Δ」
        db.ex("UPDATE runs SET status='failed' WHERE id=?", (by_var["完整模型"]["id"],))
        table2 = ablation.table_for_batch(bid)
        self.assertFalse(table2["has_base"])
        self.assertIn("无基线", table2["note"])
        for row in table2["rows"]:
            if row["role"] != "base":
                self.assertIsNone(row["delta"])
        md = report.markdown(report.build(EID))
        self.assertIn("无基线", md)

        # 全部 run 缺失 → 空状态
        db.ex("DELETE FROM runs WHERE batch_id=?", (bid,))
        table3 = ablation.table_for_batch(bid)
        self.assertTrue(table3["empty"])
        self.assertIn("全部变体缺失或失败", table3["note"])
        self.assertEqual(len(table3["rows"]), 4)

    def test_compare_page_shows_ablation_table(self):
        EID2 = 881004
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID2,))
        db.ex("DELETE FROM experiments WHERE id=?", (EID2,))
        db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
              "exec_target,default_host_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
              (EID2, UID, PID, "J3 对比实验", "x" * 20, "done", "local",
               self.host_id, db.now()))
        try:
            r = self._create_via_api({"kind": "ablation", "host_id": self.host_id,
                                      **self._cfg(seeds=1)})
            self.assertEqual(r.status_code, 200)
            r = self.client.get("/compare?ids=%s,%s" % (EID, EID2))
            self.assertEqual(r.status_code, 200)
            html = r.get_data(as_text=True)
            self.assertIn("消融表", html)
            self.assertIn("w/o 特征标准化", html)
            self.assertIn("相对完整模型的 Δ", html)
        finally:
            db.ex("DELETE FROM runs WHERE experiment_id=?", (EID2,))
            db.ex("DELETE FROM experiments WHERE id=?", (EID2,))

    def test_cancel_and_no_ablation_report_unchanged(self):
        cfg = ablation.normalize_config(self._cfg(seeds=1))
        bid = db.create_run_batch(EID, self.host_id, cfg, 4, kind="ablation",
                                  variants=cfg)
        r = self.client.post("/api/experiments/%s/batches/%s/cancel" % (EID, bid),
                             json={})
        self.assertEqual(r.status_code, 200)
        info = r.get_json()
        self.assertEqual(info["kind"], "ablation")
        self.assertEqual(info["cancelled"], 4)
        row = db.q1("SELECT started, stop_reason FROM run_batches WHERE id=?", (bid,))
        self.assertEqual(int(row["started"]), 3)
        # 新批次里没有 run 时消融表仍返回配置中的变体行（不静默消失）
        table = ablation.table_for_batch(bid)
        self.assertEqual(len(table["rows"]), 4)
        self.assertTrue(table["empty"])
        # 未创建任何消融批次时，报告与素材包不出现消融表
        db.ex("DELETE FROM run_batches WHERE experiment_id=?", (EID,))
        md = report.markdown(report.build(EID))
        self.assertNotIn("消融表", md)
        _, files = paper_kit.build(EID)
        self.assertNotIn("tables/tab_ablation.tex", files)


class config_ctx:
    def __enter__(self):
        import config
        self._ctx = config.as_user(UID)
        return self._ctx.__enter__()

    def __exit__(self, *exc):
        return self._ctx.__exit__(*exc)


if __name__ == "__main__":
    unittest.main()
