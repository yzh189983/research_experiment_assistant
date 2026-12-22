"""第二十一版 F2：全局搜索扩展服务器 / 数据集 / 想法 / 文献四类。

覆盖：
- search_all / search_counts 新增四类，limit / offset 对每类生效；
- 权限沿用现有口径：host 按 user_id，项目内数据按项目成员或 owner，且排除软删/归档项目；
- 用户 B 搜不到用户 A 的私有 host / dataset / idea / ref；
- /api/search 的 type 扩展、items 结构与顺序、counts / totals 键；
- /search 页面 type=host 可正常打开、渲染分组并分页。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402

UID_A, UID_B = 972101, 972102
KEY = "ZQ21F2检索"
PAGE_KEY = "ZQ21F2分页"
ITEM_KEYS = {"type", "icon", "id", "title", "sub", "href"}
ALL_TYPES = ("experiments", "projects", "conclusions", "runs",
             "hosts", "datasets", "ideas", "refs")
NEW_TYPES = ("hosts", "datasets", "ideas", "refs")


class TestV21F2Search(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        bootstrap_test_env()
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM users WHERE id IN (?,?)", (UID_A, UID_B))
        for uid, name in ((UID_A, "v21f2_owner"), (UID_B, "v21f2_other")):
            db.ex("INSERT INTO users(id,username,password_hash,role,created_at) "
                  "VALUES(?,?,?,?,?)", (uid, name, "x", "member", db.now()))

        cls.pid = db.create_project(KEY + " 私有项目", uid=UID_A)
        cls.eid = db.create_experiment(KEY + " 实验", KEY + " 创新点",
                                       uid=UID_A, project_id=cls.pid)

        # 每类两条：一条名称/标题含关键词，另一条在「副字段」里含关键词，
        # 同时给字段级检索准备独立 token。
        cls.host1 = db.add_host({"name": KEY + " 主机",
                                 "host": "zq21f2host1.example.com",
                                 "username": "root"}, uid=UID_A)
        cls.host2 = db.add_host({"name": "另一台服务器",
                                 "host": "zq21f2addr-%s.example.com" % KEY,
                                 "username": "root"}, uid=UID_A)

        cls.ds1 = db.add_project_dataset(cls.pid, KEY + " 数据集", uid=UID_A,
                                         version="zq21f2ver", paper="P1")
        cls.ds2 = db.add_project_dataset(cls.pid, "外部数据集", uid=UID_A,
                                         version="v2",
                                         paper=KEY + " 来源论文 zq21f2paper")

        cls.idea1 = db.create_idea(cls.pid, KEY + " 想法", uid=UID_A,
                                   pitch="说明一", detail="zq21f2detail", tags="tag1")
        cls.idea2 = db.create_idea(cls.pid, "另一个想法", uid=UID_A,
                                   pitch=KEY + " 灵感 zq21f2pitch",
                                   tags="zq21f2tag")

        cls.ref1 = db.add_ref(cls.pid, {
            "title": KEY + " 文献", "authors": "Alice",
            "venue": "ICLR zq21f2venue", "year": 2024, "tags": "ref"}, uid=UID_A)[0]
        cls.ref2 = db.add_ref(cls.pid, {
            "title": "另一篇文献", "authors": "zq21f2authors",
            "venue": KEY + " Conference", "year": 2025,
            "tags": "zq21f2reftag"}, uid=UID_A)[0]

    def setUp(self):
        self._login(UID_A)

    def _login(self, uid):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = uid
            sess["_csrf"] = "v21f2-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "v21f2-csrf"

    # ---------- 数据库层 ----------
    def test_search_all_returns_new_types(self):
        data = db.search_all(uid=UID_A, keyword=KEY, limit=20)
        self.assertEqual(set(data), set(ALL_TYPES))
        for key in NEW_TYPES:
            self.assertGreaterEqual(len(data[key]), 2, key)
            for row in data[key]:
                self.assertIn("id", row)
                self.assertIn("project_id" if key != "hosts" else "host", row)

        # 旧四类依然有结果，且旧字段风格未变
        self.assertIn(self.eid, [x["id"] for x in data["experiments"]])
        self.assertIn(self.pid, [x["id"] for x in data["projects"]])
        exp = data["experiments"][0]
        self.assertIn("title", exp)
        self.assertIn("project_name", exp)
        self.assertIn("status", exp)

        counts = db.search_counts(uid=UID_A, keyword=KEY)
        self.assertEqual(set(counts), set(ALL_TYPES))
        for key in NEW_TYPES:
            self.assertEqual(counts[key], 2, key)
        self.assertGreaterEqual(counts["experiments"], 1)
        self.assertGreaterEqual(counts["projects"], 1)

        # 空关键词也保持完整的返回键集合
        empty = db.search_all(uid=UID_A, keyword="", limit=20)
        self.assertEqual(set(empty), set(ALL_TYPES))
        self.assertTrue(all(empty[k] == [] for k in ALL_TYPES))
        self.assertEqual(set(db.search_counts(uid=UID_A, keyword="")), set(ALL_TYPES))

    def test_new_types_search_multiple_fields(self):
        cases = [
            ("hosts", "zq21f2host1", self.host1),
            ("hosts", "zq21f2addr", self.host2),
            ("datasets", "zq21f2ver", self.ds1),
            ("datasets", "zq21f2paper", self.ds2),
            ("ideas", "zq21f2pitch", self.idea2),
            ("ideas", "zq21f2detail", self.idea1),
            ("ideas", "zq21f2tag", self.idea2),
            ("refs", "zq21f2authors", self.ref2),
            ("refs", "zq21f2venue", self.ref1),
            ("refs", "zq21f2reftag", self.ref2),
        ]
        for kind, token, expected in cases:
            rows = db.search_all(uid=UID_A, keyword=token, limit=20)[kind]
            self.assertIn(expected, [r["id"] for r in rows], (kind, token))
            count = db.search_counts(uid=UID_A, keyword=token)[kind]
            self.assertGreaterEqual(count, 1, (kind, token))

    def test_limit_and_offset_apply_to_each_new_type(self):
        for key in NEW_TYPES:
            first = db.search_all(uid=UID_A, keyword=KEY, limit=1, offset=0)[key]
            second = db.search_all(uid=UID_A, keyword=KEY, limit=1, offset=1)[key]
            third = db.search_all(uid=UID_A, keyword=KEY, limit=1, offset=2)[key]
            self.assertEqual(len(first), 1, key)
            self.assertEqual(len(second), 1, key)
            self.assertEqual(third, [], key)
            self.assertNotEqual(first[0]["id"], second[0]["id"], key)

    def test_other_user_cannot_search_private_results(self):
        data = db.search_all(uid=UID_B, keyword=KEY, limit=20)
        for key in NEW_TYPES:
            self.assertEqual(data[key], [], key)
        counts = db.search_counts(uid=UID_B, keyword=KEY)
        for key in NEW_TYPES:
            self.assertEqual(counts[key], 0, key)

        # 通过接口切换用户后同样为空
        self._login(UID_B)
        for typ in ("host", "dataset", "idea", "ref"):
            resp = self.client.get("/api/search", query_string={"q": KEY, "type": typ})
            self.assertEqual(resp.get_json()["items"], [], typ)

    # ---------- API ----------
    def test_api_search_new_items_and_legacy_keys(self):
        resp = self.client.get("/api/search", query_string={
            "q": KEY, "limit": 20, "with_total": "1"})
        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()

        self.assertEqual(set(payload["counts"]), set(ALL_TYPES))
        self.assertEqual(set(payload["totals"]), set(ALL_TYPES))
        for item in payload["items"]:
            self.assertEqual(set(item), ITEM_KEYS)
        for key in NEW_TYPES:
            self.assertEqual(payload["counts"][key], 2, key)
            self.assertEqual(payload["totals"][key], 2, key)

        types = [x["type"] for x in payload["items"]]
        # 旧四类整体排在新四类之前，且旧四类之间、新四类之间顺序不变
        old_pos = [types.index(t) for t in
                   ("experiment", "project", "conclusion", "run") if t in types]
        new_pos = [types.index(t) for t in
                   ("host", "dataset", "idea", "ref") if t in types]
        if old_pos and new_pos:
            self.assertLess(max(old_pos), min(new_pos))
        self.assertLess(types.index("experiment"), types.index("project"))
        new_seen = []
        for t in types:
            if t in ("host", "dataset", "idea", "ref") and t not in new_seen:
                new_seen.append(t)
        self.assertEqual(new_seen, ["host", "dataset", "idea", "ref"])

        host_items = [x for x in payload["items"] if x["type"] == "host"]
        self.assertEqual({x["id"] for x in host_items}, {self.host1, self.host2})
        self.assertTrue(all(x["href"] == "/hosts" for x in host_items))
        ds_items = [x for x in payload["items"] if x["type"] == "dataset"]
        self.assertEqual({x["id"] for x in ds_items}, {self.ds1, self.ds2})
        self.assertTrue(all(x["href"] == "/project/%d?tab=datasets" % self.pid
                            for x in ds_items))
        idea_items = [x for x in payload["items"] if x["type"] == "idea"]
        self.assertTrue(all(x["href"] == "/project/%d?tab=ideas" % self.pid
                            for x in idea_items))
        ref_items = [x for x in payload["items"] if x["type"] == "ref"]
        self.assertTrue(all(x["href"] == "/project/%d?tab=refs" % self.pid
                            for x in ref_items))

    def test_api_search_type_filter_for_new_types(self):
        expected_href = {
            "host": "/hosts",
            "dataset": "/project/%d?tab=datasets" % self.pid,
            "idea": "/project/%d?tab=ideas" % self.pid,
            "ref": "/project/%d?tab=refs" % self.pid,
        }
        for typ, plural in (("host", "hosts"), ("dataset", "datasets"),
                            ("idea", "ideas"), ("ref", "refs")):
            resp = self.client.get("/api/search", query_string={
                "q": KEY, "type": typ, "limit": 20, "with_total": "1"})
            self.assertEqual(resp.status_code, 200)
            payload = resp.get_json()
            items = payload["items"]
            self.assertEqual(len(items), 2, typ)
            for item in items:
                self.assertEqual(set(item), ITEM_KEYS)
                self.assertEqual(item["type"], typ)
                self.assertEqual(item["href"], expected_href[typ])
            self.assertEqual(set(payload["counts"]), set(ALL_TYPES))
            self.assertEqual(set(payload["totals"]), set(ALL_TYPES))
            self.assertEqual(payload["counts"][plural], 2)
            self.assertEqual(payload["totals"][plural], 2)

        # 旧类型筛选仍可用
        resp = self.client.get("/api/search", query_string={
            "q": KEY, "type": "experiment", "limit": 20})
        items = resp.get_json()["items"]
        self.assertTrue(items)
        self.assertTrue(all(x["type"] == "experiment" for x in items))

    def test_api_search_empty_query_still_returns_recent_experiments(self):
        resp = self.client.get("/api/search", query_string={"q": "", "limit": 3})
        payload = resp.get_json()
        self.assertEqual(payload["q"], "")
        self.assertTrue(all(x["type"] == "experiment" for x in payload["items"]))
        self.assertEqual(set(payload["counts"]), {"experiments"})

    # ---------- 页面 ----------
    def test_search_page_type_host_and_pagination(self):
        resp = self.client.get("/search", query_string={"q": KEY, "type": "host"})
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn(KEY + " 主机", html)
        self.assertIn("另一台服务器", html)
        self.assertIn("zq21f2addr", html)
        self.assertIn("只看服务器", html)
        # 选中 host 时不再渲染其它分组
        self.assertNotIn(KEY + " 数据集", html)
        self.assertNotIn(KEY + " 想法", html)
        self.assertNotIn(KEY + " 文献", html)

        # 21 条主机结果：第 1 页 20 条 + 下一页，第 2 页第 21 条
        db.ex("DELETE FROM hosts WHERE name LIKE ?", (PAGE_KEY + "%",))
        for i in range(21):
            db.add_host({"name": "%s 主机%02d" % (PAGE_KEY, i),
                         "host": "zq21f2page%d.example.com" % i,
                         "username": "root"}, uid=UID_A)

        page1 = self.client.get("/search", query_string={
            "q": PAGE_KEY, "type": "host"}).get_data(as_text=True)
        self.assertIn("下一页", page1)
        self.assertIn("%s 主机20" % PAGE_KEY, page1)
        self.assertNotIn("%s 主机00" % PAGE_KEY, page1)

        resp2 = self.client.get("/search", query_string={
            "q": PAGE_KEY, "type": "host", "offset": 20})
        self.assertEqual(resp2.status_code, 200)
        page2 = resp2.get_data(as_text=True)
        self.assertIn("%s 主机00" % PAGE_KEY, page2)
        self.assertIn("上一页", page2)

    def test_search_page_new_type_filter_buttons_and_groups(self):
        resp = self.client.get("/search", query_string={"q": KEY})
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        for label in ("服务器", "数据集", "想法", "文献"):
            self.assertIn(label, html)
        # 全部结果里也能按新 href 渲染
        self.assertIn("/project/%d?tab=datasets" % self.pid, html)
        self.assertIn("/project/%d?tab=ideas" % self.pid, html)
        self.assertIn("/project/%d?tab=refs" % self.pid, html)
        self.assertIn("/hosts", html)


if __name__ == "__main__":
    unittest.main()
