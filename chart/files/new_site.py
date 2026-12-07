# Creates the site like `bench new-site`, without any password on a command line.
# Run by the site-bootstrap Job as `cd sites && <bench>/env/bin/python -c "$NEW_SITE_PY" --install-app=<app>...`.
# Reads SITE_NAME, DB_HOST, DB_PORT, DB_ROOT_USER, DB_ROOT_PASSWORD, ADMIN_PASSWORD from the
# environment and calls frappe.installer._new_site with the arguments that
# `bench new-site --db-type=mariadb --mariadb-user-host-login-scope=% --install-app=...` passes
# (frappe/commands/site.py new_site, Frappe v16.35.0 and v15.130.0).
import inspect
import json
import os
import re
import shutil
import sys
import traceback

import frappe
from frappe.installer import _new_site

PREFIX = "--install-app="


NAME = re.compile(r"\A[A-Za-z0-9_]+\Z")


def marker(site):
	"""In sites/ while the site is being created. A run that finds it knows that the run
	before was interrupted (the container was killed, the node went away): no Python
	exception is raised then, so nothing was rolled back."""
	return f".creating-{site}"


def drop_partial(site, root_user, root_password):
	"""Remove what an unfinished site creation left behind: the database and its user (named
	in site_config.json) and the site directory. Plain SQL through the bench's own MariaDB
	driver, so it is the same on every Frappe version. True when nothing is left."""
	path = os.path.join(os.getcwd(), site)
	db_name = db_user = None
	try:
		with open(os.path.join(path, "site_config.json")) as f:
			conf = json.load(f)
		db_name, db_user = conf.get("db_name"), conf.get("db_user") or conf.get("db_name")
	except (OSError, ValueError):
		pass  # not written yet: there is no database either
	if db_name:
		if not (NAME.match(str(db_name)) and NAME.match(str(db_user))):
			print("site_config.json names an unexpected database; remove the site by hand", file=sys.stderr)
			return False
		try:
			try:
				import MySQLdb as driver
			except ImportError:
				import pymysql as driver
			conn = driver.connect(
				host=os.environ["DB_HOST"], port=int(os.environ["DB_PORT"]), user=root_user, password=root_password
			)
			try:
				cur = conn.cursor()
				cur.execute(f"DROP DATABASE IF EXISTS `{db_name}`")
				for host in ("%", "localhost"):
					cur.execute(f"DROP USER IF EXISTS '{db_user}'@'{host}'")
				conn.commit()
			finally:
				conn.close()
		except Exception:
			traceback.print_exc()
			print(f"could not drop database {db_name}; the next run tries again", file=sys.stderr)
			return False
	shutil.rmtree(path, ignore_errors=True)
	return not os.path.exists(path)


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

	root_user = os.environ.get("DB_ROOT_USER") or "root"
	if os.path.exists(marker(site)):
		print(f"an earlier creation of {site} was interrupted; removing the partial site", file=sys.stderr)
		if not drop_partial(site, root_user, root_password):
			sys.exit(1)
		os.remove(marker(site))

	frappe.init(site, new_site=True)
	if site in frappe.get_all_apps():
		sys.exit(f"the bench has an app called {site}; choose another site name")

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
	with open(marker(site), "w") as f:
		f.flush()
		os.fsync(f.fileno())
	try:
		_new_site(None, site, **kwargs)
	except (Exception, SystemExit):
		traceback.print_exc()
		# Remove the half-created site directory and database so that a rerun starts clean.
		print("site creation failed; rolling back", file=sys.stderr)
		if rollback is not None:
			rollback.run()
		# Whatever the rollback left (all of it on Frappe 15). The marker stays when something
		# could not be removed, so the next run tries again.
		if drop_partial(site, root_user, root_password):
			os.remove(marker(site))
		sys.exit(1)
	os.remove(marker(site))


if __name__ == "__main__":
	main(sys.argv[1:])
