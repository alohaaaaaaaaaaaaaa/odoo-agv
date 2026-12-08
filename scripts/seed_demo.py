"""Create the small, repeatable AGV demo dataset in a fresh Odoo database.

Run through Odoo shell:
  docker compose run --rm -T odoo odoo shell -d agv_demo --stop-after-init < scripts/seed_demo.py

The script refuses to run twice. It is deliberately separate from the normal
Odoo database used for development.
"""
import os

from odoo import fields

params = env["ir.config_parameter"].sudo()
if env["stock.picking"].search_count([("origin", "=", "AGV-DEMO")]):
    raise SystemExit("AGV demo seed already exists in this database")

company = env.company
company.write({"name": "AGV Demo"})
warehouse = env["stock.warehouse"].search([("company_id", "=", company.id)], limit=1)
warehouse.write({"name": "Demo Warehouse"})

stock = env["stock.location"].search(
    [("complete_name", "=", "WH/Stock"), ("usage", "=", "internal")], limit=1
)
vendors = env["stock.location"].search([("usage", "=", "supplier")], limit=1)
customers = env["stock.location"].search([("usage", "=", "customer")], limit=1)
if not stock or not vendors or not customers:
    raise SystemExit("Default warehouse locations are missing")

destination = env["stock.location"].create({
    "name": "AGV Destination",
    "location_id": stock.id,
    "usage": "internal",
})
# Deliberately left without a mapping: this is the demo's real exception case.
unmapped = env["stock.location"].create({
    "name": "No Mapping",
    "location_id": stock.id,
    "usage": "internal",
})

picking_type_in = env["stock.picking.type"].with_context(active_test=False).search(
    [("code", "=", "incoming"), ("warehouse_id", "=", warehouse.id)], limit=1
)
picking_type_internal = env.ref("stock.picking_type_internal")
picking_type_out = env["stock.picking.type"].with_context(active_test=False).search(
    [("code", "=", "outgoing"), ("warehouse_id", "=", warehouse.id)], limit=1
)
if not (picking_type_in and picking_type_internal and picking_type_out):
    raise SystemExit("Default operation types are missing")
picking_type_internal.active = True

products = {}
for code, name, qty in (
    ("DEMO-001", "Demo Servo Motor", 12),
    ("DEMO-002", "Demo Bearing", 20),
    ("DEMO-003", "Demo Gearbox", 6),
):
    product = env["product.product"].create({
        "name": name,
        "default_code": code,
        "type": "consu",
        "is_storable": True,
        "list_price": 100,
    })
    env["stock.quant"]._update_available_quantity(product, stock, qty)
    products[code] = product

# Locations on the RCS demo map. Each side uses its own operation; the plugin
# uses the source mapping's load operation and the target mapping's unload one.
def map_location(location, station):
    env["agv.location.map"].create({
        "location_id": location.id,
        "odoo_location": location.complete_name,
        "rcs_location": station,
        "load_operation": "Load cargo",
        "unload_operation": "Unload cargo",
    })

map_location(stock, "Storage 01")
map_location(destination, "Storage 02")
map_location(vendors, "Goods in north 01")
map_location(customers, "Goods out 02")

params.set_str("odoo_agv.rcs_url", os.environ.get("DEMO_RCS_URL", "http://host.docker.internal:8090"))
params.set_str("odoo_agv.rcs_user", os.environ.get("DEMO_RCS_USER", "admin"))
params.set_str("odoo_agv.rcs_password", os.environ.get("DEMO_RCS_PASSWORD", "admin123"))
params.set_str("odoo_agv.site_code", os.environ.get("DEMO_RCS_SITE", "site-001"))
params.set_str("odoo_agv.odoo_url", os.environ.get("DEMO_ODOO_URL", "http://host.docker.internal:8069"))
params.set_bool("odoo_agv.auto_dispatch", True)
params.set_bool("odoo_agv.posting_enabled", True)
params.set_int("odoo_agv.poll_seconds", 5)

def make_picking(ptype, src, dest, product, qty, origin, confirm):
    picking = env["stock.picking"].create({
        "picking_type_id": ptype.id,
        "location_id": src.id,
        "location_dest_id": dest.id,
        "origin": origin,
        "move_ids": [(0, 0, {
            "description_picking": product.display_name,
            "product_id": product.id,
            "product_uom_qty": qty,
            "uom_id": product.uom_id.id,
            "location_id": src.id,
            "location_dest_id": dest.id,
        })],
    })
    if confirm:
        picking.action_confirm()
        picking.action_assign()
    return picking

# The one ready order: the plugin will turn this into an AGV task and dispatch.
ready = make_picking(
    picking_type_internal, stock, destination, products["DEMO-001"], 2,
    "AGV-DEMO", True,
)
# Draft orders for the customer to try without immediately creating extra work.
draft_in = make_picking(
    picking_type_in, vendors, stock, products["DEMO-002"], 8,
    "AGV-DEMO", False,
)
draft_out = make_picking(
    picking_type_out, stock, customers, products["DEMO-003"], 2,
    "AGV-DEMO", False,
)
draft_transfer = make_picking(
    picking_type_internal, stock, destination, products["DEMO-002"], 3,
    "AGV-DEMO", False,
)
# Another real exception: a station with no mapping. The plugin records it as
# "库位还没对照" without calling RCS-Web, so the demo can show the recovery path.
exception_picking = make_picking(
    picking_type_internal, stock, unmapped, products["DEMO-002"], 1,
    "AGV-DEMO", True,
)
line = exception_picking.move_line_ids[:1]
if line:
    from odoo.addons.odoo_agv.services.engine import TaskEngine
    task = env["agv.task"].create_from_picking(exception_picking, line)
    TaskEngine(env).dispatch_one(task)

# A finished history row: post a real stock move through the plugin's posting
# path, then create the matching displayed task state.
history_picking = make_picking(
    picking_type_internal, stock, destination, products["DEMO-003"], 1,
    "AGV-DEMO-HISTORY", True,
)
history_line = history_picking.move_line_ids[:1]
if history_line:
    history_task = env["agv.task"].create_from_picking(history_picking, history_line)
    history_picking.post_agv_move(
        history_task.task_id,
        [{"move_line_id": history_line.id, "quantity": history_line.quantity}],
    )
    history_task.write({
        "state": "posted",
        "rcs_order": "demo-history-finished",
        "rcs_state": "FINISHED",
        "vehicle": "AGV-04",
    })
    env["agv.task.event"].create({
        "task_id": history_task.id,
        "seq": 2,
        "event_type": "posted",
        "from_state": "created",
        "to_state": "posted",
        "actor": "system",
    })

# A cancelled history row: the vehicle order was cancelled before dispatch.
cancel_picking = make_picking(
    picking_type_internal, stock, destination, products["DEMO-001"], 1,
    "AGV-DEMO-CANCELLED", True,
)
cancel_line = cancel_picking.move_line_ids[:1]
if cancel_line:
    cancel_task = env["agv.task"].create_from_picking(cancel_picking, cancel_line)
    cancel_task.action_cancel()
    cancel_picking.action_cancel()

env.cr.commit()
print("DEMO_SEED_OK")
print("ready:", ready.name, ready.state)
print("drafts:", draft_in.name, draft_out.name, draft_transfer.name)
print("exception:", exception_picking.name)
print("history:", history_picking.name)
print("cancelled:", cancel_picking.name)
