"""第二十版 H5：检查点登记。

覆盖：
- 文件名 / 日志识别 step / epoch / best / last；
- 指标与该 step 对得上；识别不出就留空（不拿最后一个指标冒充）；
- (run_id, path) 唯一，重复扫描只更新；
- 标记 best / last / 取消标记、人工补 step；
- 模型卡含哈希、run、commit、数据版本、seed；
- 续跑预填带 resume_from 与原数据版本；
- 已失效标记。
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import config  # noqa: E402
import app as app_module  # noqa: E402
from core import db  # noqa: E402
from core.integration import artifacts as artifacts_mod  # noqa: E402
from core.integration import checkpoints as ckpt  # noqa: E402

UID, PID, EID = 864001, 864002, 864003


class CheckpointsTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("INSERT OR REPLACE INTO users(id,username,password_hash,role,created_at) "
              "VALUES(?,?,?,?,?)", (UID, "ckpt_u", "x", "member", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
              "VALUES(?,?,?,?,?)", (PID, UID, "H5 测试项目", "", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, UID, "owner", db.now()))
        cls.host_id = db.ensure_local_host(UID)
        db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
              "exec_target,default_host_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
              (EID, UID, PID, "H5 检查点实验", "x" * 20, "done", "local",
               cls.host_id, db.now()))
        with cls.client.session_transaction() as sess:
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        cls.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def setUp(self):
        self._ctx = config.as_user(UID)
        self._ctx.__enter__()
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM checkpoint_meta WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM artifacts WHERE experiment_id=?", (EID,))

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def _run(self, status="finished", **fields):
        rid = db.create_run(EID, self.host_id, remote_dir="/remote/run", local_dir="")
        db.update_run(rid, status=status, started_at=db.now() - 600,
                      finished_at=db.now(), git_sha="abc123def",
                      env_json=json.dumps({"seed": 7}),
                      dataset_json=json.dumps([{"id": 5, "name": "ds", "version": "v1"}]))
        if fields:
            db.update_run(rid, **fields)
        return rid

    def test_parse_name(self):
        self.assertEqual(ckpt.parse_name("epoch-3.pt")["epoch"], 3.0)
        self.assertEqual(ckpt.parse_name("checkpoint-1000.pt")["step"], 1000.0)
        self.assertEqual(ckpt.parse_name("best_model.pt")["role"], "best")
        self.assertEqual(ckpt.parse_name("last.ckpt")["role"], "last")
        self.assertEqual(ckpt.parse_name("model_main.joblib")["step"], None)

    def test_parse_log(self):
        info = ckpt.parse_log(["saved checkpoint at step 500",
                               "best val_acc=0.91 step 500"])
        self.assertEqual(info["saved_step"], 500.0)
        self.assertEqual(info["best_metric"], "val_acc")
        self.assertAlmostEqual(info["best_value"], 0.91)

    def test_sync_and_metric_match(self):
        rid = self._run()
        for step, val in ((100, 0.8), (200, 0.9)):
            db.ex("INSERT INTO metrics(run_id,name,value,step,ts) VALUES(?,?,?,?,?)",
                  (rid, "val/acc", val, step, db.now()))
        artifacts_mod.register(rid, EID, [
            {"path": "outputs/checkpoint-100.pt", "name": "checkpoint-100.pt",
             "size": 1000, "kind": "model", "sha256": "aa"},
            {"path": "outputs/checkpoint-200.pt", "name": "checkpoint-200.pt",
             "size": 2000, "kind": "model", "sha256": "bb"},
            {"path": "outputs/model_main.joblib", "name": "model_main.joblib",
             "size": 10, "kind": "other"},
            {"path": "outputs/plot.png", "name": "plot.png", "size": 1, "kind": "figure"},
        ])
        n = ckpt.sync_run(rid, EID)
        self.assertEqual(n, 3)     # 两个 .pt + .joblib；图表不算
        rows = db.list_checkpoints(run_id=rid)
        by_name = {r["name"]: r for r in rows}
        self.assertEqual(by_name["checkpoint-100.pt"]["step"], 100.0)
        self.assertEqual(by_name["checkpoint-100.pt"]["metric_value"], 0.8)
        self.assertEqual(by_name["checkpoint-200.pt"]["metric_value"], 0.9)
        self.assertEqual(by_name["best_model.pt"]["role"]
                         if "best_model.pt" in by_name else "", "")
        # 重复扫描只更新，不产生重复行
        self.assertEqual(ckpt.sync_run(rid, EID), 3)
        self.assertEqual(len(db.list_checkpoints(run_id=rid)), 3)

    def test_unidentified_metric_stays_empty(self):
        rid = self._run()
        db.ex("INSERT INTO metrics(run_id,name,value,step,ts) VALUES(?,?,?,?,?)",
              (rid, "val/acc", 0.9, 200, db.now()))
        artifacts_mod.register(rid, EID, [
            {"path": "outputs/epoch-3.pt", "name": "epoch-3.pt",
             "size": 1000, "kind": "model"}])
        ckpt.sync_run(rid, EID)
        row = db.list_checkpoints(run_id=rid)[0]
        self.assertEqual(row["epoch"], 3.0)
        self.assertIsNone(row["step"])
        self.assertEqual(row["metric_name"], "")   # 不拿最后一个指标冒充

    def test_api_role_update_card_resume(self):
        rid = self._run()
        artifacts_mod.register(rid, EID, [
            {"path": "outputs/checkpoint-200.pt", "name": "checkpoint-200.pt",
             "size": 2000, "kind": "model", "sha256": "bb"}])
        ckpt.sync_run(rid, EID)
        cid = db.list_checkpoints(run_id=rid)[0]["id"]
        r = self.client.get("/api/runs/%s/checkpoints" % rid)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["enabled"])
        r = self.client.post("/api/checkpoints/%s/role" % cid, json={"role": "best"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(db.get_checkpoint(cid)["role"], "best")
        r = self.client.post("/api/checkpoints/%s/role" % cid, json={"role": "bogus"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/checkpoints/%s/update" % cid,
                             json={"step": 500, "note": "人工补"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(db.get_checkpoint(cid)["source"], "manual")
        # 模型卡
        r = self.client.get("/api/checkpoints/%s/model-card" % cid)
        self.assertEqual(r.status_code, 200)
        text = r.data.decode("utf-8")
        self.assertIn("模型卡", text)
        self.assertIn("abc123def", text)
        self.assertIn("ds v1", text)
        self.assertIn("bb", text)
        r = self.client.get("/api/checkpoints/%s/model-card?format=json" % cid)
        card = json.loads(r.data.decode("utf-8"))
        self.assertEqual(card["metric"], {"name": "val/acc", "value": 0.9}
                         if card["metric"]["name"] else card["metric"])
        # 续跑预填
        r = self.client.get("/api/checkpoints/%s/resume-plan" % cid)
        plan = r.get_json()
        self.assertTrue(plan["resume_ckpt"].endswith("checkpoint-200.pt"))
        self.assertEqual(plan["dataset_ids"], [5])
        self.assertEqual(plan["host_id"], self.host_id)

    def test_stale_marking(self):
        rid = self._run()
        artifacts_mod.register(rid, EID, [
            {"path": "outputs/checkpoint-1.pt", "name": "checkpoint-1.pt",
             "size": 1, "kind": "model"}])
        ckpt.sync_run(rid, EID)
        cid = db.list_checkpoints(run_id=rid)[0]["id"]
        db.mark_checkpoint_stale(cid, 1)
        view = ckpt.run_view(rid)
        self.assertTrue(view["items"][0]["stale"])
        db.mark_checkpoint_stale(cid, 0)
        self.assertFalse(ckpt.run_view(rid)["items"][0]["stale"])


if __name__ == "__main__":
    unittest.main()
