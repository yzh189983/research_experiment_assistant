"""第二十一版 F1：首页实验卡的最近运行 / 主指标字段（只读、单条 SQL）。"""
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

UID, PID = 869001, 869002
E_EMPTY, E_FORMAL, E_NOCRITERIA, E_SMOKE_ONLY, E_PLANONLY = (
    869011, 869012, 869013, 869014, 869015)
EIDS = (E_EMPTY, E_FORMAL, E_NOCRITERIA, E_SMOKE_ONLY, E_PLANONLY)
NEW_FIELDS = ("last_run_at", "last_run_status", "last_run_id",
              "last_metric_name", "last_metric_value")


class V21F1Test(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        ph = ",".join("?" * len(EIDS))
        db.ex("DELETE FROM runs WHERE experiment_id IN (%s)" % ph, EIDS)
        db.ex("DELETE FROM experiments WHERE id IN (%s)" % ph, EIDS)
        db.ex("DELETE FROM project_members WHERE project_id=?", (PID,))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT OR REPLACE INTO users(id,username,password_hash,role,created_at) "
              "VALUES(?,?,?,?,?)", (UID, "v21_f1", "x", "member", db.now()))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
              "VALUES(?,?,?,?,?)", (PID, UID, "V21 F1 项目", "", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, UID, "owner", db.now()))
        cls.host_id = db.ensure_local_host(UID)
        for eid, title in ((E_EMPTY, "无 run"),
                           (E_FORMAL, "正式 run + 试跑"),
                           (E_NOCRITERIA, "没有判据"),
                           (E_SMOKE_ONLY, "只有试跑"),
                           (E_PLANONLY, "只有方案指标")):
            db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
                  "exec_target,default_host_id,created_at,updated_at) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?)",
                  (eid, UID, PID, title, "x" * 20, "done", "local",
                   cls.host_id, db.now(), db.now()))
        criteria = {"success": [{"metric": "val/f1", "op": ">=", "threshold": 0.8}],
                    "failure": [{"metric": "val/acc", "op": "<", "threshold": 0.5}]}
        db.ex("UPDATE experiments SET criteria_json=? WHERE id=?",
              (json.dumps(criteria), E_FORMAL))
        db.ex("UPDATE experiments SET plan_json=? WHERE id=?",
              (json.dumps({"metrics": [{"name": "accuracy"},
                                       {"name": "f1"}]}), E_PLANONLY))

        t = db.now()
        # E_FORMAL：两条正式 run + 一条更新的试跑。最近一次正式 run 应为第二条。
        cls.old_formal = db.create_run(E_FORMAL, cls.host_id, remote_dir="", local_dir="",
                                       uid=UID, purpose="full")
        db.update_run(cls.old_formal, uid=UID, status="failed",
                      started_at=t - 500, finished_at=t - 490,
                      metrics_json=json.dumps([
                          {"name": "val/f1", "last": 0.6, "best": 0.6, "points": 1}]))
        cls.latest_formal = db.create_run(E_FORMAL, cls.host_id, remote_dir="",
                                          local_dir="", uid=UID, purpose="full")
        db.update_run(cls.latest_formal, uid=UID, status="finished",
                      started_at=t - 200, finished_at=t - 100,
                      metrics_json=json.dumps([
                          {"name": "train/loss", "last": 0.2, "best": 0.1, "points": 5},
                          {"name": "val/f1", "last": 0.842, "best": 0.85, "points": 3},
                          {"name": "val/acc", "last": 0.70, "best": 0.70, "points": 3}]))
        cls.smoke = db.create_run(E_FORMAL, cls.host_id, remote_dir="", local_dir="",
                                  uid=UID, purpose="smoke")
        db.update_run(cls.smoke, uid=UID, status="running",
                      started_at=t - 10, finished_at=None,
                      metrics_json=json.dumps([
                          {"name": "val/f1", "last": 0.999, "best": 0.999, "points": 1}]))
        cls.t_latest = t - 200

        # E_NOCRITERIA：有正式 run 与指标，但判据里没有声明主指标 -> 指标两列留空。
        rid = db.create_run(E_NOCRITERIA, cls.host_id, remote_dir="", local_dir="",
                            uid=UID, purpose="full")
        db.update_run(rid, uid=UID, status="finished", started_at=t - 300,
                      finished_at=t - 250,
                      metrics_json=json.dumps([
                          {"name": "val/acc", "last": 0.5, "best": 0.5, "points": 1}]))

        # E_SMOKE_ONLY：只有试跑，没有正式 run -> 最近运行字段整体留空。
        rid = db.create_run(E_SMOKE_ONLY, cls.host_id, remote_dir="", local_dir="",
                            uid=UID, purpose="smoke")
        db.update_run(rid, uid=UID, status="finished", started_at=t - 50,
                      finished_at=t - 40,
                      metrics_json=json.dumps([
                          {"name": "val/acc", "last": 0.9, "best": 0.9, "points": 1}]))

        # E_PLANONLY：没有判据，但有方案指标 -> 主指标回退到 plan_json.metrics 的第一个。
        rid = db.create_run(E_PLANONLY, cls.host_id, remote_dir="", local_dir="",
                            uid=UID, purpose="full")
        db.update_run(rid, uid=UID, status="finished", started_at=t - 150,
                      finished_at=t - 140,
                      metrics_json=json.dumps([
                          {"name": "f1", "last": 0.80, "best": 0.80, "points": 1},
                          {"name": "accuracy", "last": 0.777, "best": 0.777,
                           "points": 1}]))

        with cls.client.session_transaction() as sess:
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        cls.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    @classmethod
    def tearDownClass(cls):
        ph = ",".join("?" * len(EIDS))
        db.ex("DELETE FROM runs WHERE experiment_id IN (%s)" % ph, EIDS)
        db.ex("DELETE FROM experiments WHERE id IN (%s)" % ph, EIDS)
        db.ex("DELETE FROM project_members WHERE project_id=?", (PID,))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("DELETE FROM hosts WHERE user_id=?", (UID,))
        db.ex("DELETE FROM users WHERE id=?", (UID,))

    def setUp(self):
        self._ctx = config.as_user(UID)
        self._ctx.__enter__()

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def _rows(self):
        return {r["id"]: r for r in db.list_experiments(uid=UID, project_id=PID)}

    def test_no_run_and_smoke_only_fields_empty(self):
        rows = self._rows()
        for eid in (E_EMPTY, E_SMOKE_ONLY):
            row = rows[eid]
            self.assertIsNone(row["last_run_at"])
            self.assertIsNone(row["last_run_status"])
            self.assertIsNone(row["last_run_id"])
            self.assertEqual(row["last_metric_name"], "")
            self.assertIsNone(row["last_metric_value"])
        self.assertEqual(rows[E_EMPTY]["run_count"], 0)
        self.assertEqual(rows[E_SMOKE_ONLY]["run_count"], 1)

    def test_latest_formal_run_time_status_and_primary_metric(self):
        row = self._rows()[E_FORMAL]
        self.assertEqual(row["run_count"], 3)  # 试跑仍计入原有 run_count，语义不变
        self.assertEqual(row["last_run_id"], self.latest_formal)
        self.assertEqual(row["last_run_at"], self.t_latest)
        self.assertEqual(row["last_run_status"], "finished")
        # 判据 success 的 val/f1 优先于 metrics_json 的第一个指标 train/loss
        self.assertEqual(row["last_metric_name"], "val/f1")
        self.assertEqual(row["last_metric_value"], 0.842)
        # 更新的 smoke run（status=running、指标 0.999）不得覆盖正式 run
        self.assertNotEqual(row["last_run_id"], self.smoke)
        self.assertNotEqual(row["last_metric_value"], 0.999)

    def test_metric_columns_blank_without_criteria_or_plan(self):
        row = self._rows()[E_NOCRITERIA]
        self.assertIsNotNone(row["last_run_id"])
        self.assertEqual(row["last_run_status"], "finished")
        self.assertEqual(row["last_metric_name"], "")
        self.assertIsNone(row["last_metric_value"])

    def test_metric_falls_back_to_first_plan_metric(self):
        row = self._rows()[E_PLANONLY]
        self.assertEqual(row["last_run_status"], "finished")
        self.assertEqual(row["last_metric_name"], "accuracy")
        self.assertEqual(row["last_metric_value"], 0.777)

    def test_api_list_returns_fields(self):
        url = "/api/experiments?project_id=%s&all=1" % PID
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)
        rows = {x["id"]: x for x in r.get_json()}
        self.assertTrue(set(EIDS).issubset(set(rows)))
        for row in rows.values():
            for field in NEW_FIELDS:
                self.assertIn(field, row)
        formal = rows[E_FORMAL]
        self.assertEqual(formal["last_run_id"], self.latest_formal)
        self.assertEqual(formal["last_run_status"], "finished")
        self.assertEqual(formal["last_run_at"], self.t_latest)
        self.assertEqual(formal["last_metric_name"], "val/f1")
        self.assertEqual(formal["last_metric_value"], 0.842)
        self.assertIsNone(rows[E_EMPTY]["last_run_id"])
        self.assertEqual(rows[E_EMPTY]["last_metric_name"], "")

        # with_total 分支的 items 与默认列表同字段
        r = self.client.get(url + "&with_total=1")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertIn("items", body)
        self.assertGreaterEqual(body["total"], len(EIDS))
        items = {x["id"]: x for x in body["items"]}
        for row in items.values():
            for field in NEW_FIELDS:
                self.assertIn(field, row)
        self.assertEqual(items[E_FORMAL]["last_metric_value"], 0.842)

    def test_query_count_constant_between_2_and_20_experiments(self):
        pid2 = db.create_project("F1 查询计数", uid=UID)
        ids = []
        try:
            for i in range(2):
                eid = db.create_experiment("F1 计数 %d" % i, "计数", uid=UID,
                                           project_id=pid2)
                ids.append(eid)
                db.ex("INSERT INTO runs(experiment_id,host_id,status,started_at,purpose) "
                      "VALUES(?,?,?,?,?)", (eid, self.host_id, "finished", db.now(),
                                            "full"))
            with mock.patch.object(db, "q", wraps=db.q) as spied:
                rows = db.list_experiments(uid=UID, project_id=pid2)
                count_2 = spied.call_count
            self.assertEqual(len(rows), 2)
            for i in range(18):
                eid = db.create_experiment("F1 计数 %d" % (i + 2), "计数", uid=UID,
                                           project_id=pid2)
                ids.append(eid)
                db.ex("INSERT INTO runs(experiment_id,host_id,status,started_at,purpose) "
                      "VALUES(?,?,?,?,?)", (eid, self.host_id, "finished", db.now(),
                                            "full"))
            with mock.patch.object(db, "q", wraps=db.q) as spied:
                rows = db.list_experiments(uid=UID, project_id=pid2)
                count_20 = spied.call_count
            self.assertEqual(len(rows), 20)
            # 主 SQL + 一次当前页 plan_json 批量补齐；实验数从 2 到 20 查询次数不变
            self.assertEqual(count_2, count_20)
            self.assertEqual(count_20, 2)
        finally:
            if ids:
                db.ex("DELETE FROM runs WHERE experiment_id IN (%s)"
                      % ",".join("?" * len(ids)), tuple(ids))
            db.ex("DELETE FROM experiments WHERE project_id=?", (pid2,))
            db.ex("DELETE FROM project_members WHERE project_id=?", (pid2,))
            db.ex("DELETE FROM projects WHERE id=?", (pid2,))


if __name__ == "__main__":
    unittest.main()
