"""baseline 代码上传：落盘隔离 / zip 解压安全 / 权限 / 生成时注入 prompt。"""
import io
import json
import os
import sys
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db, workspace  # noqa: E402
from web import jobs as jobs_module  # noqa: E402
from core.infra import auth, baseline_files  # noqa: E402

U1 = 9461
U2 = 9462
E1 = 9471
E2 = 9472                 # 属于 U2
PW = "bl-pw-123"


def _mk_exp(eid, uid, title):
    db.ex("DELETE FROM experiments WHERE id=?", (eid,))
    db.ex("INSERT INTO experiments(id,user_id,title,innovation) VALUES(?,?,?,?)",
          (eid, uid, title, "在 baseline 上做创新点：把置信度换成一致性信号"))


def _upload(name, content):
    return {"files": (io.BytesIO(content), name)}


class BaselineCodeTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        for uid, name in ((U1, "bl_u1"), (U2, "bl_u2")):
            db.ex("DELETE FROM users WHERE id=?", (uid,))
            db.ex("INSERT INTO users(id,username,password_hash,role,profile_json,created_at)"
                  " VALUES(?,?,?,?,?,?)",
                  (uid, name, auth.hash_password(PW), "member", "{}", db.now()))
        for eid in (E1, E2):
            db.purge_experiment(eid)
            baseline_files.clear(eid)
        _mk_exp(E1, U1, "baseline 实验")
        _mk_exp(E2, U2, "别人的 baseline 实验")

    @classmethod
    def tearDownClass(cls):
        for eid in (E1, E2):
            db.purge_experiment(eid)
            baseline_files.clear(eid)
        for uid in (U1, U2):
            db.ex("DELETE FROM users WHERE id=?", (uid,))

    def setUp(self):
        baseline_files.clear(E1)
        workspace.cleanup(E1)   # 上一个用例的 fake_code 会写 main.py，别让它串到下一个

    def _login(self, uid):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = uid
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    # ---------- 存取 ----------
    def test_upload_py_and_list(self):
        self._login(U1)
        r = self.client.post(f"/api/experiments/{E1}/baseline",
                             data=_upload("train.py", b"def train():\n    pass\n"),
                             content_type="multipart/form-data")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()["count"], 1)
        d = self.client.get(f"/api/experiments/{E1}/baseline").get_json()
        self.assertEqual([f["path"] for f in d["files"]], ["train.py"])
        # 落盘位置在 .baseline 下，且不混进实验文件列表
        root = os.path.join(workspace.exp_dir(E1), baseline_files.BASELINE_DIR)
        self.assertTrue(os.path.exists(os.path.join(root, "train.py")))
        self.assertEqual(workspace.list_files(E1), [])

    def test_zip_is_unpacked_and_traversal_rejected(self):
        self._login(U1)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("../evil.py", "print('x')")
            z.writestr("/etc/abs.py", "print('x')")
            z.writestr("src/model.py", "class M: pass\n")
            z.writestr("weights.bin", b"\x00\x01\x02")
        r = self.client.post(f"/api/experiments/{E1}/baseline",
                             data=_upload("proj.zip", buf.getvalue()),
                             content_type="multipart/form-data")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()["files"], ["src/model.py"])
        root = os.path.join(workspace.exp_dir(E1), baseline_files.BASELINE_DIR)
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(root), "evil.py")))

    def test_folder_upload_keeps_structure(self):
        """选整个文件夹：字段名 file:<相对路径>，子目录结构要原样保留。"""
        self._login(U1)
        data = {
            "file:proj/train.py": (io.BytesIO(b"def train(): pass\n"), "train.py"),
            "file:proj/conf/config.yaml": (io.BytesIO(b"seed: 42\n"), "config.yaml"),
            "file:proj/.git/hooks/x.py": (io.BytesIO(b"print('git')\n"), "x.py"),
            "file:proj/weights.bin": (io.BytesIO(b"\x00\x01"), "weights.bin"),
        }
        r = self.client.post(f"/api/experiments/{E1}/baseline", data=data,
                             content_type="multipart/form-data")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        got = sorted(f["path"] for f in self.client.get(
            f"/api/experiments/{E1}/baseline").get_json()["files"])
        self.assertEqual(got, ["proj/conf/config.yaml", "proj/train.py"])
        root = os.path.join(workspace.exp_dir(E1), baseline_files.BASELINE_DIR)
        self.assertTrue(os.path.isfile(os.path.join(root, "proj", "conf", "config.yaml")))
        self.assertFalse(os.path.exists(os.path.join(root, "proj", ".git")))

    def test_collect_uploads_mixes_both_shapes(self):
        """collect_uploads 同时兼容 files 字段与 file:<path> 字段。"""
        from werkzeug.datastructures import MultiDict
        from werkzeug.datastructures import FileStorage as FS
        md = MultiDict()
        md.add("files", FS(stream=io.BytesIO(b"a"), filename="a.py"))
        md.add("file:src/b.py", FS(stream=io.BytesIO(b"b"), filename="b.py"))
        got = baseline_files.collect_uploads(md)
        self.assertEqual(sorted(rel for rel, _ in got), ["a.py", "src/b.py"])

    def test_binary_and_unknown_suffix_ignored(self):
        self._login(U1)
        r = self.client.post(f"/api/experiments/{E1}/baseline",
                             data=_upload("logo.png", b"\x89PNG\r\n"),
                             content_type="multipart/form-data")
        self.assertEqual(r.status_code, 400)
        self.assertIn("没有可保存", r.get_json()["error"])

    def test_clear(self):
        self._login(U1)
        self.client.post(f"/api/experiments/{E1}/baseline",
                         data=_upload("a.py", b"print(1)\n"),
                         content_type="multipart/form-data")
        self.assertEqual(self.client.delete(f"/api/experiments/{E1}/baseline").status_code, 200)
        self.assertEqual(baseline_files.list_baseline(E1), [])

    # ---------- 权限 ----------
    def test_anonymous_rejected(self):
        with self.client.session_transaction() as sess:
            sess.clear()
        r = self.client.post(f"/api/experiments/{E1}/baseline",
                             data=_upload("a.py", b"print(1)\n"),
                             content_type="multipart/form-data")
        self.assertIn(r.status_code, (401, 302))

    def test_others_private_experiment_404(self):
        self._login(U1)
        r = self.client.post(f"/api/experiments/{E2}/baseline",
                             data=_upload("a.py", b"print(1)\n"),
                             content_type="multipart/form-data")
        self.assertEqual(r.status_code, 404)

    # ---------- 生成时注入 ----------
    def test_plan_and_code_receive_baseline(self):
        self._login(U1)
        self.client.post(f"/api/experiments/{E1}/baseline",
                         data=_upload("train.py", b"def baseline_train():\n    pass\n"),
                         content_type="multipart/form-data")
        captured = {}

        def fake_plan(innovation, feedback=None, baseline=""):
            captured["plan_baseline"] = baseline
            return {"title": "t", "metrics": [{"name": "loss", "desc": "", "higher_better": False}]}

        def fake_code(plan, python_bin="python3", gpu=False, feedback=None, baseline=""):
            captured["code_baseline"] = baseline
            return {"files": [{"path": "main.py", "content": "print(1)\n"}],
                    "entry": "main.py", "run_cmd": "python main.py",
                    "requirements": "", "notes": ""}

        with mock.patch.object(app_module.planner, "make_plan", side_effect=fake_plan), \
                mock.patch.object(app_module.coder, "generate_code", side_effect=fake_code), \
                mock.patch.object(jobs_module, "_record_llm_usage", lambda *a, **k: None):
            app_module._job_plan(E1)
            app_module._job_code(E1)

        self.assertIn("baseline_train", captured["plan_baseline"])
        self.assertIn("train.py", captured["plan_baseline"])
        self.assertIn("baseline_train", captured["code_baseline"])

    def test_no_baseline_keeps_prompt_empty(self):
        captured = {}

        def fake_plan(innovation, feedback=None, baseline=""):
            captured["b"] = baseline
            return {"title": "无 baseline 方案", "metrics": []}

        with mock.patch.object(app_module.planner, "make_plan", side_effect=fake_plan), \
                mock.patch.object(jobs_module, "_record_llm_usage", lambda *a, **k: None), \
                mock.patch.object(app_module.db, "update_experiment", lambda *a, **k: None), \
                mock.patch.object(app_module.db, "add_audit", lambda *a, **k: None), \
                mock.patch.object(app_module.db, "add_event", lambda *a, **k: None):
            app_module._job_plan(E1)
        self.assertEqual(captured["b"], "")

    # ---------- 收 CSRF 的裸 fetch ----------
    def test_extract_accepts_csrf_header(self):
        """「读取创新点文件」走裸 fetch，凭 X-CSRF-Token 通过；缺了就是「页面已过期」。"""
        self._login(U1)
        r = self.client.post("/api/extract",
                             data={"file": (io.BytesIO("# 创新点\n一致性信号".encode()), "idea.md")},
                             content_type="multipart/form-data")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertIn("一致性信号", r.get_json()["text"])
        self.client.environ_base.pop("HTTP_X_CSRF_TOKEN", None)
        r2 = self.client.post("/api/extract",
                              data={"file": (io.BytesIO(b"# x"), "a.md")},
                              content_type="multipart/form-data")
        self.assertEqual(r2.status_code, 403)

    # ---------- 摘要 ----------
    def test_summary_budget(self):
        root = os.path.join(workspace.exp_dir(E1), baseline_files.BASELINE_DIR)
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, "big.py"), "w", encoding="utf-8") as fh:
            fh.write("x = 1\n" * 5000)
        text = baseline_files.summary(E1, budget=500)
        self.assertIn("big.py", text)
        self.assertLessEqual(len(text), 800)
        self.assertIn("已截断", text)


if __name__ == "__main__":
    unittest.main()
