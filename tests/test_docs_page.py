"""工作台「使用指南」入口：docs/ 下的说明页要能被浏览器直接打开。

验收重点：

- 未登录也能读（新人先看懂怎么用，再注册）；
- 只放行白名单里的说明页，docs/ 下的其它文件（配置样例等）一律 404；
- 工作台首页确实带这个入口，不是只在 README 里提一句。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402

U_VIEWER = 9701


class DocsPageTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM users WHERE id=?", (U_VIEWER,))
        db.ex("INSERT INTO users(id,username,password_hash,role,created_at)"
              " VALUES(?,?,?,?,?)", (U_VIEWER, "docs_viewer", "x", "member", db.now()))

    def _login(self):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = U_VIEWER
            sess["_csrf"] = "test-csrf"

    def test_guide_is_readable_without_login(self):
        r = self.client.get("/docs/使用指南.html")
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/html", r.headers["Content-Type"])
        self.assertIn("实验台账", r.get_data(as_text=True))

    def test_encoded_chinese_path_also_works(self):
        r = self.client.get("/docs/%E4%BD%BF%E7%94%A8%E6%8C%87%E5%8D%97.html")
        self.assertEqual(r.status_code, 200)

    def test_only_whitelisted_pages_are_served(self):
        for path in ("/docs/config.example.json", "/docs/../app.py", "/docs/需求文档/已完成/README.md"):
            self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_workbench_has_guide_entry(self):
        # IA1：工作台并入实验台，使用指南入口跟着搬到 `/`
        self._login()
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("/docs/使用指南.html", r.get_data(as_text=True))

    def test_intro_page_is_kept(self):
        # 用户反馈：介绍页仍要保留；/home 继续渲染介绍页，不再跳转
        self._login()
        r = self.client.get("/home")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("进入实验台", html)
        self.assertIn("/docs/使用指南.html", html)


if __name__ == "__main__":
    unittest.main()
