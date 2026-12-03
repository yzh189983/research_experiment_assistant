"""第十三版 N6：两次运行的差异归因（数据 → 代码 → 超参）。

验收要点：

- 只给「变了 / 没变」，缺记录时给 ``changed=None`` + 原因，不假装「没变」；
- 两端都没有任何可比记录时 ``available=False``，前端一栏说明，不 500；
- 对照只能来自同一实验，跨实验 400。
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
from core import db  # noqa: E402
from core.analysis import attribution  # noqa: E402
from core.integration import gitlineage  # noqa: E402

U_OWNER = 9701


class AttributionBase(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM users WHERE id=?", (U_OWNER,))
        db.ex("INSERT INTO users(id,username,password_hash,role,created_at)"
              " VALUES(?,?,?,?,?)", (U_OWNER, "attr_owner", "x", "member", db.now()))
        cls.pid = db.create_project("attr-proj", uid=U_OWNER)
        cls.eid = db.create_experiment("attr-exp", "", uid=U_OWNER, project_id=cls.pid)
        cls.eid2 = db.create_experiment("attr-exp-2", "", uid=U_OWNER, project_id=cls.pid)

    @classmethod
    def tearDownClass(cls):
        for eid in (cls.eid, cls.eid2):
            db.ex("DELETE FROM runs WHERE experiment_id=?", (eid,))
            db.ex("DELETE FROM experiments WHERE id=?", (eid,))
        db.ex("DELETE FROM project_members WHERE project_id=?", (int(cls.pid),))
        db.ex("DELETE FROM projects WHERE id=?", (int(cls.pid),))
        db.ex("DELETE FROM users WHERE id=?", (U_OWNER,))

    def setUp(self):
        for eid in (self.eid, self.eid2):
            db.ex("DELETE FROM runs WHERE experiment_id=?", (eid,))

    def mk_run(self, *, params=None, datasets=None, sha=None, eid=None, t=1000):
        eid = eid or self.eid
        rid = db.create_run(eid, 0, "", "", uid=U_OWNER)
        db.ex("UPDATE runs SET status='finished', params_json=?, dataset_json=?,"
              " git_sha=?, started_at=?, finished_at=? WHERE id=?",
              (json.dumps(params or {}), json.dumps(datasets or []), sha or "",
               t, t + 10, rid))
        return rid

    def login(self):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = U_OWNER


class TestSections(AttributionBase):

    def test_param_change_is_reported(self):
        a = self.mk_run(params={"lr": 0.1, "batch": 32}, t=1000)
        b = self.mk_run(params={"lr": 0.05, "batch": 32}, t=2000)
        out = attribution.build(self.eid, b, base_id=a, uid=U_OWNER)
        self.assertTrue(out["available"])
        keys = [i["key"] for i in out["sections"]["params"]["items"]]
        self.assertEqual(keys, ["lr"])
        self.assertIn("超参", out["changed"])
        self.assertIsNone(out["sections"]["data"]["changed"])
        self.assertIsNone(out["sections"]["code"]["changed"])
        self.assertIn("无记录", out["summary"])

    def test_same_params_says_so(self):
        a = self.mk_run(params={"lr": 0.1}, t=1000)
        b = self.mk_run(params={"lr": 0.1}, t=2000)
        out = attribution.build(self.eid, b, base_id=a, uid=U_OWNER)
        self.assertFalse(out["sections"]["params"]["changed"])
        self.assertEqual(out["changed"], [])
        self.assertIn("随机种子", out["summary"])

    def test_dataset_version_change(self):
        a = self.mk_run(datasets=[{"name": "coco", "version": "v1", "hash": "aaa"}], t=1000)
        b = self.mk_run(datasets=[{"name": "coco", "version": "v2", "hash": "bbb"}], t=2000)
        out = attribution.build(self.eid, b, base_id=a, uid=U_OWNER)
        sec = out["sections"]["data"]
        self.assertTrue(sec["changed"])
        self.assertEqual(sec["items"][0]["kind"], "changed")
        self.assertIn("数据", out["changed"])

    def test_dataset_added_and_removed(self):
        a = self.mk_run(datasets=[{"name": "old", "version": "v1"}], t=1000)
        b = self.mk_run(datasets=[{"name": "new", "version": "v1"}], t=2000)
        out = attribution.build(self.eid, b, base_id=a, uid=U_OWNER)
        kinds = {i["name"]: i["kind"] for i in out["sections"]["data"]["items"]}
        self.assertEqual(kinds, {"old": "removed", "new": "added"})

    def test_code_stats_from_patch(self):
        a = self.mk_run(sha="a" * 40, t=1000)
        b = self.mk_run(sha="b" * 40, t=2000)
        patch = (
            "diff --git a/train.py b/train.py\n"
            "--- a/train.py\n+++ b/train.py\n"
            "@@ -1,2 +1,3 @@\n-x=1\n+x=2\n+y=3\n"
            "diff --git a/model.py b/model.py\n"
            "--- a/model.py\n+++ b/model.py\n"
            "@@ -1 +1 @@\n-old\n+new\n")
        with mock.patch.object(gitlineage, "diff", return_value=patch):
            out = attribution.build(self.eid, b, base_id=a, uid=U_OWNER)
        sec = out["sections"]["code"]
        self.assertTrue(sec["changed"])
        self.assertEqual(sec["additions"], 3)
        self.assertEqual(sec["deletions"], 2)
        self.assertEqual(sec["files"][0]["path"], "train.py")

    def test_code_unavailable_without_sha(self):
        a = self.mk_run(t=1000)
        b = self.mk_run(sha="b" * 40, t=2000)
        out = attribution.build(self.eid, b, base_id=a, uid=U_OWNER)
        sec = out["sections"]["code"]
        self.assertIsNone(sec["changed"])
        self.assertIn("对照组没有锁定代码快照", sec["reason"])

    def test_nothing_recorded_is_not_available(self):
        a = self.mk_run(t=1000)
        b = self.mk_run(t=2000)
        out = attribution.build(self.eid, b, base_id=a, uid=U_OWNER)
        self.assertFalse(out["available"])
        self.assertIn("无法归因", out["reason"])

    def test_missing_base_run_returns_reason(self):
        b = self.mk_run(t=2000)
        out = attribution.build(self.eid, b, base_id=999999, uid=U_OWNER)
        self.assertFalse(out["available"])

    def test_auto_picks_previous_run(self):
        a = self.mk_run(params={"lr": 0.1}, t=1000)
        b = self.mk_run(params={"lr": 0.2}, t=2000)
        _c = self.mk_run(params={"lr": 0.3}, t=3000)
        out = attribution.build(self.eid, b, uid=U_OWNER)
        self.assertEqual(out["base"]["id"], a)


class TestAttributionApi(AttributionBase):

    def test_cross_experiment_base_is_400(self):
        a = self.mk_run(t=1000, eid=self.eid2)
        b = self.mk_run(t=2000)
        self.login()
        r = self.client.get("/api/runs/%d/attribution?base=%d" % (b, a))
        self.assertEqual(r.status_code, 400)

    def test_api_returns_sections(self):
        a = self.mk_run(params={"lr": 0.1}, t=1000)
        b = self.mk_run(params={"lr": 0.2}, t=2000)
        self.login()
        r = self.client.get("/api/runs/%d/attribution?base=%d" % (b, a))
        self.assertEqual(r.status_code, 200, r.data[:200])
        body = r.get_json()
        self.assertEqual(body["base"]["id"], a)
        self.assertEqual(body["sections"]["params"]["items"][0]["key"], "lr")


if __name__ == "__main__":
    unittest.main()
