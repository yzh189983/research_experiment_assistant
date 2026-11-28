"""H1/H2/H3/H4/H5 社交层：好友、私信、卡片、定向邀请、日历共享。

只走核心层（core.social.*） + 少量 HTTP 端点，避免依赖前端。
"""
import os
import sys
import time
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402
from core.social import calendar_share, cards, dm, friends  # noqa: E402

U_A, U_B, U_C = 9301, 9302, 9303
NAMES = {U_A: "soc_friend_a", U_B: "soc_friend_b", U_C: "soc_friend_c"}


class SocialBase(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        for uid, name in NAMES.items():
            db.ex("DELETE FROM users WHERE id=?", (uid,))
            db.ex("INSERT INTO users(id,username,password_hash,role,profile_json,created_at)"
                  " VALUES(?,?,?,?,?,?)",
                  (uid, name, "x", "member", "{}", db.now()))

    @classmethod
    def tearDownClass(cls):
        for uid in NAMES:
            db.ex("DELETE FROM friendships WHERE requester_id=? OR addressee_id=?", (uid, uid))
            db.ex("DELETE FROM dm_messages WHERE sender_id=? OR recipient_id=?", (uid, uid))
            db.ex("DELETE FROM exp_plans WHERE user_id=?", (uid,))
            db.ex("DELETE FROM calendar_shares WHERE user_id=?", (uid,))
            db.ex("DELETE FROM users WHERE id=?", (uid,))

    def setUp(self):
        for uid in NAMES:
            db.ex("DELETE FROM friendships WHERE requester_id=? OR addressee_id=?", (uid, uid))
            db.ex("DELETE FROM dm_messages WHERE sender_id=? OR recipient_id=?", (uid, uid))
            db.ex("DELETE FROM exp_plans WHERE user_id=?", (uid,))
            db.ex("DELETE FROM calendar_shares WHERE user_id=?", (uid,))
            db.ex("UPDATE users SET profile_json='{}' WHERE id=?", (uid,))
        self.a, self.b, self.c = U_A, U_B, U_C

    # 工具
    def make_friends(self, x, y):
        ok, payload = friends.request(x, NAMES[y])
        self.assertTrue(ok, payload)
        fid = friends.pending_in(y)[0]["fid"]
        ok, payload = friends.answer(y, fid, "accept")
        self.assertTrue(ok, payload)
        self.assertTrue(friends.are_friends(x, y))

    def login(self, uid):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = uid
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"


class TestFriends(SocialBase):

    def test_request_accept_flow(self):
        ok, payload = friends.request(self.a, NAMES[self.b])
        self.assertTrue(ok)
        self.assertEqual(payload["status"], "pending_out")
        self.assertEqual(friends.relation(self.a, self.b)["status"], "pending_out")
        self.assertEqual(friends.relation(self.b, self.a)["status"], "pending_in")
        self.assertEqual([p["id"] for p in friends.pending_in(self.b)], [self.a])
        self.assertEqual([p["id"] for p in friends.pending_out(self.a)], [self.b])

        fid = friends.pending_in(self.b)[0]["fid"]
        ok, payload = friends.answer(self.b, fid, "accept")
        self.assertTrue(ok and payload["status"] == "accepted")
        self.assertTrue(friends.are_friends(self.a, self.b))
        self.assertTrue(friends.are_friends(self.b, self.a))
        listed = friends.list_friends(self.a)
        self.assertEqual([(f["id"], f["fid"]) for f in listed], [(self.b, fid)])

    def test_duplicate_request_is_idempotent(self):
        friends.request(self.a, NAMES[self.b])
        ok, payload = friends.request(self.a, NAMES[self.b])
        self.assertTrue(ok)
        self.assertEqual(payload["status"], "pending_out")
        self.assertEqual(len(friends.pending_out(self.a)), 1)

    def test_reverse_request_accepts_immediately(self):
        friends.request(self.a, NAMES[self.b])
        ok, payload = friends.request(self.b, NAMES[self.a])
        self.assertTrue(ok)
        self.assertEqual(payload["status"], "accepted")
        self.assertTrue(friends.are_friends(self.a, self.b))

    def test_decline_then_cooldown(self):
        friends.request(self.a, NAMES[self.b])
        fid = friends.pending_in(self.b)[0]["fid"]
        ok, _ = friends.answer(self.b, fid, "decline")
        self.assertTrue(ok)
        ok, payload = friends.request(self.a, NAMES[self.b])
        self.assertFalse(ok)
        self.assertIn("拒绝", payload["error"])

    def test_block_prevents_new_request(self):
        ok, _ = friends.block(self.b, self.a)
        self.assertTrue(ok)
        ok, payload = friends.request(self.a, NAMES[self.b])
        self.assertFalse(ok)
        self.assertFalse(friends.are_friends(self.a, self.b))

    def test_unfriend_removes_relation(self):
        self.make_friends(self.a, self.b)
        fid = friends.list_friends(self.a)[0]["fid"]
        ok, _ = friends.unfriend(self.a, fid)
        self.assertTrue(ok)
        self.assertFalse(friends.are_friends(self.a, self.b))

    def test_alias_is_one_way(self):
        self.make_friends(self.a, self.b)
        friends.set_alias(self.a, self.b, "师弟")
        self.assertEqual(friends.alias_of(self.a, self.b), "师弟")
        self.assertEqual(friends.alias_of(self.b, self.a), "")
        self.assertEqual(friends.list_friends(self.a)[0]["alias"], "师弟")
        # 存 profile，不动关系表
        self.assertNotIn("alias", dict(friends.raw_between(self.a, self.b)))

    def test_search_needs_two_chars_and_respects_discoverable(self):
        self.assertEqual(friends.search(self.a, "s"), [])
        hits = friends.search(self.a, "soc_friend_")
        self.assertIn(self.b, [h["id"] for h in hits])
        db.save_profile(self.b, {"discoverable": "0"})
        hits = friends.search(self.a, "soc_friend_")
        self.assertNotIn(self.b, [h["id"] for h in hits])

    def test_suggested_is_one_hop(self):
        self.make_friends(self.a, self.b)
        self.make_friends(self.b, self.c)
        ids = [s["id"] for s in friends.suggested(self.a)]
        self.assertIn(self.c, ids)
        self.assertNotIn(self.b, ids)


class TestDM(SocialBase):

    def test_only_friends_can_chat(self):
        msg, err = dm.send(self.a, self.b, "text", "hi")
        self.assertIsNone(msg)
        self.assertIn("好友", err)
        self.assertIsNone(dm.list_messages(self.a, self.b))

    def test_text_send_read_and_unread(self):
        self.make_friends(self.a, self.b)
        msg, err = dm.send(self.a, self.b, "text", "  今晚对一下基线  ")
        self.assertIsNone(err)
        self.assertEqual(msg["content"], "今晚对一下基线")
        self.assertTrue(msg["mine"])
        self.assertEqual(dm.unread_total(self.b), 1)
        self.assertEqual(dm.unread_by_peer(self.b), {self.a: 1})

        data = dm.list_messages(self.b, self.a)
        self.assertEqual(data["peer"]["id"], self.a)
        self.assertEqual(len(data["items"]), 1)
        self.assertFalse(data["items"][0]["mine"])

        self.assertEqual(dm.mark_read(self.b, self.a), 1)
        self.assertEqual(dm.unread_total(self.b), 0)
        convs = dm.conversations(self.b)
        self.assertEqual(convs[0]["peer"]["id"], self.a)
        self.assertEqual(convs[0]["last"]["preview"], "今晚对一下基线")

    def test_empty_and_too_long_rejected(self):
        self.make_friends(self.a, self.b)
        self.assertIn("不能为空", dm.send(self.a, self.b, "text", "   ")[1])
        self.assertIn("太长", dm.send(self.a, self.b, "text", "x" * (dm.MAX_LEN + 1))[1])

    def test_recall_window(self):
        self.make_friends(self.a, self.b)
        msg, _ = dm.send(self.a, self.b, "text", "手滑")
        self.assertTrue(dm.recall(self.a, msg["id"]))
        # 对方不能撤回我的消息
        self.assertFalse(dm.recall(self.b, msg["id"]))
        # 超时不可撤回
        msg2, _ = dm.send(self.a, self.b, "text", "旧消息")
        db.ex("UPDATE dm_messages SET created_at=? WHERE id=?",
              (time.time() - dm.RECALL_WINDOW - 10, msg2["id"]))
        self.assertFalse(dm.recall(self.a, msg2["id"]))
        self.assertEqual(dm.unread_total(self.b), 1)  # 只有未撤回的那条算未读

    def test_calendar_card_snapshot(self):
        self.make_friends(self.a, self.b)
        day = (date.today() + timedelta(days=2)).isoformat()
        db.create_exp_plan(day, "跑通 baseline", est_hours=2, uid=self.a, shared=1)
        msg, err = dm.send(self.a, self.b, "calendar_card", "", {})
        self.assertIsNone(err)
        payload = msg["payload"]
        self.assertTrue(payload.get("snapshot_at"))
        titles = [i.get("title") for i in payload.get("items") or []]
        self.assertIn("跑通 baseline", titles)

    def test_experiment_card_hides_nothing_but_requires_access(self):
        self.make_friends(self.a, self.b)
        card = cards.experiment_card(999999, self.a)
        self.assertIsNone(card)
        msg, err = dm.send(self.a, self.b, "experiment_card", "", {"exp_id": 999999})
        self.assertIsNone(msg)
        self.assertIn("实验", err)


class TestCalendarShare(SocialBase):

    def test_scope_and_link_view(self):
        self.assertEqual(calendar_share.scope_of(self.a), "off")
        ok, payload = friends.request(self.a, NAMES[self.b])
        fid = friends.pending_in(self.b)[0]["fid"]
        friends.answer(self.b, fid, "accept")

        self.assertTrue(calendar_share.set_scope(self.a, "friends"))
        self.assertEqual(calendar_share.scope_of(self.a), "friends")
        self.assertFalse(calendar_share.set_scope(self.a, "public"))

        d1 = date.today().isoformat()
        d2 = (date.today() + timedelta(days=1)).isoformat()
        db.create_exp_plan(d1, "公开的计划", est_hours=1.5, uid=self.a, shared=1)
        db.create_exp_plan(d2, "私密的计划", est_hours=1, uid=self.a, shared=0)

        other = calendar_share.friend_calendar(self.b, self.a, d1, d2)
        self.assertIsNotNone(other)
        titles = [i["title"] for i in other["items"]]
        self.assertIn("公开的计划", titles)
        self.assertNotIn("私密的计划", titles)
        # 只露四个字段
        self.assertEqual(set(other["items"][0]), {"plan_date", "title", "status", "est_hours"})

        # 未开共享的好友看不到
        self.assertIsNone(calendar_share.friend_calendar(self.a, self.b, d1, d2))

        link = calendar_share.create_link(self.a, 14)
        self.assertTrue(link["url"].startswith("/cal/"))
        view = calendar_share.public_view(link["token"])
        self.assertIsNotNone(view)
        self.assertEqual(view["owner"]["id"], self.a)
        self.assertIn("公开的计划", [i["title"] for i in view["items"]])

        self.assertTrue(calendar_share.revoke(self.a, link["id"]))
        self.assertIsNone(calendar_share.public_view(link["token"]))

    def test_public_page_renders(self):
        day = (date.today() + timedelta(days=1)).isoformat()
        db.create_exp_plan(day, "页面上要看到的计划", uid=self.a, shared=1)
        link = calendar_share.create_link(self.a, 7)
        r = self.client.get(link["url"])
        self.assertEqual(r.status_code, 200)
        self.assertIn("页面上要看到的计划".encode(), r.data)
        r = self.client.get("/cal/not-a-real-token")
        self.assertEqual(r.status_code, 404)


class TestInviteeBound(SocialBase):

    def test_only_invitee_can_join(self):
        pid = db.create_project("定向邀请项目", uid=self.a)
        inv = db.create_project_invite(pid, "viewer", 72, 1, uid=self.a, invitee_id=self.b)
        self.assertTrue(inv)
        wrong = db.apply_project_join(inv["token"], uid=self.c)
        self.assertEqual(wrong.get("status"), "wrong_invitee")
        ok = db.apply_project_join(inv["token"], uid=self.b)
        self.assertEqual(ok.get("status"), "created")
        self.assertTrue(db.decide_join_request(ok["request_id"], pid, True, uid=self.a))
        self.assertEqual(db.get_project_role(pid, self.b), "viewer")

    def test_friend_invites_api(self):
        self.make_friends(self.a, self.b)
        pid = db.create_project("好友邀请项目", uid=self.a)
        self.login(self.a)
        r = self.client.get("/api/projects/%d/friends-candidates" % pid)
        self.assertEqual(r.status_code, 200)
        self.assertIn(self.b, [x["id"] for x in r.get_json()["items"]])

        r = self.client.post("/api/projects/%d/invites/friends" % pid,
                             json={"friend_ids": [self.b], "role": "editor"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["ok"])
        role = db.get_project_role(pid, self.b)
        self.assertIn(role, ("", None))  # 还没接受，只是收到邀请
        msgs = dm.list_messages(self.b, self.a)
        self.assertEqual(msgs["items"][-1]["kind"], "project_invite")


class TestFriendPages(SocialBase):

    def test_friends_page_renders(self):
        self.login(self.a)
        r = self.client.get("/friends")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"fz-chat", r.data)
        self.assertIn(b"fz-mini", r.data)

    def test_dm_requires_friend_over_http(self):
        self.login(self.a)
        r = self.client.get("/api/dm/messages?with=%d" % self.b)
        self.assertEqual(r.status_code, 403)
        r = self.client.post("/api/dm/messages", json={"with": self.b, "content": "hi"})
        self.assertEqual(r.status_code, 403)


class TestCalendarOverlay(SocialBase):
    """H5 好友日历叠加：接口权限 + 只读字段 + 过期 410。"""

    def test_friend_overlay_api(self):
        self.make_friends(self.a, self.b)
        calendar_share.set_scope(self.a, "friends")
        today = date.today().isoformat()
        db.create_exp_plan(today, "叠加可见的计划", est_hours=2, uid=self.a, shared=1)
        db.create_exp_plan(today, "叠加私密的计划", uid=self.a, shared=0)

        self.login(self.b)
        r = self.client.get("/api/calendar/friend/%d?month=%s" % (self.a, today[:7]))
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual(data["scope"], "friends")
        self.assertEqual(data["owner"]["id"], self.a)
        titles = [i["title"] for i in data["items"]]
        self.assertIn("叠加可见的计划", titles)
        self.assertNotIn("叠加私密的计划", titles)
        self.assertEqual(set(data["items"][0]), {"plan_date", "title", "status", "est_hours"})

        # 不是好友、或者对方没开共享 → 403
        self.login(self.c)
        r = self.client.get("/api/calendar/friend/%d" % self.a)
        self.assertEqual(r.status_code, 403)

        # 关闭共享后好友也看不到
        calendar_share.set_scope(self.a, "off")
        self.login(self.b)
        r = self.client.get("/api/calendar/friend/%d" % self.a)
        self.assertEqual(r.status_code, 403)

    def test_expired_link_410_and_revoked_404(self):
        link = calendar_share.create_link(self.a, 1)
        db.ex("UPDATE calendar_shares SET expires_at=? WHERE id=?",
              (time.time() - 10, link["id"]))
        r = self.client.get(link["url"])
        self.assertEqual(r.status_code, 410)
        self.assertIn("过期".encode(), r.data)

        link2 = calendar_share.create_link(self.a, 7)
        self.assertTrue(calendar_share.revoke(self.a, link2["id"]))
        r = self.client.get(link2["url"])
        self.assertEqual(r.status_code, 404)

        r = self.client.get("/cal/no-such-token")
        self.assertEqual(r.status_code, 404)


class TestSocialAudit(SocialBase):
    """H6 审计留痕：加好友 / 拉黑 / 拉人进项目 / 生成日历链接。"""

    def tearDown(self):
        db.ex("DELETE FROM audit_log WHERE stage IN ('social','calendar','project')"
              " AND user_id IN (?,?,?)", (self.a, self.b, self.c))

    def _actions(self, uid):
        return [r["action"] for r in db.q(
            "SELECT action FROM audit_log WHERE user_id=? ORDER BY id", (uid,))]

    def test_friend_flow_writes_audit(self):
        self.login(self.a)
        r = self.client.post("/api/friends/request", json={"username": NAMES[self.b]})
        self.assertEqual(r.status_code, 200)
        self.assertIn("好友申请", self._actions(self.a))

        fid = friends.pending_in(self.b)[0]["fid"]
        self.login(self.b)
        r = self.client.post("/api/friends/%d/accept" % fid)
        self.assertEqual(r.status_code, 200)
        self.assertIn("接受好友申请", self._actions(self.b))

        # 拉黑（模块层入口，未来接 UI 时自动留痕）
        ok, _ = friends.block(self.a, self.c)
        self.assertTrue(ok)
        self.assertIn("拉黑好友", self._actions(self.a))

        # 删好友
        fid_ab = friends.raw_between(self.a, self.b)["id"]
        self.login(self.a)
        r = self.client.delete("/api/friends/%d" % fid_ab)
        self.assertEqual(r.status_code, 200)
        self.assertIn("删除好友", self._actions(self.a))

    def test_project_invite_and_link_audit(self):
        self.make_friends(self.a, self.b)
        pid = db.create_project("审计留痕项目", uid=self.a)
        self.login(self.a)
        r = self.client.post("/api/projects/%d/invites/friends" % pid,
                             json={"friend_ids": [self.b], "role": "viewer"})
        self.assertEqual(r.status_code, 200)
        r = self.client.post("/api/calendar/share/link", json={"days": 7})
        self.assertEqual(r.status_code, 200)

        rows = {(x["stage"], x["action"]) for x in db.q(
            "SELECT stage, action FROM audit_log WHERE user_id=?", (self.a,))}
        self.assertIn(("project", "邀请好友加入项目"), rows)
        self.assertIn(("calendar", "生成日历只读链接"), rows)


if __name__ == "__main__":
    unittest.main()
