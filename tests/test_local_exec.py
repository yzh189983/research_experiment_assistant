"""本机（零服务器）执行：hosts.kind / experiments.exec_target / 本地执行后端。"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as A  # noqa: E402
import config  # noqa: E402
from core import db  # noqa: E402
from core.execution import backend, local_runner, ssh_runner  # noqa: E402
from core.integration import artifacts  # noqa: E402

UID = 9831
CSRF = "test-csrf"


class _Base(unittest.TestCase):
    def setUp(self):
        bootstrap_test_env()
        db.ex("DELETE FROM experiments WHERE user_id=?", (UID,))
        db.ex("DELETE FROM hosts WHERE user_id=?", (UID,))
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        # 并发闸门是全局的：把残留的运行记录收尾，免得测试之间互相挤占名额
        db.ex("UPDATE runs SET status='success' WHERE status IN ('pending','running')")
        db.ex("DELETE FROM run_queue WHERE state='queued'")
        db.ex("INSERT INTO users(id,username,password_hash,role,created_at) VALUES(?,?,?,?,0)",
              (UID, "local_tester", "x", "user"))
        self.client = A.app.test_client()
        with self.client.session_transaction() as sess:
            sess["uid"] = UID
            sess["_csrf"] = CSRF
        # 这些用例只验证「运行主机怎么选」：不要真的起部署线程/监控线程，
        # 否则后台线程会继续摸测试共用的库，干扰后面的用例（表现为 disk I/O error）。
        # 运行域已拆到 web/runs.py，统一通过 web.deps.bg 起线程，打桩这一处即可。
        from web import deps as webdeps
        self._real_deps_bg = webdeps.bg
        webdeps.bg = lambda *a, **k: None

    def tearDown(self):
        from web import deps as webdeps
        webdeps.bg = self._real_deps_bg

    def post(self, url, payload=None):
        return self.client.post(url, json=payload or {}, headers={"X-CSRF-Token": CSRF})


class TestLocalHostRow(_Base):
    def test_schema_has_kind_and_exec_target(self):
        host_cols = [r[1] for r in db.q("PRAGMA table_info(hosts)")]
        exp_cols = [r[1] for r in db.q("PRAGMA table_info(experiments)")]
        self.assertIn("kind", host_cols)
        self.assertIn("exec_target", exp_cols)
        self.assertIn("default_host_id", exp_cols)

    def test_ensure_local_host_is_idempotent(self):
        with config.as_user(UID):
            first = db.ensure_local_host()
            second = db.ensure_local_host()
            self.assertEqual(first, second)
            host = db.get_host(first)
        self.assertEqual(host["kind"], "local")
        self.assertEqual(host["host"], "127.0.0.1")
        self.assertTrue(host["workdir"])

    def test_local_workdir_is_per_user(self):
        with config.as_user(UID):
            hid = db.ensure_local_host()
            host = db.get_host(hid)
            mine = db.local_workdir()
        self.assertEqual(host["workdir"], mine)
        self.assertNotEqual(db.local_workdir(UID + 1), mine)

    def test_local_host_cannot_be_deleted(self):
        with config.as_user(UID):
            hid = db.ensure_local_host()
            self.assertFalse(db.delete_host(hid))
            self.assertIsNotNone(db.get_host(hid))
            real = db.add_host({"name": "远端", "host": "10.0.0.9", "username": "u", "password": "p"})
            self.assertTrue(db.delete_host(real))

    def test_new_host_defaults_to_ssh(self):
        with config.as_user(UID):
            hid = db.add_host({"name": "GPU 机", "host": "10.0.0.8", "username": "u", "password": "p"})
            self.assertEqual((db.get_host(hid) or {}).get("kind") or "ssh", "ssh")

    def test_host_price_survives_read_back(self):
        """单价写入后必须能从 get_host/list_hosts 读回。

        _host_public 的字段白名单一旦漏掉 gpu_price_per_hour，页面就会按 0 回显，
        看起来像「设置没保存」，所以这里锁住读回路径。
        """
        with config.as_user(UID):
            hid = db.add_host({"name": "计费机", "host": "10.0.0.7", "username": "u",
                               "password": "p"})
            self.assertTrue(db.set_host_price(hid, 3.25))
            self.assertAlmostEqual(db.get_host(hid)["gpu_price_per_hour"], 3.25, places=2)
            row = next(h for h in db.list_hosts() if h["id"] == hid)
            self.assertAlmostEqual(row["gpu_price_per_hour"], 3.25, places=2)
            self.assertFalse(db.set_host_price(hid, -1))
            self.assertAlmostEqual(db.get_host(hid)["gpu_price_per_hour"], 3.25, places=2)


class TestCreateExperimentTarget(_Base):
    def test_create_with_local_target(self):
        r = self.post("/api/experiments", {"title": "本机实验", "innovation": "这个实验直接在本机跑，不连远程服务器",
                                          "exec_target": "local"})
        self.assertEqual(r.status_code, 200, r.data)
        exp = db.get_experiment(r.get_json()["id"])
        self.assertEqual(exp["exec_target"], "local")
        self.assertEqual(int(exp["default_host_id"] or 0), 0)

    def test_create_without_target_defaults_to_ssh(self):
        r = self.post("/api/experiments", {"title": "默认实验", "innovation": "不传执行位置时应该默认按服务器处理"})
        self.assertEqual(r.status_code, 200, r.data)
        exp = db.get_experiment(r.get_json()["id"])
        self.assertEqual(exp["exec_target"] or "ssh", "ssh")

    def test_create_with_foreign_host_rejected(self):
        r = self.post("/api/experiments", {"title": "越权", "innovation": "引用一台不属于自己的主机应当被拒绝",
                                          "exec_target": "ssh", "default_host_id": 999999})
        self.assertEqual(r.status_code, 400)

    def test_create_with_local_host_id_folds_to_local(self):
        with config.as_user(UID):
            hid = db.ensure_local_host()
        r = self.post("/api/experiments", {"title": "折叠", "innovation": "传本机 id 时应该自动折成本机执行位置",
                                          "exec_target": "ssh", "default_host_id": hid})
        self.assertEqual(r.status_code, 200, r.data)
        exp = db.get_experiment(r.get_json()["id"])
        self.assertEqual(exp["exec_target"], "local")
        self.assertEqual(int(exp["default_host_id"] or 0), 0)


class TestRunHostResolution(_Base):
    def _make(self, **kw):
        with config.as_user(UID):
            eid = db.create_experiment("解析", "运行主机解析的默认回落行为要正确", **kw)
            db.ex("UPDATE experiments SET code_json=? WHERE id=?",
                  (json.dumps({"files": [{"path": "train.py", "content": "print(1)"}]}), eid))
        return eid

    def test_local_experiment_runs_on_local_host(self):
        eid = self._make(exec_target="local")
        r = self.post(f"/api/experiments/{eid}/run", {})
        self.assertEqual(r.status_code, 200, r.data)
        with config.as_user(UID):
            run = db.latest_run(eid)
            host = db.get_host(run["host_id"])
        self.assertEqual(host["kind"], "local")

    def test_ssh_experiment_uses_default_host(self):
        with config.as_user(UID):
            hid = db.add_host({"name": "GPU-1", "host": "10.0.0.7", "username": "u", "password": "p"})
        eid = self._make(exec_target="ssh", default_host_id=hid)
        r = self.post(f"/api/experiments/{eid}/run", {})
        self.assertEqual(r.status_code, 200, r.data)
        with config.as_user(UID):
            self.assertEqual(db.latest_run(eid)["host_id"], hid)

    def test_no_host_anywhere_gives_actionable_error(self):
        eid = self._make(exec_target="ssh", default_host_id=0)
        r = self.post(f"/api/experiments/{eid}/run", {})
        self.assertEqual(r.status_code, 400)
        self.assertIn("本机", r.get_json()["error"])

    def test_explicit_host_id_still_wins(self):
        with config.as_user(UID):
            hid = db.add_host({"name": "GPU-2", "host": "10.0.0.6", "username": "u", "password": "p"})
        eid = self._make(exec_target="local")
        r = self.post(f"/api/experiments/{eid}/run", {"host_id": hid})
        self.assertEqual(r.status_code, 200, r.data)
        with config.as_user(UID):
            self.assertEqual(db.latest_run(eid)["host_id"], hid)


class TestLocalClient(_Base):
    def test_exec_command_and_sftp_roundtrip(self):
        with config.as_user(UID):
            hid = db.ensure_local_host()
            host = db.get_host(hid)
        client = backend.connect(host)
        self.assertTrue(client.is_local)
        rc, out, _ = ssh_runner.run(client, "echo local-ok")
        self.assertEqual(rc, 0)
        self.assertIn("local-ok", out)
        sub = os.path.join(client.workdir, "_probe")
        os.makedirs(sub, exist_ok=True)
        sftp = client.open_sftp()
        with sftp.open(os.path.join(sub, "a.log"), "w") as f:
            f.write("loss: 0.5\n")
        with sftp.open(os.path.join(sub, "a.log"), "r") as f:
            self.assertEqual(f.read(), b"loss: 0.5\n")
        self.assertEqual(len(sftp.listdir_attr(sub)), 1)
        import shutil
        shutil.rmtree(sub, ignore_errors=True)

    def test_artifact_scan_works_on_local_dir(self):
        with config.as_user(UID):
            hid = db.ensure_local_host()
            host = db.get_host(hid)
        client = backend.connect(host)
        run_dir = os.path.join(client.workdir, "_scan_probe")
        os.makedirs(run_dir, exist_ok=True)
        with open(os.path.join(run_dir, "model.pt"), "wb") as f:
            f.write(b"x" * 128)
        sftp = client.open_sftp()
        items = artifacts.scan_sftp(sftp, run_dir)
        names = [it["path"] for it in items]
        self.assertIn("model.pt", names)
        model = [it for it in items if it["path"] == "model.pt"][0]
        self.assertEqual(model["kind"], "model")
        import shutil
        shutil.rmtree(run_dir, ignore_errors=True)

    def test_local_system_stats(self):
        with config.as_user(UID):
            hid = db.ensure_local_host()
            host = db.get_host(hid)
        stats = ssh_runner.system_stats(host)
        self.assertIn("cpu", stats)
        self.assertIn("disk", stats)
        self.assertIsInstance(stats.get("gpus"), list)

    def test_copy_file_lands_in_workdir(self):
        with config.as_user(UID):
            hid = db.ensure_local_host()
            host = db.get_host(hid)
        client = backend.connect(host)
        src = os.path.join(config.DATA_DIR, "_copy_src.py")
        dst = os.path.join(client.workdir, "_copy_dst.py")
        with open(src, "w") as f:
            f.write("print(1)")
        backend.copy_file(client.open_sftp(), src, dst)
        self.assertTrue(os.path.exists(dst))
        os.remove(src)
        os.remove(dst)


if __name__ == "__main__":
    unittest.main()
