"""Link existing location mappings and tasks to real stock.location records."""
from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    Location = env["stock.location"]
    by_path = {loc.complete_name: loc for loc in Location.search([])}
    for row in env["agv.location.map"].search([("location_id", "=", False)]):
        loc = by_path.get(row.odoo_location)
        if loc:
            row.with_context(agv_no_heal=True).write({"location_id": loc.id})
    for task in env["agv.task"].search(["|", ("source_location_id", "=", False), ("target_location_id", "=", False)]):
        vals = {}
        if not task.source_location_id and by_path.get(task.source_location):
            vals["source_location_id"] = by_path[task.source_location].id
        if not task.target_location_id and by_path.get(task.target_location):
            vals["target_location_id"] = by_path[task.target_location].id
        if vals:
            task.write(vals)
