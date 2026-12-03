"""A5 预算账本：预扣 / 结算 / 释放 / 熔断 / 对账。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

from core import db  # noqa: E402

UID = 9601
PID = 9611
EID = 9621


class BudgetLedgerTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role) VALUES(?,?,?,?)",
              (UID, "budget_u", "x", "user"))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,monthly_budget,created_at)"
              " VALUES(?,?,?,?,?,?)", (PID, UID, "预算测试", "", 0, db.now()))
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation)"
              " VALUES(?,?,?,?,?)", (EID, UID, PID, "预算实验", "A5"))

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM budget_ledger WHERE project_id=?", (PID,))
        db.ex("DELETE FROM run_queue WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("DELETE FROM users WHERE id=?", (UID,))

    def setUp(self):
        db.ex("DELETE FROM budget_ledger WHERE project_id=?", (PID,))
        db.ex("DELETE FROM run_queue WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM usage_log WHERE experiment_id=?", (EID,))
        db.ex("UPDATE projects SET monthly_budget=0 WHERE id=?", (PID,))

    def _set_budget(self, value):
        db.ex("UPDATE projects SET monthly_budget=? WHERE id=?", (float(value), PID))

    def _mk_run(self, status="finished", hours=1.0):
        rid = db.create_run(EID, 0, "/tmp/budget-r", "/tmp/budget-l", uid=UID)
        t = db.now()
        db.ex("UPDATE runs SET status=?, started_at=?, finished_at=?, heartbeat_at=?"
              " WHERE id=?", (status, t - hours * 3600, t, t, rid))
        return db.get_run(rid, uid=UID)

    def _add_llm_cost(self, run_id, cost):
        db.add_usage("test", model="budget-test", cost=cost,
                     experiment_id=EID, run_id=run_id, uid=UID)

    # ---- 预扣 ----

    def test_budget_disabled_short_circuits(self):
        out = db.budget_reserve(PID, 999, note="不限预算")
        self.assertTrue(out["ok"])
        self.assertTrue(out["skipped"])
        self.assertEqual(db.budget_ledger_entries(PID), [])

    def test_second_reserve_is_blocked(self):
        self._set_budget(10)
        first = db.budget_reserve(PID, 6)
        self.assertTrue(first["ok"])
        self.assertFalse(first["skipped"])
        second = db.budget_reserve(PID, 6)
        self.assertFalse(second["ok"])
        self.assertAlmostEqual(second["available"], 4.0, places=6)
        self.assertIn("预算不足", second["reason"])
        self.assertEqual(len(db.budget_ledger_entries(PID)), 1)

    def test_cancel_reservation_removes_entry(self):
        self._set_budget(10)
        out = db.budget_reserve(PID, 5)
        db.budget_cancel_reservation(out["reservation_id"])
        self.assertEqual(db.budget_ledger_sum(PID)["amount"], 0.0)

    # ---- 结算 ----

    def test_settle_records_actual_and_releases_reserve(self):
        self._set_budget(10)
        run = self._mk_run()
        out = db.budget_reserve(PID, 6, run_id=run["id"])
        self.assertTrue(out["ok"])
        self._add_llm_cost(run["id"], 4.0)
        res = db.settle_run_budget(run["id"])
        self.assertFalse(res["skipped"])
        self.assertAlmostEqual(res["actual"], 4.0, places=6)
        self.assertAlmostEqual(db.budget_ledger_sum(PID)["amount"], 4.0, places=6)
        # 幂等：再结算一次不再写账
        again = db.settle_run_budget(run["id"])
        self.assertTrue(again["skipped"])
        self.assertAlmostEqual(db.budget_ledger_sum(PID)["amount"], 4.0, places=6)

    def test_settle_skips_without_reservation(self):
        run = self._mk_run()
        self.assertEqual(db.settle_run_budget(run["id"])["skipped"], True)
        self.assertEqual(db.budget_ledger_entries(PID), [])

    def test_bind_run_keeps_reservation(self):
        self._set_budget(10)
        out = db.budget_reserve(PID, 3)
        run = self._mk_run()
        db.budget_bind_run(out["reservation_id"], run["id"])
        self.assertAlmostEqual(db.budget_reserved_for_run(run["id"]), 3.0, places=6)

    # ---- 熔断 ----

    def test_block_and_resume_queued_runs(self):
        q1 = db.enqueue_run(EID, 0, [], UID)
        q2 = db.enqueue_run(EID, 0, [], UID, state="blocked_budget")
        self.assertEqual(db.block_queued_runs(PID), 1)
        states = {r["id"]: r["state"] for r in db.q(
            "SELECT id,state FROM run_queue WHERE experiment_id=?", (EID,))}
        self.assertEqual(states[q1], "blocked_budget")
        self.assertEqual(states[q2], "blocked_budget")
        self.assertEqual(db.resume_blocked_runs(PID), 2)
        states = {r["id"]: r["state"] for r in db.q(
            "SELECT id,state FROM run_queue WHERE experiment_id=?", (EID,))}
        self.assertEqual(set(states.values()), {"queued"})

    # ---- 批量成本归因 ----

    def test_batch_cost_groups_and_gain(self):
        bid = db.create_run_batch(EID, 0, {"lr": [0.1, 0.2]}, 2, uid=UID)
        r1 = self._mk_run()
        r2 = self._mk_run()
        db.ex("UPDATE runs SET batch_id=? WHERE id IN (?,?)", (bid, r1["id"], r2["id"]))
        db.add_metric(r1["id"], "acc", 0.80)
        db.add_metric(r2["id"], "acc", 0.86)
        self._add_llm_cost(r1["id"], 2.0)
        self._add_llm_cost(r2["id"], 3.0)
        out = db.batch_cost(bid, metric="acc")
        self.assertEqual(out["groups"], 2)
        self.assertAlmostEqual(out["total_cost"], 5.0, places=6)
        self.assertAlmostEqual(out["avg_cost"], 2.5, places=6)
        self.assertAlmostEqual(out["gain"], 0.06, places=6)
        self.assertAlmostEqual(out["cost_per_gain"], round(5.0 / 0.06, 4), places=4)
        self.assertEqual(out["best"]["run_id"], r2["id"])
        db.ex("DELETE FROM run_batches WHERE id=?", (bid,))

    # ---- 对账 ----

    def test_reconcile_matches_usage(self):
        self._set_budget(10)
        run = self._mk_run()
        db.budget_reserve(PID, 6, run_id=run["id"])
        self._add_llm_cost(run["id"], 4.0)
        db.settle_run_budget(run["id"])
        rec = db.budget_reconcile(PID)
        self.assertAlmostEqual(rec["ledger_sum"], 4.0, places=6)
        self.assertAlmostEqual(rec["expected"], 4.0, places=6)
        self.assertAlmostEqual(rec["diff"], 0.0, places=6)
        self.assertTrue(rec["ok"])

    def test_budget_status_reports_blocked(self):
        self._set_budget(10)
        db.budget_reserve(PID, 9)
        db.enqueue_run(EID, 0, [], UID, state="blocked_budget")
        st = db.budget_status(PID)
        self.assertTrue(st["enabled"])
        self.assertAlmostEqual(st["used"], 9.0, places=6)
        self.assertAlmostEqual(st["available"], 1.0, places=6)
        self.assertEqual(st["blocked"], 1)


if __name__ == "__main__":
    unittest.main()
