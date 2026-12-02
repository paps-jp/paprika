"""``host_url_history.idx_last_seen``: in the schema, never built at startup.

``_role_rollup`` asks "which (host, template) pairs changed in the last 30
minutes" with a predicate on ``last_seen_at`` alone. The table's other indexes
all lead with ``host``, so on prod (91M rows / 24 GB, 2026-12-03) that was a
full scan: 130-156 s per hub, and with every hub scanning at once it held
purge back and stalled another project's queue for 90 minutes.

The index was added to the prod database by hand that day -- 6.5 minutes of
online ALTER, with a watcher killing the hubs' scans so it could take its
final lock. That is not something a hub may do from its own startup, so:

  * the CREATE TABLE carries the index (a fresh database gets it);
  * it is NOT in ``_REQUIRED_INDEXES`` (which builds what is missing, from
    every hub, inside ``ensure_schema``);
  * an existing table that lacks it gets a warning naming the statement to
    run, and no DDL.
"""

import logging

from server.hub import mariadb


class _Cur:
    def __init__(self, present, fail=False):
        self.present = set(present)
        self.fail = fail
        self.log: list[tuple[str, tuple | None]] = []
        self._hit = False

    async def execute(self, sql, params=None):
        flat = " ".join(sql.split())
        self.log.append((flat, params))
        if self.fail:
            raise RuntimeError("information_schema unavailable")
        self._hit = bool(params) and tuple(params) in self.present

    async def fetchone(self):
        return (1,) if self._hit else None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Conn:
    def __init__(self, cur):
        self._cur = cur

    def cursor(self):
        return self._cur

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Pool:
    def __init__(self, present=(), fail=False):
        self.cur = _Cur(present, fail)

    def acquire(self):
        return _Conn(self.cur)


def _ddl(table):
    return " ".join(dict(mariadb._TABLES)[table].split())


def test_a_fresh_database_gets_the_index():
    assert "INDEX idx_last_seen (last_seen_at)" in _ddl("host_url_history")


def test_the_index_is_not_built_from_hub_startup():
    """Anything in ``_REQUIRED_INDEXES`` is CREATE INDEX'd by every hub that
    starts. On a restored prod database without the index that is a
    multi-minute ALTER on a 24 GB table, from 20 hubs, during startup."""
    assert "host_url_history" not in {t for t, _n, _c in mariadb._REQUIRED_INDEXES}
    assert ("host_url_history", "idx_last_seen", "(last_seen_at)") in \
        mariadb._HAND_BUILT_INDEXES


async def test_a_table_that_has_the_index_is_left_alone(caplog):
    pool = _Pool(present=[("host_url_history", "idx_last_seen")])
    with caplog.at_level(logging.WARNING, logger=mariadb.log.name):
        assert await mariadb._warn_missing_hand_built_indexes(pool) == []
    assert caplog.records == []
    assert all(sql.startswith("SELECT 1 FROM information_schema.statistics")
               for sql, _p in pool.cur.log)


async def test_a_table_without_the_index_is_reported_not_altered(caplog):
    pool = _Pool(present=[])
    with caplog.at_level(logging.WARNING, logger=mariadb.log.name):
        missing = await mariadb._warn_missing_hand_built_indexes(pool)

    assert missing == [("host_url_history", "idx_last_seen")]
    # The operator needs the exact statement, not just the name.
    msg = caplog.records[0].getMessage()
    assert "ALTER TABLE `host_url_history` ADD INDEX `idx_last_seen` (last_seen_at)" in msg
    # ...and the hub must not have run it, or anything like it.
    for sql, _p in pool.cur.log:
        assert not sql.upper().startswith(("ALTER", "CREATE")), sql


async def test_a_failed_check_does_not_stop_the_hub_from_starting(caplog):
    pool = _Pool(fail=True)
    with caplog.at_level(logging.WARNING, logger=mariadb.log.name):
        assert await mariadb._warn_missing_hand_built_indexes(pool) == []
    assert "index check" in caplog.records[0].getMessage()
