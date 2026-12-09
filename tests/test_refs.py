"""第十九版 G3：文献卡片与引用闭环。

覆盖：
- BibTeX 解析（嵌套花括号 / 多作者 / 年份 / venue）与自动生成；
- DOI 去重、标题+年份去重；
- 项目收藏 / 导出 .bib；
- 实验关联后报告 Markdown 出现「参考文献」、LaTeX 出现 \\cite 与
  thebibliography、论文素材包含 refs.bib；
- 外部检索关闭时降级为空并允许手工 BibTeX。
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
from core import db, report  # noqa: E402
from core.analysis import paper_kit, refs as refs_mod, report_tex  # noqa: E402
from core.ai import dataset_search  # noqa: E402

UID = 860101
PID = 860102
EID = 860103
OTHER_UID = 860104

BIB = """@article{zhang2024hallucination,
  title = {Hallucination Detection in {Medical} VQA},
  author = {Zhang, San and Li, Si},
  year = {2024},
  journal = {Medical Image Analysis},
  doi = {10.1000/example.1},
  url = {https://example.com/paper}
}"""


class RefsUnitTest(unittest.TestCase):

    def test_parse_bibtex_nested_braces(self):
        items = refs_mod.parse_bibtex(BIB)
        self.assertEqual(len(items), 1)
        x = items[0]
        self.assertEqual(x["title"], "Hallucination Detection in Medical VQA")
        self.assertEqual(x["authors"], "Zhang, San, Li, Si")
        self.assertEqual(x["year"], 2024)
        self.assertEqual(x["venue"], "Medical Image Analysis")
        self.assertEqual(x["doi"], "10.1000/example.1")
        self.assertTrue(x["bibtex"].startswith("@article"))

    def test_parse_bibtex_rejects_garbage(self):
        self.assertEqual(refs_mod.parse_bibtex("not bibtex"), [])
        self.assertEqual(refs_mod.parse_bibtex(""), [])

    def test_bibtex_auto_generated_and_key(self):
        meta = refs_mod.normalize_metadata({"title": "A Study of Things", "authors": "Doe, Jane",
                                            "year": 2023, "venue": "Nature", "doi": "x/y"})
        entry = refs_mod.bibtex_entry(meta)
        self.assertIn("@article{doe2023study", entry)
        self.assertIn("title = {A Study of Things}", entry)
        self.assertTrue(refs_mod.to_bibtex([meta]).startswith("@article"))

    def test_doi_normalized(self):
        meta = refs_mod.normalize_metadata(
            {"title": "T", "doi": "https://doi.org/10.1/ABC", "year": "2020"})
        self.assertEqual(meta["doi"], "10.1/ABC")
        self.assertEqual(meta["year"], 2020)


class RefsApiTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        for uid, name in ((UID, "refs_u1"), (OTHER_UID, "refs_u2")):
            db.ex("DELETE FROM users WHERE id=?", (uid,))
            db.ex("INSERT INTO users(id,username,password_hash,role,created_at) "
                  "VALUES(?,?,?,?,?)", (uid, name, "x", "member", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
              "VALUES(?,?,?,?,?)", (PID, UID, "G3 测试项目", "", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, UID, "owner", db.now()))

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM experiment_refs WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM refs WHERE project_id=?", (PID,))
        db.ex("DELETE FROM experiments WHERE user_id=?", (UID,))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        for uid in (UID, OTHER_UID):
            db.ex("DELETE FROM users WHERE id=?", (uid,))

    def setUp(self):
        self._login(UID)
        db.ex("DELETE FROM refs WHERE project_id=?", (PID,))

    def _login(self, uid):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = uid
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def _experiment(self):
        db.purge_experiment(EID)
        db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
              "exec_target,code_json,plan_json,criteria_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
              (EID, UID, PID, "G3 实验", "医学 VQA 幻觉检测", "coded", "local",
               json.dumps({"entry": "main.py", "files": [
                   {"path": "main.py", "content": "print('ok')\n"}]}),
               "{}", "{}"))

    def test_add_dedupe_link_and_exports(self):
        r = self.client.post("/api/projects/%d/refs" % PID, json={"items": [
            {"title": "Hallucination Detection in Medical VQA", "authors": "Zhang, San",
             "year": 2024, "venue": "Medical Image Analysis", "doi": "10.1000/example.1"},
            {"title": "Hallucination Detection in Medical VQA", "authors": "Zhang, San",
             "year": 2024, "venue": "Medical Image Analysis", "doi": "10.1000/example.1"},
            {"title": "Another Paper", "authors": "Li, Si", "year": 2023,
             "venue": "CVPR", "venue_tier": "CCF-A"},
        ]})
        self.assertEqual(r.status_code, 200, r.data[:300])
        d = r.get_json()
        self.assertEqual(len(d["created"]), 2)
        self.assertEqual(len(d["merged"]), 1)
        items = self.client.get("/api/projects/%d/refs" % PID).get_json()["items"]
        self.assertEqual(len(items), 2)

        ref_id = next(x["id"] for x in items if x["title"].startswith("Hallucination"))
        self._experiment()
        r = self.client.post("/api/experiments/%d/refs" % EID,
                             json={"ref_id": ref_id, "relation": "source"})
        self.assertEqual(r.status_code, 200, r.data[:300])
        self.assertEqual(len(r.get_json()["items"]), 1)

        md = self.client.get("/api/experiments/%d/report.md" % EID).get_data(as_text=True)
        self.assertIn("## 参考文献", md)
        self.assertIn("Hallucination Detection in Medical VQA", md)
        self.assertIn("1. ", md)

        r = self.client.get("/api/experiments/%d/refs.bib" % EID)
        self.assertEqual(r.status_code, 200)
        self.assertIn("@article", r.get_data(as_text=True))

        proj_bib = self.client.get("/api/projects/%d/refs.bib" % PID).get_data(as_text=True)
        self.assertEqual(proj_bib.count("@article"), 2)

        r = report.build(EID)
        tex = report_tex.latex(r)
        self.assertIn("\\cite{", tex)
        self.assertIn("\\begin{thebibliography}", tex)
        self.assertIn("来源文献", tex)

        _r, files = paper_kit.build(EID)
        self.assertIn("refs.bib", files)
        self.assertIn("@article", files["refs.bib"].decode("utf-8"))

    def test_manual_bibtex_and_delete(self):
        r = self.client.post("/api/projects/%d/refs/bibtex" % PID, json={"bibtex": BIB})
        self.assertEqual(r.status_code, 200, r.data[:300])
        self.assertEqual(len(r.get_json()["items"]), 1)
        items = self.client.get("/api/projects/%d/refs" % PID).get_json()["items"]
        rid = items[0]["id"]
        r = self.client.delete("/api/projects/%d/refs/%d" % (PID, rid))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.client.get("/api/projects/%d/refs" % PID).get_json()["items"], [])

    def test_search_degrades_when_disabled(self):
        with mock.patch.object(dataset_search, "enabled", return_value=False):
            r = self.client.post("/api/projects/%d/refs/search" % PID,
                                 json={"query": "vqa"})
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertFalse(d["enabled"])
        self.assertEqual(d["items"], [])

    def test_search_uses_real_result_shape(self):
        fake = [{"title": "Fake Paper", "authors": "A, B", "year": 2022,
                 "venue": "NeurIPS", "venue_tier": "CCF-A", "doi": "10.1/f",
                 "url": "", "abstract": "", "source": "OpenAlex", "cited_by": 3}]
        with mock.patch.object(dataset_search, "enabled", return_value=True), \
                mock.patch.object(dataset_search, "search_papers", return_value=fake):
            r = self.client.post("/api/projects/%d/refs/search" % PID,
                                 json={"query": "fake"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["items"][0]["title"], "Fake Paper")

    def test_non_member_cannot_write(self):
        self._login(OTHER_UID)
        r = self.client.post("/api/projects/%d/refs" % PID, json={"title": "x"})
        self.assertIn(r.status_code, (403, 404))


if __name__ == "__main__":
    unittest.main()
