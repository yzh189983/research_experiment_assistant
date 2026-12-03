"""第十三版 N3：失败聚类与批量处置。

这一类功能的验收重点不是「能分组」，而是：

- 同一条错误换个路径/时间戳/端口，仍然归成 1 类；
- 没有日志的 run 归入「无日志」类，不报错、不消失；
- 「标记忽略」只写审计，下次聚类照样出现（带标记），不隐藏数据；
- 只读接口不写库，非成员拿不到数据。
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
from core.analysis import failures  # noqa: E402

U_OWNER = 9601
U_OUTSIDER = 9602

MISSING_SKLEARN = (
    "Traceback (most recent call last):\n"
    "  File \"{path}\", line 12, in <module>\n"
    "ModuleNotFoundError: No module named 'sklearn'")


class FailureClusterBase(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        for uid, name in ((U_OWNER, "fc_owner"), (U_OUTSIDER, "fc_out")):
            db.ex("DELETE FROM users WHERE id=?", (uid,))
            db.ex("INSERT INTO users(id,username,password_hash,role,created_at)"
                  " VALUES(?,?,?,?,?)", (uid, name, "x", "member", db.now()))
        cls.pid = db.create_project("fc-proj", uid=U_OWNER)
        cls.eid = db.create_experiment("fc-exp", "", uid=U_OWNER, project_id=cls.pid)
        cls.eid2 = db.create_experiment("fc-exp-2", "", uid=U_OWNER, project_id=cls.pid)
        cls.host_id = db.add_host({"name": "fc-host", "host": "127.0.0.1",
                                   "username": "u"}, uid=U_OWNER)

    @classmethod
    def tearDownClass(cls):
        for eid in (cls.eid, cls.eid2):
            db.ex("DELETE FROM run_queue WHERE experiment_id=?", (eid,))
            db.ex("DELETE FROM runs WHERE experiment_id=?", (eid,))
            db.ex("DELETE FROM audit_log WHERE experiment_id=?", (eid,))
            db.ex("DELETE FROM experiments WHERE id=?", (eid,))
        db.ex("DELETE FROM audit_log WHERE project_id=?", (int(cls.pid),))
        db.ex("DELETE FROM project_members WHERE project_id=?", (int(cls.pid),))
        db.ex("DELETE FROM projects WHERE id=?", (int(cls.pid),))
        db.ex("DELETE FROM hosts WHERE user_id=?", (U_OWNER,))
        for uid in (U_OWNER, U_OUTSIDER):
            db.ex("DELETE FROM users WHERE id=?", (uid,))

    def setUp(self):
        for eid in (self.eid, self.eid2):
            db.ex("DELETE FROM run_queue WHERE experiment_id=?", (eid,))
            db.ex("DELETE FROM runs WHERE experiment_id=?", (eid,))
        db.ex("DELETE FROM audit_log WHERE experiment_id IN (?,?)", (self.eid, self.eid2))
        db.ex("DELETE FROM audit_log WHERE project_id=?", (int(self.pid),))
        failures.invalidate()

    def login(self, uid=U_OWNER):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = uid
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def mk_failed(self, log_tail, exit_code="1", host_id=0, eid=None):
        eid = eid or self.eid
        rid = db.create_run(eid, host_id, "", "", uid=U_OWNER)
        t = db.now()
        db.ex("UPDATE runs SET status='failed', log_tail=?, exit_code=?,"
              " started_at=?, finished_at=? WHERE id=?",
              (log_tail, exit_code, t - 60, t, rid))
        return rid


class TestClustering(FailureClusterBase):

    def test_same_error_with_different_paths_is_one_cluster(self):
        for i, path in enumerate(("/home/alice/proj/train.py",
                                  "/tmp/build_1234/train.py",
                                  "C:\\work\\2026\\train.py")):
            self.mk_failed(MISSING_SKLEARN.format(path=path), exit_code="1",
                           eid=self.eid if i < 2 else self.eid2)
        data = failures.build(self.pid, days=0)
        self.assertEqual(data["totals"]["clusters"], 1, data["clusters"])
        c = data["clusters"][0]
        self.assertEqual(c["run_count"], 3)
        self.assertEqual(c["experiment_count"], 2)
        self.assertEqual(c["label"], "ModuleNotFoundError")
        self.assertIn("sklearn", c["sample"])

    def test_missing_log_goes_to_its_own_cluster(self):
        self.mk_failed("")
        data = failures.build(self.pid, days=0)
        sigs = [c["signature"] for c in data["clusters"]]
        self.assertIn(failures.NO_LOG_SIG, sigs)
        c = [x for x in data["clusters"] if x["signature"] == failures.NO_LOG_SIG][0]
        self.assertEqual(c["label"], "无日志")
        self.assertEqual(c["run_count"], 1)

    def test_different_errors_stay_separate(self):
        self.mk_failed(MISSING_SKLEARN.format(path="/a/train.py"))
        self.mk_failed("CUDA out of memory. Tried to allocate 2.00 GiB", exit_code="1")
        data = failures.build(self.pid, days=0)
        self.assertEqual(data["totals"]["clusters"], 2)
        labels = sorted(c["label"] for c in data["clusters"])
        self.assertIn("ModuleNotFoundError", labels)

    def test_two_hundred_failed_runs_is_fast(self):
        t0 = time.time()
        for i in range(200):
            self.mk_failed(MISSING_SKLEARN.format(path="/run/%d/train.py" % i))
        data = failures.build(self.pid, days=0)
        cost = time.time() - t0
        self.assertEqual(data["clusters"][0]["run_count"], 200)
        # 建数据占大头，这里只保证聚类本身不是几十秒级的
        self.assertLess(cost, 5.0)


class TestFailureApi(FailureClusterBase):

    def test_ignore_is_marker_not_delete(self):
        rid = self.mk_failed(MISSING_SKLEARN.format(path="/a/train.py"))
        self.login()
        body = self.client.get("/api/projects/%d/failures/clusters?days=0" % self.pid).get_json()
        sig = body["clusters"][0]["signature"]
        r = self.client.post("/api/projects/%d/failures/ignore" % self.pid,
                             json={"signature": sig})
        self.assertEqual(r.status_code, 200, r.data[:200])
        n = db.q1("SELECT COUNT(*) n FROM audit_log WHERE project_id=? AND stage='note'"
                  " AND action='忽略失败聚类'", (int(self.pid),))["n"]
        self.assertEqual(n, 1)
        body = self.client.get("/api/projects/%d/failures/clusters?days=0" % self.pid).get_json()
        c = [x for x in body["clusters"] if x["signature"] == sig][0]
        self.assertTrue(c["ignored"])
        self.assertEqual(c["run_count"], 1)     # 数据还在
        self.assertIn(rid, [x["id"] for x in c["runs"]])

    def test_unignore_clears_marker(self):
        self.mk_failed(MISSING_SKLEARN.format(path="/a/train.py"))
        self.login()
        sig = failures.build(self.pid, days=0)["clusters"][0]["signature"]
        self.client.post("/api/projects/%d/failures/ignore" % self.pid, json={"signature": sig})
        self.client.post("/api/projects/%d/failures/unignore" % self.pid, json={"signature": sig})
        body = self.client.get("/api/projects/%d/failures/clusters?days=0" % self.pid).get_json()
        c = [x for x in body["clusters"] if x["signature"] == sig][0]
        self.assertFalse(c["ignored"])

    def test_ignore_unknown_signature_is_404(self):
        self.login()
        r = self.client.post("/api/projects/%d/failures/ignore" % self.pid,
                             json={"signature": "deadbeef1234"})
        self.assertEqual(r.status_code, 404)

    def test_requeue_enqueues_failed_runs(self):
        rid = self.mk_failed(MISSING_SKLEARN.format(path="/a/train.py"), host_id=self.host_id)
        self.login()
        r = self.client.post("/api/projects/%d/failures/requeue" % self.pid,
                             json={"run_ids": [rid]})
        self.assertEqual(r.status_code, 200, r.data[:200])
        body = r.get_json()
        self.assertEqual(len(body["queued"]), 1)
        row = db.q1("SELECT * FROM run_queue WHERE experiment_id=?", (self.eid,))
        self.assertIsNotNone(row)
        self.assertEqual(row["state"], "queued")

    def test_outsider_is_403(self):
        self.mk_failed(MISSING_SKLEARN.format(path="/a/train.py"))
        self.login(U_OUTSIDER)
        self.assertEqual(
            self.client.get("/api/projects/%d/failures/clusters" % self.pid).status_code, 403)
        self.assertEqual(
            self.client.post("/api/projects/%d/failures/ignore" % self.pid,
                             json={"signature": "x"}).status_code, 403)
        self.assertEqual(
            self.client.post("/api/projects/%d/failures/requeue" % self.pid,
                             json={"run_ids": [1]}).status_code, 403)

    def test_days_filter(self):
        self.mk_failed(MISSING_SKLEARN.format(path="/a/train.py"))
        db.ex("UPDATE runs SET finished_at=? WHERE experiment_id=?",
              (db.now() - 40 * 86400, self.eid))
        self.assertEqual(failures.build(self.pid, days=7)["totals"]["runs"], 0)
        self.assertEqual(failures.build(self.pid, days=0)["totals"]["runs"], 1)


if __name__ == "__main__":
    unittest.main()
