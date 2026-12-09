"""从 idea 到实验代码：下载源检测、服务器目录、生成进度、创建草稿。"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as A  # noqa: E402
import config  # noqa: E402
from core import coder, db  # noqa: E402
from core.execution import browse as browse_mod  # noqa: E402
from core.execution import gpu_probe  # noqa: E402
from core.execution import remote_paths, ssh_runner  # noqa: E402
from core.integration import download_check  # noqa: E402
from core.storage import migrations  # noqa: E402
from web import jobs  # noqa: E402
from web import hosts as hosts_web  # noqa: E402

UID = 9842
CSRF = "test-csrf"


class _Base(unittest.TestCase):
    def setUp(self):
        bootstrap_test_env()
        with config.as_user(UID):
            db.ex("DELETE FROM experiments WHERE user_id=?", (UID,))
            db.ex("DELETE FROM experiment_drafts WHERE user_id=?", (UID,))
            db.ex("DELETE FROM users WHERE id=?", (UID,))
            db.ex("INSERT INTO users(id,username,password_hash,role,created_at) "
                  "VALUES(?,?,?,?,0)", (UID, "idea_tester", "x", "user"))
        self.client = A.app.test_client()
        with self.client.session_transaction() as sess:
            sess["uid"] = UID
            sess["_csrf"] = CSRF

    def post(self, url, payload=None):
        return self.client.post(url, json=payload or {}, headers={"X-CSRF-Token": CSRF})

    def get(self, url):
        return self.client.get(url)

    def new_exp(self, **kw):
        with config.as_user(UID):
            eid = db.create_experiment(
                kw.pop("title", "下载源实验"),
                kw.pop("innovation", "验证镜像下载能力对实验结果无影响，这是一个足够长的创新点描述"),
                **kw)
        self.assertIsNotNone(eid)
        return eid


class TestSchemaAndDrafts(_Base):
    def test_schema_v24_columns_and_draft_table(self):
        self.assertEqual(migrations.CURRENT_VERSION, 31)
        cols = {r[1] for r in db.q("PRAGMA table_info(experiments)")}
        self.assertIn("download_source", cols)
        self.assertIn("remote_subdir", cols)
        draft_cols = {r[1] for r in db.q("PRAGMA table_info(experiment_drafts)")}
        for col in ("user_id", "title", "innovation", "template_params_json",
                    "download_source", "remote_subdir"):
            self.assertIn(col, draft_cols)

    def test_draft_save_get_delete(self):
        with config.as_user(UID):
            db.save_experiment_draft({
                "title": "医疗 VQA 草稿", "innovation": "先写一半的想法",
                "template_params": {"lr": "1e-3"}, "download_source": "hf-mirror",
                "remote_subdir": "/data/me/runs", "exec_target": "local",
            })
            draft = db.get_experiment_draft()
        self.assertEqual(draft["title"], "医疗 VQA 草稿")
        self.assertEqual(draft["template_params"], {"lr": "1e-3"})
        self.assertEqual(draft["download_source"], "hf-mirror")
        self.assertEqual(draft["remote_subdir"], "/data/me/runs")
        with config.as_user(UID):
            self.assertEqual(db.save_experiment_draft({"title": "覆盖后的标题"}),
                             draft["id"])
            self.assertEqual(db.get_experiment_draft()["title"], "覆盖后的标题")
            db.delete_experiment_draft()
            self.assertIsNone(db.get_experiment_draft())

    def test_draft_api_roundtrip(self):
        r = self.get("/api/experiment-drafts")
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.get_json()["draft"])
        r = self.post("/api/experiment-drafts", {
            "title": "接口草稿", "innovation": "一个还没写完但想保留的想法",
            "download_source": "modelscope", "remote_subdir": "research/x",
            "template_params": {"seed": "42"}})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(r.get_json()["draft"])
        r = self.get("/api/experiment-drafts")
        self.assertEqual(r.get_json()["draft"]["download_source"], "modelscope")
        r = self.client.delete("/api/experiment-drafts", headers={"X-CSRF-Token": CSRF})
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(self.get("/api/experiment-drafts").get_json()["draft"])

    def test_empty_draft_rejected(self):
        r = self.post("/api/experiment-drafts", {})
        self.assertEqual(r.status_code, 400)


class TestCreatePlacement(_Base):
    def test_create_persists_download_source_and_subdir(self):
        r = self.post("/api/experiments", {
            "title": "指定目录", "innovation": "这是一个足够长度的创新点，用来验证目录与下载源",
            "download_source": "hf-mirror", "remote_subdir": "/data/me/projects",
            "exec_target": "local"})
        self.assertEqual(r.status_code, 200, r.data)
        eid = r.get_json()["id"]
        with config.as_user(UID):
            exp = db.get_experiment(eid)
        self.assertEqual(exp["download_source"], "hf-mirror")
        self.assertEqual(exp["remote_subdir"], "/data/me/projects")

    def test_create_rejects_parent_escape(self):
        r = self.post("/api/experiments", {
            "title": "越界目录", "innovation": "目录里带 ../.. 必须被拒绝，不能写到工作目录之外",
            "remote_subdir": "../../etc"})
        self.assertEqual(r.status_code, 400)

    def test_placement_api_updates_and_rejects(self):
        eid = self.new_exp()
        r = self.post(f"/api/experiments/{eid}/placement", {
            "remote_subdir": "runs/medical", "download_source": "modelscope"})
        self.assertEqual(r.status_code, 200, r.data)
        body = r.get_json()
        self.assertEqual(body["placement"]["remote_subdir"], "runs/medical")
        with config.as_user(UID):
            exp = db.get_experiment(eid)
        self.assertEqual(exp["download_source"], "modelscope")
        bad = self.post(f"/api/experiments/{eid}/placement",
                        {"remote_subdir": "a/../../b"})
        self.assertEqual(bad.status_code, 400)

    def test_get_exp_includes_placement(self):
        eid = self.new_exp(remote_subdir="/srv/code")
        r = self.get(f"/api/experiments/{eid}")
        self.assertEqual(r.status_code, 200)
        placement = r.get_json()["placement"]
        self.assertEqual(placement["remote_subdir"], "/srv/code")


class TestRemotePaths(unittest.TestCase):
    def test_clean_subdir(self):
        self.assertEqual(remote_paths.clean_subdir(""), "")
        self.assertEqual(remote_paths.clean_subdir(" runs//medical/ "), "runs/medical")
        self.assertEqual(remote_paths.clean_subdir("/data/me"), "/data/me")
        self.assertEqual(remote_paths.clean_subdir("~/runs"), "~/runs")
        self.assertEqual(remote_paths.clean_subdir("./a/./b"), "a/b")
        with self.assertRaises(remote_paths.PathError):
            remote_paths.clean_subdir("a/../../b")
        with self.assertRaises(remote_paths.PathError):
            remote_paths.clean_subdir("a\x00b")

    def test_run_dir_uses_subdir(self):
        host = {"id": 3, "workdir": "~/research-runs", "name": "gpu-1"}
        exp = {"id": 7, "remote_subdir": "medical"}
        self.assertEqual(remote_paths.base_dir(host, exp), "~/research-runs/medical")
        self.assertEqual(remote_paths.run_dir(host, exp, 12),
                         "~/research-runs/medical/exp7_r12")
        self.assertEqual(remote_paths.plan_dir(host, exp),
                         "~/research-runs/medical/exp7_r<运行号>")

    def test_run_dir_default_and_absolute(self):
        host = {"id": 1, "workdir": "/home/me/runs"}
        self.assertEqual(remote_paths.run_dir(host, {"id": 2}, 9),
                         "/home/me/runs/exp2_r9")
        self.assertEqual(remote_paths.run_dir(host, {"id": 2, "remote_subdir": "/data/x"}, 9),
                         "/data/x/exp2_r9")

    def test_placement_without_run_shows_plan(self):
        host = {"id": 5, "name": "gpu", "workdir": "/home/me/runs", "kind": "ssh"}
        info = remote_paths.placement({"id": 3, "remote_subdir": "x"}, None, host=host)
        self.assertEqual(info["remote_base"], "/home/me/runs/x")
        self.assertEqual(info["planned_dir"], "/home/me/runs/x/exp3_r<运行号>")
        self.assertEqual(info["remote_dir"], "")

    def test_placement_tolerates_dirty_subdir(self):
        host = {"id": 5, "name": "gpu", "workdir": "/home/me/runs", "kind": "ssh"}
        info = remote_paths.placement({"id": 3, "remote_subdir": "../etc"}, None, host=host)
        self.assertEqual(info["remote_base"], "")
        self.assertIn("..", info["error"])


class TestDownloadCheck(unittest.TestCase):
    def test_parse_probe_output(self):
        text = ("noise\n__REKIT_JSON__" +
                json.dumps({"hf": {"ok": False}, "hf_mirror": {"ok": True},
                            "modelscope": {"ok": True}}))
        parsed = download_check.parse_probe_output(text)
        self.assertTrue(parsed["hf_mirror"]["ok"])
        self.assertIsNone(download_check.parse_probe_output("nothing here"))

    def test_recommend_priority(self):
        self.assertEqual(download_check.recommend(
            {"hf": {"ok": True}, "hf_mirror": {"ok": True}}), "")
        self.assertEqual(download_check.recommend(
            {"hf": {"ok": False}, "hf_mirror": {"ok": True},
             "modelscope": {"ok": True}}), "hf-mirror")
        self.assertEqual(download_check.recommend(
            {"hf": {"ok": False}, "hf_mirror": {"ok": False},
             "modelscope": {"ok": True}}), "modelscope")
        self.assertEqual(download_check.recommend(
            {"hf": {"ok": False}, "hf_mirror": {"ok": False},
             "modelscope": {"ok": False}}), "")

    def test_normalize_source(self):
        self.assertEqual(download_check.normalize_source("HuggingFace"), "hf")
        self.assertEqual(download_check.normalize_source("hf_mirror"), "hf-mirror")
        self.assertEqual(download_check.normalize_source("modelscope"), "modelscope")
        self.assertEqual(download_check.normalize_source("auto"), "")
        self.assertEqual(download_check.normalize_source("nonsense"), "")

    def test_probe_cmd_has_python_and_sites(self):
        cmd = download_check._probe_cmd("python3", 4)
        self.assertIn("python3 - <<'PY'", cmd)
        self.assertIn("huggingface.co", cmd)
        self.assertIn("hf-mirror.com", cmd)
        self.assertIn("modelscope.cn", cmd)


class TestBrowseDirs(_Base):
    """可视化选目录：只列目录、可新建、不能越权浏览别人的主机。"""

    def setUp(self):
        super().setUp()
        with config.as_user(UID):
            self.hid = db.ensure_local_host()
        base = os.path.join(config.DATA_DIR, "browse_case")
        self.addCleanup(lambda: __import__("shutil").rmtree(base, ignore_errors=True))
        for name in ("alpha", "beta"):
            os.makedirs(os.path.join(base, name), exist_ok=True)
        with open(os.path.join(base, "note.txt"), "w", encoding="utf-8") as f:
            f.write("x")
        self.base = base

    def test_browse_lists_only_directories(self):
        r = self.get("/api/browse?local=1&path=" + self.base)
        self.assertEqual(r.status_code, 200, r.data)
        data = r.get_json()
        self.assertEqual(data["path"], self.base)
        names = [d["name"] for d in data["dirs"]]
        self.assertIn("alpha", names)
        self.assertIn("beta", names)
        self.assertNotIn("note.txt", names)
        self.assertEqual(data["parent"], os.path.dirname(self.base))
        self.assertTrue(data["workdir"])
        self.assertTrue(data["roots"])

    def test_browse_defaults_to_host_workdir(self):
        r = self.get("/api/browse?local=1")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(os.path.isdir(r.get_json()["path"]))

    def test_browse_missing_path_is_400(self):
        r = self.get("/api/browse?local=1&path=" + os.path.join(self.base, "nope"))
        self.assertEqual(r.status_code, 400)

    def test_mkdir_creates_and_returns_path(self):
        r = self.post("/api/browse/mkdir", {"local": 1, "path": self.base, "name": "gamma"})
        self.assertEqual(r.status_code, 200, r.data)
        created = r.get_json()["path"]
        self.assertTrue(os.path.isdir(created))
        self.assertEqual(created, os.path.join(self.base, "gamma"))

    def test_mkdir_rejects_slash_and_dotdot(self):
        for name in ("a/b", "..", ""):
            r = self.post("/api/browse/mkdir", {"local": 1, "path": self.base, "name": name})
            self.assertEqual(r.status_code, 400, name)

    def test_browse_host_carries_credentials(self):
        """浏览要走真 SSH：必须带解密后的密码/私钥，否则报「认证失败」。"""
        with config.as_user(UID):
            ssh_host = db.add_host({"name": "gpu-ssh", "host": "10.0.0.8",
                                    "username": "me", "password": "s3cret"})
            self.addCleanup(lambda: db.ex("DELETE FROM hosts WHERE id=?", (ssh_host,)))
        host = browse_mod._host(ssh_host, False)
        self.assertEqual(host["password"], "s3cret")

    def test_resolve_exec_host_falls_back_to_single_ssh(self):
        """前端偶发丢 host_id 时，只有一台 SSH 服务器就自动用它；多台则要求明确选择。"""
        with config.as_user(UID):
            db.ex("DELETE FROM hosts WHERE user_id=? AND kind!='local'", (UID,))
            hid = db.add_host({"name": "only-ssh", "host": "10.0.0.8",
                               "username": "me", "password": "p"})
            self.addCleanup(lambda: db.ex("DELETE FROM hosts WHERE user_id=? AND kind!='local'",
                                          (UID,)))
            self.assertEqual(hosts_web._resolve_exec_host(0, False)[0], hid)
            db.add_host({"name": "second", "host": "10.0.0.9",
                         "username": "me", "password": "p"})
            self.assertEqual(hosts_web._resolve_exec_host(0, False)[0], 0)

    def test_browse_other_users_host_is_404(self):
        other = UID + 7
        with config.as_user(other):
            db.ex("DELETE FROM hosts WHERE user_id=?", (other,))
            db.ex("INSERT INTO users(id,username,password_hash,role,created_at) "
                  "VALUES(?,?,?,?,0)", (other, "other_owner", "x", "user"))
            foreign = db.add_host({"name": "别人的机器", "host": "10.0.0.9",
                                   "username": "u", "password": "p"})
            self.addCleanup(lambda: db.ex("DELETE FROM hosts WHERE user_id=?", (other,)))
            self.addCleanup(lambda: db.ex("DELETE FROM users WHERE id=?", (other,)))
        r = self.get(f"/api/browse?host_id={foreign}")
        self.assertEqual(r.status_code, 404)


class TestGpuCheck(_Base):
    def test_parse_two_gpus(self):
        out = ("0, NVIDIA GeForce RTX 4080, 16376, 1024, 7, 535.104.05\n"
               "1, NVIDIA GeForce RTX 4090, 24564, 0, 0, 535.104.05\n")
        parsed = gpu_probe.parse(out)
        self.assertTrue(parsed["available"])
        self.assertEqual(parsed["count"], 2)
        self.assertEqual(parsed["gpus"][0]["name"], "NVIDIA GeForce RTX 4080")
        self.assertEqual(parsed["gpus"][0]["memory_free_mb"], 15352)
        self.assertIn("2 张可用 GPU", gpu_probe.summarize(parsed))

    def test_parse_no_gpu(self):
        parsed = gpu_probe.parse(gpu_probe.NO_GPU)
        self.assertFalse(parsed["available"])
        self.assertEqual(parsed["reason"], "no_nvidia_smi")
        self.assertIn("nvidia-smi", gpu_probe.summarize(parsed))

    def test_parse_permission_denied(self):
        parsed = gpu_probe.parse("bash: /usr/bin/nvidia-smi: Permission denied")
        self.assertFalse(parsed["available"])
        self.assertEqual(parsed["reason"], "permission_denied")
        self.assertIn("权限", gpu_probe.summarize(parsed))

    def test_parse_driver_error(self):
        parsed = gpu_probe.parse(
            "NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver.")
        self.assertFalse(parsed["available"])
        self.assertEqual(parsed["reason"], "driver_error")

    def test_parse_malformed_rows_are_skipped(self):
        parsed = gpu_probe.parse("not,a,valid,row\n0, RTX 3080, 10240, 100, 3, 535.1\n")
        self.assertEqual(parsed["count"], 1)

    def test_gpu_endpoint_local(self):
        r = self.post("/api/gpu-check", {"exec_target": "local"})
        self.assertEqual(r.status_code, 200, r.data)
        body = r.get_json()
        self.assertIn("available", body)
        self.assertIn("summary", body)


class TestRunnerEnvAndCode(_Base):
    def test_download_env_block(self):
        self.assertEqual(ssh_runner.download_env_block(""), "")
        mirror = ssh_runner.download_env_block("hf-mirror")
        self.assertIn("HF_ENDPOINT=https://hf-mirror.com", mirror)
        ms = ssh_runner.download_env_block("modelscope")
        self.assertIn("REKIT_DOWNLOAD_SOURCE=modelscope", ms)
        self.assertEqual(ssh_runner.download_env_block("weird"), "")

    def test_resolve_remote_home_local(self):
        home = os.path.expanduser("~")
        self.assertEqual(ssh_runner._resolve_remote_home(None, "~/runs/x", is_local=True),
                         os.path.join(home, "runs/x"))
        self.assertEqual(ssh_runner._resolve_remote_home(None, "/abs/x", is_local=True),
                         "/abs/x")

    def test_code_progress_tracks_py_files(self):
        seen = []
        tracker = coder._CodeProgress(seen.append, interval=0)
        tracker.feed('{"files": [{"path": "main.py", "content": "import os')
        tracker.feed('\\nprint(1)"}, {"path": "utils.py", "content": "x=1"}')
        joined = "\n".join(seen)
        self.assertIn("main.py", joined)
        self.assertIn("utils.py", joined)
        tracker.done({"files": [{"path": "main.py"}, {"path": "utils.py"}]})
        self.assertIn("代码已写完", seen[-1])

    def test_download_hint(self):
        self.assertIn("hf-mirror.com", coder._download_hint("hf-mirror"))
        self.assertIn("modelscope", coder._download_hint("modelscope"))
        self.assertIn("HuggingFace", coder._download_hint("hf"))

    def test_stream_progress_falls_back_when_server_has_no_sse(self):
        calls = []

        def fake_chat(messages, system=None, **kw):
            calls.append(kw)
            if kw.get("stream"):
                return ""          # 服务端不支持流式：没有 delta 也没有正文
            return json.dumps({"files": [
                {"path": "main.py", "content": "print(1)\n"}]})

        plan = {"metrics": [{"name": "acc", "desc": ""}],
                "implementation": {"estimated_runtime": "1 分钟"}}
        with mock.patch.object(coder.llm, "chat", side_effect=fake_chat), \
                mock.patch.object(coder, "_max_tokens", return_value=4096):
            code = coder.generate_code(plan, on_progress=lambda m: None)
        self.assertEqual(code["files"][0]["path"], "main.py")
        self.assertTrue(calls[0].get("stream"))
        self.assertFalse(calls[1].get("stream"))

    def test_job_code_passes_source_and_progress(self):
        eid = self.new_exp(download_source="hf-mirror")
        captured = {}

        def fake_generate(plan, **kw):
            captured.update(kw)
            return {"files": [{"path": "main.py", "content": "print(1)\n"}],
                    "entry": "main.py", "run_cmd": "python main.py",
                    "requirements": "", "notes": ""}

        with config.as_user(UID):
            db.update_experiment(eid, plan_json=json.dumps(
                {"title": "t", "metrics": [{"name": "acc", "desc": "", "higher_better": True}]}))
            old = jobs.coder.generate_code
            jobs.coder.generate_code = fake_generate
            try:
                jobs._job_code(eid)
            finally:
                jobs.coder.generate_code = old
        self.assertEqual(captured.get("download_source"), "hf-mirror")
        self.assertTrue(callable(captured.get("on_progress")))


if __name__ == "__main__":
    unittest.main()
