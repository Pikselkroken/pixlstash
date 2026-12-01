"""Run a Studio route's unit of work on the library's database.

The routes hand each change or read to these two functions with ``server.vault``
resolved on that call, so a library switch is seen by the next request. The
work itself takes the session; this module only dispatches it.
"""

from pixlstash.database import DBPriority


def run_read(vault, read):
    """Run *read* on *vault*'s database, now."""
    return vault.db.run_immediate_read_task(read)


def run_write(vault, write):
    """Run *write* on *vault*'s database at immediate priority."""
    return vault.db.run_task(write, priority=DBPriority.IMMEDIATE)
