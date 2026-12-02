# Creates the site like `bench new-site`, without any password on a command line.
# Run by the site-bootstrap Job as `cd sites && <bench>/env/bin/python -c "$NEW_SITE_PY" --install-app=<app>...`.
# Reads SITE_NAME, DB_HOST, DB_PORT, DB_ROOT_USER, DB_ROOT_PASSWORD, ADMIN_PASSWORD from the
# environment and calls frappe.installer._new_site with the arguments that
# `bench new-site --db-type=mariadb --mariadb-user-host-login-scope=% --install-app=...` passes
# (frappe/commands/site.py new_site, Frappe v16.35.0).
import os
import sys
import traceback

import frappe
from frappe.installer import _new_site
from frappe.utils import CallbackManager

PREFIX = "--install-app="


def main(argv):
	site = os.environ["SITE_NAME"]
	apps = []
	for arg in argv:
		if not arg.startswith(PREFIX):
			sys.exit(f"unexpected argument {arg!r}")
		apps.append(arg[len(PREFIX):])
	if any(app.strip().lower() == "erpnext" for app in apps):
		sys.exit("GUARDRAIL: refusing to install erpnext")
	# pop: the passwords leave this process's environment (and every child's) right away.
	root_password = os.environ.pop("DB_ROOT_PASSWORD", "")
	admin_password = os.environ.pop("ADMIN_PASSWORD", "")
	if not root_password or not admin_password:
		sys.exit("DB_ROOT_PASSWORD and ADMIN_PASSWORD must be set")

	frappe.init(site, new_site=True)
	if site in frappe.get_all_apps():
		sys.exit(f"the bench has an app called {site}; choose another site name")

	rollback = CallbackManager()
	try:
		_new_site(
			None,
			site,
			db_root_username=os.environ.get("DB_ROOT_USER") or "root",
			db_root_password=root_password,
			admin_password=admin_password,
			install_apps=apps,
			db_type="mariadb",
			db_host=os.environ["DB_HOST"],
			db_port=int(os.environ["DB_PORT"]),
			mariadb_user_host_login_scope="%",
			rollback_callback=rollback,
		)
	except (Exception, SystemExit):
		traceback.print_exc()
		# Remove the half-created site directory and database so that a rerun starts clean
		# (the Job skips an existing site_config.json).
		print("site creation failed; rolling back", file=sys.stderr)
		rollback.run()
		sys.exit(1)
	finally:
		del root_password, admin_password


if __name__ == "__main__":
	main(sys.argv[1:])
