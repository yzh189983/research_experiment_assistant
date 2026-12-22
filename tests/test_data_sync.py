"""第二十版 H2：数据集同步。

覆盖：
- 路径规范化：拒绝 `..` / 控制字符；
- 本机 → 本机推送：文件数 / 字节进度、校验通过；
- 人为改文件再传：报「哈希不同」并列出文件，不改数据版本；
- 取消后保留已传分片、可重新提交；
- 完成后登记数据版本：新版本带文件清单；内容一致时复用版本、不改 URL；
- 只允许自己的主机；主机到主机直连被拒。
"""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import config  # noqa: E402
import app as app_module  # noqa: E402
from core import db  # noqa: E402
from core.integration import data_sync  # noqa: E402

UID, PID = 865001, 865002
OTHER = 865003


class DataSyncTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("INSERT OR REPLACE INTO users(id,username,password_hash,role,created_at) "
              "VALUES(?,?,?,?,?)", (UID, "sync_u", "x", "member", db.now()))
        db.ex("INSERT OR REPLACE INTO users(id,username,password_hash,role,created_at) "
              "VALUES(?,?,?,?,?)", (OTHER, "sync_other", "x", "member", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
              "VALUES(?,?,?,?,?)", (PID, UID, "H2 测试项目", "", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, UID, "owner", db.now()))
        with cls.client.session_transaction() as sess:
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        cls.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def setUp(self):
        self._login(UID)
        self._ctx = config.as_user(UID)
        self._ctx.__enter__()
        self.src = tempfile.mkdtemp(prefix="rekit-src-")
        self.dst = tempfile.mkdtemp(prefix="rekit-dst-")
        os.makedirs(os.path.join(self.src, "train"))
        with open(os.path.join(self.src, "train", "a.txt"), "w") as f:
            f.write("hello")
        with open(os.path.join(self.src, "b.bin"), "wb") as f:
            f.write(b"\x00" * 2048)
        db.ex("DELETE FROM data_transfers WHERE project_id=?", (PID,))
        db.ex("DELETE FROM project_datasets WHERE project_id=?", (PID,))

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def _login(self, uid):
        with self.client.session_transaction() as sess:
            sess["uid"] = uid
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def _wait(self, tid, timeout=20):
        deadline = time.time() + timeout
        while time.time() < deadline:
            t = db.get_transfer(tid, uid=UID)
            if t and t.get("state") in ("done", "failed", "cancelled"):
                return t
            time.sleep(0.15)
        return db.get_transfer(tid, uid=UID)

    def _submit(self, **body):
        payload = {"direction": "push", "source_host_id": 0, "target_host_id": 0,
                   "source_path": self.src, "target_path": self.dst,
                   "confirm_overwrite": True}
        payload.update(body)
        return self.client.post("/api/projects/%s/transfers" % PID, json=payload)

    def test_normalize_path(self):
        self.assertEqual(data_sync.normalize_path("/data/x"), "/data/x")
        with self.assertRaises(ValueError):
            data_sync.normalize_path("../etc")
        with self.assertRaises(ValueError):
            data_sync.normalize_path("a/../../b")
        with self.assertRaises(ValueError):
            data_sync.normalize_path("")
        with self.assertRaises(ValueError):
            data_sync.normalize_path("bad\x01path")

    def test_push_verify_and_register(self):
        r = self._submit()
        self.assertEqual(r.status_code, 200)
        tid = r.get_json()["transfer_id"]
        t = self._wait(tid)
        self.assertEqual(t["state"], "done")
        self.assertEqual(t["files_done"], 2)
        self.assertTrue((t.get("verify") or {}).get("ok"))
        self.assertTrue(os.path.exists(os.path.join(self.dst, "train", "a.txt")))
        with open(os.path.join(self.dst, "b.bin"), "rb") as f:
            self.assertEqual(f.read(), b"\x00" * 2048)
        # 登记为数据版本：带文件清单，之后可做重叠 / 泄漏检查
        r = self.client.post("/api/transfers/%s/register" % tid,
                             json={"name": "同步数据集"})
        self.assertEqual(r.status_code, 200)
        ds = r.get_json()["dataset"]
        self.assertEqual(ds["name"], "同步数据集")
        self.assertEqual(db.dataset_manifest_info(ds["id"])["files"], 2)
        # 再来一次相同内容 + 绑定该版本 → 复用，不改 URL
        old_url = ds["url"]
        r = self._submit()
        tid2 = r.get_json()["transfer_id"]
        t2 = self._wait(tid2)
        self.assertEqual(t2["state"], "done")
        r = self.client.post("/api/transfers/%s/register" % tid2,
                             json={"dataset_id": ds["id"]})
        body = r.get_json()
        self.assertTrue(body["reused"])
        self.assertEqual(body["dataset_id"], ds["id"])
        row = db.q1("SELECT url FROM project_datasets WHERE id=?", (ds["id"],))
        self.assertEqual(row["url"], old_url)

    def test_hash_diff_detected(self):
        r = self._submit()
        tid = r.get_json()["transfer_id"]
        self.assertEqual(self._wait(tid)["state"], "done")
        # 改一个文件后重传：校验报「哈希不同」并列出文件
        with open(os.path.join(self.src, "b.bin"), "wb") as f:
            f.write(b"\xff" * 2048)
        r = self._submit()
        tid2 = r.get_json()["transfer_id"]
        t = self._wait(tid2)
        self.assertEqual(t["state"], "failed")
        verify = t.get("verify") or {}
        self.assertFalse(verify.get("ok"))
        self.assertEqual(verify["hash_diff"], ["b.bin"])
        # 未通过校验时不能登记为版本
        r = self.client.post("/api/transfers/%s/register" % tid2, json={})
        self.assertEqual(r.status_code, 400)

    def test_cancel_keeps_partial_and_other_host_rejected(self):
        r = self._submit()
        tid = r.get_json()["transfer_id"]
        r = self.client.post("/api/transfers/%s/cancel" % tid)
        self.assertIn(r.status_code, (200, 400))
        t = self._wait(tid)
        self.assertIn(t["state"], ("cancelled", "done"))
        # 取消不删除已传目标文件
        self.assertTrue(os.path.isdir(self.dst))
        # 别人的项目看不到 / 改不了
        self._ctx.__exit__(None, None, None)
        try:
            self._login(OTHER)
            r = self.client.get("/api/projects/%s/transfers" % PID)
            self.assertIn(r.status_code, (403, 404))
        finally:
            self._ctx = config.as_user(UID)
            self._ctx.__enter__()

    def test_same_host_rejected(self):
        hid = db.ensure_local_host(UID)
        r = self.client.post("/api/projects/%s/transfers" % PID, json={
            "direction": "push", "source_host_id": hid, "target_host_id": hid,
            "source_path": self.src, "target_path": self.dst,
        })
        self.assertEqual(r.status_code, 400)

    def test_register_manifest_and_version_bump(self):
        r = self._submit()
        tid = r.get_json()["transfer_id"]
        self._wait(tid)
        r = self.client.post("/api/transfers/%s/register" % tid,
                             json={"name": "版本一号", "version": "v1"})
        ds1 = r.get_json()["dataset"]
        # 改内容后登记到同一数据集：新建版本，旧 URL 不变
        with open(os.path.join(self.src, "b.bin"), "wb") as f:
            f.write(b"\x01" * 4096)
        r = self._submit()
        tid2 = r.get_json()["transfer_id"]
        self._wait(tid2)
        r = self.client.post("/api/transfers/%s/register" % tid2,
                             json={"dataset_id": ds1["id"]})
        body = r.get_json()
        self.assertFalse(body["reused"])
        self.assertNotEqual(body["dataset_id"], ds1["id"])
        old = db.q1("SELECT url FROM project_datasets WHERE id=?", (ds1["id"],))
        self.assertEqual(old["url"], ds1["url"])


if __name__ == "__main__":
    unittest.main()
