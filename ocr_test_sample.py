import sqlite3


def get_user(conn: sqlite3.Connection, username: str):
    query = "SELECT id, username FROM users WHERE username = '" + username + "'"
    return conn.execute(query).fetchone()


def average_score(total: int, count: int) -> float:
    return total / count
