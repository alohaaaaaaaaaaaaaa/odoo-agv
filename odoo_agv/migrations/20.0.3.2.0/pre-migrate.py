def migrate(cr, version):
    cr.execute(
        "SELECT res_id FROM ir_model_data WHERE module = 'odoo_agv' AND name = 'action_agv_settings' "
        "AND model = 'ir.actions.act_window'"
    )
    row = cr.fetchone()
    if not row:
        return
    cr.execute("UPDATE ir_ui_menu SET action = NULL WHERE action = %s", (f"ir.actions.act_window,{row[0]}",))
    cr.execute("DELETE FROM ir_act_window WHERE id = %s", (row[0],))
    cr.execute(
        "DELETE FROM ir_model_data WHERE module = 'odoo_agv' AND name = 'action_agv_settings'"
    )
