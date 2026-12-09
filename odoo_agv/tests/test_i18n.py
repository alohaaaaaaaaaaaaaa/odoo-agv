import re
from pathlib import Path

from odoo.tests import TransactionCase, tagged
from odoo.tools.translate import translation_file_reader

from ..services.engine import TaskEngine

ZH_PO = Path(__file__).resolve().parent.parent / "i18n" / "zh_CN.po"
PLACEHOLDER = re.compile(r"%\([a-z_]+\)s|%s")


@tagged("post_install", "-at_install")
class TestI18n(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["res.lang"]._activate_lang("zh_CN")
        cls.env["ir.module.module"].search([("name", "=", "odoo_agv")])._update_translations(["zh_CN"], overwrite=True)

    def test_every_term_has_a_chinese_translation(self):
        with ZH_PO.open("rb") as fileobj:
            rows = list(translation_file_reader(fileobj, fileformat="po"))
        empty = [row["src"] for row in rows if row["src"] and not row["value"]]
        self.assertFalse(empty)
        mismatched = [
            row["src"] for row in rows
            if row["value"] and sorted(PLACEHOLDER.findall(row["src"])) != sorted(PLACEHOLDER.findall(row["value"]))
        ]
        self.assertFalse(mismatched)

    def test_reason_follows_the_reader_language(self):
        task = self.env["agv.task"].create({"odoo_ref": "TEST/LANG"})
        TaskEngine(self.env)._raise(task, "mapping_missing", "WH/Stock")
        zh = task.with_context(lang="zh_CN")
        en = task.with_context(lang="en_US")
        self.assertEqual(zh.open_exception_reason, "库位还没对照")
        self.assertIn("还没有对应的车队站点", zh.open_exception_detail)
        self.assertEqual(en.open_exception_reason, "Location not mapped yet")
        self.assertIn("has no fleet station yet", en.open_exception_detail)
        self.assertEqual(zh.state_label, "需要处理")
        self.assertEqual(en.state_label, "Needs attention")

    def test_menus_and_views_are_translated(self):
        menu = self.env.ref("odoo_agv.menu_agv_root")
        self.assertEqual(menu.with_context(lang="zh_CN").name, "搬运")
        self.assertEqual(menu.with_context(lang="en_US").name, "Transport")
        arch = self.env["agv.task"].with_context(lang="zh_CN").get_views([(False, "form")])["views"]["form"]["arch"]
        self.assertIn("打开库存单据", arch)
