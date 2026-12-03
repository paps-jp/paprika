"""The reconciler must find the live hubs without walking the Redis keyspace.

It used to ``SCAN MATCH paprika:hubs:*`` on every tick -- every key in Redis,
to find about twenty. Redis runs one command at a time, so a full walk is paid
for by every hub that shares it. Measured on prod, 2026-12-03:

  * 1.06M keys, ``count=200`` -> ~5,300 SCAN calls per pass;
  * one pass every 20 s -> 264 SCAN calls/s, around the clock;
  * SCAN was 70% of all the time Redis spent executing commands.

Nothing was visibly wrong: the upstreams stayed correct, the reconciler logged
nothing. The hub_ids were in the ``paprika:hubs:index`` ZSET the whole time
(``indexed_ips`` already read it), so the presence read is now that ZSET plus
one MGET. Pinned here: which commands it sends, and that the answer -- who is
alive, at which address -- is what the scan gave.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import time
import types
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "nginx_reconciler.py"

SUBNET = "192.168.50"


@pytest.fixture()
def recon(monkeypatch):
    """Import nginx_reconciler.py standalone with a stub ``redis`` module
    (the real redis-py is only present in the hub image)."""
    monkeypatch.setitem(sys.modules, "redis", types.ModuleType("redis"))
    spec = importlib.util.spec_from_file_location("_nginx_reconciler", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "HUB_SUBNET", SUBNET)
    return mod


def _row(hub_id, *, age=0.0, **extra):
    return json.dumps({"hub_id": hub_id, "ts": time.time() - age, **extra})


class _Redis:
    """The two reads the reconciler is allowed, as redis-py without
    ``decode_responses`` answers them (bytes), plus the ones it is not."""

    def __init__(self, index=(), rows=None, fail=()):
        self.index = list(index)
        self.rows = dict(rows or {})
        self.fail = set(fail)
        self.calls: list[str] = []

    def zrange(self, key, start, stop):
        self.calls.append("zrange")
        if "zrange" in self.fail:
            raise RuntimeError("redis down")
        assert key == "paprika:hubs:index"
        return [h.encode() for h in self.index]

    def mget(self, keys):
        self.calls.append("mget")
        if "mget" in self.fail:
            raise RuntimeError("redis down")
        out = []
        for k in keys:
            v = self.rows.get(k)
            out.append(v.encode() if isinstance(v, str) else v)
        return out

    # Anything that walks the keyspace, or reads keys one round trip at a
    # time, is the regression.
    def scan_iter(self, *a, **kw):
        raise AssertionError("SCAN: the reconciler walked the whole keyspace")

    def scan(self, *a, **kw):
        raise AssertionError("SCAN: the reconciler walked the whole keyspace")

    def keys(self, *a, **kw):
        raise AssertionError("KEYS: the reconciler walked the whole keyspace")

    def get(self, key):
        raise AssertionError(f"GET {key}: one round trip per hub")


def test_live_hubs_are_read_with_two_commands_and_no_scan(recon):
    r = _Redis(
        index=["hub-35", "hub-36", "hub-37"],
        rows={
            "paprika:hubs:hub-35": _row("hub-35"),
            "paprika:hubs:hub-36": _row("hub-36"),
            "paprika:hubs:hub-37": _row("hub-37"),
        },
    )
    assert recon.registered_ips(r) == {f"{SUBNET}.35", f"{SUBNET}.36", f"{SUBNET}.37"}
    assert r.calls == ["zrange", "mget"]


def test_a_hub_whose_row_expired_or_went_stale_is_not_alive(recon):
    """The index keeps every hub ever seen; only a fresh row means alive."""
    r = _Redis(
        index=["hub-35", "hub-40", "hub-41"],
        rows={
            "paprika:hubs:hub-35": _row("hub-35"),
            # hub-40: row TTL'd out -> MGET answers None
            "paprika:hubs:hub-41": _row("hub-41", age=recon.HUB_TTL_S + 30),
        },
    )
    assert recon.registered_ips(r) == {f"{SUBNET}.35"}


def test_an_explicit_ip_in_the_row_wins_over_the_hub_id(recon):
    r = _Redis(
        index=["hub-35", "a1b2c3d4e5f6"],
        rows={
            "paprika:hubs:hub-35": _row("hub-35", ip="192.168.60.7"),
            # A hub whose id is a container hostname is still found by its ip.
            "paprika:hubs:a1b2c3d4e5f6": _row("a1b2c3d4e5f6", ip="192.168.60.8"),
        },
    )
    assert recon.registered_ips(r) == {"192.168.60.7", "192.168.60.8"}


def test_a_row_without_hub_id_takes_it_from_the_index(recon):
    r = _Redis(
        index=["hub-38"],
        rows={"paprika:hubs:hub-38": json.dumps({"ts": time.time()})},
    )
    assert recon.registered_ips(r) == {f"{SUBNET}.38"}


def test_an_empty_index_is_no_hubs_not_an_error(recon):
    """Reachable Redis, nobody registered: an empty set, which the caller
    reads as "leave nginx alone" -- and no MGET with zero keys."""
    r = _Redis(index=[])
    assert recon.registered_ips(r) == set()
    assert r.calls == ["zrange"]


@pytest.mark.parametrize("broken", ["zrange", "mget"])
def test_a_redis_error_returns_none_so_the_config_is_left_alone(recon, broken):
    """None, not an empty set: an empty set with the health probe off would
    be read as "no hubs" and, with a partial answer, would drop live hubs."""
    r = _Redis(
        index=["hub-35"],
        rows={"paprika:hubs:hub-35": _row("hub-35")},
        fail=[broken],
    )
    assert recon.registered_ips(r) is None


def test_a_malformed_row_is_skipped_without_losing_the_others(recon):
    r = _Redis(
        index=["hub-35", "hub-36", "hub-37", "hub-38"],
        rows={
            "paprika:hubs:hub-35": "{not json",
            "paprika:hubs:hub-36": json.dumps(["a", "list"]),
            "paprika:hubs:hub-37": json.dumps({"hub_id": "hub-37", "ts": "soon"}),
            "paprika:hubs:hub-38": _row("hub-38"),
        },
    )
    assert recon.registered_ips(r) == {f"{SUBNET}.38"}


def test_reconcile_once_does_not_scan_either(recon, monkeypatch, tmp_path):
    """End to end through one tick: presence, index candidates and the drain
    set are all read, the upstream is rewritten, and still nothing scans."""
    conf = tmp_path / "nginx.conf"
    conf.write_text(
        "http {\n"
        "    upstream hubs {\n"
        f"        server {SUBNET}.35:8100 max_fails=3 fail_timeout=10s;\n"
        "        keepalive 64;\n"
        "    }\n"
        "    upstream hubs_sticky {\n"
        "        hash $worker_id consistent;\n"
        f"        server {SUBNET}.35:8100 max_fails=3 fail_timeout=10s;\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(recon, "NGINX_CONF", str(conf))
    monkeypatch.setattr(recon, "probe_health", lambda ip: True)
    monkeypatch.setattr(
        recon, "_nginx",
        lambda *a: types.SimpleNamespace(returncode=0, stderr=""),
    )
    recon._STREAKS.clear()

    r = _Redis(
        index=["hub-35", "hub-36"],
        rows={
            "paprika:hubs:hub-35": _row("hub-35"),
            "paprika:hubs:hub-36": _row("hub-36"),
        },
    )
    r.smembers = lambda key: set()

    recon.reconcile_once(r)

    out = conf.read_text(encoding="utf-8")
    assert f"server {SUBNET}.36:8100" in out
    assert set(r.calls) == {"zrange", "mget"}
