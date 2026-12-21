"""One connector per company. Keep the original company's existing keys."""


class Connection:
    def __init__(self, env):
        self.params = env["ir.config_parameter"].sudo()
        self.company_id = env.company.id
        self.primary = self.company_id == env.ref("base.main_company").id

    def _key(self, key):
        if self.primary or not key.startswith("odoo_agv."):
            return key
        return f"odoo_agv.company.{self.company_id}.{key.removeprefix('odoo_agv.')}"

    def get_str(self, key):
        return self.params.get_str(self._key(key))

    def set_str(self, key, value):
        self.params.set_str(self._key(key), value)

    def get_bool(self, key, default):
        return self.params.get_bool(self._key(key), default)

    def set_bool(self, key, value):
        self.params.set_bool(self._key(key), value)
