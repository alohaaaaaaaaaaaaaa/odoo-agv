"""Run with make test-deploy. Only config rendering uses the real Compose CLI."""

import ast
import json
import os
import runpy
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
VERSION = ast.literal_eval((ROOT / "odoo_agv/__manifest__.py").read_text())["version"]

# No daemon needed. Record decisions in an isolated checkout without printing secrets.
DOCKER = r"""#!/bin/sh
set -eu
echo "$*" >> "$FAKE/log"
case "$*" in
  'volume ls '*)
    if test -e "$FAKE/volumes"; then
      printf 'odoo-agv-%s_db-data\nodoo-agv-%s_odoo-data\n' "$AGV_MODE" "$AGV_MODE"
    fi ;;
  'volume inspect '*) echo "${VOLUME_ID:-$AGV_INSTALLATION_ID}" ;;
  *'up -d --wait --wait-timeout 180 db') touch "$FAKE/volumes" ;;
  *'FROM pg_database WHERE NOT datistemplate'*) echo "${OTHER_DATABASES:?}" ;;
  *'FROM pg_database'*) if test -f "$FAKE/db"; then echo 1; else echo 0; fi ;;
  *'FROM ir_config_parameter'*) cat "$FAKE/db" ;;
  *'FROM ir_module_module'*) echo "${INSTALLED:-$VERSION}" ;;
  *'FROM agv_task'*) echo "${PENDING:-0}" ;;
  *'DROP DATABASE agv_demo WITH (FORCE)'*) rm "$FAKE/db" ;;
  *'odoo shell '*)
    cat > "$FAKE/shell"
    if grep -q 'params.set_str("odoo_agv.installation"' "$FAKE/shell"; then
      if [ "$AGV_MODE" = site ]; then test "${#ODOO_INITIAL_PASSWORD}" -ge 24; fi
      echo "$AGV_MODE/$AGV_INSTALLATION_ID" >"$FAKE/db"
    fi ;;
  *'pg_dump '*) echo backup ;;
  *'--entrypoint tar '*) tar -czf - -C "$FAKE" db ;;
  *' -u odoo_agv '*) test "${UPGRADE_OK:-1}" = 1 ;;
esac
"""


class Deployment(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for folder, names in {
            "deploy": ("install.sh", "compose.yaml", "reset-demo.sh"),
            "scripts": ("seed_demo.py", "initialize_odoo.py"),
            "odoo_agv": ("__manifest__.py",),
        }.items():
            (self.root / folder).mkdir()
            for name in names:
                shutil.copy(ROOT / folder / name, self.root / folder)
        docker = self.root / "docker"
        docker.write_text(DOCKER)
        docker.chmod(0o700)
        self.envfile = self.root / "deploy/.env"
        self.log = self.root / "log"

    def run_script(self, *args, reset=False, ok=True, **settings):
        self.log.write_text("")
        script = "reset-demo.sh" if reset else "install.sh"
        result = subprocess.run(
            [str(self.root / "deploy" / script), *args],
            env=dict(PATH=f"{self.root}:/usr/bin:/bin", HOME=str(self.root), FAKE=str(self.root),
                     VERSION=VERSION, **settings),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return self.log.read_text()

    def test_site_password_before_http_and_no_mixed_modes(self):
        calls = self.run_script(ODOO_BIND="127.0.0.1")
        self.assertIn("--project-name odoo-agv-site", calls)
        self.assertIn(" -d agv_site -i odoo_agv ", calls)
        self.assertLess(calls.index("odoo shell"), calls.index("up -d --no-deps --wait"))
        values = dict(line.split("=", 1) for line in self.envfile.read_text().splitlines())
        self.assertEqual(values["ODOO_BIND"], "127.0.0.1")
        self.assertEqual(self.envfile.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(values["ODOO_INITIAL_PASSWORD"], calls)
        self.assertNotIn("odoo shell", self.run_script())
        self.assertEqual(self.run_script(reset=True, ok=False), "")
        self.assertEqual(self.run_script("--demo", ok=False), "")
        self.assertNotIn("up -d --no-deps --wait", self.run_script(INSTALLED="old", ok=False))

    def test_no_implicit_migration_or_new_data_on_loss(self):
        self.envfile.write_text("POSTGRES_DB=postgres\nPOSTGRES_USER=odoo\n")
        self.assertEqual(self.run_script(ok=False), "")
        self.assertEqual(self.run_script(reset=True, ok=False), "")
        self.envfile.unlink()
        self.run_script()
        (self.root / "volumes").unlink()
        self.assertNotIn("up -d", self.run_script(ok=False))

    def test_reset_checks_project_and_database_ownership(self):
        self.assertEqual(self.run_script(reset=True, ok=False), "")
        self.run_script("--demo")
        self.assertNotIn("DROP DATABASE", self.run_script(reset=True, VOLUME_ID="foreign", ok=False))
        calls = self.run_script(reset=True, COMPOSE_PROJECT_NAME="odoo-agv-site")
        self.assertIn("--project-name odoo-agv-demo", calls)
        self.assertIn("DROP DATABASE agv_demo WITH (FORCE)", calls)
        (self.root / "db").write_text("site/another-installation")
        calls = self.run_script(reset=True, ok=False)
        self.assertNotIn("stop odoo", calls)
        self.assertNotIn("DROP DATABASE", calls)

    def test_upgrade_backs_up_and_never_restarts_after_failure(self):
        self.run_script()
        self.assertNotIn("stop odoo", self.run_script("--upgrade", PENDING="1", ok=False))
        calls = self.run_script("--upgrade", UPGRADE_OK="0", ok=False)
        self.assertLess(calls.index("stop odoo"), calls.index("pg_dump"))
        self.assertLess(calls.index("--entrypoint tar"), calls.index(" -u odoo_agv "))
        self.assertNotIn("up -d --no-deps --wait", calls)
        self.assertIn("up -d --no-deps --wait", self.run_script("--upgrade"))

    def test_developer_reset_refuses_shared_volumes(self):
        for other in ("1", "0"):
            self.log.write_text("")
            result = subprocess.run(
                ["make", "-f", str(ROOT / "Makefile"), "reset"], cwd=self.root,
                env={"PATH": f"{self.root}:/usr/bin:/bin", "FAKE": str(self.root), "OTHER_DATABASES": other},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode == 0, other == "0", result.stdout + result.stderr)
            self.assertEqual("down -v" in self.log.read_text(), other == "0")

    def test_initializer_sets_the_site_password_only_once(self):
        env = MagicMock()
        params = env["ir.config_parameter"].sudo()
        params.get_str.return_value = ""
        admin = env.ref("base.user_admin")
        script = self.root / "scripts/initialize_odoo.py"
        with patch.dict(os.environ, AGV_MODE="site", AGV_INSTALLATION_ID="host", ODOO_INITIAL_PASSWORD="x" * 40):
            env.cr.dbname = "agv_demo"
            with self.assertRaises(SystemExit):
                runpy.run_path(str(script), {"env": env})
            admin.write.assert_not_called()
            env.cr.dbname = "agv_site"
            runpy.run_path(str(script), {"env": env})
            params.set_str.assert_called_once_with("odoo_agv.installation", "site/host")
            params.get_str.return_value = "site/host"
            with self.assertRaises(SystemExit):
                runpy.run_path(str(script), {"env": env})
        admin.write.assert_called_once_with({"password": "x" * 40})
        env.cr.commit.assert_called_once_with()

    @unittest.skipUnless(shutil.which("docker"), "Compose CLI not installed")
    def test_project_isolation(self):
        def render(file, **settings):
            out = subprocess.check_output(
                ["docker", "compose", "--env-file", os.devnull, "-f", str(ROOT / file),
                 "config", "--format", "json"],
                env=dict(PATH=os.environ["PATH"], HOME=os.environ["HOME"], **settings),
            )
            return json.loads(out)

        dev = render("docker/compose.yaml")
        self.assertEqual(dev["name"], "odoo-agv")
        self.assertEqual(dev["services"]["db"]["ports"][0]["host_ip"], "127.0.0.1")
        names = {v["name"] for v in dev["volumes"].values()}
        for mode in ("site", "demo"):
            cfg = render("deploy/compose.yaml", AGV_MODE=mode, AGV_INSTALLATION_ID="abcd",
                         POSTGRES_PASSWORD="dummy", ODOO_DB=f"agv_{mode}", AGV_PULL_POLICY="never")
            self.assertEqual(cfg["name"], f"odoo-agv-{mode}")
            self.assertNotIn("ports", cfg["services"]["db"])
            odoo = cfg["services"]["odoo"]
            self.assertIn("--no-database-list", odoo["command"])
            self.assertEqual(odoo["pull_policy"], "never")
            self.assertEqual(odoo["command"][:2], ["-d", f"agv_{mode}"])
            self.assertEqual(odoo["ports"][0]["published"], "8070")
            names.update(v["name"] for v in cfg["volumes"].values())
        self.assertEqual(len(names), 6)


if __name__ == "__main__":
    unittest.main()
