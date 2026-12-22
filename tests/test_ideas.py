"""第二十版 H1：研究想法池。

覆盖：
- 录入 / 列表 / 状态分组 / 评分可留空；
- 轻量去重只提示，不自动合并；
- 放弃必须写原因并进审计；
- 转实验只预填，创建后回填 promoted + 实验 id，文献跟着进实验；
- viewer 只读，非项目成员 404；不创建想法时不影响现有建实验路径。
"""
import sys
import unittest

sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.dirname(
    __import__("os").path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402

UID, PID, EID = 861001, 861002, 861003
VIEWER = 861004


def _mk_user(uid, name):
    db.ex("INSERT OR REPLACE INTO users(id,username,password_hash,role,created_at) "
          "VALUES(?,?,?,?,?)", (uid, name, "x", "member", db.now()))


class IdeasTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        _mk_user(UID, "idea_owner")
        _mk_user(VIEWER, "idea_viewer")
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
              "VALUES(?,?,?,?,?)", (PID, UID, "H1 测试项目", "", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, UID, "owner", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, VIEWER, "viewer", db.now()))

    def _login(self, uid=UID):
        with self.client.session_transaction() as sess:
            sess["uid"] = uid
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def test_create_list_and_dedup(self):
        self._login()
        r = self.client.post("/api/projects/%s/ideas" % PID,
                             json={"title": "用反事实一致性检测医学 VQA 幻觉"})
        self.assertEqual(r.status_code, 200)
        idea = r.get_json()["idea"]
        self.assertEqual(idea["status"], "inbox")
        self.assertIsNone(idea["scores"]["novelty"])
        iid = idea["id"]

        # 相似标题只提示，不自动合并
        r = self.client.post("/api/projects/%s/ideas" % PID,
                             json={"title": "用反事实一致性检测医学VQA幻觉"})
        self.assertEqual(r.status_code, 200)
        dup = r.get_json()["duplicates"]
        self.assertEqual(len(dup["ideas"]), 1)
        self.assertEqual(dup["ideas"][0]["id"], iid)
        self.assertEqual(db.count_ideas(PID), 2)
        # 两条都还在：没有自动删除 / 合并
        self.assertTrue(db.get_idea(iid))

    def test_scores_optional_and_status(self):
        self._login()
        iid = db.create_idea(PID, "评分可留空的想法", uid=UID)
        r = self.client.put("/api/ideas/%s" % iid,
                            json={"novelty": 5, "feasibility": 3,
                                  "decision_note": "值得先做小验证"})
        self.assertEqual(r.status_code, 200)
        idea = r.get_json()["idea"]
        self.assertEqual(idea["scores"]["novelty"], 5)
        self.assertIsNone(idea["scores"]["data_ready"])
        # 非法评分
        r = self.client.put("/api/ideas/%s" % iid, json={"novelty": 9})
        self.assertEqual(r.status_code, 400)
        # 放弃必须有原因
        r = self.client.post("/api/ideas/%s/status" % iid, json={"status": "dropped"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/ideas/%s/status" % iid,
                             json={"status": "dropped", "decision_note": "数据拿不到"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["idea"]["status"], "dropped")
        # 放弃原因进审计（项目级）
        row = db.q1("SELECT * FROM audit_log WHERE project_id=? AND action LIKE '%想法%' "
                    "ORDER BY id DESC LIMIT 1", (PID,))
        self.assertIn("数据拿不到", row["detail_json"])

    def test_promote_links_experiment_and_refs(self):
        self._login()
        iid = db.create_idea(PID, "转实验的想法", uid=UID)
        # 关联一篇项目文献
        ref_id = db.ex("""INSERT INTO refs(project_id,title,authors,year,venue,
                          added_by,created_at) VALUES(?,?,?,?,?,?,?)""",
                       (PID, "Some Paper", "A. Author", 2024, "ICLR", UID, db.now()))
        r = self.client.post("/api/ideas/%s/refs" % iid,
                             json={"ref_id": ref_id, "relation": "source"})
        self.assertEqual(r.status_code, 200)
        eid = db.ex("INSERT INTO experiments(user_id,project_id,title,innovation,status,"
                    "created_at) VALUES(?,?,?,?,?,?)",
                    (UID, PID, "从想法建的实验", "x" * 20, "draft", db.now()))
        r = self.client.post("/api/ideas/%s/promote" % iid,
                             json={"experiment_id": eid})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["linked_refs"], 1)
        idea = db.get_idea(iid)
        self.assertEqual(idea["status"], "promoted")
        self.assertEqual(idea["promoted_experiment_id"], eid)
        # 文献跟着进实验
        links = db.list_experiment_refs(eid)
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["id"], ref_id)
        # 项目不符的实验不能挂
        other = db.ex("INSERT INTO projects(owner_id,name,description,created_at) "
                      "VALUES(?,?,?,?)", (UID, "另一个项目", "", db.now()))
        other_exp = db.ex("INSERT INTO experiments(user_id,project_id,title,innovation,"
                          "status,created_at) VALUES(?,?,?,?,?,?)",
                          (UID, other, "别处实验", "x" * 20, "draft", db.now()))
        iid2 = db.create_idea(PID, "再转一次", uid=UID)
        r = self.client.post("/api/ideas/%s/promote" % iid2,
                             json={"experiment_id": other_exp})
        self.assertEqual(r.status_code, 404)

    def test_viewer_readonly_and_non_member_404(self):
        self._login(VIEWER)
        r = self.client.get("/api/projects/%s/ideas" % PID)
        self.assertEqual(r.status_code, 200)
        r = self.client.post("/api/projects/%s/ideas" % PID, json={"title": "viewer 想录"})
        self.assertEqual(r.status_code, 403)
        iid = db.create_idea(PID, "viewer 不能改", uid=UID)
        r = self.client.post("/api/ideas/%s/status" % iid, json={"status": "evaluating"})
        self.assertEqual(r.status_code, 403)
        # 非项目成员
        _mk_user(861099, "idea_stranger")
        self._login(861099)
        r = self.client.get("/api/projects/%s/ideas" % PID)
        self.assertEqual(r.status_code, 404)

    def test_prefill_and_feasibility_without_llm(self):
        self._login()
        iid = db.create_idea(PID, "预填标题", uid=UID, detail="正文内容")
        r = self.client.get("/api/ideas/%s/prefill" % iid)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["title"], "预填标题")
        innovation = r.get_json()["innovation"]
        self.assertIn("正文内容", innovation)
        self.assertGreaterEqual(len(innovation), 10)
        r = self.client.post("/api/ideas/%s/feasibility" % iid)
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.get_json()["ok"])


if __name__ == "__main__":
    unittest.main()
