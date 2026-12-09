"""第十九版 G4：实验迭代器。

覆盖：
- 建议生成：目标未达成 → 下一轮参数矩阵 + 证据（当前最优 / 假设计数）；
- 手动确认：创建计划只生成建议，不建批次；执行才建批次；
- 停止条件：目标达成 / 最大轮次 / 预算不足 / 连续两轮无改善；
- 跳过与手动停止；自动开关写入审计。
"""
import json
import os
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402
from core.analysis import iteration as it  # noqa: E402
from web import iterations as iterations_mod  # noqa: E402

UID = 860201
PID = 860202
EID = 860203
CODE = {"entry": "main.py", "files": [{"path": "main.py", "content": "print('ok')\n"}]}


def _metric(value, name="val/acc"):
    return json.dumps([{"name": name, "last": value}], ensure_ascii=False)


class IterationTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role,created_at) VALUES(?,?,?,?,?)",
              (UID, "iter_u", "x", "member", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) VALUES(?,?,?,?,?)",
              (PID, UID, "G4 测试项目", "", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, UID, "owner", db.now()))
        db.ensure_local_host(UID)

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM iteration_rounds WHERE plan_id IN "
              "(SELECT id FROM iteration_plans WHERE experiment_id=?)", (EID,))
        db.ex("DELETE FROM iteration_plans WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM run_batches WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM experiments WHERE user_id=?", (UID,))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("DELETE FROM users WHERE id=?", (UID,))

    def setUp(self):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"
        db.ex("DELETE FROM iteration_rounds WHERE plan_id IN "
              "(SELECT id FROM iteration_plans WHERE experiment_id=?)", (EID,))
        db.ex("DELETE FROM iteration_plans WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM run_batches WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
        self._experiment()

    def _experiment(self):
        db.purge_experiment(EID)
        db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
              "exec_target,code_json,plan_json,criteria_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
              (EID, UID, PID, "G4 迭代实验", "迭代", "coded", "local",
               json.dumps(CODE),
               json.dumps({"metrics": [{"name": "val/acc"}]}),
               json.dumps({"success": [{"metric": "val/acc"}]})))

    def _run(self, rid, value, status="finished", batch_id=0, params=None):
        db.ex("""INSERT INTO runs(id,user_id,experiment_id,host_id,status,metrics_json,
                 params_json,batch_id,started_at,finished_at)
                 VALUES(?,?,?,?,?,?,?,?,?,?)""",
              (rid, UID, EID, 1, status, _metric(value),
               json.dumps(params or {}, ensure_ascii=False), int(batch_id),
               db.now() - 60, db.now()))
        db.ex("INSERT INTO metrics(run_id,name,value,step,ts) VALUES(?,?,?,?,?)",
              (rid, "val/acc", value, 1, db.now()))

    def _finished_runs(self):
        for i, (lr, acc) in enumerate(((0.1, 0.70), (0.2, 0.72), (0.3, 0.75),
                                       (0.4, 0.78), (0.5, 0.80), (0.6, 0.82))):
            self._run(860400 + i, acc, params={"lr": lr})

    def _plan(self, **kw):
        args = dict(metric="val/acc", direction="higher", target=0.99,
                    max_rounds=3, budget_limit=0, auto=False)
        args.update(kw)
        return db.create_iteration_plan(EID, PID, UID, args["metric"],
                                        args["direction"], args["target"],
                                        max_rounds=args["max_rounds"],
                                        budget_limit=args["budget_limit"],
                                        auto=args["auto"])

    def _batch(self):
        return db.create_run_batch(EID, db.ensure_local_host(UID), {}, 2, note="test")

    def test_suggest_generates_matrix_and_evidence(self):
        self._finished_runs()
        plan = db.get_iteration_plan(self._plan())
        result = it.suggest(EID, plan)
        self.assertIn("suggestion", result)
        self.assertEqual(result["round"], 1)
        self.assertTrue(result["suggestion"]["params"])
        self.assertEqual(result["evidence"]["current_best"], 0.82)
        self.assertIn("当前最优", " ".join(result["rationale"]))

    def test_suggest_stops_when_target_already_reached(self):
        self._run(860410, 0.99)
        plan = db.get_iteration_plan(self._plan(target=0.9))
        result = it.suggest(EID, plan)
        self.assertEqual(result["stop"], it.STOP_TARGET)

    def test_suggest_stops_at_max_rounds(self):
        self._run(860411, 0.5)
        plan = db.get_iteration_plan(self._plan(max_rounds=1))
        db.update_iteration_plan(plan["id"], current_round=1)
        plan = db.get_iteration_plan(plan["id"])
        self.assertEqual(it.suggest(EID, plan)["stop"], it.STOP_ROUNDS)

    def test_create_plan_only_suggests_then_execute_builds_batch(self):
        self._finished_runs()
        r = self.client.post("/api/experiments/%d/iteration-plans" % EID,
                             json={"metric": "val/acc", "target": 0.99,
                                   "max_rounds": 3})
        self.assertEqual(r.status_code, 200, r.data[:300])
        d = r.get_json()
        self.assertEqual(d["round"]["status"], "suggested")
        self.assertFalse(db.q("SELECT id FROM run_batches WHERE experiment_id=?", (EID,)))
        pid = d["plan"]["id"]

        from web import runs as runs_mod
        with mock.patch.object(runs_mod, "start_matrix_batch",
                               return_value=4242) as start:
            r = self.client.post("/api/iteration-plans/%d/execute" % pid, json={})
        self.assertEqual(r.status_code, 200, r.data[:300])
        self.assertEqual(start.call_count, 1)
        rounds = db.list_iteration_rounds(pid)
        self.assertEqual(rounds[0]["status"], "running")
        self.assertEqual(int(rounds[0]["batch_id"]), 4242)

    def test_advance_marks_done_when_target_reached(self):
        bid = self._batch()
        plan = self._plan(target=0.9)
        rid = db.add_iteration_round(plan, 1, "running", {"metric": "val/acc"},
                                     {"current_best": 0.8}, batch_id=bid)
        self._run(860421, 0.95, batch_id=bid)
        self._run(860422, 0.91, batch_id=bid)
        iterations_mod.advance_plan(plan)
        plan_row = db.get_iteration_plan(plan)
        self.assertEqual(plan_row["status"], "done")
        self.assertEqual(plan_row["stop_reason"], it.STOP_TARGET)
        rounds = db.list_iteration_rounds(plan)
        self.assertEqual(rounds[0]["status"], "done")
        ev = json.loads(rounds[0]["evidence_json"])
        self.assertAlmostEqual(ev["best"], 0.95)
        self.assertTrue(ev["improved"])

    def test_advance_stops_at_max_rounds(self):
        bid = self._batch()
        plan = self._plan(target=0.99, max_rounds=1)
        db.update_iteration_plan(plan, current_round=1)
        db.add_iteration_round(plan, 1, "running", {"metric": "val/acc"},
                               {"current_best": 0.8}, batch_id=bid)
        self._run(860431, 0.8, batch_id=bid)
        iterations_mod.advance_plan(plan)
        self.assertEqual(db.get_iteration_plan(plan)["stop_reason"], it.STOP_ROUNDS)

    def test_advance_stops_on_two_stagnant_rounds(self):
        bid = self._batch()
        plan = self._plan(target=0.99, max_rounds=5)
        db.update_iteration_plan(plan, current_round=2)
        db.add_iteration_round(plan, 1, "done", {"metric": "val/acc"},
                               {"current_best": 0.8, "improved": False})
        db.add_iteration_round(plan, 2, "running", {"metric": "val/acc"},
                               {"current_best": 0.8}, batch_id=bid)
        self._run(860441, 0.8, batch_id=bid)
        iterations_mod.advance_plan(plan)
        self.assertEqual(db.get_iteration_plan(plan)["stop_reason"], it.STOP_STAGNANT)

    def test_advance_stops_on_budget(self):
        bid = self._batch()
        plan = self._plan(target=0.99, max_rounds=5, budget_limit=1)
        db.update_iteration_plan(plan, current_round=2)
        old = db.add_iteration_round(plan, 1, "done", {"metric": "val/acc"},
                                     {"current_best": 0.8})
        db.ex("UPDATE iteration_rounds SET cost=5 WHERE id=?", (old,))
        db.add_iteration_round(plan, 2, "running", {"metric": "val/acc"},
                               {"current_best": 0.8}, batch_id=bid)
        self._run(860451, 0.85, batch_id=bid)
        iterations_mod.advance_plan(plan)
        self.assertEqual(db.get_iteration_plan(plan)["stop_reason"], it.STOP_BUDGET)

    def test_skip_and_stop_api(self):
        self._finished_runs()
        r = self.client.post("/api/experiments/%d/iteration-plans" % EID,
                             json={"metric": "val/acc", "target": 0.99})
        pid = r.get_json()["plan"]["id"]
        r = self.client.post("/api/iteration-plans/%d/skip" % pid, json={})
        self.assertEqual(r.status_code, 200, r.data[:300])
        self.assertEqual(db.list_iteration_rounds(pid)[0]["status"], "skipped")
        r = self.client.post("/api/iteration-plans/%d/stop" % pid, json={})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(db.get_iteration_plan(pid)["status"], "stopped")

    def test_auto_toggle_audited(self):
        self._finished_runs()
        pid = self._plan()
        r = self.client.post("/api/iteration-plans/%d/auto" % pid, json={"auto": True})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(int(db.get_iteration_plan(pid)["auto"]), 1)
        audits = db.list_audits(EID, limit=20)
        self.assertTrue(any("自动执行" in (a.get("action") or "") for a in audits))


class IterationPanelEntryTest(unittest.TestCase):
    """G4 入口回归：实验页「10 迭代计划」按钮必须能打开弹窗。

    入口按钮用 ``data-panel="iteration"``，``openPanel()`` 只认 PANEL_TITLES 里登记过的
    名字；漏登记会让点击完全没反应（线上故障），所以这里做一次静态一致性检查。
    """

    def test_every_data_panel_has_a_title_and_card(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "templates/experiment/experiment.html"),
                  encoding="utf-8") as fh:
            tpl = fh.read()
        with open(os.path.join(root, "static/js/experiment.js"), encoding="utf-8") as fh:
            js = fh.read()
        names = set(re.findall(r'data-panel="([a-z_]+)"', tpl))
        self.assertIn("iteration", names, "实验页缺少「10 迭代计划」入口")
        block = js.split("const PANEL_TITLES = {", 1)[1].split("};", 1)[0]
        titles = set(re.findall(r"^\s*([a-z_]+)\s*:", block, re.M))
        self.assertEqual(names - titles, set(),
                         "这些 data-panel 没在 PANEL_TITLES 里登记：%s"
                         % (sorted(names - titles),))
        modal = tpl.split('id="panel-modal"', 1)[1]
        for name in sorted(names):
            self.assertIn('data-work-card="%s"' % name, modal,
                          "弹窗里缺 %s 卡片，点了会是空的" % name)


if __name__ == "__main__":
    unittest.main()
