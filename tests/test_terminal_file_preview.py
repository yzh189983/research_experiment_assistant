"""终端文件模式：隐藏项列表、分页预览、图片 / 二进制识别、搜索。"""
import base64
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import auth, db  # noqa: E402

UID = 9821
HID = 9822
PW = "file-preview-test-pw"
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")


class TestTerminalFilePreview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="rekit-fm-")
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM hosts WHERE id=?", (HID,))
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role,created_at) "
              "VALUES(?,?,?,?,?)", (UID, "fm_preview_user", auth.hash_password(PW),
                                     "member", db.now()))
        db.ex("INSERT INTO hosts(id,user_id,name,host,port,username,auth_type,password,"
              "workdir,python_bin,gpu,kind,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (HID, UID, "fm-local", "127.0.0.1", 0, "u", "password", "",
               cls.root, "python3", 0, "local", db.now()))
        # 目录 / 隐藏文件 / 文本 / 长文本 / 图片 / 二进制 / 伪图片 / 依赖目录
        os.makedirs(os.path.join(cls.root, "adir"), exist_ok=True)
        os.makedirs(os.path.join(cls.root, "project", "sub"), exist_ok=True)
        os.makedirs(os.path.join(cls.root, "project", ".secret"), exist_ok=True)
        os.makedirs(os.path.join(cls.root, "project", "node_modules", "pkg"), exist_ok=True)
        cls.write("notes.txt", "alpha\nbeta\ngamma\n")
        cls.write(".env", "TOKEN=hidden\n")
        cls.write("long.txt", "\n".join("line %03d" % i for i in range(450)) + "\n")
        cls.write("project/alpha.py", "print('alpha')\n")
        cls.write("project/alpha.md", "# alpha\n")
        cls.write("project/sub/alpha_data.csv", "a,b\n1,2\n")
        cls.write("project/.secret/alpha.key", "hidden-term\n")
        cls.write("project/node_modules/pkg/alpha.js", "console.log('hidden')\n")
        cls.write("project/chart.png", PNG_1PX, binary=True)
        cls.write("project/fake.png", "<html><script>alert(1)</script></html>")
        cls.write("project/weights.pt", b"\x00\x01\x02weights" * 8, binary=True)
        cls.write("project/mystery.dat", b"\x00\x01binary-sniff", binary=True)
        cls.write("project/paper.pdf", b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n", binary=True)
        cls.write("project/fake.pdf", "not a pdf")

    @classmethod
    def write(cls, rel, data, binary=False):
        path = os.path.join(cls.root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if binary:
            with open(path, "wb") as fh:
                fh.write(data)
        else:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(data)

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM hosts WHERE id=?", (HID,))
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        shutil.rmtree(cls.root, ignore_errors=True)

    def setUp(self):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def get(self, path):
        return self.client.get("/api/terminal/%d%s" % (HID, path))

    # ---------- 目录列表 ----------
    def test_listing_marks_hidden_and_dirs_first(self):
        r = self.get("/files?path=")
        self.assertEqual(r.status_code, 200, r.data[:200])
        d = r.get_json()
        self.assertTrue(d["ok"])
        entries = d["entries"]
        names = [e["name"] for e in entries]
        self.assertIn(".env", names)
        self.assertIn("project", names)
        env = next(e for e in entries if e["name"] == ".env")
        notes = next(e for e in entries if e["name"] == "notes.txt")
        self.assertTrue(env["hidden"])
        self.assertFalse(notes["hidden"])
        # 目录排在文件前
        kinds = [e["dir"] for e in entries]
        self.assertEqual(kinds, sorted(kinds, reverse=True))

    # ---------- 文本分页 / 二进制识别 ----------
    def test_text_preview_pages_until_eof(self):
        r = self.get("/files/preview?path=long.txt&lines=200&offset=0")
        d = r.get_json()
        self.assertEqual(r.status_code, 200, d)
        self.assertTrue(d["ok"])
        self.assertEqual(d["kind"], "text")
        self.assertEqual(len(d["lines"]), 200)
        self.assertEqual(d["lines"][0], "line 000")
        self.assertEqual(d["next_offset"], 200)
        self.assertFalse(d["eof"])
        self.assertTrue(d["truncated"])
        r2 = self.get("/files/preview?path=long.txt&lines=200&offset=200").get_json()
        self.assertEqual(len(r2["lines"]), 200)
        self.assertEqual(r2["lines"][0], "line 200")
        self.assertFalse(r2["eof"])
        r3 = self.get("/files/preview?path=long.txt&lines=200&offset=400").get_json()
        self.assertEqual(len(r3["lines"]), 50)
        self.assertEqual(r3["lines"][0], "line 400")
        self.assertTrue(r3["eof"])
        self.assertFalse(r3["truncated"])
        r4 = self.get("/files/preview?path=long.txt&lines=200&offset=9000").get_json()
        self.assertEqual(r4["lines"], [])
        self.assertTrue(r4["eof"])

    def test_exact_page_boundary_is_eof(self):
        self.write("exact.txt", "a\nb\nc\n")
        d = self.get("/files/preview?path=exact.txt&lines=4&offset=0").get_json()
        self.assertEqual(d["lines"], ["a", "b", "c"])
        self.assertTrue(d["eof"])       # 文件正好 3 行，不误报可加载更多
        self.assertFalse(d["truncated"])

    def test_binary_is_not_decoded_as_text(self):
        d = self.get("/files/preview?path=project/weights.pt").get_json()
        self.assertTrue(d["ok"])
        self.assertEqual(d["kind"], "binary")
        self.assertNotIn("lines", d)
        # 没有扩展名线索时靠 NUL 嗅探
        d2 = self.get("/files/preview?path=project/mystery.dat").get_json()
        self.assertEqual(d2["kind"], "binary")
        self.assertNotIn("lines", d2)

    # ---------- 图片内联 ----------
    def test_image_preview_and_blob(self):
        d = self.get("/files/preview?path=project/chart.png").get_json()
        self.assertEqual(d["kind"], "image")
        self.assertEqual(d["mime"], "image/png")
        self.assertNotIn("lines", d)
        r = self.get("/files/blob?path=project/chart.png")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data, PNG_1PX)
        self.assertTrue(r.headers["Content-Type"].startswith("image/png"))
        self.assertIn("inline", r.headers["Content-Disposition"])
        self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("no-store", r.headers["Cache-Control"])

    def test_pdf_preview_and_blob(self):
        d = self.get("/files/preview?path=project/paper.pdf").get_json()
        self.assertEqual(d["kind"], "pdf")
        self.assertEqual(d["mime"], "application/pdf")
        self.assertNotIn("lines", d)
        r = self.get("/files/blob?path=project/paper.pdf")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data.startswith(b"%PDF"))
        self.assertTrue(r.headers["Content-Type"].startswith("application/pdf"))
        self.assertIn("inline", r.headers["Content-Disposition"])

    def test_blob_rejects_fake_image_binary_and_text(self):
        self.assertEqual(self.get("/files/blob?path=project/fake.png").status_code, 415)
        self.assertEqual(self.get("/files/blob?path=project/fake.pdf").status_code, 415)
        self.assertEqual(self.get("/files/blob?path=project/weights.pt").status_code, 415)
        self.assertEqual(self.get("/files/blob?path=notes.txt").status_code, 415)

    # ---------- 搜索 ----------
    def test_search_hides_hidden_and_skips_dependency_dirs(self):
        r = self.get("/files/search?q=alpha&hidden=0")
        d = r.get_json()
        self.assertEqual(r.status_code, 200, d)
        self.assertTrue(d["ok"])
        rels = {x["rel"] for x in d["items"]}
        self.assertIn("project/alpha.py", rels)
        self.assertIn("project/alpha.md", rels)
        self.assertIn("project/sub/alpha_data.csv", rels)
        self.assertNotIn("project/.secret/alpha.key", rels)
        self.assertNotIn("project/node_modules/pkg/alpha.js", rels)
        self.assertFalse(d["incomplete"])
        # 打开隐藏项后能搜到隐藏文件，但仍然跳过 node_modules
        d2 = self.get("/files/search?q=alpha&hidden=1").get_json()
        rels2 = {x["rel"] for x in d2["items"]}
        self.assertIn("project/.secret/alpha.key", rels2)
        self.assertNotIn("project/node_modules/pkg/alpha.js", rels2)

    def test_search_path_query_and_limit(self):
        d = self.get("/files/search?q=project/sub&hidden=0").get_json()
        rels = {x["rel"] for x in d["items"]}
        self.assertIn("project/sub/alpha_data.csv", rels)
        d2 = self.get("/files/search?q=alpha&limit=2&hidden=0").get_json()
        self.assertEqual(len(d2["items"]), 2)
        self.assertTrue(d2["truncated"])
        self.assertGreaterEqual(d2["total"], 3)
        self.assertEqual(self.get("/files/search?q=").get_json()["items"], [])

    # ---------- 安全边界 ----------
    def test_preview_respects_home_and_rejects_dirs(self):
        self.assertEqual(self.get("/files/preview?path=adir").status_code, 400)
        # 越界路径被规范化回主目录内，且不会读取到主目录外的父文件
        outside = os.path.join(os.path.dirname(self.root), "outside-secret.txt")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("TOP-SECRET")
        try:
            r = self.get("/files/preview?path=../outside-secret.txt")
            d = r.get_json()
            # 若路径穿越生效会直接读到父目录文件并返回 200；这里必须失败且不泄露内容
            self.assertFalse(d.get("ok"))
            self.assertNotIn("TOP-SECRET", r.get_data(as_text=True))
        finally:
            os.remove(outside)


if __name__ == "__main__":
    unittest.main()
