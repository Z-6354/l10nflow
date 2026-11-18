from contextlib import contextmanager


@contextmanager
def write_transaction(sessions):
    """Serialize authorization/fencing reads with writes under SQLite's single-writer lock.

    SQLAlchemy Session.begin alone does not start a SQLite transaction for SELECT in legacy
    driver mode. BEGIN IMMEDIATE must happen before checking mutable authority or lease state.
    Never hold this context across an external call.
    """
    with sessions() as db:
        try:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
