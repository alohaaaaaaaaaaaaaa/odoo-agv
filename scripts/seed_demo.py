import os

from odoo import fields

if os.environ.get("AGV_MODE") != "demo" or env.cr.dbname != "agv_demo":
    raise SystemExit("Refusing to seed a non-demo database")
params = env["ir.config_parameter"].sudo()
if params.get_str("odoo_agv.installation"):
    raise SystemExit("Only a fresh demo database can be seeded")
if env["stock.picking"].search_count([("origin", "=", "AGV-DEMO")]):
    raise SystemExit("AGV demo seed already exists in this database")

lang = os.environ.get("DEMO_LANG", "en_US")
if lang != "en_US":
    env["res.lang"]._activate_lang(lang)
    env["ir.module.module"].search([("name", "=", "odoo_agv")])._update_translations([lang], overwrite=True)
env.ref("base.user_admin").partner_id.lang = lang
env.ref("base.user_admin").tour_enabled = False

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

# Never guess that the RCS on the host controls a simulator.
simulator = os.environ.get("DEMO_RCS_URL", "").strip()
if simulator:
    params.set_str("odoo_agv.rcs_url", simulator)
    params.set_str("odoo_agv.rcs_user", os.environ.get("DEMO_RCS_USER", "admin"))
    params.set_str("odoo_agv.rcs_password", os.environ.get("DEMO_RCS_PASSWORD", "admin123"))
params.set_str("odoo_agv.site_code", os.environ.get("DEMO_RCS_SITE", "site-001"))
params.set_str("odoo_agv.odoo_url", os.environ.get("DEMO_ODOO_URL", "http://host.docker.internal:8069"))
params.set_bool("odoo_agv.auto_dispatch", bool(simulator))
params.set_bool("odoo_agv.posting_enabled", True)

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

ready = make_picking(
    picking_type_internal, stock, destination, products["DEMO-001"], 2,
    "AGV-DEMO", True,
)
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
exception_picking = make_picking(
    picking_type_internal, stock, unmapped, products["DEMO-002"], 1,
    "AGV-DEMO", True,
)
line = exception_picking.move_line_ids[:1]
if line:
    from odoo.addons.odoo_agv.services.engine import TaskEngine
    task = env["agv.task"]._create_from_picking(exception_picking, line)
    TaskEngine(env)._raise(task, "mapping_missing", unmapped.complete_name)

history_picking = make_picking(
    picking_type_internal, stock, destination, products["DEMO-003"], 1,
    "AGV-DEMO-HISTORY", True,
)
history_line = history_picking.move_line_ids[:1]
if history_line:
    history_task = env["agv.task"]._create_from_picking(history_picking, history_line)
    history_task._capture_delivery()
    history_line.picked = True
    history_picking.with_context(skip_backorder=True).button_validate()
    if history_picking.state != "done":
        raise SystemExit("Could not validate the historical demo transfer")
    history_picking.agv_task_id = history_task.task_id
    history_task.write({
        "seq": 2,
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

cancel_picking = make_picking(
    picking_type_internal, stock, destination, products["DEMO-001"], 1,
    "AGV-DEMO-CANCELLED", True,
)
cancel_line = cancel_picking.move_line_ids[:1]
if cancel_line:
    cancel_task = env["agv.task"]._create_from_picking(cancel_picking, cancel_line)
    cancel_task.action_cancel()
    cancel_picking.action_cancel()

env.cr.commit()
print("DEMO_SEED_OK")
print("ready:", ready.name, ready.state)
print("drafts:", draft_in.name, draft_out.name, draft_transfer.name)
print("exception:", exception_picking.name)
print("history:", history_picking.name)
print("cancelled:", cancel_picking.name)
