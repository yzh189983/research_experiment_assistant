"""第十三版 N1/N2/N8：假设台账、实验组合矩阵、成本收益。

这三个功能都踩在同一类风险上：**看起来有，实际是空壳**——

- 假设台账不能自己「判成支持」：自动裁决只出建议，``status`` 只有人工采纳才变；
- 台账的阈值/文本在判据锁定后不可改，但判定可以改；
- 组合矩阵必须一条口径到底：主指标末值、判据命中、花费与实验页一致，且调用不写库。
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
from core.analysis import ledger, portfolio  # noqa: E402

U_OWNER = 9501
METRIC = "val/acc"


class LedgerBase(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM users WHERE id=?", (U_OWNER,))
        db.ex("INSERT INTO users(id,username,password_hash,role,profile_json,created_at)"
              " VALUES(?,?,?,?,?,?)", (U_OWNER, "ledger_owner", "x", "member", "{}", db.now()))
        cls.pid = db.create_project("ledger-proj", uid=U_OWNER)
        cls.eid = db.create_experiment("ledger-exp", "", uid=U_OWNER, project_id=cls.pid)

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM runs WHERE experiment_id=?", (cls.eid,))
        db.ex("DELETE FROM hosts WHERE user_id=?", (U_OWNER,))
        db.ex("DELETE FROM experiment_hypotheses WHERE experiment_id=?", (cls.eid,))
        db.ex("DELETE FROM audit_log WHERE experiment_id=? OR project_id=?",
              (cls.eid, int(cls.pid)))
        db.ex("DELETE FROM experiments WHERE id=?", (cls.eid,))
        db.ex("DELETE FROM project_members WHERE project_id=?", (int(cls.pid),))
        db.ex("DELETE FROM projects WHERE id=?", (int(cls.pid),))
        db.ex("DELETE FROM users WHERE id=?", (U_OWNER,))

    def setUp(self):
        db.ex("DELETE FROM runs WHERE experiment_id=?", (self.eid,))
        db.ex("DELETE FROM hosts WHERE user_id=?", (U_OWNER,))
        db.ex("DELETE FROM experiment_hypotheses WHERE experiment_id=?", (self.eid,))
        db.ex("DELETE FROM audit_log WHERE experiment_id=? OR project_id=?",
              (self.eid, int(self.pid)))
        db.ex("UPDATE experiments SET criteria_locked=0, criteria_json='' WHERE id=?", (self.eid,))

    def login(self):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = U_OWNER
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def mk_runs(self, values, batch_id=0):
        ids = []
        for v in values:
            rid = db.create_run(self.eid, 0, "", "", uid=U_OWNER, batch_id=batch_id)
            db.add_metric(rid, METRIC, float(v), step=1)
            db.ex("UPDATE runs SET status='finished', metrics_json=? WHERE id=?",
                  (json.dumps([{"name": METRIC, "last": float(v), "best": float(v)}]), rid))
            ids.append(rid)
        return ids

    def mk_priced_run(self, rid, price=2.0, hours=1.0):
        """给 run 挂一台有单价的主机并补上起止时间，让 F14 成本算得出钱。"""
        host_id = db.ex(
            "INSERT INTO hosts(user_id,name,host,username,gpu_price_per_hour,kind,created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (U_OWNER, "ledger-host", "127.0.0.1", "u", float(price), "local", db.now()))
        start = 1000.0
        db.ex("UPDATE runs SET host_id=?, started_at=?, finished_at=? WHERE id=?",
              (host_id, start, start + float(hours) * 3600, rid))
        return host_id


class TestThresholdSuggestion(LedgerBase):

    def test_above_threshold_is_suggested_supported_but_status_stays_pending(self):
        self.mk_runs([0.91])
        hid = db.add_hypothesis(self.eid, "val/acc 达到 0.90", metric=METRIC,
                                direction="higher", compare_to="threshold", threshold=0.90)
        item = [x for x in ledger.attach(self.eid)["items"] if x["id"] == hid][0]
        self.assertEqual(item["suggestion"], "supported")
        self.assertEqual(item["status"], "pending")     # 建议不等于判定
        self.assertIn("仅 1 次运行", item["reason"])

    def test_below_threshold_is_suggested_rejected(self):
        self.mk_runs([0.81])
        hid = db.add_hypothesis(self.eid, "val/acc 达到 0.90", metric=METRIC,
                                direction="higher", compare_to="threshold", threshold=0.90)
        item = [x for x in ledger.attach(self.eid)["items"] if x["id"] == hid][0]
        self.assertEqual(item["suggestion"], "rejected")
        # 没达标时不能写「0.81 ≥ 0.90」
        self.assertIn("<阈值", item["reason"])

    def test_tiny_p_value_is_not_printed_as_one(self):
        """极端差异时 p 会下溢成 0.0，展示不能变成「1.000」。"""
        self.mk_runs([0.10, 0.101, 0.102, 0.99, 0.991, 0.992])
        hid = db.add_hypothesis(self.eid, "后一半更好", metric=METRIC,
                                compare_to="baseline")
        item = [x for x in ledger.attach(self.eid)["items"] if x["id"] == hid][0]
        self.assertEqual(item["suggestion"], "supported")
        self.assertIn("显著", item["reason"])
        self.assertNotIn("1.000", item["reason"])

    def test_lower_better_flips_comparison(self):
        ids = self.mk_runs([0.12])
        db.ex("UPDATE runs SET metrics_json=? WHERE id=?",
              (json.dumps([{"name": "train/loss", "last": 0.12, "best": 0.12}]), ids[0]))
        hid = db.add_hypothesis(self.eid, "loss 低于 0.2", metric="train/loss",
                                direction="lower", compare_to="threshold", threshold=0.2)
        item = [x for x in ledger.attach(self.eid)["items"] if x["id"] == hid][0]
        self.assertEqual(item["suggestion"], "supported")

    def test_missing_threshold_gives_reason_not_guess(self):
        self.mk_runs([0.91])
        hid = db.add_hypothesis(self.eid, "只说指标没说阈值", metric=METRIC,
                                compare_to="threshold")
        item = [x for x in ledger.attach(self.eid)["items"] if x["id"] == hid][0]
        self.assertIsNone(item["suggestion"])
        self.assertEqual(item["reason"], "未设阈值")


class TestBaselineSuggestion(LedgerBase):

    def test_two_runs_is_too_few(self):
        self.mk_runs([0.80, 0.82])
        hid = db.add_hypothesis(self.eid, "改进后半段更好", metric=METRIC,
                                compare_to="baseline")
        item = [x for x in ledger.attach(self.eid)["items"] if x["id"] == hid][0]
        self.assertIsNone(item["suggestion"])
        self.assertIn("样本量不足", item["reason"])

    def test_clear_separation_is_significant(self):
        self.mk_runs([0.60, 0.61, 0.62, 0.90, 0.91, 0.92])
        hid = db.add_hypothesis(self.eid, "改进后半段更好", metric=METRIC,
                                compare_to="baseline")
        item = [x for x in ledger.attach(self.eid)["items"] if x["id"] == hid][0]
        self.assertEqual(item["suggestion"], "supported", item["reason"])
        self.assertLess(item["p"], 0.05)

    def test_batches_take_precedence_over_halving(self):
        self.mk_runs([0.60, 0.61], batch_id=7)
        self.mk_runs([0.90, 0.91], batch_id=8)
        hid = db.add_hypothesis(self.eid, "第二批更好", metric=METRIC, compare_to="baseline")
        item = [x for x in ledger.attach(self.eid)["items"] if x["id"] == hid][0]
        self.assertEqual(item["suggestion"], "supported", item["reason"])


class TestDecideAndLock(LedgerBase):

    def test_decide_writes_status_and_audit(self):
        self.mk_runs([0.91])
        hid = db.add_hypothesis(self.eid, "val/acc 达到 0.90", metric=METRIC,
                                compare_to="threshold", threshold=0.90)
        self.login()
        r = self.client.post("/api/hypotheses/%d/decide" % hid, json={"status": "supported"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(db.get_hypothesis(hid)["status"], "supported")
        n = db.q1("SELECT COUNT(*) n FROM audit_log WHERE experiment_id=? AND stage='hypothesis'",
                  ( self.eid,))["n"]
        self.assertEqual(n, 1)

    def test_bad_status_is_400(self):
        hid = db.add_hypothesis(self.eid, "随便一条假设", metric=METRIC)
        self.login()
        r = self.client.post("/api/hypotheses/%d/decide" % hid, json={"status": "maybe"})
        self.assertEqual(r.status_code, 400)

    def test_locked_criteria_blocks_text_edit_but_allows_decide(self):
        hid = db.add_hypothesis(self.eid, "val/acc 达到 0.90", metric=METRIC,
                                compare_to="threshold", threshold=0.90)
        db.ex("UPDATE experiments SET criteria_locked=1 WHERE id=?", (self.eid,))
        self.login()
        r = self.client.patch("/api/hypotheses/%d" % hid, json={"text": "改一下文本内容"})
        self.assertEqual(r.status_code, 409)
        r = self.client.post("/api/hypotheses/%d/decide" % hid, json={"status": "inconclusive"})
        self.assertEqual(r.status_code, 200)

    def test_create_from_api_then_list(self):
        self.login()
        r = self.client.post("/api/experiments/%d/hypotheses" % self.eid,
                             json={"text": "手写一条假设", "metric": METRIC,
                                   "compare_to": "threshold", "threshold": 0.9})
        self.assertEqual(r.status_code, 200)
        body = self.client.get("/api/experiments/%d/hypotheses" % self.eid).get_json()
        self.assertEqual(body["counts"]["total"], 1)
        self.assertEqual(body["items"][0]["text"], "手写一条假设")


class TestPortfolio(LedgerBase):

    def test_numbers_match_and_call_is_readonly(self):
        self.mk_runs([0.70, 0.80])
        db.ex("UPDATE experiments SET criteria_json=?, criteria_locked=1 WHERE id=?",
              (json.dumps({"success": [{"metric": METRIC, "op": ">=", "value": 0.75}],
                           "failure": []}), self.eid))
        before = db.q1("SELECT COUNT(*) n FROM audit_log WHERE project_id=?", (self.pid,))["n"]
        data = portfolio.build(self.pid)
        row = [r for r in data["experiments"] if r["id"] == self.eid][0]
        self.assertEqual(row["primary_metric"], METRIC)
        self.assertAlmostEqual(row["primary_value"], 0.80, places=5)
        self.assertEqual(row["criteria_total"], 1)
        self.assertAlmostEqual(row["delta"], 0.10, places=5)
        after = db.q1("SELECT COUNT(*) n FROM audit_log WHERE project_id=?", (self.pid,))["n"]
        self.assertEqual(before, after)

    def test_empty_experiment_is_not_zero(self):
        data = portfolio.build(self.pid)
        row = [r for r in data["experiments"] if r["id"] == self.eid][0]
        self.assertIsNone(row["primary_value"])
        self.assertIsNone(row["delta"])
        self.assertIn("还没有完成的 run", row["missing"])

    def test_roi_negative_delta_has_reason(self):
        ids = self.mk_runs([0.90, 0.70])
        self.mk_priced_run(ids[0])
        items = portfolio.roi(self.pid)["items"]
        row = [r for r in items if r["id"] == self.eid][0]
        self.assertIsNone(row["cost_per_point"])
        self.assertEqual(row["reason"], "无正收益")

    def test_roi_positive_delta_prices_per_point(self):
        ids = self.mk_runs([0.70, 0.80])
        self.mk_priced_run(ids[0], price=2.0, hours=1.0)   # 花费 2 元
        items = portfolio.roi(self.pid)["items"]
        row = [r for r in items if r["id"] == self.eid][0]
        self.assertEqual(row["reason"], "")
        self.assertAlmostEqual(row["cost"], 2.0, places=4)
        # 2 元 / (0.10 提升 × 100) = 0.2 元/百分点
        self.assertAlmostEqual(row["cost_per_point"], 0.2, places=4)

    def test_roi_without_cost_says_unpriced_not_zero(self):
        self.mk_runs([0.70, 0.80])
        items = portfolio.roi(self.pid)["items"]
        row = [r for r in items if r["id"] == self.eid][0]
        self.assertIsNone(row["cost_per_point"])
        self.assertEqual(row["reason"], "本机运行，未计价")

    def test_budget_tight_gives_advice_but_no_auto_release(self):
        db.ex("UPDATE projects SET monthly_budget=? WHERE id=?", (10.0, self.pid))
        db.budget_ledger_add(self.pid, "reserve", 8.5)
        try:
            ids = self.mk_runs([0.70, 0.80])
            self.mk_priced_run(ids[0], price=2.0, hours=1.0)
            out = portfolio.roi(self.pid)
            self.assertTrue(out["tight"])
            self.assertIn("85%", out["advice_note"])
            self.assertEqual([x["id"] for x in out["advice"]], [self.eid])
            # 只建议：队列状态不该被改动
            queued = db.q1("SELECT COUNT(*) n FROM run_queue WHERE state='queued'")
            self.assertEqual(queued["n"], 0)
        finally:
            db.ex("DELETE FROM budget_ledger WHERE project_id=?", (int(self.pid),))
            db.ex("UPDATE projects SET monthly_budget=0 WHERE id=?", (self.pid,))

    def test_budget_relaxed_has_no_advice(self):
        out = portfolio.roi(self.pid)
        self.assertFalse(out["tight"])
        self.assertEqual(out["advice"], [])

    def test_experiment_roi_returns_single_row(self):
        ids = self.mk_runs([0.70, 0.80])
        self.mk_priced_run(ids[0], price=2.0, hours=1.0)
        row = portfolio.experiment_roi(self.eid)
        self.assertEqual(row["id"], self.eid)
        self.assertAlmostEqual(row["cost_per_point"], 0.2, places=4)


if __name__ == "__main__":
    unittest.main()
