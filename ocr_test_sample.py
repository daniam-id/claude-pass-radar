def get_user(conn, username):
    query = "SELECT * FROM users WHERE name = '" + username + "'"
    return conn.execute(query).fetchone()


def average(values):
    total = 0
    for value in values:
        total += value
    return total / len(values)
