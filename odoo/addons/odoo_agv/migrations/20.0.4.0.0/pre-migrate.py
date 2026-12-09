def migrate(cr, version):
    cr.execute(
        "SELECT 1 FROM information_schema.columns WHERE table_name = 'agv_exception' AND column_name = 'detail'"
    )
    if not cr.fetchone():
        return
    cr.execute("ALTER TABLE agv_exception ADD COLUMN IF NOT EXISTS raw_detail text")
    cr.execute(
        """
        UPDATE agv_exception e
           SET raw_detail = COALESCE(NULLIF(t.last_error, ''), e.detail)
          FROM agv_task t
         WHERE t.id = e.task_id AND e.raw_detail IS NULL
        """
    )
