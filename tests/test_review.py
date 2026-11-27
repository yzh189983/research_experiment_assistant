"""R1/R2/R3：多选转发、同行复核签署、复现回填。

重点不是「接口能通」，而是几条硬边界：
- 多选转发整批校验，不做部分成功；
- 复核授权按 scope 给最小集，撤销 / 过期立即失权；
- 签署后不可再改，报告里能查到签名；
- 复现日志含本机路径或内网地址时拒绝保存。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402
from core.analysis import report  # noqa: E402
from core.social import dm, review  # noqa: E402
from tests.test_social import SocialBase  # noqa: E402


class ReviewBase(SocialBase):

    def setUp(self):
        super().setUp()
        db.ex("DELETE FROM repro_attempts")
        db.ex("DELETE FROM review_requests")
        for uid in (self.a, self.b, self.c):
            db.ex("DELETE FROM experiments WHERE user_id=?", (uid,))
        self.make_friends(self.a, self.b)
        self.make_friends(self.a, self.c)
        self.eid = db.create_experiment("复核测试实验", "让判据站得住", uid=self.a)
        self.assertIsNotNone(self.eid)

    def tearDown(self):
        for uid in (self.a, self.b, self.c):
            for row in db.q("SELECT id FROM experiments WHERE user_id=?", (uid,)):
                db.ex("DELETE FROM review_requests WHERE experiment_id=?", (row["id"],))
                db.ex("DELETE FROM experiments WHERE id=?", (row["id"],))
        db.ex("DELETE FROM repro_attempts")
        super().tearDown()


class TestBroadcast(ReviewBase):

    def test_sends_one_message_per_friend(self):
        res, err = dm.broadcast(self.a, [self.b, self.c], "text", "一起看下这个")
        self.assertIsNone(err)
        self.assertEqual(res["count"], 2)
        self.assertTrue(res["broadcast_id"])
        for peer in (self.b, self.c):
            items = dm.list_messages(self.a, peer)["items"]
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["content"], "一起看下这个")
            self.assertEqual(items[0]["broadcast_id"], res["broadcast_id"])

    def test_rejects_whole_batch_on_non_friend(self):
        res, err = dm.broadcast(self.a, [self.b, 9999], "text", "hi")
        self.assertIsNone(res)
        self.assertIn("好友", err)
        # 一条都不该发出去
        self.assertEqual(dm.list_messages(self.a, self.b)["items"], [])

    def test_limit_is_ten(self):
        res, err = dm.broadcast(self.a, list(range(100, 111)), "text", "hi")
        self.assertIsNone(res)
        self.assertIn("10", err)

    def test_receipts_count_reads(self):
        res, _ = dm.broadcast(self.a, [self.b, self.c], "text", "看一下")
        dm.mark_read(self.b, self.a)
        data = dm.broadcast_receipts(self.a, res["broadcast_id"])
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["read"], 1)
        # 收件人看得到消息，但看不到回执汇总
        self.assertIsNone(dm.broadcast_receipts(self.b, res["broadcast_id"]))

    def test_empty_text_rejected(self):
        res, err = dm.broadcast(self.a, [self.b], "text", "   ")
        self.assertIsNone(res)
        self.assertIn("不能为空", err)


class TestReviewFlow(ReviewBase):

    def _request(self, scope="criteria", reviewer=None):
        data, err = review.request(self.a, self.eid, reviewer or self.b, scope,
                                   0, "帮我看判据")
        self.assertIsNone(err)
        return data

    def test_pending_then_accept_grants_scope(self):
        data = self._request()
        self.assertEqual(data["status"], "pending")
        self.assertIsNone(review.can_view_for_review(self.b, self.eid))

        ok, _ = review.answer(self.b, data["id"], "accept")
        self.assertTrue(ok)
        self.assertEqual(review.can_view_for_review(self.b, self.eid), "criteria")

    def test_duplicate_request_rejected(self):
        self._request()
        data, err = review.request(self.a, self.eid, self.b, "criteria", 0, "")
        self.assertIsNone(data)
        self.assertIn("已经发出过", err)

    def test_signature_and_immutability(self):
        data = self._request()
        review.answer(self.b, data["id"], "accept")
        done, err = review.submit(self.b, data["id"], "minor", "判据没问题，但提升只有 0.3 个点")
        self.assertIsNone(err)
        self.assertEqual(len(done["signature"]), 64)
        # 再提交一次必须失败（已 done）
        again, err2 = review.submit(self.b, data["id"], "pass", "改主意了")
        self.assertIsNone(again)
        self.assertIn("接受", err2)
        # 发起人也不能撤销已签署的
        _, err3 = review.answer(self.a, data["id"], "cancel")
        self.assertIn("不能撤销", err3)

    def test_cancel_revokes_immediately(self):
        data = self._request()
        review.answer(self.b, data["id"], "accept")
        self.assertEqual(review.can_view_for_review(self.b, self.eid), "criteria")
        review.answer(self.a, data["id"], "cancel")
        self.assertIsNone(review.can_view_for_review(self.b, self.eid))

    def test_expiry_loses_access(self):
        data = self._request()
        review.answer(self.b, data["id"], "accept")
        db.ex("UPDATE review_requests SET expires_at=? WHERE id=?",
              (1, data["id"]))
        self.assertIsNone(review.can_view_for_review(self.b, self.eid))
        rows = review.list_for(self.a, "out")
        self.assertEqual(rows[0]["status"], "expired")

    def test_experiment_owner_only(self):
        _, err = review.request(self.c, self.eid, self.b, "criteria", 0, "")
        self.assertIn("不存在", err)

    def test_non_friend_cannot_be_reviewer(self):
        db.ex("DELETE FROM friendships WHERE requester_id=? OR addressee_id=?",
              (self.b, self.b))
        _, err = review.request(self.a, self.eid, self.b, "criteria", 0, "")
        self.assertIn("好友", err)

    def test_scope_gates_code(self):
        data = self._request("criteria")
        review.answer(self.b, data["id"], "accept")
        brief, err = review.brief(self.b, data["id"])
        self.assertIsNone(err)
        self.assertNotIn("code_files", brief)
        self.assertNotIn("repro_ready", brief)

        data2 = self._request("repro", self.c)
        review.answer(self.c, data2["id"], "accept")
        brief2, _ = review.brief(self.c, data2["id"])
        self.assertIn("code_files", brief2)
        self.assertIn("repro_ready", brief2)

    def test_brief_rejects_outsider(self):
        data = self._request()
        brief, err = review.brief(self.c, data["id"])
        self.assertIsNone(brief)
        self.assertIn("无权", err)

    def test_report_contains_signed_section(self):
        data = self._request()
        review.answer(self.b, data["id"], "accept")
        review.submit(self.b, data["id"], "pass", "判据是跑前定的，指标也撑得住")
        r = report.build(self.eid)
        self.assertEqual(len(r["peer_reviews"]), 1)
        md = report.markdown(r)
        self.assertIn("同行复核签署", md)
        self.assertIn("判据是跑前定的", md)
        self.assertIn("签名", md)


class TestRepro(ReviewBase):

    def _accepted_repro(self):
        data, err = review.request(self.a, self.eid, self.b, "repro", 0, "")
        self.assertIsNone(err)
        review.answer(self.b, data["id"], "accept")
        return data

    def test_rejects_log_with_local_path(self):
        data = self._accepted_repro()
        _, err = review.submit_repro(self.b, data["id"], "ok", [], "",
                                     "Traceback /Users/xiayutian/run.py:12")
        self.assertIn("内网地址", err)
        self.assertEqual(review.repro_summary(self.eid)["total"], 0)

    def test_accepts_clean_log_and_aggregates(self):
        data = self._accepted_repro()
        ok, err = review.submit_repro(self.b, data["id"], "diff",
                                      [{"k": "acc", "mine": 0.712, "theirs": 0.708}],
                                      "CUDA 12.1", "step 100 acc=0.708")
        self.assertIsNone(err)
        self.assertTrue(ok["ok"])
        summary = review.repro_summary(self.eid)
        self.assertEqual(summary["total"], 1)
        self.assertEqual(summary["diff"], 1)
        self.assertIn("1 人复现", summary["label"])

    def test_requires_repro_scope(self):
        data, _ = review.request(self.a, self.eid, self.b, "criteria", 0, "")
        review.answer(self.b, data["id"], "accept")
        _, err = review.submit_repro(self.b, data["id"], "ok")
        self.assertIn("复现复核人", err)


class TestReviewHttp(ReviewBase):

    def test_broadcast_endpoint(self):
        self.login(self.a)
        r = self.client.post("/api/dm/broadcast",
                             json={"friend_ids": [self.b, self.c], "content": "hi"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["count"], 2)
        bid = r.get_json()["broadcast_id"]
        r2 = self.client.get("/api/dm/broadcast/%s" % bid)
        self.assertEqual(r2.get_json()["total"], 2)

    def test_broadcast_rejects_eleven(self):
        self.login(self.a)
        r = self.client.post("/api/dm/broadcast",
                             json={"friend_ids": list(range(200, 212)), "content": "hi"})
        self.assertEqual(r.status_code, 400)

    def test_review_endpoint_and_page(self):
        self.login(self.a)
        r = self.client.post("/api/review/requests",
                             json={"experiment_id": self.eid, "reviewer_id": self.b,
                                   "scope": "criteria", "message": "看一眼"})
        self.assertEqual(r.status_code, 200)
        rid = r.get_json()["request"]["id"]
        page = self.client.get("/review/%d" % rid)
        self.assertEqual(page.status_code, 200)
        self.assertIn("复核", page.get_data(as_text=True))

        # 复核人接不到发起人的接口权限，但能打开自己的视图
        self.login(self.b)
        ok = self.client.post("/api/review/requests/%d/accept" % rid)
        self.assertEqual(ok.status_code, 200)
        view = self.client.get("/api/review/requests/%d" % rid)
        self.assertEqual(view.status_code, 200)
        self.assertEqual(view.get_json()["scope"], "criteria")

    def test_outsider_cannot_read(self):
        self.login(self.a)
        rid = self.client.post("/api/review/requests",
                               json={"experiment_id": self.eid, "reviewer_id": self.b}
                               ).get_json()["request"]["id"]
        self.login(self.c)
        r = self.client.get("/api/review/requests/%d" % rid)
        self.assertEqual(r.status_code, 403)
