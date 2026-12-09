"""项目任务清单 + 好友页项目群：谁做哪个实验、预计 / 实际完成，群聊在好友页可见。

只走 HTTP + 少量 DB 断言，重点验证三件事：
- 任务只能挂本项目实验、负责人必须是项目成员；
- viewer 可以读、负责人可以报告完成，但不能改分配；
- 好友页的项目群只列「我所在的项目」，讨论内容复用项目消息权限。
"""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402

OWNER, EDITOR, VIEWER, OUTSIDER = 9401, 9402, 9403, 9404
NAMES = {OWNER: "task_owner", EDITOR: "task_editor",
         VIEWER: "task_viewer", OUTSIDER: "task_outsider"}


class TestProjectTasks(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        for uid, name in NAMES.items():
            db.ex("DELETE FROM users WHERE id=?", (uid,))
            db.ex("INSERT INTO users(id,username,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                  (uid, name, "x", "member", db.now()))
        cls.pid = db.create_project("任务清单测试项目", "验证任务分配与完成时间",
                                    uid=OWNER)
        db.set_project_member(cls.pid, EDITOR, "editor", uid=OWNER)
        db.set_project_member(cls.pid, VIEWER, "viewer", uid=OWNER)
        cls.eid = db.create_experiment("主实验", "验证任务清单", uid=OWNER,
                                       project_id=cls.pid)
        # 另一个项目的实验，用来验证跨项目挂任务会被拒绝
        cls.other_pid = db.create_project("另一个项目", "", uid=OWNER)
        cls.other_eid = db.create_experiment("别处实验", "不属于本项目", uid=OWNER,
                                             project_id=cls.other_pid)

    @classmethod
    def tearDownClass(cls):
        for pid in (cls.pid, cls.other_pid):
            db.ex("DELETE FROM project_tasks WHERE project_id=?", (pid,))
            db.ex("DELETE FROM project_messages WHERE project_id=?", (pid,))
            db.ex("DELETE FROM experiments WHERE project_id=?", (pid,))
            db.ex("DELETE FROM project_members WHERE project_id=?", (pid,))
            db.ex("DELETE FROM projects WHERE id=?", (pid,))
        for uid in NAMES:
            db.ex("DELETE FROM project_tasks WHERE assignee_id=? OR created_by=?", (uid, uid))
            db.ex("DELETE FROM users WHERE id=?", (uid,))

    def setUp(self):
        db.ex("DELETE FROM project_tasks WHERE project_id IN (?,?)", (self.pid, self.other_pid))
        db.ex("DELETE FROM project_messages WHERE project_id IN (?,?)", (self.pid, self.other_pid))

    def _login(self, uid):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = uid
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def _add_task(self, assignee=EDITOR, experiment=None, due=1893456000):
        return self.client.post(f"/api/projects/{self.pid}/tasks", json={
            "experiment_id": self.eid if experiment is None else experiment,
            "assignee_id": assignee,
            "due_at": due,
            "title": "跑主实验",
        })

    # ---- 任务清单 ----

    def test_owner_creates_task_with_all_fields(self):
        self._login(OWNER)
        r = self._add_task()
        self.assertEqual(r.status_code, 200, r.data[:300])
        items = r.get_json()["items"]
        self.assertEqual(len(items), 1)
        task = items[0]
        self.assertEqual(task["experiment_title"], "主实验")
        self.assertEqual(task["assignee_name"], "task_editor")
        self.assertEqual(task["status"], "todo")
        self.assertGreater(task["due_at"], 0)
        self.assertEqual(task["completed_at"], 0)
        self.assertEqual(task["title"], "跑主实验")

    def test_task_must_use_project_experiment_and_member(self):
        self._login(OWNER)
        r = self.client.post(f"/api/projects/{self.pid}/tasks", json={
            "experiment_id": self.other_eid, "assignee_id": EDITOR})
        self.assertEqual(r.status_code, 400)
        self.assertIn("实验", r.get_json()["error"])
        r = self.client.post(f"/api/projects/{self.pid}/tasks", json={
            "experiment_id": self.eid, "assignee_id": OUTSIDER})
        self.assertEqual(r.status_code, 400)
        self.assertIn("成员", r.get_json()["error"])

    def test_viewer_reads_but_cannot_assign(self):
        self._login(EDITOR)
        self.assertEqual(self._add_task(assignee=VIEWER).status_code, 200)
        self._login(VIEWER)
        self.assertEqual(self.client.get(f"/api/projects/{self.pid}/tasks").status_code, 200)
        self.assertEqual(self._add_task().status_code, 403)

    def test_non_member_cannot_read_tasks(self):
        self._login(OUTSIDER)
        self.assertEqual(self.client.get(f"/api/projects/{self.pid}/tasks").status_code, 403)

    def test_assignee_marks_done_and_actual_time_is_recorded(self):
        self._login(EDITOR)
        tid = self._add_task(assignee=VIEWER).get_json()["items"][0]["id"]
        self._login(VIEWER)
        r = self.client.put(f"/api/projects/{self.pid}/tasks/{tid}",
                            json={"status": "done"})
        self.assertEqual(r.status_code, 200, r.data[:300])
        task = r.get_json()["items"][0]
        self.assertEqual(task["status"], "done")
        self.assertGreater(task["completed_at"], time.time() - 60)
        # 重新打开任务会清空实际完成时间，避免留下假完成记录
        r = self.client.put(f"/api/projects/{self.pid}/tasks/{tid}",
                            json={"status": "doing"})
        self.assertEqual(r.get_json()["items"][0]["completed_at"], 0)

    def test_assignee_cannot_change_assignment(self):
        self._login(EDITOR)
        tid = self._add_task(assignee=VIEWER).get_json()["items"][0]["id"]
        self._login(VIEWER)
        r = self.client.put(f"/api/projects/{self.pid}/tasks/{tid}",
                            json={"due_at": 1893456000})
        self.assertEqual(r.status_code, 403)
        r = self.client.put(f"/api/projects/{self.pid}/tasks/{tid}",
                            json={"assignee_id": VIEWER})
        self.assertEqual(r.status_code, 403)

    def test_editor_updates_due_and_manual_completion_time(self):
        self._login(EDITOR)
        tid = self._add_task().get_json()["items"][0]["id"]
        r = self.client.put(f"/api/projects/{self.pid}/tasks/{tid}", json={
            "due_at": "2030-01-02T03:04:00", "completed_at": 1893500000,
            "status": "done"})
        self.assertEqual(r.status_code, 200, r.data[:300])
        task = r.get_json()["items"][0]
        self.assertGreater(task["due_at"], 0)
        self.assertEqual(int(task["completed_at"]), 1893500000)

    def test_actual_time_alone_marks_task_done(self):
        self._login(EDITOR)
        tid = self._add_task().get_json()["items"][0]["id"]
        r = self.client.put(f"/api/projects/{self.pid}/tasks/{tid}",
                            json={"completed_at": 1893600000})
        self.assertEqual(r.status_code, 200, r.data[:300])
        task = r.get_json()["items"][0]
        self.assertEqual(task["status"], "done")
        self.assertEqual(int(task["completed_at"]), 1893600000)

    def test_owner_deletes_task(self):
        self._login(OWNER)
        tid = self._add_task().get_json()["items"][0]["id"]
        r = self.client.delete(f"/api/projects/{self.pid}/tasks/{tid}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["items"], [])

    # ---- 好友页项目群 ----

    def test_friends_projects_lists_my_projects_with_last_message(self):
        self._login(EDITOR)
        self.assertEqual(self.client.post(f"/api/projects/{self.pid}/messages",
                                          json={"content": "今晚跑主实验"}).status_code, 200)
        data = self.client.get("/api/friends/projects").get_json()["items"]
        mine = [p for p in data if p["id"] == self.pid]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["role"], "editor")
        self.assertEqual(mine[0]["preview"], "今晚跑主实验")
        self.assertEqual(mine[0]["last_username"], "task_editor")
        # 不在项目里的用户看不到这个群
        self._login(OUTSIDER)
        data = self.client.get("/api/friends/projects").get_json()["items"]
        self.assertNotIn(self.pid, [p["id"] for p in data])

    def test_friends_page_contains_project_group_and_task_tab(self):
        self._login(OWNER)
        html = self.client.get("/friends").get_data(as_text=True)
        self.assertIn('data-tab="projects"', html)
        self.assertIn("项目群", html)
        html = self.client.get(f"/project/{self.pid}").get_data(as_text=True)
        self.assertIn('data-detail-tab="tasks"', html)
        self.assertIn("任务清单", html)

    def test_project_messages_keep_role_permissions(self):
        self._login(VIEWER)
        self.assertEqual(self.client.get(f"/api/projects/{self.pid}/messages").status_code, 200)
        self.assertEqual(self.client.post(f"/api/projects/{self.pid}/messages",
                                          json={"content": "viewer 不能发"}).status_code, 403)
        self._login(OUTSIDER)
        self.assertEqual(self.client.get(f"/api/projects/{self.pid}/messages").status_code, 403)


if __name__ == "__main__":
    unittest.main()
