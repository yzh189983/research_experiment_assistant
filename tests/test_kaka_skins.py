"""助手皮肤（经典 / 圣诞 / 新年）的渲染与静态回归。

只守三件容易在改版里丢掉的事：
1. 换肤入口（对话窗 / 底部卡片）存在，且三套皮肤的选项都在；
2. 选择要落到 `data-kaka-skin` 上，并且首屏脚本能在首屏前恢复本机选择；
3. 两套节日皮肤覆盖好友、SuperAgent、卡卡的全部可见形象。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import db  # noqa: E402

U_SKIN = 9811
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class KakaSkinsTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM users WHERE id=?", (U_SKIN,))
        db.ex("INSERT INTO users(id,username,password_hash,role,created_at)"
              " VALUES(?,?,?,?,?)", (U_SKIN, "skin_tester", "x", "member", db.now()))

    def _get(self, path):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = U_SKIN
            sess["_csrf"] = "test-csrf"
        r = self.client.get(path)
        self.assertEqual(r.status_code, 200)
        return r.get_data(as_text=True)

    def test_switcher_lists_three_skins(self):
        html = self._get("/")
        self.assertIn('id="kaka-skin-btn"', html)
        self.assertIn('id="kaka-skins"', html)
        self.assertIn('id="pod-skins"', html)
        self.assertIn("kaka-skin-trigger", html)
        self.assertIn("换肤", html)
        self.assertIn("助手皮肤", html)
        self.assertIn("sa-av-pom", html)
        for skin in ("classic", "christmas", "newyear"):
            self.assertIn('data-kaka-skin-opt="%s"' % skin, html)
        # 首屏脚本要在样式生效前恢复本机选择
        self.assertIn("rekit-kaka-skin", html)
        self.assertLess(html.index("rekit-kaka-skin"), html.index("css/app.css"))

    def test_skin_styles_cover_every_kaka_face(self):
        with open(os.path.join(ROOT, "static", "css", "pages.css"), encoding="utf-8") as f:
            css = f.read()
        for skin in ("christmas", "newyear"):
            self.assertIn('html[data-kaka-skin="%s"] .kaka-av::before' % skin, css)
            self.assertIn('html[data-kaka-skin="%s"] .pck::before' % skin, css)
            self.assertIn('html[data-kaka-skin="%s"] .pcf::before' % skin, css)
            self.assertIn('html[data-kaka-skin="%s"] .pca::before' % skin, css)
            self.assertIn('html[data-kaka-skin="%s"] .sa-av::before' % skin, css)
            self.assertIn('html[data-kaka-skin="%s"] .kaka-workbench .kaka-mini-hat' % skin, css)
        # 三点水：皮肤面板必须真的画出来
        self.assertIn(".kaka-skin-opt[aria-pressed=\"true\"]", css)

    def test_skin_choice_is_persisted_by_script(self):
        with open(os.path.join(ROOT, "static", "js", "app.js"), encoding="utf-8") as f:
            js = f.read()
        self.assertIn("rekit-kaka-skin", js)
        self.assertIn("data-kaka-skin-opt", js)
        self.assertIn("localStorage.setItem(SKIN_KEY, name)", js)
        self.assertIn("kaka:open-skins", js)
        with open(os.path.join(ROOT, "static", "js", "pod.js"), encoding="utf-8") as f:
            pod_js = f.read()
        self.assertIn("kaka:open-skins", pod_js)


if __name__ == "__main__":
    unittest.main()
