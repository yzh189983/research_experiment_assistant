"""服务器表单「工作目录」下拉框：未保存主机的自动测连与目录探测接口。"""
import os
import shutil
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as A  # noqa: E402
import config  # noqa: E402
from core import db  # noqa: E402
from core.execution import browse as browse_mod  # noqa: E402
from core.execution import ssh_runner  # noqa: E402

UID = 9971
CSRF = "test-csrf"


def _probe_result(**kw):
    data = {
        "path": "/home/me/runs", "parent": "/home/me",
        "dirs": [{"name": "alpha", "path": "/home/me/runs/alpha"}],
        "home": "/home/me", "workdir": "/home/me/runs",
        "default_path": "/home/me/research-runs",
        "fallback_from": "", "same_as_workdir": True, "roots": [],
    }
    data.update(kw)
    return data, {"os": "Linux 6.1", "cpu": "8", "mem": "16", "python": "Python 3.11",
                  "gpu": "no-gpu", "has_gpu": False}


class _Base(unittest.TestCase):
    def setUp(self):
        bootstrap_test_env()
        with config.as_user(UID):
            db.ex("DELETE FROM hosts WHERE user_id=?", (UID,))
            db.ex("DELETE FROM users WHERE id=?", (UID,))
            db.ex("INSERT INTO users(id,username,password_hash,role,created_at) "
                  "VALUES(?,?,?,?,0)", (UID, "wd_tester", "x", "user"))
        self.client = A.app.test_client()
        with self.client.session_transaction() as sess:
            sess["uid"] = UID
            sess["_csrf"] = CSRF

    def post(self, url, payload=None):
        return self.client.post(url, json=payload or {}, headers={"X-CSRF-Token": CSRF})

    def add_ssh(self, **kw):
        base = {"name": "gpu-ssh", "host": "10.0.0.8", "username": "me",
                "auth_type": "password", "password": "s3cret",
                "workdir": "~/research-runs"}
        base.update(kw)
        with config.as_user(UID):
            hid = db.add_host(base)
        self.addCleanup(lambda: db.ex("DELETE FROM hosts WHERE id=?", (hid,)))
        return hid


class TestProbeRoute(_Base):
    def test_rejects_incomplete_connection_form(self):
        cases = [
            ({}, "服务器地址"),
            ({"host": "10.0.0.8"}, "用户名"),
            ({"host": "10.0.0.8", "username": "me"}, "密码"),
            ({"host": "10.0.0.8", "username": "me", "auth_type": "key"}, "私钥"),
            ({"host": "10.0.0.8", "username": "me", "password": "p", "port": "x"}, "端口"),
        ]
        for payload, hint in cases:
            r = self.post("/api/hosts/probe", payload)
            self.assertEqual(r.status_code, 400, payload)
            self.assertIn(hint, r.get_json()["error"])

    def test_tests_form_connection_and_returns_directories(self):
        calls = {}

        def fake_probe(host, path=""):
            calls["host"], calls["path"] = host, path
            return _probe_result()

        with mock.patch.object(browse_mod, "probe", side_effect=fake_probe):
            r = self.post("/api/hosts/probe", {
                "host": "10.0.0.8", "port": 2200, "username": "me",
                "auth_type": "password", "password": "pw",
                "python_bin": "python3.11", "workdir": "~/runs"})
        self.assertEqual(r.status_code, 200, r.data)
        data = r.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["info"]["os"], "Linux 6.1")
        self.assertEqual(data["path"], "/home/me/runs")
        self.assertEqual(data["dirs"][0]["name"], "alpha")
        self.assertEqual(data["default_path"], "/home/me/research-runs")
        host = calls["host"]
        self.assertEqual(host["host"], "10.0.0.8")
        self.assertEqual(host["port"], 2200)
        self.assertEqual(host["username"], "me")
        self.assertEqual(host["password"], "pw")
        self.assertEqual(host["workdir"], "~/runs")
        self.assertEqual(host["python_bin"], "python3.11")
        self.assertEqual(calls["path"], "")

    def test_forwards_explicit_browse_path(self):
        seen = {}

        def fake_probe(host, path=""):
            seen["path"] = path
            return _probe_result()

        with mock.patch.object(browse_mod, "probe", side_effect=fake_probe):
            r = self.post("/api/hosts/probe", {
                "host": "10.0.0.8", "username": "me", "password": "pw",
                "path": "/data/runs"})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(seen["path"], "/data/runs")

    def test_edit_reuses_saved_password_when_left_blank(self):
        hid = self.add_ssh()
        seen = {}

        def fake_probe(host, path=""):
            seen["host"] = host
            return _probe_result(path="/data/runs", workdir="/data/runs")

        with mock.patch.object(browse_mod, "probe", side_effect=fake_probe):
            r = self.post("/api/hosts/probe", {
                "host_id": hid, "host": "10.0.0.9", "username": "me",
                "auth_type": "password", "password": "", "workdir": "/data/runs"})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(seen["host"]["password"], "s3cret")
        self.assertEqual(seen["host"]["host"], "10.0.0.9")
        self.assertEqual(seen["host"]["workdir"], "/data/runs")

    def test_switching_auth_type_does_not_reuse_old_password(self):
        hid = self.add_ssh()
        r = self.post("/api/hosts/probe", {
            "host_id": hid, "host": "10.0.0.9", "username": "me",
            "auth_type": "key", "key_path": ""})
        self.assertEqual(r.status_code, 400)
        self.assertIn("私钥", r.get_json()["error"])

    def test_rejects_other_users_host(self):
        other = UID + 3
        with config.as_user(other):
            db.ex("DELETE FROM hosts WHERE user_id=?", (other,))
            db.ex("DELETE FROM users WHERE id=?", (other,))
            db.ex("INSERT INTO users(id,username,password_hash,role,created_at) "
                  "VALUES(?,?,?,?,0)", (other, "wd_other", "x", "user"))
            foreign = db.add_host({"name": "别人的机器", "host": "10.0.0.9",
                                   "username": "u", "password": "p"})
            self.addCleanup(lambda: db.ex("DELETE FROM hosts WHERE id=?", (foreign,)))
            self.addCleanup(lambda: db.ex("DELETE FROM users WHERE id=?", (other,)))
        r = self.post("/api/hosts/probe", {
            "host_id": foreign, "host": "10.0.0.9", "username": "u", "password": "p"})
        self.assertEqual(r.status_code, 404)

    def test_connection_failure_returns_502_with_reason(self):
        err = ssh_runner.SSHError("SSH 认证失败，检查用户名/密码/私钥")
        with mock.patch.object(browse_mod, "probe", side_effect=err):
            r = self.post("/api/hosts/probe", {
                "host": "10.0.0.8", "username": "me", "password": "bad"})
        self.assertEqual(r.status_code, 502)
        body = r.get_json()
        self.assertFalse(body["ok"])
        self.assertIn("认证失败", body["error"])

    def test_requires_login(self):
        anon = A.app.test_client()
        r = anon.post("/api/hosts/probe", json={
            "host": "10.0.0.8", "username": "me", "password": "p"},
            headers={"X-CSRF-Token": CSRF})
        self.assertIn(r.status_code, (302, 401, 403))


class TestProbeBrowse(_Base):
    def setUp(self):
        super().setUp()
        with config.as_user(UID):
            self.hid = db.ensure_local_host()
            self.host = db.get_host(self.hid, include_secrets=True)
        self.base = os.path.join(config.DATA_DIR, "probe_case")
        self.addCleanup(lambda: shutil.rmtree(self.base, ignore_errors=True))
        for name in ("alpha", "beta"):
            os.makedirs(os.path.join(self.base, name), exist_ok=True)
        with open(os.path.join(self.base, "note.txt"), "w", encoding="utf-8") as f:
            f.write("x")

    def test_probe_lists_dirs_and_default_path(self):
        data, info = browse_mod.probe(self.host, path=self.base)
        self.assertEqual(data["path"], self.base)
        names = [d["name"] for d in data["dirs"]]
        self.assertIn("alpha", names)
        self.assertIn("beta", names)
        self.assertNotIn("note.txt", names)
        self.assertTrue(data["default_path"].endswith("/research-runs"))
        self.assertIn("os", info)

    def test_probe_falls_back_to_home_when_workdir_missing(self):
        host = dict(self.host, workdir="/no/such/workdir-for-test")
        data, _ = browse_mod.probe(host, path="")
        self.assertEqual(data["path"], os.path.expanduser("~"))
        self.assertEqual(data["fallback_from"], "/no/such/workdir-for-test")

    def test_explicit_missing_path_errors(self):
        with self.assertRaises(browse_mod.BrowseError):
            browse_mod.probe(self.host, path="/no/such/path-for-test")


if __name__ == "__main__":
    unittest.main()
