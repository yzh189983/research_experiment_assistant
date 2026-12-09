"""第十九版 G2：数据文件清单、重叠与跨 split 泄漏检查。

覆盖：
- 本地目录生成清单（train/val 共用 50% 文件 → 泄漏比例 0.5）；
- 两个版本的文件级重叠（相同 / 变化 / 新增 / 删除）；
- 外部 URL 明确「未检查」，不扫描；
- envcheck：有泄漏时 warn，严格模式下 fail；没有清单时只提示不报错。
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402
from core.execution import envcheck  # noqa: E402
from core.integration import data_manifest  # noqa: E402

UID = 860001
PID = 860002
EID = 860003


class DatasetManifestTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role,created_at) VALUES(?,?,?,?,?)",
              (UID, "dsmanifest_u", "x", "member", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) VALUES(?,?,?,?,?)",
              (PID, UID, "G2 测试项目", "", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, UID, "owner", db.now()))
        cls.host_id = db.ensure_local_host(UID)
        cls.root = tempfile.mkdtemp(prefix="rekit-ds-")
        for split, names in (("train", ("a.bin", "b.bin")),
                             ("val", ("a.bin", "c.bin"))):
            os.makedirs(os.path.join(cls.root, split), exist_ok=True)
            for n in names:
                with open(os.path.join(cls.root, split, n), "wb") as f:
                    f.write((n[0].upper() * 200).encode())

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM dataset_files WHERE dataset_id IN "
              "(SELECT id FROM project_datasets WHERE project_id=?)", (PID,))
        db.ex("DELETE FROM project_datasets WHERE project_id=?", (PID,))
        db.ex("DELETE FROM experiments WHERE user_id=?", (UID,))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        shutil.rmtree(cls.root, ignore_errors=True)

    def setUp(self):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"
        db.ex("DELETE FROM dataset_files WHERE dataset_id IN "
              "(SELECT id FROM project_datasets WHERE project_id=?)", (PID,))
        db.ex("DELETE FROM project_datasets WHERE project_id=?", (PID,))

    def _dataset(self, name, url):
        r = self.client.post("/api/projects/%d/datasets" % PID,
                             json={"name": name, "url": url, "status": "confirmed"})
        self.assertEqual(r.status_code, 200, r.data[:300])
        return r.get_json()["id"]

    def _manifest(self, did, host_id=0):
        return self.client.post("/api/projects/%d/datasets/%d/manifest" % (PID, did),
                                json={"host_id": host_id})

    def _experiment(self):
        db.purge_experiment(EID)
        db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
              "exec_target,code_json,plan_json,criteria_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
              (EID, UID, PID, "G2 实验", "泄漏检查", "coded", "local",
               json.dumps({"entry": "main.py", "files": [
                   {"path": "main.py", "content": "print('ok')\n"}]}),
               "{}", "{}"))
        return EID

    def test_manifest_and_leak(self):
        did = self._dataset("泄漏集", self.root)
        r = self._manifest(did)
        self.assertEqual(r.status_code, 200, r.data[:300])
        body = r.get_json()
        self.assertEqual(body["files"], 4)
        self.assertEqual(body["leak"]["cross_split_ratio"], 0.5)
        self.assertEqual(len(body["leak"]["cross_split_groups"]), 1)

        leak = self.client.get("/api/projects/%d/datasets/%d/leak" % (PID, did)).get_json()
        self.assertEqual(leak["file_count"], 4)
        self.assertEqual(leak["split_counts"]["train"], 2)
        self.assertTrue(leak["checked"])
        self.assertEqual(leak["cross_split_ratio"], 0.5)
        paths = leak["cross_split_groups"][0]["paths"]
        self.assertEqual(sorted(paths), ["train/a.bin", "val/a.bin"])

    def test_overlap_two_versions(self):
        a = self._dataset("版本A", self.root)
        other = tempfile.mkdtemp(prefix="rekit-ds2-", dir=os.path.dirname(self.root))
        try:
            for split, names in (("train", ("a.bin", "b.bin", "d.bin")),
                                 ("val", ("a.bin", "c.bin"))):
                os.makedirs(os.path.join(other, split), exist_ok=True)
                for n in names:
                    with open(os.path.join(other, split, n), "wb") as f:
                        f.write((n[0].upper() * 200).encode())
            b = self._dataset("版本B", other)
            self.assertEqual(self._manifest(a).status_code, 200)
            self.assertEqual(self._manifest(b).status_code, 200)
            r = self.client.get("/api/projects/%d/datasets/overlap?a=%d&b=%d"
                                % (PID, a, b))
            self.assertEqual(r.status_code, 200, r.data[:300])
            d = r.get_json()
            self.assertEqual(d["counts"]["same"], 4)
            self.assertEqual(d["counts"]["added"], 1)
            self.assertEqual(d["counts"]["changed"], 0)
            self.assertEqual(d["counts"]["removed"], 0)
        finally:
            shutil.rmtree(other, ignore_errors=True)

    def test_external_url_not_scanned(self):
        did = self._dataset("外部数据", "https://example.com/data.zip")
        r = self._manifest(did)
        self.assertEqual(r.status_code, 400)
        self.assertIn("URL", r.get_json()["error"])
        items, fail = data_manifest.check_for_datasets(PID, [did], strict=True)
        self.assertTrue(any("未检查" in x["detail"] for x in items))
        self.assertFalse(fail)

    def test_envcheck_warn_then_strict_fail(self):
        did = self._dataset("泄漏集", self.root)
        self.assertEqual(self._manifest(did).status_code, 200)
        eid = self._experiment()
        result = envcheck.run(eid, self.host_id, dataset_ids=[did], force=True)
        data_items = [x for x in result["checks"] if x["key"].startswith("data:")]
        self.assertTrue(any(x["status"] == "warn" and "跨 split" in x["detail"]
                            for x in data_items), result)
        self.assertTrue(result["ok"])          # 默认只提醒，不阻塞
        db.set_dataset_strict(PID, True)
        try:
            result = envcheck.run(eid, self.host_id, dataset_ids=[did], force=True)
            self.assertFalse(result["ok"])
            self.assertTrue(any(x["status"] == "fail" and "跨 split" in x["detail"]
                                for x in result["checks"]))
        finally:
            db.set_dataset_strict(PID, False)
            envcheck.clear_cache()

    def test_no_manifest_is_hint_not_error(self):
        did = self._dataset("还没清单", self.root)
        items, fail = data_manifest.check_for_datasets(PID, [did], strict=True)
        self.assertTrue(any(x["status"] == "warn" and "还没有文件清单" in x["detail"]
                            for x in items))
        self.assertFalse(fail)


if __name__ == "__main__":
    unittest.main()
