"""Database helpers shared by the metadata app."""

from django.db import connection


def set_local_work_mem(work_mem: str) -> None:
    """Let each sort and hash of the current transaction use ``work_mem``
    (e.g. ``"32MB"``) before spilling to disk.

    Until the transaction ends, like ``set_local_statement_timeout``. An
    empty value keeps the database's own setting. PostgreSQL only.
    """
    if not work_mem or connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT set_config('work_mem', %s, true)", [work_mem])


def set_local_statement_timeout(timeout_ms: int) -> None:
    """Limit each statement of the current transaction to ``timeout_ms``.

    Replaces the database's own ``statement_timeout`` until the transaction
    ends; outside a transaction it has no effect. 0 switches the limit off
    (PostgreSQL's meaning of 0). PostgreSQL only; a no-op elsewhere.

    ``set_config()`` rather than ``SET``, which takes no bound parameters and
    so fails when the driver binds them on the server.
    """
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT set_config('statement_timeout', %s, true)",
            [str(int(timeout_ms))],
        )
