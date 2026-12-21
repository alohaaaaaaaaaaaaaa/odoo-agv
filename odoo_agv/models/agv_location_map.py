from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools.translate import LazyTranslate

from ..services.connection import Connection
from ..services.rcs_client import RcsClient, RcsError

_lt = LazyTranslate(__name__)

OPERATION_LABELS = {
    "NOP": _lt("Arrive only"),
    "Load cargo": _lt("Load"),
    "Unload cargo": _lt("Unload"),
    "CHARGE": _lt("Charge"),
    "Cut": _lt("Cut"),
    "Drill": _lt("Drill"),
}


def operation_label(op):
    label = OPERATION_LABELS.get(op or "NOP")
    return str(label) if label is not None else op


class AgvLocationMap(models.Model):
    _name = "agv.location.map"
    _description = "Location mapping: warehouse location to fleet station"
    _rec_name = "odoo_location"
    _order = "odoo_location"
    _check_company_auto = True

    company_id = fields.Many2one("res.company", default=lambda self: self.env.company, required=True, index=True)
    location_id = fields.Many2one(
        "stock.location", "Warehouse location", index=True, ondelete="restrict", check_company=True,
        domain="[('company_id', 'in', [False, company_id]), ('usage', 'in', ('internal', 'transit', 'supplier', 'customer'))]",
    )
    odoo_location = fields.Char("Warehouse location (path)", required=True, index=True)
    rcs_location = fields.Char("Fleet station", required=True)
    load_operation = fields.Char("When loading", default="NOP")
    unload_operation = fields.Char("When unloading", default="NOP")
    load_label = fields.Char(compute="_compute_labels")
    unload_label = fields.Char(compute="_compute_labels")
    task_count = fields.Integer("Transport tasks", compute="_compute_task_count")

    _odoo_location_uniq = models.Constraint(
        "unique(company_id, odoo_location)", "This location is already mapped. Each location maps to one station."
    )
    _location_id_uniq = models.Constraint(
        "unique(company_id, location_id)", "This location is already mapped. Each location maps to one station."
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
    @api.depends_context("lang")
    def _compute_labels(self):
        for record in self:
            record.load_label = operation_label(record.load_operation)
            record.unload_label = operation_label(record.unload_operation)

    def _compute_task_count(self):
        Task = self.env["agv.task"]
        for record in self:
            record.task_count = Task.search_count(record._task_domain())

    def _task_domain(self):
        locations = self.mapped("location_id").ids
        paths = self.filtered(lambda m: not m.location_id).mapped("odoo_location")
        return [
            ("company_id", "=", self.company_id.id),
            "|", "|", "|",
            ("source_location_id", "in", locations),
            ("target_location_id", "in", locations),
            ("source_location", "in", paths),
            ("target_location", "in", paths),
        ]

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create([self._fill_path(dict(v)) for v in vals_list])
        records._heal_blocked_tasks()
        return records

    def write(self, vals):
        result = super().write(self._fill_path(dict(vals)))
        if {
            "company_id", "location_id", "odoo_location", "rcs_location", "load_operation", "unload_operation"
        } & set(vals):
            self._heal_blocked_tasks()
        return result

    def _heal_blocked_tasks(self):
        if self.env.context.get("agv_no_heal"):
            return 0
        healed = 0
        for company, records in self.grouped("company_id").items():
            Task = self.env["agv.task"].with_company(company)
            if not Connection(Task.env).get_bool("odoo_agv.auto_dispatch", True):
                continue
            healed += Task.sudo()._retry_where([
                ("open_exception_code_stored", "in", ("mapping_missing", "operation_invalid")),
                *records._task_domain(),
            ])
        if healed:
            self.env.user._bus_send(
                "simple_notification",
                {
                    "type": "success",
                    "title": self.env._("Dispatched again"),
                    "message": self.env._("1 transport task waiting on this location was dispatched again") if healed == 1
                    else self.env._("%s transport tasks waiting on this location were dispatched again", healed),
                },
            )
        return healed

    @api.model
    def find_for(self, location, path):
        domain = [("company_id", "=", self.env.company.id)]
        if location:
            if location.company_id and location.company_id != self.env.company:
                return self.browse()
            found = self.search(domain + [("location_id", "=", location.id)], limit=1)
            if found:
                return found
            path = location.complete_name
        if not path:
            return self.browse()
        return self.search(domain + [("location_id", "=", False), ("odoo_location", "=", path)], limit=1)

    @api.model
    def page_data(self):
        self.check_access("read")
        rows = []
        for m in self.search([("company_id", "=", self.env.company.id)]):
            path = m.location_id.complete_name or m.odoo_location or ""
            name, _, parent = path.rpartition("/")[::-1] if "/" in path else (path, "", "")
            unusual = []
            if (m.load_operation or "NOP") != "Load cargo":
                unusual.append(self.env._("loading: %s", m.load_label))
            if (m.unload_operation or "NOP") != "Unload cargo":
                unusual.append(self.env._("unloading: %s", m.unload_label))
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
            [("company_id", "=", self.env.company.id), ("state", "=", "exception"),
             ("open_exception_code_stored", "=", "mapping_missing")]
        )
        for task in stuck:
            for location, path in (
                (task.source_location_id, task.source_location),
                (task.target_location_id, task.target_location),
            ):
                path = location.complete_name or path
                if path and not self.find_for(location, path):
                    entry = waiting.setdefault((location.id, path), {"location": path, "location_id": location.id, "tasks": 0})
                    entry["tasks"] += 1
        return {
            "rows": rows,
            "waiting": sorted(waiting.values(), key=lambda w: -w["tasks"]),
            "auto_dispatch": Connection(self.env).get_bool("odoo_agv.auto_dispatch", True),
        }

    @api.model
    def rcs_locations(self):
        self.check_access("read")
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
        self.ensure_one()
        self.check_access("read")
        data = self.with_company(self.company_id).rcs_locations()
        _ = self.env._
        if not data["ok"]:
            raise UserError(_("Can't read the fleet map: %s", data["error"]))
        station = next((r for r in data["locations"] if r["name"] == self.rcs_location), None)
        if not station:
            raise UserError(_("The fleet map has no station “%s”.", self.rcs_location))
        allowed = {op["value"] for op in station["operations"]}
        bad = [
            _("%(when)s “%(operation)s”", when=label, operation=operation_label(op))
            for label, op in ((_("loading"), self.load_operation), (_("unloading"), self.unload_operation))
            if (op or "NOP") not in allowed
        ]
        if bad:
            names = ", ".join(op["label"] for op in station["operations"])
            raise UserError(_(
                "%(station)s doesn't support %(bad)s. This station can: %(names)s",
                station=self.rcs_location, bad=", ".join(bad), names=names,
            ))
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Mapping is correct"),
                "message": _("%(location)s → %(station)s; both actions are supported", location=self.odoo_location, station=self.rcs_location),
                "type": "success",
            },
        }
