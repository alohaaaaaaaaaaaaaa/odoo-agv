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

    cr.execute("UPDATE ir_model_constraint SET module = %s WHERE module = %s", (new_id, old_id))
    cr.execute(
        "DELETE FROM ir_model_relation WHERE module = %s", (old_id,)
    )

    cr.execute(
        "DELETE FROM ir_module_module_dependency WHERE module_id = %s AND name = %s",
        (new_id, OLD),
    )
    cr.execute(
        "UPDATE ir_module_module SET state = 'uninstalled', latest_version = NULL WHERE id = %s",
        (old_id,),
    )
    _logger.info("odoo_agv: merged %s (was %s) into %s", OLD, state, NEW)
