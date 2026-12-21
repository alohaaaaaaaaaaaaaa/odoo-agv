"""Preserve dispatch identities when upgrading to per-company tasks."""

from urllib.parse import urlsplit


def _check(cr, problem, query):
    cr.execute(query + " LIMIT 10")
    rows = cr.fetchall()
    if rows:
        raise RuntimeError(
            f"odoo_agv upgrade blocked: {problem}. Reconcile these records before retrying "
            f"(first 10 groups): {rows}"
        )


def _companies(cr):
    cr.execute(
        "SELECT res_id FROM ir_model_data WHERE module='base' AND name='main_company' AND model='res.company'"
    )
    main = cr.fetchone()
    if not main:
        raise RuntimeError("odoo_agv upgrade blocked: base.main_company is missing")
    cr.execute("ALTER TABLE agv_task ADD COLUMN IF NOT EXISTS company_id integer")
    cr.execute("ALTER TABLE agv_location_map ADD COLUMN IF NOT EXISTS company_id integer")
    cr.execute("""
        UPDATE agv_task t SET company_id = COALESCE(
            (SELECT company_id FROM stock_picking WHERE id = t.picking_id),
            (SELECT company_id FROM stock_move_line WHERE id = t.move_line_id),
            %s
        ) WHERE company_id IS NULL
    """, main)
    cr.execute("""
        UPDATE agv_location_map m SET company_id = COALESCE(
            (SELECT company_id FROM stock_location WHERE id = m.location_id), %s
        ) WHERE company_id IS NULL
    """, main)
    _check(cr, "duplicate agv_location_map (company_id, location_id)", """
        SELECT company_id, location_id, array_agg(id ORDER BY id)
        FROM agv_location_map WHERE location_id IS NOT NULL
        GROUP BY company_id, location_id HAVING count(*) > 1
    """)
    cr.execute("ALTER TABLE agv_location_map DROP CONSTRAINT IF EXISTS agv_location_map_odoo_location_uniq")


def _recover_orders(cr):
    # The old client incremented rcs_attempt even on a lost HTTP response.
    # Bind the exact name used for that attempt. Never infer transported goods
    # from today's stock lines or manufacture a successful delivery snapshot.
    cr.execute("""
        WITH pending AS (
            SELECT id, state
              FROM agv_task
             WHERE rcs_order IS NULL AND rcs_attempt > 0
               AND state NOT IN ('posted', 'cancelled', 'compensated')
               AND COALESCE(open_exception_code_stored, '') NOT IN
                   ('mapping_missing', 'operation_invalid', 'vehicle_unavailable', 'overweight')
               AND COALESCE(last_error, '') !~
                   '^(POST /api/orders → (400|401|403|422):|No RCS-Web address configured|RCS-Web login failed:|This address is not RCS-Web: the login endpoint)'
        ), recovered AS (
            UPDATE agv_task t
               SET rcs_order = CASE WHEN rcs_attempt = 1 THEN task_id ELSE task_id || '-' || rcs_attempt END,
                   rcs_state = 'RECONCILING', state = 'exception',
                   open_exception_code_stored = 'result_unknown',
                   seq = COALESCE(seq, 0) + 1, state_since = now() AT TIME ZONE 'UTC'
              FROM pending p WHERE t.id = p.id
         RETURNING t.id, t.seq, p.state AS previous_state, t.state_since
        )
        INSERT INTO agv_task_event
            (task_id, seq, event_type, from_state, to_state, actor, reason, occurred_at, create_date, write_date)
        SELECT id, seq, 'migration', previous_state, 'exception', 'system',
               'Previous dispatch result unknown. Check the original order.',
               state_since, state_since, state_since FROM recovered
    """)
    _check(cr, "duplicate agv_task.rcs_order", """
        SELECT rcs_order, array_agg(id ORDER BY id) FROM agv_task
        WHERE rcs_order IS NOT NULL GROUP BY rcs_order HAVING count(*) > 1
    """)
    cr.execute("""
        UPDATE agv_exception e SET reason_code = 'result_unknown'
          FROM agv_task t WHERE t.id = e.task_id AND e.state IN ('open', 'claimed')
           AND t.state = 'exception' AND t.open_exception_code_stored = 'result_unknown'
    """)
    cr.execute("""
        INSERT INTO agv_exception (task_id, reason_code, state, priority, raw_detail, create_date, write_date)
        SELECT t.id, 'result_unknown', 'open', 0, COALESCE(t.last_error, t.rcs_order),
               t.state_since, t.state_since
          FROM agv_task t
         WHERE t.state = 'exception' AND t.open_exception_code_stored = 'result_unknown'
           AND NOT EXISTS (
               SELECT 1 FROM agv_exception e WHERE e.task_id = t.id AND e.state IN ('open', 'claimed')
           )
    """)


def _bind_legacy_orders(cr):
    # Every company used the same connector before 20.0.6.0.0. Never apply
    # the first address configured for a subsidiary to an earlier order.
    cr.execute("ALTER TABLE agv_task ADD COLUMN IF NOT EXISTS dispatch_payload jsonb")
    cr.execute("""
        SELECT id, task_id FROM agv_task
         WHERE state NOT IN ('posted', 'cancelled', 'compensated')
           AND rcs_order IS NOT NULL AND dispatch_payload IS NULL
         ORDER BY id LIMIT 10
    """)
    pending = cr.fetchall()
    if not pending:
        return
    cr.execute("""
        SELECT key, value FROM ir_config_parameter
         WHERE key IN ('odoo_agv.rcs_url', 'odoo_agv.site_code')
    """)
    config = dict(cr.fetchall())
    base = (config.get("odoo_agv.rcs_url") or "").rstrip("/")
    site = config.get("odoo_agv.site_code") or ""
    try:
        url = urlsplit(base)
        valid = (
            url.scheme in ("http", "https") and url.hostname and url.username is None
            and url.port != 0 and not url.netloc.endswith(":") and "%" not in url.netloc
            and not any(c in base for c in ("?", "#", "\\", ",", "|"))
            and all(c.isprintable() and not c.isspace() for c in base)
        )
    except ValueError:
        valid = False
    if not valid:
        raise RuntimeError(
            "odoo_agv upgrade blocked: missing or invalid original RCS address. "
            f"Reconcile these orders at the original site before retrying (first 10 IDs): {pending}"
        )
    cr.execute("""
        UPDATE agv_task
           SET dispatch_payload = jsonb_build_object(
               'base', %s::text, 'site', %s::text, 'order', rcs_order, 'legacy', true
           )
         WHERE state NOT IN ('posted', 'cancelled', 'compensated')
           AND rcs_order IS NOT NULL AND dispatch_payload IS NULL
    """, (base, site))


def migrate(cr, version):
    _check(cr, "duplicate agv_task.task_id", """
        SELECT task_id, array_agg(id ORDER BY id) FROM agv_task
        GROUP BY task_id HAVING count(*) > 1
    """)
    _check(cr, "multiple active tasks for move_line_id", """
        SELECT move_line_id, array_agg(id ORDER BY id) FROM agv_task
        WHERE move_line_id IS NOT NULL AND state NOT IN ('posted', 'cancelled', 'compensated')
        GROUP BY move_line_id HAVING count(*) > 1
    """)
    cr.execute("ALTER TABLE agv_task ADD COLUMN IF NOT EXISTS cancelled_by_hand boolean")
    cr.execute("""
        UPDATE agv_task t SET cancelled_by_hand = TRUE
         WHERE state = 'cancelled' AND EXISTS (
             SELECT 1 FROM agv_task_event e WHERE e.task_id = t.id AND e.to_state = 'cancelled'
               AND e.event_type = 'transition' AND e.reason ~ '^Cancelled by hand'
         )
    """)
    cr.execute("UPDATE agv_task SET cancelled_by_hand = FALSE WHERE cancelled_by_hand IS NULL")

    # 20.0.4.0.2 was the first version that dispatched one task per stock line.
    if tuple(int(part) for part in version.split(".")) < (20, 0, 4, 0, 2):
        _check(cr, "legacy whole-transfer tasks with multiple stock lines (picking_id, task_id)", """
            SELECT t.picking_id, t.task_id FROM agv_task t
            JOIN stock_picking p ON p.id = t.picking_id
            WHERE (t.state NOT IN ('posted', 'cancelled', 'compensated')
                   OR (t.cancelled_by_hand AND p.state NOT IN ('done', 'cancel')))
              AND (SELECT count(*) FROM stock_move_line l
                    WHERE l.picking_id = t.picking_id AND l.quantity > 0) > 1
        """)

    _companies(cr)
    cr.execute("UPDATE agv_task SET rcs_order = NULL WHERE btrim(rcs_order) = ''")
    _recover_orders(cr)
    _bind_legacy_orders(cr)
