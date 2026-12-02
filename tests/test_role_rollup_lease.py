"""The role rollup and the nightly review must run on ONE hub, not on all.

Both take a Redis lease before working. Both looked the client up as
``state.redis`` and the hub's name as ``state.hub_id`` -- two attributes
``AppState`` has never had. ``None`` was read as "no Redis, single hub, go
ahead", so from 2026-08-15 every hub ran every rollup pass.

What that cost on prod (2026-12-03, 20 hubs, one shared MariaDB):

  * each hub recounted the same ~860 hosts every cycle, 290-320 s a pass;
  * the database VM averaged 9.5 cores on it, all day;
  * on 2026-12-02 the 20 simultaneous scans of ``host_url_history`` (91M
    rows, no usable index then) held purge back long enough to stall another
    project's queue for 90 minutes.

Nothing looked wrong from the hub's side: every pass succeeded and logged its
numbers. So the lookup itself is pinned here -- client from the job store,
name from ``config`` -- together with the three outcomes that matter: a hub
that loses the lease does no work, the hub that wins does, and a hub with no
Redis at all still runs.
"""

import pytest

from server.hub import _nightly_review, _pull_queue, _role_rollup, mariadb
from server.hub._state import config, state


class _Redis:
    """SET NX / GET / EXPIRE, shared by every "hub" in a test -- they are the
    same process taking turns under different ``config.hub_id`` values."""

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.kv: dict[str, str] = {}
        self.ttl: dict[str, int] = {}
        self.expire_calls: list[tuple[str, int]] = []

    async def set(self, key, val, ex=None, nx=False):
        if self.fail:
            raise RuntimeError("redis down")
        if nx and key in self.kv:
            return None
        self.kv[key] = val
        self.ttl[key] = ex
        return True

    async def get(self, key):
        if self.fail:
            raise RuntimeError("redis down")
        return self.kv.get(key)

    async def expire(self, key, seconds):
        if self.fail:
            raise RuntimeError("redis down")
        self.expire_calls.append((key, seconds))
        if key not in self.kv:
            return 0
        self.ttl[key] = seconds
        return 1

    def lapse(self, key):
        """The TTL ran out."""
        self.kv.pop(key, None)
        self.ttl.pop(key, None)


class _Store:
    """Stands in for the job store, which is where the client actually lives."""

    def __init__(self, r):
        self._r = r


@pytest.fixture
def hub(monkeypatch):
    """Install a Redis client (or none) the way a real hub holds it, and let
    the test switch which hub "we" are."""

    def _install(r):
        monkeypatch.setattr(
            _pull_queue.state, "store", _Store(r) if r is not None else None,
            raising=False,
        )
        monkeypatch.setattr(_pull_queue.state, "hubs", None, raising=False)
        return r

    def _as(hub_id):
        monkeypatch.setattr(config, "hub_id", hub_id)

    _install.as_hub = _as
    _as("hub-a")
    return _install


@pytest.fixture
def rollup(monkeypatch):
    """A rollup whose aggregation is a counter: ``run_once`` returns 7 for a
    pass that ran, and ``passes`` lists the hubs that ran one."""
    passes: list[str] = []

    async def _count(pool):
        return 5  # non-empty rollup -> incremental path

    async def _incremental(pool, lookback_min=30):
        passes.append(config.hub_id)
        return 7

    monkeypatch.setattr(state, "mariadb_pool", object(), raising=False)
    monkeypatch.setattr(mariadb, "host_template_roles_count", _count)
    monkeypatch.setattr(_role_rollup, "refresh_incremental", _incremental)
    return passes


def test_appstate_has_no_redis_or_hub_id():
    """The premise. If someone adds either attribute to ``AppState`` this
    fails and the lookups below deserve a second look -- but as long as it
    holds, ``getattr(state, "redis", None)`` is a silent None."""
    assert not hasattr(state, "redis")
    assert not hasattr(state, "hub_id")
    assert config.hub_id


async def test_only_the_hub_holding_the_lease_aggregates(hub, rollup):
    r = hub(_Redis())

    hub.as_hub("hub-a")
    assert await _role_rollup.run_once() == 7

    hub.as_hub("hub-b")
    assert await _role_rollup.run_once() == 0

    assert rollup == ["hub-a"], "the hub that lost the lease still aggregated"
    assert r.kv[_role_rollup._LEASE_KEY] == "hub-a"
    assert r.ttl[_role_rollup._LEASE_KEY] == _role_rollup._LEASE_TTL_S


async def test_the_lease_passes_to_another_hub_once_it_lapses(hub, rollup):
    r = hub(_Redis())

    hub.as_hub("hub-a")
    assert await _role_rollup.run_once() == 7
    r.lapse(_role_rollup._LEASE_KEY)

    hub.as_hub("hub-b")
    assert await _role_rollup.run_once() == 7
    assert rollup == ["hub-a", "hub-b"]
    assert r.kv[_role_rollup._LEASE_KEY] == "hub-b"


async def test_a_hub_without_redis_still_aggregates(hub, rollup, monkeypatch):
    """Single-hub install: no store client, no hub registry. There is nobody
    to coordinate with, so the pass must run."""
    hub(None)
    monkeypatch.setattr(_pull_queue.state, "redis", None, raising=False)

    assert await _role_rollup.run_once() == 7
    assert rollup == ["hub-a"]


async def test_a_redis_error_counts_as_lease_taken(hub, rollup):
    """A hub that cannot reach Redis cannot know it is alone. Twenty hubs
    all deciding "I'll run" on the same blip is the failure being fixed, so
    an error skips the pass; the next tick tries again."""
    hub(_Redis(fail=True))

    assert await _role_rollup.run_once() == 0
    assert rollup == []


async def test_nightly_review_runs_on_the_lease_holder_only(hub, monkeypatch):
    """Same lookup, same bug, in the nightly review. The pass is long and
    calls an LLM per host, so "did it start" is observed at its first step
    after the lease: resolving the reasoning engine."""
    r = hub(_Redis())
    started: list[str] = []

    async def _no_engine():
        started.append(config.hub_id)
        return None  # the pass stops here; that is enough to see it began

    monkeypatch.setattr(state, "mariadb_pool", object(), raising=False)
    monkeypatch.setattr(_nightly_review, "_resolve_reasoning_target", _no_engine)

    hub.as_hub("hub-a")
    await _nightly_review.run_once()
    hub.as_hub("hub-b")
    await _nightly_review.run_once()

    assert started == ["hub-a"], "a second hub started the same day's review"
    (key,) = r.kv
    assert key.startswith(_nightly_review._LEASE_KEY_PREFIX)
    assert r.kv[key] == "hub-a"


async def test_nightly_review_without_redis_still_runs(hub, monkeypatch):
    hub(None)
    monkeypatch.setattr(_pull_queue.state, "redis", None, raising=False)
    started: list[str] = []

    async def _no_engine():
        started.append(config.hub_id)
        return None

    monkeypatch.setattr(state, "mariadb_pool", object(), raising=False)
    monkeypatch.setattr(_nightly_review, "_resolve_reasoning_target", _no_engine)

    await _nightly_review.run_once()
    assert started == ["hub-a"]
