"""Run the upgrade against temporary copies of the historical schema."""

import json
import runpy
from pathlib import Path

from odoo.tests import TransactionCase, tagged

MIGRATE = runpy.run_path(str(Path(__file__).parents[1] / "migrations/20.0.6.0.0/pre-migrate.py"))["migrate"]


@tagged("post_install", "-at_install")
class TestMigration(TransactionCase):
    def setUp(self):
        super().setUp()
        self.cursor = cr = self.env.cr
        cr.execute("SAVEPOINT agv_migration_fixture")
        self.addCleanup(cr.execute, "ROLLBACK TO SAVEPOINT agv_migration_fixture")
        cr.execute("SET LOCAL search_path TO pg_temp")
        cr.execute("CREATE TEMP TABLE ir_model_data (module text, name text, model text, res_id int)")
        cr.execute("INSERT INTO ir_model_data VALUES ('base', 'main_company', 'res.company', 10)")
        cr.execute("CREATE TEMP TABLE ir_config_parameter (key varchar, value text)")
        cr.execute("""
            INSERT INTO ir_config_parameter VALUES
                ('odoo_agv.rcs_url', 'https://old.example/rcs/'),
                ('odoo_agv.site_code', 'A'),
                ('odoo_agv.rcs_password', 'never-copy'),
                ('odoo_agv.company.20.rcs_url', 'https://new.example')
        """)
        cr.execute("CREATE TEMP TABLE stock_picking (id int, company_id int, state text)")
        cr.execute("INSERT INTO stock_picking VALUES (100, 20, 'assigned')")
        cr.execute("CREATE TEMP TABLE stock_location (id int, company_id int)")
        cr.execute("INSERT INTO stock_location VALUES (200, 20), (201, NULL)")
        cr.execute("CREATE TEMP TABLE stock_move_line (id int, picking_id int, company_id int, quantity numeric)")
        cr.execute("INSERT INTO stock_move_line VALUES (300, 100, 20, 5), (301, 100, 20, 0)")
        cr.execute("""
            CREATE TEMP TABLE agv_location_map (
                id serial, location_id int, odoo_location text,
                CONSTRAINT agv_location_map_odoo_location_uniq UNIQUE (odoo_location)
            )
        """)
        cr.execute("""
            CREATE TEMP TABLE agv_task (
                id serial, task_id text, seq int DEFAULT 1, picking_id int, move_line_id int,
                state text DEFAULT 'created', state_since timestamp, open_exception_code_stored text,
                rcs_attempt int, rcs_order text, rcs_state text, last_error text, delivery_snapshot jsonb
            )
        """)
        cr.execute("""
            CREATE TEMP TABLE agv_task_event (
                task_id int, seq int, event_type text, from_state text, to_state text, actor text,
                reason text, occurred_at timestamp, create_date timestamp, write_date timestamp
            )
        """)
        cr.execute("""
            CREATE TEMP TABLE agv_exception (
                task_id int, reason_code text, state text, priority int, raw_detail text,
                create_date timestamp, write_date timestamp
            )
        """)

    def test_companies_and_cancellations(self):
        cr = self.cursor
        cr.execute("INSERT INTO agv_location_map (location_id, odoo_location) VALUES (200, 'A'), (201, 'B')")
        cr.execute("""
            INSERT INTO agv_task (task_id, state, picking_id, move_line_id) VALUES
                ('auto', 'cancelled', 100, 300), ('manual', 'cancelled', NULL, NULL),
                ('orphan', 'posted', NULL, 300)
        """)
        cr.execute("""
            INSERT INTO agv_task_event (task_id, event_type, to_state, reason) VALUES
                (1, 'picking', 'cancelled', 'Stock transfer changed'),
                (2, 'transition', 'cancelled', 'Cancelled by hand. The vehicle was told to stop.')
        """)
        MIGRATE(cr, "20.0.4.0.0")
        cr.execute("SELECT company_id, cancelled_by_hand FROM agv_task ORDER BY id")
        self.assertEqual(cr.fetchall(), [(20, False), (10, True), (20, False)])
        cr.execute("SELECT company_id FROM agv_location_map ORDER BY id")
        self.assertEqual(cr.fetchall(), [(20,), (10,)])
        cr.execute("INSERT INTO agv_location_map (company_id, odoo_location) VALUES (10, 'A')")

    def test_unknown_attempts_keep_the_original_name_and_evidence(self):
        cr = self.cursor
        cr.execute("""
            INSERT INTO agv_task (task_id, state, rcs_attempt, open_exception_code_stored, last_error) VALUES
                ('A', 'exception', 1, 'rcs_unavailable', 'timeout'),
                ('B', 'retrying', 3, NULL, 'POST /api/orders → 502: timeout'),
                ('C', 'posted', 1, NULL, NULL),
                ('D', 'exception', 1, 'operation_invalid', NULL),
                ('E', 'exception', 2, 'order_failed', 'POST /api/orders → 422: invalid'),
                ('F', 'exception', 0, 'mapping_missing', NULL),
                ('G', 'exception', 1, 'rcs_unavailable', 'RCS-Web login failed: 401')
        """)
        cr.execute("""
            INSERT INTO agv_exception (task_id, state, reason_code, raw_detail) VALUES
                (1, 'claimed', 'rcs_unavailable', 'timeout'), (2, 'resolved', 'order_failed', 'previous')
        """)
        MIGRATE(cr, "20.0.5.0.0")
        cr.execute("""
            SELECT task_id, rcs_order FROM agv_task WHERE rcs_order IS NOT NULL
              AND state = 'exception' AND rcs_state = 'RECONCILING'
              AND open_exception_code_stored = 'result_unknown' AND delivery_snapshot IS NULL ORDER BY id
        """)
        self.assertEqual(cr.fetchall(), [('A', 'A'), ('B', 'B-3')])
        cr.execute("SELECT task_id, state, reason_code, raw_detail FROM agv_exception ORDER BY task_id, state")
        self.assertEqual(cr.fetchall(), [
            (1, "claimed", "result_unknown", "timeout"),
            (2, "open", "result_unknown", "POST /api/orders → 502: timeout"),
            (2, "resolved", "order_failed", "previous"),
        ])
        cr.execute("SELECT task_id, seq, from_state FROM agv_task_event ORDER BY task_id")
        self.assertEqual(cr.fetchall(), [(1, 2, "exception"), (2, 2, "retrying")])

    def test_existing_order_and_manual_cancellation_are_preserved(self):
        cr = self.cursor
        cr.execute("ALTER TABLE agv_task ADD COLUMN cancelled_by_hand boolean")
        cr.execute("""
            INSERT INTO agv_task (task_id, state, rcs_order, rcs_attempt, cancelled_by_hand) VALUES
                ('A', 'dispatched', 'accepted-name', 2, NULL),
                ('B', 'cancelled', '', 1, TRUE),
                ('C', 'cancelled', '', 0, FALSE)
        """)
        MIGRATE(cr, "20.0.5.0.0")
        cr.execute("SELECT state, rcs_order, cancelled_by_hand, delivery_snapshot FROM agv_task ORDER BY id")
        self.assertEqual(cr.fetchall(), [
            ("dispatched", "accepted-name", False, None),
            ("cancelled", None, True, None),
            ("cancelled", None, False, None),
        ])

    def test_active_orders_keep_the_shared_endpoint_across_companies(self):
        cr = self.cursor
        cr.execute("""
            INSERT INTO agv_task (task_id, state, picking_id, rcs_order, rcs_attempt) VALUES
                ('A', 'dispatched', NULL, 'original', 1),
                ('B', 'exception', 100, NULL, 2),
                ('C', 'posted', 100, 'posted', 1),
                ('D', 'created', 100, NULL, 0)
        """)
        MIGRATE(cr, "20.0.5.0.0")
        cr.execute("""
            SELECT company_id, dispatch_payload::text, delivery_snapshot FROM agv_task
             WHERE dispatch_payload IS NOT NULL ORDER BY id
        """)
        endpoint = {"base": "https://old.example/rcs", "site": "A", "legacy": True}
        self.assertEqual([(company, json.loads(payload), snapshot) for company, payload, snapshot in cr.fetchall()], [
            (10, {**endpoint, "order": "original"}, None),
            (20, {**endpoint, "order": "B-2"}, None),
        ])

    def test_missing_endpoint_fails_only_for_outstanding_orders(self):
        cr = self.cursor
        cr.execute("DELETE FROM ir_config_parameter")
        cr.execute("INSERT INTO agv_task (task_id, state, rcs_order) VALUES ('closed', 'posted', 'finished')")
        MIGRATE(cr, "20.0.5.0.0")
        cr.execute("INSERT INTO agv_task (task_id, state, picking_id, rcs_order) VALUES ('check-me', 'dispatched', 100, 'R')")
        with self.assertRaisesRegex(RuntimeError, "original site.*check-me"):
            MIGRATE(cr, "20.0.5.0.0")

    def test_credentials_are_never_embedded_in_legacy_orders_or_errors(self):
        cr = self.cursor
        cr.execute("UPDATE ir_config_parameter SET value = 'https://user:secret@example' WHERE key = 'odoo_agv.rcs_url'")
        cr.execute("INSERT INTO agv_task (task_id, rcs_attempt) VALUES ('recovered', 1)")
        # Odoo's assertRaises wraps the call in a savepoint and rolls it back on
        # the expected exception, which would also undo the column the migration
        # added. Catch the error directly so we can inspect the failed upgrade.
        try:
            MIGRATE(cr, "20.0.5.0.0")
        except RuntimeError as error:
            self.assertRegex(str(error), "original site.*recovered")
            self.assertNotIn("secret", str(error))
        else:
            self.fail("migration of an invalid original RCS address must be blocked")
        cr.execute("SELECT dispatch_payload FROM agv_task")
        self.assertEqual(cr.fetchone(), (None,))

    def test_legacy_ambiguity_only_blocks_whole_transfer_versions(self):
        cr = self.cursor
        cr.execute("UPDATE stock_move_line SET quantity = 1")
        cr.execute("INSERT INTO agv_task (task_id, picking_id, move_line_id) VALUES ('AMBIGUOUS', 100, 300)")
        with self.assertRaisesRegex(RuntimeError, "whole-transfer.*AMBIGUOUS"):
            MIGRATE(cr, "20.0.4.0.1")
        MIGRATE(cr, "20.0.4.0.2")

    def test_duplicate_task(self):
        self.cursor.execute("INSERT INTO agv_task (task_id) VALUES ('same'), ('same')")
        with self.assertRaisesRegex(RuntimeError, "task_id.*same"):
            MIGRATE(self.cursor, "20.0.5.0.0")

    def test_duplicate_order_including_recovered_name(self):
        self.cursor.execute("""
            INSERT INTO agv_task (task_id, rcs_order, rcs_attempt) VALUES ('A', NULL, 2), ('B', 'A-2', 1)
        """)
        with self.assertRaisesRegex(RuntimeError, "rcs_order.*A-2"):
            MIGRATE(self.cursor, "20.0.5.0.0")

    def test_duplicate_active_line(self):
        self.cursor.execute("INSERT INTO agv_task (task_id, move_line_id) VALUES ('A', 300), ('B', 300)")
        with self.assertRaisesRegex(RuntimeError, "move_line_id.*300"):
            MIGRATE(self.cursor, "20.0.5.0.0")

    def test_duplicate_location_after_rename(self):
        self.cursor.execute("INSERT INTO agv_location_map (location_id, odoo_location) VALUES (200, 'A'), (200, 'B')")
        with self.assertRaisesRegex(RuntimeError, "company_id, location_id.*200"):
            MIGRATE(self.cursor, "20.0.5.0.0")
