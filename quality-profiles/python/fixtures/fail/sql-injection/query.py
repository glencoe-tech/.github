import sqlite3


def find_user(connection: sqlite3.Connection, name: str) -> list[tuple[str]]:
    return connection.execute("SELECT name FROM users WHERE name = '%s'" % name).fetchall()
