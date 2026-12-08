"""agv_bridge is merged into odoo_agv.

Before odoo_agv's new code loads, take over every record agv_bridge owned:
the stock.picking fields (agv_task_id, agv_pallet_id), the unique constraint
that guarantees one posting per task, and the picking view. Then mark
agv_bridge as uninstalled *without* running its uninstall, so none of those
columns or constraints are dropped.

Safe to run on databases that never had agv_bridge.
"""
import logging

_logger = logging.getLogger(__name__)

OLD = "agv_bridge"
NEW = "odoo_agv"


def migrate(cr, version):
    cr.execute("SELECT id, state FROM ir_module_module WHERE name = %s", (OLD,))
    row = cr.fetchone()
    if not row:
        return
    old_id, state = row
    cr.execute("SELECT id FROM ir_module_module WHERE name = %s", (NEW,))
    new_id = cr.fetchone()[0]

    # the picking view keeps its xml id under the new module; the merged view
    # file in odoo_agv will update it in place
    cr.execute(
        "DELETE FROM ir_model_data WHERE module = %s AND name = 'view_picking_form_agv'",
        (OLD,),
    )
    cr.execute(
        "SELECT res_id FROM ir_model_data WHERE module = %s AND name = 'view_picking_form_agv'",
        (NEW,),
    )
    keep_view = cr.fetchone()
    cr.execute(
        "SELECT id FROM ir_ui_view WHERE name = 'stock.picking.form.agv' AND model = 'stock.picking' ORDER BY id"
    )
    views = [r[0] for r in cr.fetchall()]
    stale = [v for v in views if not keep_view or v != keep_view[0]]
    if stale:
        cr.execute("DELETE FROM ir_ui_view WHERE id = ANY(%s)", (stale,))

    # every other xml id: move it, unless odoo_agv already has the same name
    cr.execute(
        """
        UPDATE ir_model_data old SET module = %s
         WHERE old.module = %s
           AND NOT EXISTS (
               SELECT 1 FROM ir_model_data n WHERE n.module = %s AND n.name = old.name
           )
        """,
        (NEW, OLD, NEW),
    )
    cr.execute("DELETE FROM ir_model_data WHERE module = %s", (OLD,))

    # the constraint and field ownership registries
    cr.execute("UPDATE ir_model_constraint SET module = %s WHERE module = %s", (new_id, old_id))
    cr.execute(
        "DELETE FROM ir_model_relation WHERE module = %s", (old_id,)
    )

    # drop the dependency, then retire the old module without uninstalling it
    cr.execute(
        "DELETE FROM ir_module_module_dependency WHERE module_id = %s AND name = %s",
        (new_id, OLD),
    )
    cr.execute(
        "UPDATE ir_module_module SET state = 'uninstalled', latest_version = NULL WHERE id = %s",
        (old_id,),
    )
    _logger.info("odoo_agv: merged %s (was %s) into %s", OLD, state, NEW)
