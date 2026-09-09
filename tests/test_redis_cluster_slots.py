"""Every multi-key Redis call, against a cache that is cluster mode.

ElastiCache Serverless runs Valkey in cluster mode. Redis refuses any command
whose keys span slots - MULTI/EXEC and EVAL both - with:

    CROSSSLOT Keys in request don't hash to the same slot

A person's barrier key, their value keys and their index key hash to different
slots, so three separate things were failing in production and only one of them
was visible:

  - every discovery start, from the first one, surfacing as a 503 that asked
    the person to retry something that could never work;
  - every person-cache write, swallowed by "except Exception", so the cache
    looked empty rather than broken and the profile was rebuilt on every read;
  - every person-cache read, the same way.

The delete path already knew - it says so in a comment and deletes one key at a
time. These tests keep the rest of the file in step with it.
"""

from __future__ import annotations

import ast
import inspect

from career_dna_service import cache
from career_dna_service.ingestion import discovery_pipeline


def test_every_eval_is_explicitly_single_key():
    """A one-key status CAS is cluster-safe; cross-slot Lua is not."""
    source = inspect.getsource(cache)
    tree = ast.parse(source)
    eval_calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "eval"
    ]

    assert eval_calls
    assert all(
        len(call.args) >= 2
        and isinstance(call.args[1], ast.Constant)
        and call.args[1].value == 1
        for call in eval_calls
    )


def test_no_multi_key_mget_survives():
    """MGET across a barrier key and a value key spans slots."""
    source = inspect.getsource(cache)

    assert ".mget(" not in source


def test_discovery_does_not_open_a_cross_slot_transaction():
    source = inspect.getsource(discovery_pipeline._set_session)

    assert "transaction=False" in source
    assert "transaction=True" not in source


def test_the_erasure_barrier_is_still_checked_on_write():
    """Dropping the Lua script must not drop what it guaranteed.

    Erasure sets a permanent barrier and then sweeps. A write that read the
    barrier before it was set and landed after the sweep is the one gap, so the
    barrier is read again afterwards and such a value is removed.
    """
    source = inspect.getsource(cache._set_person_cache)

    assert source.count("_person_erasure_key(person_id)") == 2
    assert "await r.delete(cache_key)" in source
    assert "srem" in source


def test_a_read_stops_at_the_barrier():
    """An erased person's values are not fetched, let alone returned."""
    source = inspect.getsource(cache._read_person_keys)

    assert "if erased:" in source
    assert source.index("_person_erasure_key") < source.index("for key in keys")
