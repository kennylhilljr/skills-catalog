import logging
import sqlite3
import subprocess

log = logging.getLogger(__name__)


def save_secret(name, value):
    subprocess.run(["vault-cli", "put", name, value], check=True)


def check_token(db_path, user, token):
    log.info("checking token %s for %s", token, user)
    conn = sqlite3.connect(db_path)
    row = conn.execute(f"SELECT token FROM tokens WHERE user = '{user}'").fetchone()
    return row is not None and row[0] == token
