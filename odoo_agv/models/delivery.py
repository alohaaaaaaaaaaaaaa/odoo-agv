from odoo import fields, models
from odoo.exceptions import UserError


def _contents(line):
    """Physical identity of a delivery, independent of the reservation row ID."""
    return {
        "company_id": line.company_id.id,
        "picking_id": line.picking_id.id,
        "move_id": line.move_id.id,
        "product_id": line.product_id.id,
        "quantity": line.quantity,
        "uom_id": line.uom_id.id,
        "quantity_product_uom": line.quantity_product_uom,
        "product_uom_id": line.product_id.uom_id.id,
        "location_id": line.location_id.id,
        "location_dest_id": line.location_dest_id.id,
        "lot_id": line.lot_id.id,
        "lot_name": line.lot_name or line.lot_id.name or False,
        "owner_id": line.owner_id.id,
        "package_id": line.package_id.id,
        "result_package_id": line.result_package_id.id,
        "is_entire_pack": line.is_entire_pack,
    }


class AgvTask(models.Model):
    _inherit = "agv.task"

    delivery_snapshot = fields.Json("Dispatched stock line", readonly=True, copy=False)

    def _capture_delivery(self):
        """Capture once per new order, never when following an earlier request."""
        self.ensure_one()
        line = self.move_line_id
        if not line or not line.move_id or line.picking_id != self.picking_id or line.quantity <= 0:
            raise UserError(self.env._("The stock line for this task no longer exists."))
        self.delivery_snapshot = {"move_line_id": line.id, "contents": _contents(line)}

    def _matches_line(self, line):
        self.ensure_one()
        snapshot = self.delivery_snapshot
        return bool(
            snapshot and line and line.picking_id == self.picking_id
            and snapshot.get("contents") == _contents(line)
        )

    def _delivery_matches(self):
        self.ensure_one()
        line = self.move_line_id
        if not self._matches_line(line):
            return False
        original_id = self.delivery_snapshot["move_line_id"]
        if line.id == original_id:
            return True
        # Re-reserving stock can replace a move line. Only an unambiguous,
        # identical reservation for the same stock move can stand in for it.
        return (
            not self.env["stock.move.line"].browse(original_id).exists()
            and len(self.picking_id.move_line_ids.filtered(self._matches_line)) == 1
        )

    def _check_delivery(self):
        self.ensure_one()
        if not self._delivery_matches():
            raise UserError(self.env._(
                "Check the delivered goods for %s. The stock line changed or has no dispatch record.",
                self.odoo_ref or self.task_id,
            ))
