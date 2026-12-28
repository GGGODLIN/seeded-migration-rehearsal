def load(db):
    return db.execute('SELECT customers.legacy_name FROM customers')
