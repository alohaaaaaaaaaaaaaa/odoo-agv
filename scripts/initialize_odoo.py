"""Complete a new installation in the Odoo shell before publishing the HTTP port."""

import os

mode = os.environ["AGV_MODE"]
identity = os.environ["AGV_INSTALLATION_ID"]
params = env["ir.config_parameter"].sudo()
if mode not in ("site", "demo") or env.cr.dbname != f"agv_{mode}" or not identity:
    raise SystemExit("Wrong installation target")
if params.get_str("odoo_agv.installation"):
    raise SystemExit("This database was already initialized")
admin = env.ref("base.user_admin")
if mode == "site":
    password = os.environ["ODOO_INITIAL_PASSWORD"]
    if len(password) < 24:
        raise SystemExit("Missing initial password")
    admin.write({"password": password})
admin.tour_enabled = False
params.set_str("odoo_agv.installation", f"{mode}/{identity}")
env.cr.commit()
