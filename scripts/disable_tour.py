"""Disable Odoo's first-login tours.

The web-tour clipboard helper raises on plain HTTP (non-secure context) in
Odoo 20. The demo is served over HTTP on port 8070, so tours are disabled.
"""
user = env.ref("base.user_admin")
user.tour_enabled = False
env.cr.commit()
print("TOUR_OFF")
