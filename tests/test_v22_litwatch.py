"""第二十二版 J1：文献雷达（保存检索条件 → 新论文进「待读」）。

覆盖：
- 首次只建基线不推送历史论文；之后只落新命中候选并只通知一次，重复巡检不重复推；
- 已收藏过的 DOI / arXiv id 不再进候选；
- 关闭 / 删除后不再触发；外部检索关闭 / 超时静默降级、不阻塞文献列表；
- viewer 不能创建，跨项目不可见；每次最多推 10 条；
- 候选支持收藏 / 转为想法 / 忽略；现有文献列表与 refs.bib 行为不变；
- search_papers 作者 / arXiv 分类过滤扩展（不传时原行为不变）。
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
import config  # noqa: E402
from core import db  # noqa: E402
from core.ai import dataset_search  # noqa: E402
from core.analysis import litwatch, refs as refs_mod  # noqa: E402

UID, PID = 884001, 884002
VIEWER, OTHER = 884003, 884004
OTHER_PID = 884005
T0 = 1700000000.0


class LitWatchTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        for uid, name in ((UID, "lw_owner"), (VIEWER, "lw_viewer"), (OTHER, "lw_other")):
            db.ex("INSERT OR REPLACE INTO users(id,username,password_hash,role,created_at) "
                  "VALUES(?,?,?,?,?)", (uid, name, "x", "member", db.now()))
        for pid, owner in ((PID, UID), (OTHER_PID, OTHER)):
            db.ex("DELETE FROM projects WHERE id=?", (pid,))
            db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
                  "VALUES(?,?,?,?,?)", (pid, owner, "J1 测试项目 %s" % pid, "", db.now()))
            db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
                  "VALUES(?,?,?,?)", (pid, owner, "owner", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, VIEWER, "viewer", db.now()))

    def setUp(self):
        self._ctx = config.as_user(UID)
        self._ctx.__enter__()
        for table in ("ref_feed_items", "ref_watches", "refs", "experiment_refs",
                      "research_ideas", "notifications"):
            db.ex("DELETE FROM %s" % table)
        self._login(UID)

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def _login(self, uid):
        with self.client.session_transaction() as sess:
            sess["uid"] = uid
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def _paper(self, title, doi="", url="", year=2025, venue="NeurIPS"):
        return {"title": title, "authors": "Alice, Bob", "year": year,
                "url": url or ("https://doi.org/" + doi if doi else
                               "https://arxiv.org/abs/2401.00001"),
                "abstract": "abstract of " + title, "source": "OpenAlex",
                "cited_by": 10, "venue": venue, "venue_tier": "CCF-A"}

    def _new_watch(self, query="vqa", interval="daily", name="VQA 订阅"):
        r = self.client.post("/api/projects/%s/watches" % PID, json={
            "name": name, "query": query, "authors": "", "year_from": 2024,
            "interval": interval})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r.get_json()["watch"]["id"]

    def _run(self, wid, now_ts, papers):
        return litwatch.run_watch(wid, now_ts=now_ts, search_fn=lambda *a, **k: list(papers))

    def _notif_count(self):
        row = db.q1("SELECT COUNT(*) AS n FROM notifications WHERE user_id=? AND kind='litwatch'",
                    (UID,))
        return int((row or {}).get("n") or 0)

    def test_baseline_then_new_hits_once(self):
        wid = self._new_watch("vqa hallucination")
        history = [self._paper("Old Paper A", doi="10.1/old-a"),
                   self._paper("Old Paper B", url="https://arxiv.org/abs/2301.00002")]
        # 首次：只建基线，不推送历史论文
        res = self._run(wid, T0, history)
        self.assertTrue(res["ok"])
        self.assertTrue(res.get("baseline"))
        self.assertEqual(res["new"], 0)
        self.assertEqual(db.list_ref_feed_items(PID, status="new"), [])
        self.assertEqual(self._notif_count(), 0)
        w = db.get_ref_watch(wid)
        self.assertEqual(int(w["baseline_done"]), 1)
        self.assertAlmostEqual(w["last_success_at"], T0)
        # 第二次巡检：只有新命中进候选，只通知一次
        paper_new1 = self._paper("New Paper 1", doi="10.1/new-1")
        paper_new2 = self._paper("New Paper 2", url="https://arxiv.org/abs/2401.12345")
        t1 = T0 + 86400 + 1
        res = self._run(wid, t1, history + [paper_new1, paper_new2])
        self.assertFalse(res.get("baseline"))
        self.assertEqual(res["new"], 2)
        items = db.list_ref_feed_items(PID, status="new")
        self.assertEqual(len(items), 2)
        self.assertEqual({x["title"] for x in items}, {"New Paper 1", "New Paper 2"})
        self.assertEqual({x["status"] for x in items}, {"new"})
        self.assertEqual(self._notif_count(), 1)
        # 第三次巡检同两条：不重复进候选、不重复通知
        t2 = t1 + 86400 + 1
        res = self._run(wid, t2, history + [paper_new1, paper_new2])
        self.assertEqual(res["new"], 0)
        self.assertEqual(len(db.list_ref_feed_items(PID, status="new")), 2)
        self.assertEqual(self._notif_count(), 1)
        # 巡检只通知站内（默认 notify 未开启 / 事件白名单无 litwatch）
        with mock.patch("core.integration.notify.send_to_user") as send:
            self._run(wid, t2 + 86401, history + [paper_new1, paper_new2,
                                                  self._paper("New Paper 3", doi="10.1/new-3")])
            self.assertFalse(send.called)
        self.assertEqual(self._notif_count(), 2)

    def test_collected_doi_and_arxiv_not_candidates(self):
        refs_mod.add_metadata(PID, {
            "title": "Already Collected", "authors": "A", "year": 2025,
            "doi": "10.1/collected", "url": "https://doi.org/10.1/collected",
            "venue": "ICML"}, uid=UID)
        refs_mod.add_metadata(PID, {
            "title": "Arxiv Collected", "authors": "B", "year": 2024,
            "url": "https://arxiv.org/abs/2402.99999"}, uid=UID)
        wid = self._new_watch("q")
        base = [self._paper("History", doi="10.1/history")]
        self._run(wid, T0, base)
        dup_doi = self._paper("Already Collected", doi="10.1/collected")
        dup_ax = self._paper("Arxiv Collected", url="https://arxiv.org/abs/2402.99999")
        fresh = self._paper("Fresh One", doi="10.1/fresh")
        res = self._run(wid, T0 + 86401, base + [dup_doi, dup_ax, fresh])
        self.assertEqual(res["new"], 1)
        items = db.list_ref_feed_items(PID, status="new")
        self.assertEqual([x["title"] for x in items], ["Fresh One"])

    def test_patrol_due_and_interval(self):
        wid = self._new_watch("q", interval="daily")
        papers = [self._paper("Old", doi="10.1/o")]
        # 首次立即到点（建基线）
        self.assertEqual(len(litwatch.due_watches(now_ts=T0)), 1)
        litwatch.patrol_once(now_ts=T0, search_fn=lambda *a, **k: list(papers))
        self.assertEqual(litwatch.due_watches(now_ts=T0 + 100), [])
        newp = self._paper("After Day", doi="10.1/newday")
        out = litwatch.patrol_once(now_ts=T0 + 86401,
                                   search_fn=lambda *a, **k: list(papers + [newp]))
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["new"], 1)
        # 未到点不巡检
        self.assertEqual(litwatch.patrol_once(now_ts=T0 + 86402,
                                              search_fn=lambda *a, **k: []), [])
        # 多 watch 串行；单个失败不影响另一个
        wid2 = self._new_watch("q2", interval="daily", name="另一个")
        def flaky(query, **kw):
            if query == "q2":
                raise RuntimeError("network down")
            return papers
        out = litwatch.patrol_once(now_ts=T0 + 2 * 86401, search_fn=flaky)
        self.assertEqual({x["watch_id"] for x in out}, {wid, wid2})
        err = db.get_ref_watch(wid2)
        self.assertIn("network down", err["last_error"])

    def test_disable_delete_and_external_off(self):
        wid = self._new_watch("q")
        self._run(wid, T0, [self._paper("Old", doi="10.1/o")])
        # 关闭：不再到点、不触发
        r = self.client.put("/api/watches/%s" % wid, json={"enabled": False})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(litwatch.due_watches(now_ts=T0 + 10 * 86400), [])
        called = []
        res = litwatch.run_watch(wid, now_ts=T0 + 86401,
                                 search_fn=lambda *a, **k: called.append(1) or [])
        self.assertEqual(res.get("skipped"), "disabled")
        self.assertEqual(called, [])
        r = self.client.post("/api/watches/%s/run" % wid, json={})
        self.assertEqual(r.status_code, 400)
        # 删除：watch 与候选都清掉
        r = self.client.post("/api/watches/%s/run" % wid, json={})
        db.update_ref_watch(wid, enabled=1, baseline_done=1, last_run_at=T0,
                            last_success_at=T0)
        self._run(wid, T0 + 86401, [self._paper("New", doi="10.1/n")])
        self.assertEqual(len(db.list_ref_feed_items(PID, status="new")), 1)
        r = self.client.delete("/api/watches/%s" % wid)
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(db.get_ref_watch(wid))
        self.assertEqual(db.list_ref_feed_items(PID, status="new"), [])
        # 外部检索关闭：不发外部请求、不报错、保留上次成功时间
        wid2 = self._new_watch("q2")
        self._run(wid2, T0, [self._paper("Old2", doi="10.1/o2")])
        old_success = db.get_ref_watch(wid2)["last_success_at"]
        with mock.patch.object(litwatch.dataset_search, "enabled", return_value=False), \
                mock.patch.object(litwatch.dataset_search, "search_papers",
                                  side_effect=AssertionError("不应发外部请求")):
            res = litwatch.run_watch(wid2, now_ts=T0 + 86401)
        self.assertTrue(res["ok"])
        self.assertEqual(res.get("skipped"), "disabled_external")
        self.assertEqual(res["new"], 0)
        w = db.get_ref_watch(wid2)
        self.assertAlmostEqual(w["last_success_at"], old_success)
        self.assertIn("外部检索已关闭", w["last_error"])
        for url in ("/api/projects/%s/refs" % PID,
                    "/api/projects/%s/refs.bib" % PID,
                    "/api/projects/%s/watches" % PID):
            self.assertEqual(self.client.get(url).status_code, 200)
        # 外部超时：静默降级、记 last_error、不影响文献列表
        wid3 = self._new_watch("q3")
        self._run(wid3, T0, [self._paper("Old3", doi="10.1/o3")])
        with mock.patch.object(litwatch.dataset_search, "search_papers",
                               side_effect=RuntimeError("read timed out token=secret")):
            res = litwatch.run_watch(wid3, now_ts=T0 + 86401)
        self.assertFalse(res["ok"])
        w = db.get_ref_watch(wid3)
        self.assertIn("timed out", w["last_error"])
        from core import crypto as crypto_mod
        self.assertEqual(w["last_error"],
                         crypto_mod.redact("read timed out token=secret")[:300])
        self.assertEqual(self.client.get("/api/projects/%s/refs" % PID).status_code, 200)
        # 接口展示 last_error 已脱敏
        items = self.client.get("/api/projects/%s/watches" % PID).get_json()["items"]
        shown = [x for x in items if x["id"] == wid3][0]
        self.assertIn("timed out", shown["last_error"])

    def test_permissions_and_cross_project(self):
        # viewer 看不到创建入口在页面层由模板控制；直接调接口也不能创建
        self._login(VIEWER)
        r = self.client.post("/api/projects/%s/watches" % PID,
                             json={"query": "vqa", "interval": "daily"})
        self.assertEqual(r.status_code, 403)
        # 跨项目不可见：另一个 owner 访问本项目 watch 接口 → 404
        self._login(OTHER)
        r = self.client.post("/api/projects/%s/watches" % PID, json={"query": "x"})
        self.assertEqual(r.status_code, 404)
        self._login(UID)
        wid = self._new_watch("q")
        self._run(wid, T0, [self._paper("Old", doi="10.1/o")])
        self._run(wid, T0 + 86401, [self._paper("New", doi="10.1/n")])
        item = db.list_ref_feed_items(PID, status="new")[0]
        self._login(OTHER)
        self.assertEqual(self.client.post("/api/watch-items/%s/save" % item["id"], json={}).status_code, 404)
        self.assertEqual(self.client.put("/api/watches/%s" % wid, json={"enabled": False}).status_code, 404)
        self._login(VIEWER)
        self.assertEqual(self.client.get("/api/projects/%s/watches" % PID).status_code, 200)
        self.assertEqual(self.client.post("/api/watch-items/%s/save" % item["id"], json={}).status_code, 403)
        self.assertEqual(self.client.post("/api/watch-items/%s/idea" % item["id"], json={}).status_code, 403)
        self.assertEqual(self.client.post("/api/watch-items/%s/ignore" % item["id"], json={}).status_code, 403)
        # viewer 直接建 watch 仍 403（即使已存在）
        self.assertEqual(self.client.post("/api/projects/%s/watches" % PID,
                                          json={"query": "x"}).status_code, 403)

    def test_candidate_actions_and_existing_refs(self):
        wid = self._new_watch("q")
        self._run(wid, T0, [self._paper("Old", doi="10.1/o")])
        self._run(wid, T0 + 86401, [
            self._paper("Save Me", doi="10.1/save"),
            self._paper("Idea Me", doi="10.1/idea"),
            self._paper("Ignore Me", doi="10.1/ignore"),
            self._paper("Limit A", doi="10.1/la"),
            self._paper("Limit B", doi="10.1/lb"),
        ])
        # 单次最多推 10 条，这里是 5 条；先验证 <=10
        items = db.list_ref_feed_items(PID, status="new")
        self.assertEqual(len(items), 5)
        by_title = {x["title"]: x for x in items}
        # 收藏
        r = self.client.post("/api/watch-items/%s/save" % by_title["Save Me"]["id"], json={})
        self.assertEqual(r.status_code, 200)
        ref_id = r.get_json()["ref_id"]
        self.assertTrue(db.get_ref(ref_id))
        self.assertEqual(db.get_ref_feed_item(by_title["Save Me"]["id"])["status"], "saved")
        # 转为想法
        r = self.client.post("/api/watch-items/%s/idea" % by_title["Idea Me"]["id"], json={})
        self.assertEqual(r.status_code, 200)
        idea = db.get_idea(r.get_json()["idea_id"])
        self.assertIsNotNone(idea)
        self.assertEqual(idea["title"], "Idea Me")
        self.assertEqual(idea["status"], "inbox")
        self.assertEqual(db.get_ref_feed_item(by_title["Idea Me"]["id"])["status"], "saved")
        # 忽略
        r = self.client.post("/api/watch-items/%s/ignore" % by_title["Ignore Me"]["id"], json={})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(db.get_ref_feed_item(by_title["Ignore Me"]["id"])["status"], "ignored")
        # 仍为 new 的候选
        remaining = db.list_ref_feed_items(PID, status="new")
        self.assertEqual({x["title"] for x in remaining}, {"Limit A", "Limit B"})
        # 现有文献列表与 refs.bib 行为不变
        data = self.client.get("/api/projects/%s/refs" % PID).get_json()
        self.assertEqual(len(data["items"]), 1)
        bib = self.client.get("/api/projects/%s/refs.bib" % PID).get_data(as_text=True)
        self.assertIn("@article{", bib)
        self.assertIn("Save Me", bib)

    def test_max_push_per_run_and_duplicate_manual(self):
        wid = self._new_watch("q")
        self._run(wid, T0, [])
        many = [self._paper("Paper %02d" % i, doi="10.1/m%02d" % i) for i in range(15)]
        res = self._run(wid, T0 + 86401, many)
        self.assertEqual(res["new"], 10)       # 每次最多推 10 条
        self.assertEqual(len(db.list_ref_feed_items(PID, status="new")), 10)
        self.assertEqual(self._notif_count(), 1)
        # 下一轮把剩余 5 条补进候选，之前的不重复
        res2 = self._run(wid, T0 + 2 * 86401, many)
        self.assertEqual(res2["new"], 5)
        titles = [x["title"] for x in db.list_ref_feed_items(PID, status="new")]
        self.assertEqual(len(titles), 15)
        self.assertEqual(len(set(titles)), 15)
        # 人工「仍然要」：候选 DOI 与已收藏重复时仍可保存并合并
        refs_mod.add_metadata(PID, {"title": "Paper 00", "authors": "A", "year": 2025,
                                    "doi": "10.1/m00"}, uid=UID)
        item0 = [x for x in db.list_ref_feed_items(PID, status="new")
                 if x["title"] == "Paper 00"][0]
        r = self.client.post("/api/watch-items/%s/save" % item0["id"], json={})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.get_json()["created"])
        self.assertEqual(r.get_json()["ref_id"],
                         db.q1("SELECT id FROM refs WHERE project_id=? AND doi='10.1/m00'",
                               (PID,))["id"])

    def test_search_papers_extension(self):
        calls = []

        class Resp:
            def __init__(self, payload=None, content=b""):
                self._payload = payload or {}
                self.content = content

            def raise_for_status(self):
                pass

            def json(self):
                return self._payload

        def fake_get(url, params, timeout):
            calls.append((url, dict(params)))
            if "openalex" in url:
                return Resp({"results": [
                    {"title": "Authored Paper", "publication_year": 2025,
                     "authorships": [{"author": {"display_name": "Alice"}}],
                     "primary_location": {"source": {"display_name": "NeurIPS"}},
                     "doi": "https://doi.org/10.1/authored", "cited_by_count": 3}]})
            xml = (b"<feed xmlns='http://www.w3.org/2005/Atom'>"
                   b"<entry><id>http://arxiv.org/abs/2401.5</id><title>Cat Paper</title>"
                   b"<summary>abs</summary><published>2025-01-01T00:00:00Z</published>"
                   b"<author><name>Alice</name></author></entry></feed>")
            return Resp(content=xml)

        with mock.patch.object(dataset_search, "_get", side_effect=fake_get):
            items = dataset_search.search_papers("vqa", limit=1, authors="Alice, Bob",
                                                 category="cs.CV")
        self.assertTrue(items)
        oa = [c for c in calls if "openalex" in c[0]][0][1]
        self.assertIn("raw_author_name.search:Alice", oa.get("filter", ""))
        # 作者过滤生效：即使 OpenAlex 只返回 1 条也够 limit=1；再测 ArXiv 分类
        calls.clear()
        with mock.patch.object(dataset_search, "_get", side_effect=fake_get):
            def fake_get_empty(url, params, timeout):
                calls.append((url, dict(params)))
                if "openalex" in url:
                    return Resp({"results": []})
                return fake_get(url, params, timeout)
            with mock.patch.object(dataset_search, "_get", side_effect=fake_get_empty):
                items2 = dataset_search.search_papers("vqa", limit=1, authors="Alice",
                                                      category="cs.CV")
        ax = [c for c in calls if "arxiv" in c[0]][0][1]["search_query"]
        self.assertIn("au:Alice", ax)
        self.assertIn("cat:cs.CV", ax)
        self.assertTrue(items2)
        # 不传 authors / category 时查询串保持原样
        calls.clear()
        with mock.patch.object(dataset_search, "_get", side_effect=fake_get_empty):
            dataset_search.search_papers("vqa", limit=1)
        ax = [c for c in calls if "arxiv" in c[0]][0][1]["search_query"]
        self.assertEqual(ax, "all:vqa")
        self.assertNotIn("raw_author_name", [c for c in calls if "openalex" in c[0]][0][1].get("filter", ""))


if __name__ == "__main__":
    unittest.main()
