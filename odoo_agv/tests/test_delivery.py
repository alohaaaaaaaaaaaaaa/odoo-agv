from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.tests import TransactionCase, new_test_user, tagged


@tagged("post_install", "-at_install")
class TestDelivery(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        warehouse = cls.env["stock.warehouse"].search([("company_id", "=", cls.env.company.id)], limit=1)
        cls.src = warehouse.lot_stock_id
        cls.dst, cls.other = cls.env["stock.location"].create([
            {"name": name, "location_id": cls.src.id, "usage": "internal"}
            for name in ("Delivery", "Other dock")
        ])
        products = cls.env["product.product"].create([
            {"name": name, "type": "consu", "is_storable": True} for name in ("Pump", "Motor")
        ])
        for product in products:
            cls.env["stock.quant"]._update_available_quantity(product, cls.src, 10)
        cls.picking = cls.env["stock.picking"].create({
            "picking_type_id": warehouse.int_type_id.id,
            "location_id": cls.src.id,
            "location_dest_id": cls.dst.id,
            "move_ids": [
                Command.create({
                    "product_id": product.id,
                    "product_uom_qty": 3,
                    "uom_id": product.uom_id.id,
                    "location_id": cls.src.id,
                    "location_dest_id": cls.dst.id,
                }) for product in products
            ],
        })
        cls.picking.action_confirm()
        cls.picking.action_assign()

    def _deliver(self):
        first, last = [
            self.env["agv.task"].sudo()._create_from_picking(self.picking, line)
            for line in self.picking.move_line_ids
        ]
        for task in (first, last):
            task._capture_delivery()
            task._transition("dispatched")
            task._transition("confirmed")
        last._transition("posting")
        return first, last

    def _lines(self):
        return [{"move_line_id": line.id, "quantity": line.quantity} for line in self.picking.move_line_ids]

    def test_verified_picking_posts_once(self):
        _, last = self._deliver()
        lines = self._lines()
        self.assertEqual(self.picking._post_agv_move(last.task_id, lines)["status"], "posted")
        self.assertEqual(self.picking._post_agv_move(last.task_id, lines)["status"], "duplicate")
        self.assertEqual(self.picking.state, "done")

    def test_stock_user_cannot_supply_or_clear_a_posting_reference(self):
        user = new_test_user(self.env, login="agv_posting_guard", groups="stock.group_stock_user")
        picking = self.picking.with_user(user)
        with self.assertRaises(AccessError):
            picking.write({"agv_task_id": "forged"})
        with self.assertRaises(AccessError):
            picking.with_context(default_agv_task_id="forged").create({})
        _, last = self._deliver()
        self.picking._post_agv_move(last.task_id, self._lines())
        with self.assertRaises(AccessError):
            picking.write({"agv_task_id": False})
        self.assertEqual(self.picking.agv_task_id, last.task_id)

    def test_last_callback_checks_previous_delivery_destination(self):
        first, last = self._deliver()
        first.move_line_id.location_dest_id = self.other
        self.assertTrue(last._delivery_matches())
        with self.assertRaises(UserError):
            self.picking._post_agv_move(last.task_id, self._lines())
        self.assertNotEqual(self.picking.state, "done")
        self.assertFalse(self.picking.agv_task_id)

    def test_edited_quantity_rejected_even_if_posting_uses_updated_quantity(self):
        first, last = self._deliver()
        first.move_line_id.quantity = 2
        self.assertFalse(first._delivery_matches())
        with self.assertRaises(UserError):
            self.picking._post_agv_move(last.task_id, self._lines())
        self.assertEqual(first.move_line_id.quantity, 2)
        self.assertFalse(any(self.picking.move_line_ids.mapped("picked")))

    def test_tracking_and_destination_package_must_match(self):
        first, last = self._deliver()
        first.move_line_id.lot_name = "Unexpected serial"
        self.assertFalse(first._delivery_matches())
        last.move_line_id.result_package_id = self.env["stock.package"].create({"name": "Replacement"})
        self.assertFalse(last._delivery_matches())

    def test_missing_dispatch_snapshot_requires_manual_verification(self):
        first, last = self._deliver()
        first.delivery_snapshot = False
        with self.assertRaises(UserError):
            self.picking._post_agv_move(last.task_id, self._lines())
        self.assertFalse(self.picking.agv_task_id)

    def test_reject_incomplete_or_inflated_receipt(self):
        _, last = self._deliver()
        lines = self._lines()
        with self.assertRaises(UserError):
            self.picking._post_agv_move(last.task_id, lines[:1])
        lines[0]["quantity"] += 1
        with self.assertRaises(UserError):
            self.picking._post_agv_move(last.task_id, lines)
        self.assertFalse(any(self.picking.move_line_ids.mapped("picked")))

    def test_prevalidation_wizard_rolls_back_picked_flags(self):
        _, last = self._deliver()
        with patch.object(type(self.picking), "button_validate", return_value={"type": "ir.actions.act_window"}):
            result = self.picking._post_agv_move(last.task_id, self._lines())
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(self.picking.state, "assigned")
        self.assertFalse(any(self.picking.move_line_ids.mapped("picked")))
        self.assertFalse(self.picking.agv_task_id)
