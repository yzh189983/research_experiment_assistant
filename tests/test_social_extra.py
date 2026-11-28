"""R4/R5/R6/R7：技能标签、资源空档共享、结论附议、本周进展摘要。

这几条的共同点是「多给一点信息」的诱惑很大，所以硬边界都写进测试：
- 摘要不带实验 id / 项目 id / 路径 / 内网地址；
- 技能标签超 8 个或超长直接拒绝，不静默截断；
- 结论附议只对「真的收到卡」的人开放，且必须写理由；
- 资源空档只出卡型号 / 显存 / 时段，默认关闭。
"""
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402
from core.social import digest, endorse, resource_share, skills  # noqa: E402
from tests.test_social import SocialBase  # noqa: E402


class ExtraBase(SocialBase):

    def setUp(self):
        super().setUp()
        db.ex("DELETE FROM conclusion_endorsements")
        db.ex("DELETE FROM conclusions WHERE user_id IN (?,?,?)", (self.a, self.b, self.c))
        db.ex("DELETE FROM runs WHERE user_id IN (?,?,?)", (self.a, self.b, self.c))
        db.ex("DELETE FROM experiments WHERE user_id IN (?,?,?)", (self.a, self.b, self.c))
        db.ex("DELETE FROM hosts WHERE user_id IN (?,?,?)", (self.a, self.b, self.c))
        self.make_friends(self.a, self.b)
        self.make_friends(self.a, self.c)
        self.make_friends(self.b, self.c)


class TestSkills(ExtraBase):

    def test_normalize_splits_and_dedupes(self):
        tags, err = skills.normalize("PyTorch，统计建模、PyTorch / SSH 集群")
        self.assertIsNone(err)
        self.assertEqual(tags, ["PyTorch", "统计建模", "SSH 集群"])

    def test_normalize_accepts_list(self):
        tags, err = skills.normalize(["配准一致性", "高斯泼溅"])
        self.assertIsNone(err)
        self.assertEqual(tags, ["配准一致性", "高斯泼溅"])

    def test_rejects_more_than_eight(self):
        tags, err = skills.normalize(["技能%d" % i for i in range(9)])
        self.assertIsNone(tags)
        self.assertIn("8", err)

    def test_rejects_too_long_tag(self):
        tags, err = skills.normalize(["这是一个超过十六个字的技能标签用来测试拒绝逻辑"])
        self.assertIsNone(tags)
        self.assertIn("16", err)

    def test_stores_and_reads_back(self):
        db.save_profile(self.a, {"skills": ["PyTorch", "多模态"]})
        self.assertEqual(skills.of(self.a), ["PyTorch", "多模态"])

    def test_reads_legacy_string(self):
        db.save_profile(self.a, {"skills": "PyTorch，多模态"})
        self.assertEqual(skills.of(self.a), ["PyTorch", "多模态"])

    def test_search_by_skill(self):
        from core.social import friends
        db.save_profile(self.b, {"skills": ["高斯泼溅"]})
        db.save_profile(self.c, {"skills": ["统计建模"]})
        hits = friends.search(self.a, "", skill="高斯泼溅")
        self.assertEqual([h["id"] for h in hits], [self.b])
        self.assertEqual(hits[0]["skills"], ["高斯泼溅"])
        self.assertNotIn("email", hits[0])


class TestDigest(ExtraBase):

    def setUp(self):
        super().setUp()
        db.ex("DELETE FROM runs WHERE user_id IN (?,?,?)", (self.a, self.b, self.c))
        self.eid = db.create_experiment("摘要实验", "让摘要能取到数", uid=self.a)
        self.host = db.add_host({"name": "摘要机", "host": "10.0.0.9", "username": "root"},
                                uid=self.a)

    def test_build_has_numbers_and_no_ids(self):
        import json
        rid1 = db.create_run(self.eid, self.host, "/Users/someone/a", "/Users/someone/b",
                             uid=self.a)
        db.update_run(rid1, uid=self.a, status="finished", finished_at=time.time(),
                      metrics_json=json.dumps([{"name": "val_acc", "value": 0.8}]))
        rid2 = db.create_run(self.eid, self.host, "/Users/someone/c", "/Users/someone/d",
                             uid=self.a)
        db.update_run(rid2, uid=self.a, status="finished", finished_at=time.time(),
                      metrics_json=json.dumps([{"name": "val_acc", "value": 0.85}]))

        data = digest.build(self.a, 7)
        self.assertEqual(data["stats"]["runs"], 2)
        self.assertEqual(data["stats"]["finished"], 2)
        self.assertEqual(data["stats"]["success_rate"], 100)
        self.assertIn("val_acc", data["text"])
        self.assertIn("0.850", data["text"])

        # 硬边界：不带任何 id / 路径 / 内网地址
        text = data["text"]
        self.assertNotIn("#%d" % self.eid, text)
        self.assertNotIn("experiment_id", text)
        self.assertNotIn("/Users/", text)
        self.assertNotIn("10.0.0.9", text)
        self.assertNotIn("someone", text)

    def test_failed_runs_report_causes(self):
        import json
        rid = db.create_run(self.eid, self.host, "/tmp/a", "/tmp/b", uid=self.a)
        db.update_run(rid, uid=self.a, status="failed", finished_at=time.time(),
                      diagnosis_json=json.dumps({"cause": "显存不足"}))
        data = digest.build(self.a, 7)
        self.assertEqual(data["stats"]["failed"], 1)
        self.assertIn("显存不足", data["text"])

    def test_empty_window_is_not_blank(self):
        data = digest.build(self.b, 7)
        self.assertEqual(data["stats"]["runs"], 0)
        self.assertIn("没有新的运行记录", data["text"])

    def test_digest_card_payload_is_text_only(self):
        from core.social import dm
        text = digest.build(self.a, 7)["text"]
        msg, err = dm.send(self.a, self.b, "digest_card", "", {"text": text,
                                                              "run_ids": [1, 2, 3]})
        self.assertIsNone(err)
        payload = msg["payload"]
        self.assertEqual(set(payload.keys()), {"text"})
        self.assertNotIn("run_ids", payload)

    def test_empty_digest_card_rejected(self):
        from core.social import dm
        msg, err = dm.send(self.a, self.b, "digest_card", "", {"text": "   "})
        self.assertIsNone(msg)
        self.assertIn("空", err)


class TestEndorse(ExtraBase):

    def setUp(self):
        super().setUp()
        self.cid = db.add_conclusion(
            0, "低资源场景下大模型存在系统性幻觉", uid=self.a,
            conditions="样本量 < 1000", counterexamples="换成检索增强后消失",
            evidence=[{"metric": "hallucination_rate", "value": "0.31", "run_id": 7}])

    def test_only_receiver_can_endorse(self):
        res, err = endorse.send_card(self.a, self.cid, [self.b])
        self.assertIsNone(err)
        self.assertEqual(res["count"], 1)
        # b 收到过卡，可以表态
        data, err = endorse.endorse(self.b, self.cid, "endorse", "我在两个数据集上复现了")
        self.assertIsNone(err)
        # c 没收到卡
        data, err = endorse.endorse(self.c, self.cid, "endorse", "我也觉得是")
        self.assertIsNone(data)
        self.assertIn("只有收到", err)

    def test_note_is_required(self):
        endorse.send_card(self.a, self.cid, [self.b])
        data, err = endorse.endorse(self.b, self.cid, "endorse", "")
        self.assertIsNone(data)
        self.assertIn("理由", err)
        data, err = endorse.endorse(self.b, self.cid, "endorse", "四个字")
        self.assertIsNone(data)

    def test_repeat_overwrites_not_inserts(self):
        endorse.send_card(self.a, self.cid, [self.b])
        endorse.endorse(self.b, self.cid, "endorse", "第一次附议")
        endorse.endorse(self.b, self.cid, "dispute", "改主意了，有反例")
        rows = db.q("SELECT * FROM conclusion_endorsements WHERE conclusion_id=?", (self.cid,))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["verdict"], "dispute")
        s = endorse.summary(self.cid, self.a)
        self.assertEqual(s["endorse"], 0)
        self.assertEqual(s["dispute"], 1)

    def test_summary_counts_and_mine(self):
        endorse.send_card(self.a, self.cid, [self.b, self.c])
        endorse.endorse(self.b, self.cid, "endorse", "我复现了，结论成立")
        endorse.endorse(self.c, self.cid, "dispute", "我的反例不支持")
        s = endorse.summary(self.cid, self.a)
        self.assertEqual((s["endorse"], s["dispute"], s["total"]), (1, 1, 2))
        self.assertEqual(s["mine"], "")
        # 明细只给所有者看
        self.assertEqual(len(s["items"]), 2)
        self.assertEqual(endorse.summary(self.cid, self.b)["items"], [])

    def test_stale_basis_marks_card(self):
        endorse.send_card(self.a, self.cid, [self.b])
        with mock.patch.object(db, "project_lineage",
                               return_value={"nodes": [], "edges": [],
                                             "stale_conclusions": [{"id": self.cid}]}):
            self.assertTrue(endorse.summary(self.cid, self.a)["stale_basis"])
        self.assertFalse(endorse.summary(self.cid, self.a)["stale_basis"])

    def test_cannot_share_others_conclusion(self):
        res, err = endorse.send_card(self.b, self.cid, [self.a])
        self.assertIsNone(res)
        self.assertIn("无权", err)

    def test_card_payload_hides_run_ids(self):
        endorse.send_card(self.a, self.cid, [self.b])
        msg = db.q1("SELECT payload_json FROM dm_messages WHERE recipient_id=? "
                    "AND kind='conclusion_card'", (self.b,))
        self.assertNotIn("run_id", msg["payload_json"])


class TestResourceShare(ExtraBase):

    def setUp(self):
        super().setUp()
        self.pid = db.create_project("资源空档测试", uid=self.a)
        self.host = db.add_host({"name": "算力机", "host": "127.0.0.1", "username": "root"},
                                uid=self.a)
        self.rid = db.add_project_gpu_resource(
            self.pid, self.host, 0, name="A100 80G", memory_mb=81920, uid=self.a)
        self.assertTrue(self.rid > 0)

    def tearDown(self):
        db.ex("DELETE FROM project_gpu_reservations WHERE project_id=?", (self.pid,))
        db.ex("DELETE FROM project_gpu_resources WHERE project_id=?", (self.pid,))
        db.ex("DELETE FROM project_members WHERE project_id=?", (self.pid,))
        db.ex("DELETE FROM projects WHERE id=?", (self.pid,))
        db.ex("DELETE FROM hosts WHERE id=?", (self.host,))
        super().tearDown()

    def test_default_is_off(self):
        self.assertEqual(resource_share.scope_of(self.a), "off")
        self.login(self.b)
        r = self.client.get("/api/friends/resources/%d" % self.a)
        self.assertEqual(r.status_code, 403)

    def test_friend_sees_models_without_host_details(self):
        ok, err = resource_share.set_scope(self.a, "friends")
        self.assertTrue(ok, err)
        self.login(self.b)
        r = self.client.get("/api/friends/resources/%d" % self.a)
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["registered"])
        self.assertEqual(len(data["models"]), 1)
        model = data["models"][0]
        self.assertEqual(model["name"], "A100 80G")
        self.assertEqual(model["memory_mb"], 81920)
        self.assertTrue(model["borrowable"])
        self.assertTrue(model["free"])
        blob = str(data)
        for leak in ("127.0.0.1", "root", "算力机", "资源空档测试", "project_id", "host"):
            self.assertNotIn(leak, blob)

    def test_reservation_removes_free_window(self):
        now = time.time()
        start, end = now + 2 * 3600, now + 6 * 3600
        self.assertIsNotNone(db.add_project_gpu_reservation(
            self.pid, self.rid, start, end, uid=self.a))
        data = resource_share.slots(self.a)
        self.assertTrue(data["models"])
        for w in data["models"][0]["free"]:
            self.assertFalse(w["start"] < end and w["end"] > start,
                             "被预约的时段不该出现在空档里")

    def test_no_resource_means_unregistered(self):
        db.ex("DELETE FROM project_gpu_resources WHERE project_id=?", (self.pid,))
        resource_share.set_scope(self.a, "friends")
        self.login(self.b)
        r = self.client.get("/api/friends/resources/%d" % self.a)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.get_json()["registered"])

    def test_non_friend_cannot_see(self):
        resource_share.set_scope(self.a, "friends")
        db.ex("DELETE FROM friendships WHERE requester_id=? AND addressee_id=?", (self.a, self.c))
        db.ex("DELETE FROM friendships WHERE requester_id=? AND addressee_id=?", (self.c, self.a))
        self.login(self.c)
        r = self.client.get("/api/friends/resources/%d" % self.a)
        self.assertEqual(r.status_code, 403)


class TestExtraHttp(ExtraBase):

    def setUp(self):
        super().setUp()
        self.eid = db.create_experiment("HTTP 摘要实验", "", uid=self.a)
        self.cid = db.add_conclusion(0, "可以附议的结论", uid=self.a)

    def test_digest_endpoint(self):
        self.login(self.a)
        r = self.client.get("/api/dm/digest?days=7")
        self.assertEqual(r.status_code, 200)
        self.assertIn("text", r.get_json())

    def test_skill_saved_through_profile(self):
        self.login(self.a)
        r = self.client.post("/api/profile", json={"skills": "PyTorch，统计建模"})
        self.assertEqual(r.status_code, 200, r.data[:200])
        self.assertEqual(skills.of(self.a), ["PyTorch", "统计建模"])

        r = self.client.post("/api/profile", json={"skills": ["标签%d" % i for i in range(9)]})
        self.assertEqual(r.status_code, 400)

        r = self.client.get("/api/friends/search?q=&skill=PyTorch")
        self.assertEqual(r.status_code, 200)

    def test_endorse_http_permission(self):
        endorse.send_card(self.a, self.cid, [self.b])

        self.login(self.b)
        r = self.client.post("/api/conclusions/%d/endorsements" % self.cid,
                             json={"verdict": "endorse", "note": "我复现了这个结论"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["summary"]["endorse"], 1)

        self.login(self.c)
        r = self.client.post("/api/conclusions/%d/endorsements" % self.cid,
                             json={"verdict": "endorse", "note": "我也同意这个结论"})
        self.assertEqual(r.status_code, 403)

    def test_endorse_http_requires_note(self):
        endorse.send_card(self.a, self.cid, [self.b])
        self.login(self.b)
        r = self.client.post("/api/conclusions/%d/endorsements" % self.cid,
                             json={"verdict": "endorse", "note": ""})
        self.assertEqual(r.status_code, 400)

    def test_friend_resource_http_roundtrip(self):
        pid = db.create_project("HTTP 资源项目", uid=self.a)
        host = db.add_host({"name": "机", "host": "127.0.0.1", "username": "root"}, uid=self.a)
        db.add_project_gpu_resource(pid, host, 0, name="RTX 4090", memory_mb=24576, uid=self.a)
        self.login(self.a)
        r = self.client.put("/api/profile/resource-share", json={"scope": "friends"})
        self.assertEqual(r.status_code, 200)
        self.login(self.b)
        r = self.client.get("/api/friends/resources/%d" % self.a)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["models"][0]["name"], "RTX 4090")

        self.login(self.a)
        self.client.put("/api/profile/resource-share", json={"scope": "off"})
        self.login(self.b)
        self.assertEqual(self.client.get("/api/friends/resources/%d" % self.a).status_code, 403)

        db.ex("DELETE FROM project_gpu_resources WHERE project_id=?", (pid,))
        db.ex("DELETE FROM project_members WHERE project_id=?", (pid,))
        db.ex("DELETE FROM projects WHERE id=?", (pid,))
        db.ex("DELETE FROM hosts WHERE id=?", (host,))


if __name__ == "__main__":
    unittest.main()
