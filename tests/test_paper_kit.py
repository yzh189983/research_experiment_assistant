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

    def test_main_tex_is_overleaf_ready(self):
        """main.tex 必须能被 Overleaf 直接编译：XeLaTeX + ctex + 图/表都真被引用。"""
        with config.as_user(UID):
            content, _ = paper_kit.zip_bytes(EID)
        z = zipfile.ZipFile(io.BytesIO(content))
        main = z.read("main.tex").decode("utf-8")
        self.assertTrue(main.startswith("% !TEX program = xelatex"), main[:60])
        # Overleaf 默认 pdfLaTeX：必须走 CJKutf8 + gbsn，不能只依赖 ctex
        self.assertIn("\\usepackage{iftex}", main)
        self.assertIn("\\usepackage{CJKutf8}", main)
        self.assertIn("\\begin{CJK*}{UTF8}{gbsn}", main)
        self.assertIn("\\end{CJK*}", main)
        # XeLaTeX/LuaLaTeX 分支
        self.assertIn("\\usepackage[UTF8]{ctex}", main)
        # 表（即使实验没有可统计指标，也应有 input 指令，内容是注释）
        self.assertIn("\\input{tables/tab_main.tex}", main)
        # 每个被引用的图都必须真的在包里，否则 Overleaf 编译报 file not found
        import re
        for path in re.findall(r"\\includegraphics(?:\[[^\]]*\])?\{([^}]+)\}", main):
            self.assertIn(path, z.namelist())

    def test_all_tex_sources_are_utf8(self):
        with config.as_user(UID):
            _, files = paper_kit.build(EID)
        for name, blob in files.items():
            if not name.endswith(".tex"):
                continue
            try:
                blob.decode("utf-8")
            except UnicodeDecodeError as e:
                self.fail("%s 不是 UTF-8：%s" % (name, e))

    def test_figure_file_names_are_ascii_and_unique(self):
        """中文指标名不能变成 LaTeX 找不到的 UTF-8 文件名，也不能撞车。"""
        self.assertEqual(paper_kit._safe_name("acc"), "acc")
        cn1 = paper_kit._safe_name("准确率")
        cn2 = paper_kit._safe_name("召回率")
        self.assertTrue(cn1.isascii() and cn2.isascii())
        self.assertNotEqual(cn1, cn2)


if __name__ == "__main__":
    unittest.main()
