"""Runs INSIDE the image (piped to the bench's Python by scripts/install-test.sh), cwd = sites/.

Creates a site the way `bench new-site` does (frappe v16.35.0: frappe.commands.site.new_site ->
frappe.installer._new_site), but reads the passwords from the environment instead of the
command line, so they never appear in a process list:

  argv: SITE [APP ...]          apps installed after frappe, in this order
  env:  DB_ROOT_PASSWORD, ADMIN_PASSWORD (required; removed from os.environ after reading)
        DB_HOST (mariadb), DB_PORT (3306), DB_ROOT_USERNAME (root)

Same options as the chart's site-bootstrap Job: MariaDB over TCP with the user login scope '%'
(what --no-mariadb-socket / --mariadb-user-host-login-scope='%' set).
"""
import os
import sys

if len(sys.argv) < 2:
    sys.exit("usage: new_site.py SITE [APP ...]")
site, apps = sys.argv[1], sys.argv[2:]
try:
    db_root_password = os.environ.pop("DB_ROOT_PASSWORD")
    admin_password = os.environ.pop("ADMIN_PASSWORD")
except KeyError as e:
    sys.exit(f"{e.args[0]} is not set")

import frappe  # noqa: E402
from frappe.installer import _new_site  # noqa: E402

frappe.init(site, new_site=True)
try:
    _new_site(
        None,  # db_name: generated, like bench new-site
        site,
        db_root_username=os.environ.get("DB_ROOT_USERNAME", "root"),
        db_root_password=db_root_password,
        admin_password=admin_password,
        install_apps=apps,
        db_type="mariadb",
        db_host=os.environ.get("DB_HOST", "mariadb"),
        db_port=int(os.environ.get("DB_PORT", "3306")),
        mariadb_user_host_login_scope="%",
    )
finally:
    frappe.destroy()
