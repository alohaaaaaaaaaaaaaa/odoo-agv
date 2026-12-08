from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestPostAgvMove(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.warehouse = cls.env["stock.warehouse"].search(
            [("company_id", "=", cls.env.company.id)], limit=1
        )
        cls.stock_loc = cls.warehouse.lot_stock_id
        cls.dest_loc = cls.env["stock.location"].create(
            {
                "name": "AGV Dest",
                "location_id": cls.stock_loc.id,
                "usage": "internal",
            }
        )
        cls.product = cls.env["product.product"].create(
            {
                "name": "Servo Motor",
                "type": "consu",
                "is_storable": True,
            }
        )
        cls.env["stock.quant"]._update_available_quantity(
            cls.product, cls.stock_loc, 100
        )

    def _make_picking(self, qty=5):
        return self.env["stock.picking"].create(
            {
                "picking_type_id": self.warehouse.int_type_id.id,
                "location_id": self.stock_loc.id,
                "location_dest_id": self.dest_loc.id,
                "origin": "AGV TEST",
                "move_ids": [
                    (
                        0,
                        0,
                        {
                            # stock.move.name does not exist in Odoo 20.
                            # The UoM field is uom_id, not product_uom.
                            "product_id": self.product.id,
                            "product_uom_qty": qty,
                            "uom_id": self.product.uom_id.id,
                            "location_id": self.stock_loc.id,
                            "location_dest_id": self.dest_loc.id,
                        },
                    )
                ],
            }
        )

    def _ready_picking(self, qty=5):
        picking = self._make_picking(qty=qty)
        picking.action_confirm()
        picking.action_assign()
        self.assertTrue(picking.move_line_ids, "reservation should create move lines")
        return picking

    def _dest_qty(self):
        return self.env["stock.quant"]._get_available_quantity(
            self.product, self.dest_loc
        )


    def test_post_success(self):
        picking = self._ready_picking()
        move_line = picking.move_line_ids[0]

        result = picking.post_agv_move(
            "task-success", [{"move_line_id": move_line.id, "quantity": 5}]
        )

        self.assertEqual(result["status"], "posted")
        self.assertEqual(result["picking_id"], picking.id)
        self.assertIsNone(result["backorder_id"])
        self.assertEqual(picking.state, "done")
        self.assertEqual(picking.agv_task_id, "task-success")
        self.assertEqual(self._dest_qty(), 5)

    def test_post_twice_is_duplicate(self):
        picking = self._ready_picking()
        move_line = picking.move_line_ids[0]
        lines = [{"move_line_id": move_line.id, "quantity": 5}]

        first = picking.post_agv_move("task-dup", lines)
        second = picking.post_agv_move("task-dup", lines)

        self.assertEqual(first["status"], "posted")
        self.assertEqual(second["status"], "duplicate")
        self.assertEqual(self._dest_qty(), 5, "must not post twice")

    def test_partial_creates_backorder(self):
        picking = self._ready_picking(qty=10)
        move_line = picking.move_line_ids[0]

        result = picking.post_agv_move(
            "task-partial", [{"move_line_id": move_line.id, "quantity": 4}]
        )

        self.assertEqual(result["status"], "posted")
        self.assertEqual(picking.state, "done")
        self.assertEqual(self._dest_qty(), 4)

        backorder = picking.backorder_ids
        self.assertEqual(len(backorder), 1, "remainder must become a backorder")
        self.assertEqual(sum(backorder.move_ids.mapped("product_uom_qty")), 6)
        self.assertFalse(backorder.agv_task_id, "task id must not be copied")

    def test_zero_quantity_rejected(self):
        picking = self._ready_picking()
        move_line = picking.move_line_ids[0]

        result = picking.post_agv_move(
            "task-zero", [{"move_line_id": move_line.id, "quantity": 0}]
        )

        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["reason"], "ZERO_QUANTITY")
        self.assertEqual(picking.state, "assigned")
        self.assertFalse(picking.agv_task_id)

    def test_unknown_move_line_rejected(self):
        picking = self._ready_picking()

        result = picking.post_agv_move(
            "task-bad-line", [{"move_line_id": 999999999, "quantity": 1}]
        )

        self.assertEqual(result["status"], "rejected")
        self.assertTrue(result["reason"].startswith("MOVE_LINE_NOT_FOUND"))

    def test_optimistic_lock_conflict(self):
        picking = self._ready_picking()
        move_line = picking.move_line_ids[0]

        result = picking.post_agv_move(
            "task-conflict",
            [{"move_line_id": move_line.id, "quantity": 5}],
            expected_write_date="1999-01-01 00:00:00",
        )

        self.assertEqual(result["status"], "conflict")
        self.assertIn("current_write_date", result)
        self.assertEqual(picking.state, "assigned")

    def test_unique_constraint_on_task_id(self):
        first = self._ready_picking(qty=1)
        second = self._ready_picking(qty=1)

        first.agv_task_id = "task-shared"
        self.env.flush_all()

        with self.assertRaises(Exception):
            second.agv_task_id = "task-shared"
            self.env.flush_all()
