from odoo import api, fields, models
from odoo.exceptions import UserError

from ..services.rcs_client import RcsClient, RcsError

# openTCS operation names → what a warehouse person calls them
OPERATION_LABELS = {
    "NOP": "只到达",
    "Load cargo": "装货",
    "Unload cargo": "卸货",
    "CHARGE": "充电",
    "Cut": "切割",
    "Drill": "钻孔",
}


def operation_label(op):
    return OPERATION_LABELS.get(op or "NOP", op or "只到达")


class AgvLocationMap(models.Model):
    _name = "agv.location.map"
    _description = "库位对照：仓库里的库位 → 车队地图上的站点"
    _rec_name = "odoo_location"
    _order = "odoo_location"

    location_id = fields.Many2one(
        "stock.location", "仓库库位", index=True, ondelete="restrict",
        domain="[('usage', 'in', ('internal', 'transit', 'supplier', 'customer'))]",
    )
    # kept for older rows and as the lookup key; follows location_id when set
    odoo_location = fields.Char("仓库库位（路径）", required=True, index=True)
    rcs_location = fields.Char("车队站点", required=True)
    load_operation = fields.Char("装货时", default="NOP")
    unload_operation = fields.Char("卸货时", default="NOP")
    load_label = fields.Char(compute="_compute_labels")
    unload_label = fields.Char(compute="_compute_labels")
    task_count = fields.Integer("用过的搬运单", compute="_compute_task_count")

    _odoo_location_uniq = models.Constraint(
        "unique(odoo_location)", "这个库位已经有对照了，一个库位只能对应一个站点。"
    )

    @api.onchange("location_id")
    def _onchange_location_id(self):
        if self.location_id:
            self.odoo_location = self.location_id.complete_name

    def _fill_path(self, vals):
        if vals.get("location_id"):
            vals["odoo_location"] = self.env["stock.location"].browse(vals["location_id"]).complete_name
        return vals

    @api.depends("load_operation", "unload_operation")
    def _compute_labels(self):
        for record in self:
            record.load_label = operation_label(record.load_operation)
            record.unload_label = operation_label(record.unload_operation)

    def _compute_task_count(self):
        Task = self.env["agv.task"]
        for record in self:
            record.task_count = Task.search_count(
                ["|", ("source_location", "=", record.odoo_location),
                 ("target_location", "=", record.odoo_location)]
            )

    # ---- self-healing: fixing a mapping re-dispatches what it was blocking --

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create([self._fill_path(dict(v)) for v in vals_list])
        records._heal_blocked_tasks()
        return records

    def write(self, vals):
        result = super().write(self._fill_path(dict(vals)))
        if not self.env.context.get("agv_no_heal") and {
            "location_id", "odoo_location", "rcs_location", "load_operation", "unload_operation"
        } & set(vals):
            self._heal_blocked_tasks()
        return result

    def _heal_blocked_tasks(self):
        paths = [p for p in self.mapped("odoo_location") if p]
        if not paths:
            return 0
        Task = self.env["agv.task"]
        healed = Task.retry_where(
            [
                ("open_exception_code_stored", "in", ("mapping_missing", "operation_invalid")),
                "|",
                ("source_location", "in", paths),
                ("target_location", "in", paths),
            ]
        )
        if healed:
            self.env.user._bus_send(
                "simple_notification",
                {"type": "success", "title": "已重新派车", "message": f"{healed} 张因这个库位卡住的搬运单已经重新派车"},
            )
        return healed

    @api.model
    def find_for(self, location, path):
        """Prefer the real location record; fall back to the stored path."""
        if location:
            found = self.search([("location_id", "=", location.id)], limit=1)
            if found:
                return found
        return self.search([("odoo_location", "=", path)], limit=1) if path else self.browse()

    @api.model
    def page_data(self):
        """The 库位对照 page: every row, plus locations stuck tasks are waiting on."""
        rows = []
        for m in self.search([]):
            path = m.location_id.complete_name or m.odoo_location or ""
            name, _, parent = path.rpartition("/")[::-1] if "/" in path else (path, "", "")
            # the usual pair needs no words; only say it when it is different
            unusual = []
            if (m.load_operation or "NOP") != "Load cargo":
                unusual.append(f"装货时{m.load_label}")
            if (m.unload_operation or "NOP") != "Unload cargo":
                unusual.append(f"卸货时{m.unload_label}")
            rows.append(
                {
                    "id": m.id,
                    "name": name,
                    "parent": parent,
                    "station": m.rcs_location,
                    "note": " · ".join(unusual),
                }
            )
        waiting = {}
        stuck = self.env["agv.task"].search(
            [("state", "=", "exception"), ("open_exception_code_stored", "=", "mapping_missing")]
        )
        for task in stuck:
            for location, path in (
                (task.source_location_id, task.source_location),
                (task.target_location_id, task.target_location),
            ):
                if path and not self.find_for(location, path):
                    entry = waiting.setdefault(path, {"location": path, "location_id": location.id, "tasks": 0})
                    entry["tasks"] += 1
        return {"rows": rows, "waiting": sorted(waiting.values(), key=lambda w: -w["tasks"])}

    # ---- RCS lookups used by the form widgets ------------------------------

    @api.model
    def rcs_locations(self):
        """Station names and the operations each allows, from the live map."""
        try:
            model = RcsClient(self.env).plant_model()
        except RcsError as exc:
            return {"ok": False, "error": str(exc), "locations": []}
        types = {t.get("name"): t.get("allowedOperations") or [] for t in model.get("locationTypes") or []}
        rows = []
        for loc in model.get("locations") or []:
            ops = types.get(loc.get("typeName"), [])
            rows.append(
                {
                    "name": loc.get("name"),
                    "type": loc.get("typeName"),
                    "operations": [{"value": op, "label": operation_label(op)} for op in ops or ["NOP"]],
                }
            )
        rows.sort(key=lambda r: r["name"] or "")
        return {"ok": True, "locations": rows}

    def action_delete(self):
        self.unlink()
        return {"type": "ir.actions.act_window_close"}

    def action_check(self):
        """Compare this row with the live map and say plainly what is wrong."""
        self.ensure_one()
        data = self.rcs_locations()
        if not data["ok"]:
            raise UserError(f"读不到车队地图：{data['error']}")
        station = next((r for r in data["locations"] if r["name"] == self.rcs_location), None)
        if not station:
            raise UserError(f"车队地图上没有「{self.rcs_location}」这个站点。")
        allowed = {op["value"] for op in station["operations"]}
        bad = [
            f"{label}「{operation_label(op)}」"
            for label, op in (("装货时", self.load_operation), ("卸货时", self.unload_operation))
            if (op or "NOP") not in allowed
        ]
        if bad:
            names = "、".join(op["label"] for op in station["operations"])
            raise UserError(f"{self.rcs_location} 不支持 {'、'.join(bad)}。这个站点可以：{names}")
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "对照正确",
                "message": f"{self.odoo_location} → {self.rcs_location}，装卸动作都可用",
                "type": "success",
            },
        }
