"""功能层 F1/F2/F4/F5/F7/F8/F10/F11/F12 的单元测试（不依赖网络与 SSH）。"""
import io
import json
import os
import sys
import time
import unittest
import uuid
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

from core import db  # noqa: E402
from core.analysis import guard, stats  # noqa: E402


class TestGuardRules(unittest.TestCase):
    """F4：护栏规则判定。"""

    def test_no_improve_triggers(self):
        pts = [(i, 0.5) for i in range(1, 21)]
        res = guard.check_rules(
            [{"type": "no_improve", "metric": "acc", "steps": 10, "tol": 0.001}], pts)
        self.assertTrue(res["triggered"])
        self.assertIn("没有优于", res["reason"])

    def test_no_improve_not_triggered_when_still_improving(self):
        pts = [(i, i / 100.0) for i in range(1, 21)]
        res = guard.check_rules(
            [{"type": "no_improve", "metric": "acc", "steps": 10}], pts)
        self.assertFalse(res["triggered"])

    def test_threshold_and_nan(self):
        res = guard.check_rules(
            [{"type": "threshold", "metric": "loss", "cmp": ">=", "value": 5}],
            [(1, 1.0), (2, 6.0)])
        self.assertTrue(res["triggered"])
        res = guard.check_rules(
            [{"type": "nan", "metric": "acc", "steps": 3}],
            [(1, 0.5), (2, None), (3, None), (4, None)])
        self.assertTrue(res["triggered"])
        self.assertIn("NaN", res["reason"])

    def test_empty_points(self):
        self.assertFalse(guard.check_rules([{"type": "nan", "metric": "a"}], [])["triggered"])

    def test_plan_heal_mapping(self):
        self.assertEqual(guard.plan_heal({"signature": "CUDA OOM"})["action"], "reallocate")
        self.assertEqual(guard.plan_heal({"signature": "timeout"})["action"], "retry")
        self.assertEqual(guard.plan_heal({"signature": "SyntaxError"})["action"], "notify")
        self.assertEqual(guard.plan_heal({})["action"], "notify")


class TestAdjustPvalues(unittest.TestCase):
    """F5：多重比较校正。"""

    def test_holm_monotonic(self):
        adj = stats.adjust_pvalues([0.01, 0.04, 0.03], "holm")
        self.assertEqual(len(adj), 3)
        self.assertGreaterEqual(adj[0], 0.03)      # 0.01*3
        self.assertTrue(all(0 <= p <= 1 for p in adj))

    def test_bonferroni(self):
        self.assertAlmostEqual(stats.adjust_pvalues([0.01, 0.02], "bonferroni")[0], 0.02)

    def test_none_passthrough(self):
        self.assertEqual(stats.adjust_pvalues([0.1, 0.2], "none"), [0.1, 0.2])

    def test_compare_many_needs_two_groups(self):
        self.assertFalse(stats.compare_many("acc", {"A": []})["ok"])


class TestFeatureDb(unittest.TestCase):
    """F1/F7/F8/F10/F11/F12 的数据层。"""

    def setUp(self):
        self.uid = 9101
        db.ex("DELETE FROM users WHERE id=?", (self.uid,))
        # 用户名用随机串：按毫秒取模会在 100 秒内循环，两次连跑必然撞名
        self.uid = db.add_user("feat_user_%s" % uuid.uuid4().hex[:10], "x",
                               role="admin") or self.uid
        self.pid = db.create_project("功能层测试项目", uid=self.uid)
        self.eid = db.create_experiment("功能层实验", "测试创新点描述足够长", uid=self.uid,
                                        project_id=self.pid)

    # ---- F1 ----
    def test_dataset_version_and_snapshot(self):
        d1 = db.add_project_dataset(self.pid, "cifar10", uid=self.uid, url="http://x")
        d2 = db.add_project_dataset(self.pid, "cifar10", uid=self.uid, url="http://x")
        rows = {r["id"]: r for r in db.list_project_datasets(self.pid, uid=self.uid)}
        self.assertEqual(rows[d1]["version"], "v1")
        self.assertEqual(rows[d2]["version"], "v2")
        self.assertTrue(rows[d1]["content_hash"])
        self.assertNotEqual(rows[d1]["content_hash"], rows[d2]["content_hash"])
        snap = db.dataset_snapshot(self.pid, [d1, d2])
        self.assertEqual([s["version"] for s in snap], ["v1", "v2"])
        # 版本改动后指纹必须变
        db.update_project_dataset(d1, self.pid, {"version": "v1.1"}, uid=self.uid)
        snap2 = db.dataset_snapshot(self.pid, [d1])
        self.assertNotEqual(snap[0]["hash"], snap2[0]["hash"])

    # ---- F6 ----
    def test_board_todo(self):
        rid = db.create_run(self.eid, 1, "/tmp/r", "/tmp/l", uid=self.uid)
        db.update_run(rid, uid=self.uid, status="finished")
        db.add_metric(rid, "acc", 0.8, step=1)
        board = db.project_board(self.pid)
        self.assertEqual(len(board["runs"]), 1)
        self.assertEqual(board["runs"][0]["spark"], [0.8])
        self.assertEqual(len(board["todo"]["summary"]), 1)
        self.assertEqual(board["counts"]["summary"], 1)

    # ---- F7 ----
    def test_conclusion_crud_and_refs(self):
        rid = db.create_run(self.eid, 1, "/tmp/r", "/tmp/l", uid=self.uid)
        cid = db.add_conclusion(self.pid, "学习率 0.1 更稳", body="正文",
                                evidence=[{"run_id": rid, "experiment_id": self.eid}],
                                source_experiment_id=self.eid, source_run_id=rid,
                                uid=self.uid)
        self.assertTrue(cid)
        self.assertEqual(db.conclusion_ref_count(rid), 1)
        self.assertEqual(len(db.conclusions_referencing_run(rid)), 1)
        self.assertEqual(len(db.list_conclusions(self.pid, search="学习率")), 1)
        self.assertEqual(len(db.list_conclusions(self.pid, search="不存在的词")), 0)
        db.update_conclusion(cid, self.pid, {"body": "改过的正文"}, uid=self.uid)
        self.assertEqual(db.get_conclusion(cid)["body"], "改过的正文")
        db.delete_conclusion(cid, self.pid, uid=self.uid)
        self.assertEqual(db.conclusion_ref_count(rid), 0)
        self.assertIsNone(db.get_conclusion(cid))

    # ---- F8 ----
    def test_lineage_edges_and_stale(self):
        r1 = db.create_run(self.eid, 1, "/tmp/r", "/tmp/l", uid=self.uid)
        db.update_run(r1, uid=self.uid, git_sha="a" * 40, dataset_json=json.dumps(
            [{"name": "d", "version": "v1"}]))
        child = db.create_experiment("下游实验", "下游创新点描述足够长", uid=self.uid,
                                     project_id=self.pid)
        db.update_experiment(child, uid=self.uid,
                             forked_from_experiment_id=self.eid,
                             forked_from_run_id=r1)
        lin = db.project_lineage(self.pid)
        self.assertEqual(len(lin["nodes"]), 2)
        self.assertEqual(len(lin["edges"]), 1)
        self.assertEqual(lin["edges"][0]["from"], self.eid)
        # 上游再跑一次（代码/数据变了）→ 下游被标记 stale
        r2 = db.create_run(self.eid, 1, "/tmp/r2", "/tmp/l2", uid=self.uid)
        db.update_run(r2, uid=self.uid, git_sha="b" * 40)
        lin2 = db.project_lineage(self.pid)
        self.assertTrue([n for n in lin2["nodes"] if n["id"] == child][0]["stale"])

    # ---- F10 ----
    def test_notify_subscription_and_dedup(self):
        sub = db.save_notify_subscription({"on_fail": False, "webhook": "http://h"}, uid=self.uid)
        self.assertFalse(sub["on_fail"])
        self.assertTrue(sub["on_finish"])
        self.assertEqual(db.get_notify_subscription(self.uid)["webhook"], "http://h")
        rid = db.create_run(self.eid, 1, "/tmp/r", "/tmp/l", uid=self.uid)
        self.assertEqual(db.mark_run_notified(rid), 1)
        self.assertEqual(db.mark_run_notified(rid), 0)

    # ---- F11 ----
    def test_project_template_crud(self):
        tid = db.add_project_template(self.pid, "团队模板", innovation="创新点",
                                      plan={"a": 1}, code={"files": []},
                                      criteria={"primary": "acc"}, uid=self.uid)
        items = db.list_project_templates(self.pid)
        self.assertEqual(len(items), 1)
        tpl = db.get_project_template(tid, self.pid)
        self.assertEqual(json.loads(tpl["plan_json"]), {"a": 1})
        db.delete_project_template(tid, self.pid, uid=self.uid)
        self.assertEqual(len(db.list_project_templates(self.pid)), 0)

    # ---- F12 ----
    def test_gpu_reconcile_noshow(self):
        res_id = db.add_project_gpu_resource(self.pid, 5, 0, name="卡0", uid=self.uid)
        past = time.time() - 7200
        db.add_project_gpu_reservation(self.pid, res_id, past, past + 3600, uid=self.uid)
        data = db.gpu_reconcile(self.pid, days=7)
        self.assertEqual(len(data["windows"]), 1)
        self.assertTrue(data["windows"][0]["noshow"])
        self.assertEqual(data["windows"][0]["utilization"], 0.0)
        self.assertEqual(len(data["noshow"]), 1)
        self.assertGreaterEqual(db.gpu_noshow_count(self.pid, self.uid), 1)

    def test_guard_config_roundtrip(self):
        db.set_guard_config(self.eid, [{"type": "nan", "metric": "acc", "steps": 5}], True)
        cfg = db.list_guard_config(self.eid)
        self.assertTrue(cfg["auto_heal"])
        self.assertEqual(cfg["rules"][0]["type"], "nan")


class TestEffectSize(unittest.TestCase):
    """F5：效应量 Cohen's d。"""

    def _runs(self, values):
        return [{"metrics_json": json.dumps([{"name": "acc", "value": v}])} for v in values]

    def test_cohen_d_sign_and_edge(self):
        self.assertGreater(stats.cohen_d([0.70, 0.72, 0.71], [0.90, 0.91, 0.89]), 1.0)
        self.assertLess(stats.cohen_d([0.90, 0.91, 0.89], [0.70, 0.72, 0.71]), -1.0)
        self.assertEqual(stats.cohen_d([0.8], [0.9]), 0.0)
        self.assertEqual(stats.cohen_d([0.8, 0.8], [0.8, 0.8]), 0.0)

    def test_compare_groups_reports_d(self):
        res = stats.compare_groups("acc", self._runs([0.70, 0.72, 0.71]),
                                   self._runs([0.90, 0.91, 0.89]))
        self.assertTrue(res["ok"])
        self.assertGreater(res["cohen_d"], 0)
        res2 = stats.compare_many("acc", {"A": self._runs([0.70, 0.72, 0.71]),
                                          "B": self._runs([0.90, 0.91, 0.89])})
        self.assertGreater(res2["comparisons"][0]["cohen_d"], 0)


class TestReproBundle(unittest.TestCase):
    """F2：复现包包含代码快照、入口、种子与数据版本。"""

    def setUp(self):
        from core import workspace
        stamp = int(time.time() * 1000 % 1000000)
        self.uid = db.add_user("repro_%s" % stamp, "x", role="admin")
        self.pid = db.create_project("复现项目", uid=self.uid)
        self.eid = db.create_experiment("复现实验", "足够长的创新点描述用于复现包单元测试",
                                        uid=self.uid, project_id=self.pid)
        code = {"entry": "train.py",
                "files": [{"path": "train.py", "content": "print('x')"}]}
        db.update_experiment(self.eid, uid=self.uid, code_json=json.dumps(code))
        workspace.write_files(self.eid, code)
        self.hid = db.add_host({"name": "node1", "host": "10.0.0.1", "port": 22,
                                "username": "u", "password": "p",
                                "python_bin": "/usr/bin/python3.11"}, uid=self.uid)
        self.rid = db.create_run(self.eid, self.hid, "/data/r", "/tmp/l", uid=self.uid)
        db.update_run(self.rid, uid=self.uid, status="finished", git_sha="c" * 40,
                      env_json=json.dumps({"seed": 7}),
                      dataset_json=json.dumps([{"id": 1, "name": "d", "version": "v2",
                                                "hash": "abc123456789"}]))

    def test_bundle_contains_code_entry_and_seed(self):
        from core.integration import repro
        run = db.q1("SELECT * FROM runs WHERE id=?", (self.rid,))
        exp = db.get_experiment(self.eid, uid=self.uid)
        blob = repro.build_zip(run, exp, env_text="python: 3.11\n")
        z = zipfile.ZipFile(io.BytesIO(blob))
        names = z.namelist()
        for required in ("launch.sh", "README.md", "run.json", "data.json", "env.txt"):
            self.assertIn(required, names)
        launch = z.read("launch.sh").decode()
        self.assertIn("SEED=7", launch)
        self.assertIn("train.py", launch)
        self.assertIn("/usr/bin/python3.11", launch)
        meta = json.loads(z.read("run.json"))
        self.assertEqual(meta["repro"]["seed"], 7)
        self.assertEqual(meta["repro"]["entry"], "train.py")
        self.assertIn("code/train.py", names)
        self.assertIn("种子：`7`", z.read("README.md").decode())


if __name__ == "__main__":
    unittest.main()
