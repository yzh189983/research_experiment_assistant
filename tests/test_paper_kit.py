"""A3 论文素材包：必需文件齐全、内容可读、数字有出处。"""
import io
import json
import os
import sys
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import config  # noqa: E402
from core import db  # noqa: E402
from core.analysis import paper_kit  # noqa: E402

UID = 9811
EID = 9821


class PaperKitTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role) VALUES(?,?,?,?)",
              (UID, "kit_u", "x", "user"))
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("INSERT INTO experiments(id,user_id,title,innovation,criteria_locked,"
              "code_json) VALUES(?,?,?,?,?,?)",
              (EID, UID, "论文测试", "新方法", 1,
               json.dumps({"files": {"train.py": "print(1)"}})))
        rid = db.create_run(EID, 1, "/tmp/kit-r", "/tmp/kit-l", uid=UID,
                            git_sha="deadbeef")
        db.ex("UPDATE runs SET status='finished', env_json=?, metrics_json=? WHERE id=?",
              (json.dumps({"seed": 42, "python": "3.11.6"}),
               json.dumps([{"name": "acc", "value": 0.81}]), rid))
        db.add_metric(rid, "acc", 0.81, step=1)

    def test_zip_contains_required_files(self):
        with config.as_user(UID):
            content, _ = paper_kit.zip_bytes(EID)
        names = set(zipfile.ZipFile(io.BytesIO(content)).namelist())
        for must in ("main.tex", "tables/tab_main.tex", "claims.json",
                     "checklist.md", "sections/abstract.tex", "sections/03_results.tex",
                     "repro/run.sh", "repro/env.json"):
            self.assertIn(must, names)
        table = zipfile.ZipFile(io.BytesIO(content)).read("tables/tab_main.tex").decode("utf-8")
        self.assertIn("acc", table)

    def test_claims_carry_evidence(self):
        with config.as_user(UID):
            _, files = paper_kit.build(EID)
        payload = json.loads(files["claims.json"].decode("utf-8"))
        self.assertEqual(payload["experiment_id"], EID)
        self.assertTrue(payload["claims"][0]["evidence"]["run_ids"])
        self.assertEqual(payload["claims"][0]["evidence"]["code_sha"], "deadbeef")

    def test_claims_carry_verify_tier_and_delta(self):
        with config.as_user(UID):
            _, files = paper_kit.build(EID)
        payload = json.loads(files["claims.json"].decode("utf-8"))
        claim = payload["claims"][0]
        self.assertIn(payload["verify_tier"], ("verified", "supported", "unverified"))
        self.assertIn("audit_ids", claim)
        # 每个进主表的指标都要能说出「和谁比、差多少」
        self.assertIn("acc", claim["delta"])
        self.assertIn("delta_basis", claim["delta"]["acc"])

    def test_readme_and_named_sections(self):
        with config.as_user(UID):
            _, files = paper_kit.build(EID)
        readme = files["README.md"].decode("utf-8")
        self.assertIn("不建议写入正文", readme)
        self.assertIn("怎么复现", readme)
        for name in ("sections/02_methods.tex", "sections/03_results.tex",
                     "sections/04_limitations.tex"):
            self.assertIn(name, files)

    def test_figures_are_per_metric_svg(self):
        try:
            import matplotlib  # noqa: F401
        except Exception:
            self.skipTest("未安装 matplotlib，图源不可用")
        with config.as_user(UID):
            _, files = paper_kit.build(EID)
        self.assertIn("figures/fig_acc.svg", files)
        self.assertTrue(files["figures/fig_acc.svg"].startswith(b"<"))


if __name__ == "__main__":
    unittest.main()
