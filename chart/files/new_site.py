# Creates the site like `bench new-site`, without any password on a command line.
# Run by the site-bootstrap Job as `cd sites && <bench>/env/bin/python -c "$NEW_SITE_PY" --install-app=<app>...`.
# Reads SITE_NAME, DB_HOST, DB_PORT, DB_ROOT_USER, DB_ROOT_PASSWORD, ADMIN_PASSWORD from the
# environment and calls frappe.installer._new_site with the arguments that
# `bench new-site --db-type=mariadb --mariadb-user-host-login-scope=% --install-app=...` passes
# (frappe/commands/site.py new_site, Frappe v16.35.0 and v15.130.0).
import inspect
import json
import os
import shutil
import sys
import traceback

import frappe
from frappe.installer import _new_site

PREFIX = "--install-app="


def drop_half_created(site, root_user, root_password):
	"""Frappe 15 has no rollback for a failed new site: remove what it left behind, the
	database and its user (named in site_config.json) and the site directory."""
	path = os.path.join(os.getcwd(), site)
	try:
		with open(os.path.join(path, "site_config.json")) as f:
			db_name = json.load(f).get("db_name")
	except (OSError, ValueError):
		db_name = None
	if db_name:
		try:
			from frappe.database import drop_user_and_database

			frappe.destroy()
			frappe.init(site)
			drop_user_and_database(db_name, root_user, root_password)
		except Exception:
			traceback.print_exc()
			print(f"could not drop database {db_name}; drop it by hand", file=sys.stderr)
	shutil.rmtree(path, ignore_errors=True)


def main(argv):
	site = os.environ["SITE_NAME"]
	apps = []
	for arg in argv:
		if not arg.startswith(PREFIX):
			sys.exit(f"unexpected argument {arg!r}")
		apps.append(arg[len(PREFIX):])
	# pop: the passwords leave this process's environment (and every child's) right away.
	root_password = os.environ.pop("DB_ROOT_PASSWORD", "")
	admin_password = os.environ.pop("ADMIN_PASSWORD", "")
	if not root_password or not admin_password:
		sys.exit("DB_ROOT_PASSWORD and ADMIN_PASSWORD must be set")

	frappe.init(site, new_site=True)
	if site in frappe.get_all_apps():
		sys.exit(f"the bench has an app called {site}; choose another site name")

	root_user = os.environ.get("DB_ROOT_USER") or "root"
	kwargs = dict(
		db_root_username=root_user,
		db_root_password=root_password,
		admin_password=admin_password,
		install_apps=apps,
		db_type="mariadb",
		db_host=os.environ["DB_HOST"],
		db_port=int(os.environ["DB_PORT"]),
		mariadb_user_host_login_scope="%",
	)
	# Frappe 16 rolls a failed site back through a callback manager; Frappe 15 has neither.
	rollback = None
	if "rollback_callback" in inspect.signature(_new_site).parameters:
		from frappe.utils import CallbackManager

		rollback = kwargs["rollback_callback"] = CallbackManager()
	try:
		_new_site(None, site, **kwargs)
	except (Exception, SystemExit):
		traceback.print_exc()
		# Remove the half-created site directory and database so that a rerun starts clean
		# (the Job skips an existing site_config.json).
		print("site creation failed; rolling back", file=sys.stderr)
		if rollback is not None:
			rollback.run()
		else:
			drop_half_created(site, root_user, root_password)
		sys.exit(1)
	finally:
		del root_password, admin_password


if __name__ == "__main__":
	main(sys.argv[1:])
