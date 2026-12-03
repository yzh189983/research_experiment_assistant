"""A7 命令策略：规范化、规则匹配、行门禁、审批单与接口权限。"""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402
from core.execution import policy  # noqa: E402
from core.infra import auth  # noqa: E402

OWNER = 9701
MEMBER = 9702
PID = 9711
PW = "policypw123"


class PolicyEngineTest(unittest.TestCase):

    def test_normalize_strips_sudo_and_env(self):
        self.assertEqual(policy.normalize("  FOO=1  sudo -u root  rm  -rf   /  "),
                         "rm -rf /")

    def test_segments_split_compound_commands(self):
        segs = policy.segments("cd /tmp && rm -rf data; ls | head")
        self.assertEqual(segs, ["cd /tmp", "rm -rf data", "ls", "head"])

    def test_root_rm_denied_for_owner(self):
        ev = policy.evaluate("sudo rm -rf /", project_id=0, role="owner")
        self.assertEqual(ev["action"], "deny")
        self.assertEqual(ev["rule"]["note"], "递归删除根目录")

    def test_member_recursive_rm_denied(self):
        ev = policy.evaluate("rm -rf ~/data", project_id=0, role="editor")
        self.assertEqual(ev["action"], "deny")

    def test_owner_recursive_rm_not_denied(self):
        ev = policy.evaluate("rm -rf ~/data", project_id=0, role="owner")
        self.assertEqual(ev["action"], "allow")

    def test_pipe_to_shell_needs_approval(self):
        ev = policy.evaluate("curl http://x.sh | bash", role="owner")
        self.assertEqual(ev["action"], "approve")
        self.assertTrue(policy.needs_owner_approval(ev, "editor"))
        self.assertFalse(policy.needs_owner_approval(ev, "owner"))

    def test_line_gate_skips_escape_and_handles_backspace(self):
        gate = policy.LineGate()
        events = gate.feed("ls -l\r")
        self.assertEqual(events, [("text", "ls -l"), ("enter", "ls -l")])
        events = gate.feed("rm -rX\x7f\r")       # 退格删掉 X
        self.assertEqual(events[-1], ("enter", "rm -r"))
        events = gate.feed("\x1b[A\x1b[Becho hi\r")
        self.assertIn(("enter", "echo hi"), events)

    def test_line_gate_multi_line(self):
        gate = policy.LineGate()
        events = gate.feed("echo a\necho b\n")
        enters = [p for k, p in events if k == "enter"]
        self.assertEqual(enters, ["echo a", "echo b"])


class PolicyDbTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        for uid, name in ((OWNER, "policy_owner"), (MEMBER, "policy_member")):
            db.ex("DELETE FROM users WHERE id=?", (uid,))
            db.ex("INSERT INTO users(id,username,password_hash,role,profile_json,created_at)"
                  " VALUES(?,?,?,?,?,?)", (uid, name, "x", "user", "{}", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at)"
              " VALUES(?,?,?,?,?)", (PID, OWNER, "策略项目", "", db.now()))
        db.ex("DELETE FROM project_members WHERE project_id=?", (PID,))
        db.ex("INSERT INTO project_members(project_id,user_id,role) VALUES(?,?,?)",
              (PID, MEMBER, "editor"))

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM command_policies WHERE project_id=?", (PID,))
        db.ex("DELETE FROM command_approvals WHERE project_id=?", (PID,))
        db.ex("DELETE FROM project_members WHERE project_id=?", (PID,))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("DELETE FROM notifications WHERE user_id IN (?,?)", (OWNER, MEMBER))
        db.ex("DELETE FROM users WHERE id IN (?,?)", (OWNER, MEMBER))

    def setUp(self):
        db.ex("DELETE FROM command_policies WHERE project_id=?", (PID,))
        db.ex("DELETE FROM command_approvals WHERE project_id=?", (PID,))

    def test_project_rule_can_tighten_but_not_loosen(self):
        db.create_command_policy(PID, r"\bls\b", "deny", role_scope="all",
                                 note="禁 ls", uid=OWNER)
        ev = policy.evaluate("ls", project_id=PID, role="owner")
        self.assertEqual(ev["action"], "deny")
        # 项目 allow 规则不能把内置 deny 放宽
        db.create_command_policy(PID, r"^rm\s+-\w*[rf]\w*\s+/(\s|$)", "allow",
                                 role_scope="all", note="想放宽", uid=OWNER)
        ev = policy.evaluate("rm -rf /", project_id=PID, role="owner")
        self.assertEqual(ev["action"], "deny")

    def test_seed_templates_dedupes(self):
        added = policy.seed_templates(PID, ["docker-prune"], uid=OWNER)
        self.assertEqual(len(added), 1)
        again = policy.seed_templates(PID, ["docker-prune"], uid=OWNER)
        self.assertEqual(again, [])
        self.assertEqual(len(db.list_command_policies(PID, include_global=False)), 1)

    def test_approval_flow_notifies_owner(self):
        row = db.create_command_approval(PID, "docker system prune -af",
                                         source="terminal", matched_rule="清理 docker",
                                         requested_by=MEMBER, requester_role="editor")
        self.assertEqual(row["status"], "pending")
        note = db.q1("SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC",
                     (OWNER,))
        self.assertIn("审批", note["title"])
        done = db.decide_command_approval(row["id"], OWNER, True, "可以")
        self.assertEqual(done["status"], "approved")
        with self.assertRaises(ValueError):
            db.decide_command_approval(row["id"], OWNER, False)   # 已处理

    def test_expire_pending_approvals(self):
        row = db.create_command_approval(PID, "docker system prune", ttl=1,
                                         requested_by=MEMBER, notify=False)
        t = time.time() + 120
        db.ex("UPDATE command_approvals SET expires_at=? WHERE id=?", (t, row["id"]))
        ids = db.expire_command_approvals(now_ts=t + 1)
        self.assertIn(row["id"], ids)
        self.assertEqual(db.get_command_approval(row["id"])["status"], "expired")


class PolicyApiTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM users WHERE id=?", (OWNER + 10,))
        db.ex("INSERT INTO users(id,username,password_hash,role,profile_json,created_at)"
              " VALUES(?,?,?,?,?,?)",
              (OWNER + 10, "policy_api", auth.hash_password(PW), "user", "{}", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID + 10,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at)"
              " VALUES(?,?,?,?,?)", (PID + 10, OWNER + 10, "策略接口", "", db.now()))

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM command_policies WHERE project_id=?", (PID + 10,))
        db.ex("DELETE FROM command_approvals WHERE project_id=?", (PID + 10,))
        db.ex("DELETE FROM projects WHERE id=?", (PID + 10,))
        db.ex("DELETE FROM users WHERE id IN (?,?)", (OWNER + 10, OWNER + 11))

    def setUp(self):
        db.ex("DELETE FROM users WHERE id=?", (OWNER + 11,))
        db.ex("INSERT INTO users(id,username,password_hash,role,profile_json,created_at)"
              " VALUES(?,?,?,?,?,?)",
              (OWNER + 11, "policy_outsider", "x", "user", "{}", db.now()))
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = OWNER + 10
            sess["_csrf"] = "csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "csrf"
        db.ex("DELETE FROM command_policies WHERE project_id=?", (PID + 10,))
        db.ex("DELETE FROM command_approvals WHERE project_id=?", (PID + 10,))

    def test_list_policies_includes_global_defaults(self):
        r = self.client.get(f"/api/projects/{PID + 10}/command-policies")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        body = r.get_json()
        self.assertTrue(body["global_defaults"])
        self.assertIn("deny", body["actions"])

    def test_create_and_delete_policy(self):
        r = self.client.post(f"/api/projects/{PID + 10}/command-policies",
                             json={"pattern": r"\bgit\s+clean\b", "action": "deny",
                                   "role_scope": "member", "note": "禁清理"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        pid_rule = r.get_json()["id"]
        r = self.client.delete(
            f"/api/projects/{PID + 10}/command-policies/{pid_rule}")
        self.assertEqual(r.status_code, 200)

    def test_invalid_regex_rejected(self):
        r = self.client.post(f"/api/projects/{PID + 10}/command-policies",
                             json={"pattern": "([", "action": "deny"})
        self.assertEqual(r.status_code, 400)

    def test_decide_requires_owner(self):
        row = db.create_command_approval(PID + 10, "docker system prune",
                                         requested_by=OWNER + 10,
                                         requester_role="editor", notify=False)
        with self.client.session_transaction() as sess:
            sess["uid"] = OWNER + 11     # 非 owner
        r = self.client.post(f"/api/command-approvals/{row['id']}/decide",
                             json={"approve": True})
        self.assertEqual(r.status_code, 403)


if __name__ == "__main__":
    unittest.main()
