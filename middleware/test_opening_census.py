"""Census mirror and sites route logic (opening_census.py). No game, no network, model disabled.

The cases follow the opening wire contract, section 5 (the sites route), 8 (the fold) and the
errata E5 (offset cursor bound) and E6 (verdicts keyed by site and use). ``CoreDouble`` is the
game's end of the loop as Core's ``GM_SiteCensus`` implements it, so whole upload scripts
(lost replies, middleware restarts with and without the mirror, Core's own probe cap) can be
run to the end and checked for termination, not only for reply shapes.
"""

from __future__ import annotations

import ast
import json
import math
import random
import subprocess
import sys
from pathlib import Path

import pytest

import opening_census as oc
import opening_wire as wire
from opening_census import (CensusError, OpeningCensus, Verdict, flags_usable, hold_circle_clear, is_usable,
                            parse_frame, relay_anchor_points)
from opening_wire import Probe, Zone

HERE = Path(__file__).resolve().parent
INSTANCE = "2af4ea90-f0a5-4862-b761-19417c4a0bc4"
SESSION = "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4"
INSTANCE_2 = "7b1c55d2-0c4e-4a51-9c39-5d6e1f2a3b4c"
SESSION_2 = "core_7b1c55d2-0c4e-4a51-9c39-5d6e1f2a3b4c"
EVERON = ("everon", "ai_war_everon")
ARLAND = ("arland", "conflict")
RELAY = ("everon", "relay_rush")
HQ_NORTH = (1293.5, 6025.0)
HQ_SOUTH = (4826.0, 2091.0)


# ── Server-compatible state callables (the shape of server._read_state_json / _write_state_json) ──

def write_json(path: Path, data: dict) -> bool:
    encoded = json.dumps(data, default=str).encode("utf-8")
    if len(encoded) > 1024 * 1024:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(".godmode-state-test")
    temp.write_bytes(encoded)
    temp.replace(path)
    return True


def read_json(path: Path) -> dict:
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def make(tmp_path, identity=EVERON, *, instance=INSTANCE, session=SESSION, pair=True) -> OpeningCensus:
    census = OpeningCensus(tmp_path, read_json, write_json)
    if pair:
        census.pair(instance, session, *identity)
    return census


# ── Rows and frames ──

def row(site_id, kind, x, z, *, r=0, flags=0, y=12.5, src="game", reason="", use="", off=0):
    return {"site_id": site_id, "kind": kind, "src": src, "x": float(x), "y": float(y), "z": float(z), "r": r,
            "flags": flags, "reason": reason, "use": use, "off": off}


def verdict_row(site_id, use, flags, *, x=2500.0, z=4000.0, reason="", off=0, r=0):
    return row(site_id, "probe", x, z, src="probe", flags=flags, reason=reason, use=use, off=off, r=r, y=55.0)


def everon_rows(total=96) -> list[dict]:
    """A census shaped like Everon's. Authored posts, anchors and side-operation sites have
    invented positions: the scenario's real ones are private run-time data."""
    rows = [
        row("base_hqnorth", "base", *HQ_NORTH, r=150, flags=4096, y=37.8),
        row("base_hqsouth", "base", *HQ_SOUTH, r=150, flags=4096),
        row("nsp_2094_5435", "native_spawn", 2094.0, 5435.0, y=108.2),
        row("anchor_1111_6222", "anchor", 1111.4, 6222.2, y=2.7),
        row("post_longhill_road", "post_authored", 2210.0, 5300.0),
        row("sop_sawmill_resupply_pickup", "side_op", 3120.0, 4410.0, r=60),
        row("sop_sawmill_resupply_delivery", "side_op", 3900.0, 3000.0, r=45),
    ]
    for index in range(11):
        rows.append(row(f"base_{2000 + 151 * index}_{3000 + 97 * index}", "base", 2000 + 151 * index,
                        3000 + 97 * index, r=100, flags=8192 if index % 3 == 0 else 64))
    index = 0
    while len(rows) < total:
        kind = "native_spawn" if index % 2 == 0 else "anchor"
        prefix = "nsp" if kind == "native_spawn" else "anchor"
        rows.append(row(f"{prefix}_{2500 + 13 * index}_{4100 + 29 * index}", kind, 2500 + 13 * index,
                        4100 + 29 * index))
        index += 1
    return sorted(rows, key=lambda item: item["site_id"])


def digest_of(rows) -> int:
    return wire.census_digest([(item["site_id"], item["kind"]) for item in rows])


def frame(sites, offset, *, enumerated, digest, probe_seq=0, identity=EVERON, instance=INSTANCE, session=SESSION):
    return {"version": 1, "instance": instance, "session_id": session, "terrain_id": identity[0],
            "scenario_id": identity[1], "digest": digest, "enumerated": enumerated, "offset": offset,
            "probe_seq": probe_seq, "sites": list(sites)}


def page(rows, offset, **kwargs):
    kwargs.setdefault("enumerated", len(rows))
    kwargs.setdefault("digest", digest_of(rows))
    return frame(rows[offset:offset + 48], offset, **kwargs)


def header(rows, **kwargs):
    kwargs.setdefault("enumerated", len(rows))
    kwargs.setdefault("digest", digest_of(rows))
    return frame([], -1, **kwargs)


def verdicts(rows, sites, seq, offset=None, **kwargs):
    kwargs.setdefault("enumerated", len(rows))
    kwargs.setdefault("digest", digest_of(rows))
    return frame(sites, len(rows) if offset is None else offset, probe_seq=seq, **kwargs)


def upload(census, rows, **kwargs) -> dict:
    reply = None
    for offset in range(0, len(rows), 48):
        reply = census.accept_frame(page(rows, offset, **kwargs))
    if not rows:
        reply = census.accept_frame(frame([], 0, enumerated=0, digest=wire.fold(""), **kwargs))
    return reply


def probes(count, use="post", start=0, r=None) -> list[Probe]:
    radius = (30 if use == "hold" else 0) if r is None else r
    return [Probe(f"cand_{1000 + start + index}_{7000 - start - index}", 1000.0 + 7 * (start + index),
                  7000.0 - 3 * (start + index), use, radius) for index in range(count)]


def keys(reply) -> list[tuple[str, str]]:
    return [(item["site_id"], item["use"]) for item in reply["probes"]]


# ── Pairing and the 409 answers ──

def test_frame_from_an_unpaired_instance_is_409(tmp_path):
    census = make(tmp_path, pair=False)
    rows = everon_rows()
    with pytest.raises(CensusError) as error:
        census.accept_frame(page(rows, 0))
    assert error.value.status == 409
    census.pair(INSTANCE, SESSION, *EVERON)
    assert census.accept_frame(page(rows, 0))["next_offset"] == 48


def test_frame_for_another_session_or_identity_is_409(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    for bad in (page(rows, 0, session=SESSION_2), page(rows, 0, identity=("arland", "ai_war_everon")),
                page(rows, 0, identity=RELAY), page(rows, 0, instance=INSTANCE_2)):
        with pytest.raises(CensusError) as error:
            census.accept_frame(bad)
        assert error.value.status == 409
    assert census.summary(SESSION)["rows"] == 0


def test_retired_session_and_its_instance_answer_409(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    census.accept_frame(page(rows, 0))
    census.pair(INSTANCE_2, SESSION_2, *EVERON)        # a new world on the same game
    census.retire(SESSION)
    with pytest.raises(CensusError) as error:
        census.accept_frame(page(rows, 0))
    assert error.value.status == 409
    census.pair(INSTANCE, SESSION, *EVERON)            # a retired instance is never paired again
    with pytest.raises(CensusError):
        census.accept_frame(page(rows, 0))
    assert census.accept_frame(page(rows, 0, instance=INSTANCE_2, session=SESSION_2))["next_offset"] == 48
    assert census.summary(SESSION)["state"] == "unpaired"


def test_a_session_keeps_its_state_when_the_bridge_mints_a_new_instance(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    census.accept_frame(page(rows, 0))
    census.pair(INSTANCE_2, SESSION, *EVERON)
    with pytest.raises(CensusError):
        census.accept_frame(page(rows, 48))            # the old instance is gone
    assert census.accept_frame(page(rows, 48, instance=INSTANCE_2))["next_offset"] == -1
    assert census.complete(SESSION)


def test_an_instance_that_reports_another_identity_is_retired(tmp_path):
    census = make(tmp_path)
    census.pair(INSTANCE, SESSION_2, *ARLAND)
    with pytest.raises(CensusError):
        census.accept_frame(page(everon_rows(), 0))
    with pytest.raises(CensusError):
        census.accept_frame(page(everon_rows(), 0, identity=ARLAND, session=SESSION_2))
    same = make(tmp_path / "same")
    same.accept_frame(page(everon_rows(), 0))
    same.pair(INSTANCE, SESSION, *ARLAND)                    # the same session id under another identity
    for identity in (EVERON, ARLAND):
        with pytest.raises(CensusError) as error:
            same.accept_frame(page(everon_rows(), 0, identity=identity))
        assert error.value.status == 409
    assert same.summary(SESSION)["state"] == "unpaired"


def test_pair_ignores_values_outside_the_wire_alphabets(tmp_path):
    census = make(tmp_path, pair=False)
    for args in ((None, SESSION, *EVERON), ("short", SESSION, *EVERON), (INSTANCE, "bad id!", *EVERON),
                 (INSTANCE, SESSION, "../etc", "ai_war_everon"), (INSTANCE, SESSION, "everon", "")):
        census.pair(*args)
    assert census.summary(SESSION)["state"] == "unpaired"
    assert not list(tmp_path.rglob("*.json"))


def test_sessions_kept_in_memory_are_bounded(tmp_path):
    census = make(tmp_path, pair=False)
    for index in range(oc.MAX_SESSIONS + 3):
        census.pair(f"instance-{index:04d}-abcdefghij", f"core_session_{index:04d}", *EVERON)
    assert len(census._sessions) == oc.MAX_SESSIONS
    assert census.summary("core_session_0000")["state"] == "unpaired"
    assert census.summary(f"core_session_{oc.MAX_SESSIONS + 2:04d}")["state"] == "waiting"


# ── Paging ──

def test_paging_follows_the_server_cursor(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    assert census.accept_frame(page(rows, 48)) == {"next_offset": 0, "probe_seq": 0, "probes": []}   # a gap
    assert census.summary(SESSION)["rows"] == 0
    assert census.accept_frame(page(rows, 0)) == {"next_offset": 48, "probe_seq": 0, "probes": []}
    assert census.accept_frame(page(rows, 0)) == {"next_offset": 48, "probe_seq": 0, "probes": []}   # re-sent
    assert census.summary(SESSION)["state"] == "paging"
    overlap = frame(rows[40:88], 40, enumerated=96, digest=digest_of(rows))
    assert census.accept_frame(overlap)["next_offset"] == 88
    assert census.accept_frame(page(rows, 88)) == {"next_offset": -1, "probe_seq": 0, "probes": []}
    assert census.complete(SESSION)
    assert census.digest(SESSION) == digest_of(rows)
    assert census.summary(SESSION)["rows"] == 96
    assert census.accept_frame(header(rows)) == {"next_offset": -1, "probe_seq": 0, "probes": []}
    assert not census.wants_pages(SESSION)


def test_a_duplicate_site_in_one_page_is_422(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    bad = page(rows, 0)
    bad["sites"][1] = dict(bad["sites"][0])
    with pytest.raises(CensusError) as error:
        parse_frame(bad)
    assert error.value.status == 422
    with pytest.raises(CensusError) as error:
        census.accept_frame(bad)
    assert error.value.status == 422
    with pytest.raises(CensusError) as error:
        census.accept_frame(json.dumps(bad).encode())
    assert error.value.status == 422


def test_a_duplicate_site_across_pages_is_422(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    census.accept_frame(page(rows, 0))
    again = page(rows, 48)
    again["sites"][0] = dict(rows[3])
    with pytest.raises(CensusError) as error:
        census.accept_frame(again)
    assert error.value.status == 422


def test_more_than_48_rows_a_page_past_the_count_or_more_than_1024_rows_is_422(tmp_path):
    census = make(tmp_path)
    rows = everon_rows(200)
    with pytest.raises(CensusError) as error:
        census.accept_frame(frame(rows[:49], 0, enumerated=200, digest=digest_of(rows)))
    assert error.value.status == 422
    with pytest.raises(CensusError) as error:
        census.accept_frame(frame(rows[:48], 180, enumerated=200, digest=digest_of(rows)))
    assert error.value.status == 422
    with pytest.raises(CensusError) as error:
        census.accept_frame(frame(rows[:1], 0, enumerated=1025, digest=1))
    assert error.value.status == 422


def test_enumerated_rows_after_verdict_rows_are_422(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    mixed = frame([verdict_row("cand_1650_5723", "post", 47), rows[0]], 96, enumerated=96, digest=digest_of(rows))
    with pytest.raises(CensusError) as error:
        census.accept_frame(mixed)
    assert error.value.status == 422


def test_body_limit_and_bad_json(tmp_path):
    with pytest.raises(CensusError) as error:
        parse_frame(b"{" + b" " * oc.BODY_LIMIT + b"}")
    assert error.value.status == 413
    for body in (b"{not json", b"[]", "null", b'{"version": 2}'):
        with pytest.raises(CensusError) as error:
            parse_frame(body)
        assert error.value.status == 422


def test_frame_offset_is_one_cursor_bounded_by_errata_e5(tmp_path):
    rows = everon_rows()
    late = verdicts(rows, [verdict_row("cand_1650_5723", "post", 47)], 9, offset=1500)
    assert wire.parse_sites_frame(late) is None or wire.parse_sites_frame(late).offset == 1500
    assert parse_frame(late).offset == 1500
    assert parse_frame(json.dumps(late)).offset == 1500
    assert isinstance(parse_frame(late), wire.SitesFrame)
    with pytest.raises(CensusError) as error:
        parse_frame(verdicts(rows, [], 9, offset=oc.CURSOR_MAX + 1))
    assert error.value.status == 422


def test_a_full_1024_row_census(tmp_path):
    census = make(tmp_path, ARLAND)
    rows = everon_rows(1024)
    reply = upload(census, rows, identity=ARLAND)
    assert reply["next_offset"] == -1 and census.complete(SESSION)
    assert census.summary(SESSION)["rows"] == 1024


def test_rows_of_an_unknown_kind_are_kept_for_the_digest(tmp_path):
    census = make(tmp_path)
    rows = everon_rows(10)
    rows.append(row("zz_future_thing", "lighthouse", 10.0, 10.0))
    upload(census, rows)
    assert census.complete(SESSION)
    assert census.verdict(SESSION, "zz_future_thing").kind == "lighthouse"
    assert not census.usable(SESSION, "post")


# ── The digest ──

def test_the_three_row_golden_census_completes(tmp_path):
    census = make(tmp_path)
    rows = [row("base_hqnorth", "base", *HQ_NORTH, r=150, flags=4096), row("base_hqsouth", "base", *HQ_SOUTH, r=150,
            flags=4096), row("nsp_2094_5435", "native_spawn", 2094.0, 5435.0)]
    assert digest_of(rows) == 1931089605
    assert census.accept_frame(page(rows, 0, digest=1931089605))["next_offset"] == -1
    assert census.digest(SESSION) == 1931089605
    assert census.summary(SESSION)["digest_order"] == "sorted"


def test_a_digest_mismatch_re_pages_once_then_stops(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    wrong = digest_of(rows) + 1
    census.accept_frame(page(rows, 0, digest=wrong))
    assert census.accept_frame(page(rows, 48, digest=wrong))["next_offset"] == 0    # rows dropped, upload again
    assert census.summary(SESSION)["rows"] == 0
    census.accept_frame(page(rows, 0, digest=wrong))
    assert census.accept_frame(page(rows, 48, digest=wrong))["next_offset"] == -1   # given up: no 4 Hz re-paging
    summary = census.summary(SESSION)
    assert summary["state"] == "mismatch" and not summary["complete"] and summary["digest"] == 0
    assert not census.wants_pages(SESSION)
    assert not census.side_op_sites(SESSION) and not census.bases(SESSION)


def test_only_ascii_order_and_digest_complete_a_census(tmp_path):
    census = make(tmp_path)
    rows = sorted(everon_rows(94) + [row("nsp_25_10", "native_spawn", 25.0, 10.0),
                                     row("nsp_2500_9", "native_spawn", 2500.0, 9.0)], key=lambda item: item["site_id"])
    core_order = sorted(rows, key=lambda item: item["site_id"].replace("_", " "))   # "_" before the digits
    assert core_order != rows and digest_of(core_order) == digest_of(rows)
    reported = wire.fold("".join(f"{item['site_id']}:{item['kind']}\n" for item in core_order))
    assert reported != digest_of(rows)
    # Even a correct sorted digest cannot bless rows sent in a different order.
    with pytest.raises(CensusError) as error:
        upload(census, core_order, digest=digest_of(rows))
    assert error.value.status == 422 and not census.complete(SESSION)
    census = make(tmp_path / "wrong-digest")
    # Nor can the alternate-order digest bless correctly ordered rows.
    assert upload(census, rows, digest=reported)["next_offset"] == 0
    assert not census.complete(SESSION)
    assert upload(census, rows)["next_offset"] == -1
    assert census.complete(SESSION) and census.digest(SESSION) == digest_of(rows)


def test_an_enumeration_that_changes_within_a_session_is_paged_again(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    upload(census, rows)
    assert census.complete(SESSION)
    more = everon_rows(97)
    assert census.accept_frame(header(more))["next_offset"] == 0
    assert not census.complete(SESSION)
    upload(census, more)
    assert census.digest(SESSION) == digest_of(more)
    assert census.wants_pages(SESSION, reported_digest=digest_of(rows))
    assert not census.wants_pages(SESSION, reported_digest=digest_of(more))


def test_a_header_frame_before_any_row_starts_the_upload(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    assert census.accept_frame(header(rows))["next_offset"] == 0
    assert census.summary(SESSION)["state"] == "paging"


def test_digest_zero_waits_for_the_digest(tmp_path):
    census = make(tmp_path)
    rows = everon_rows(30)
    assert census.accept_frame(page(rows, 0, digest=0))["next_offset"] == -1        # every row held
    assert not census.complete(SESSION)
    census.accept_frame(header(rows))
    assert census.complete(SESSION)


# ── The mirror file ──

def test_the_mirror_is_written_and_a_new_world_reuses_its_rows(tmp_path):
    rows = everon_rows()
    census = make(tmp_path)
    upload(census, rows)
    path = tmp_path / "opening_state" / "census-everon-ai_war_everon.json"
    assert census.path_for(*EVERON) == path
    saved = json.loads(path.read_text())
    assert saved["digest"] == digest_of(rows) and saved["enumerated"] == 96 and len(saved["rows"]) == 96
    restarted = make(tmp_path, instance=INSTANCE_2, session=SESSION_2)        # Core restarted: a new session
    assert restarted.accept_frame(page(rows, 0, instance=INSTANCE_2, session=SESSION_2))["next_offset"] == -1
    assert restarted.complete(SESSION_2) and restarted.digest(SESSION_2) == digest_of(rows)
    assert restarted.side_op_sites(SESSION_2) == census.side_op_sites(SESSION)


def test_a_new_digest_replaces_the_mirrored_rows(tmp_path):
    census = make(tmp_path)
    upload(census, everon_rows())
    census.pair(INSTANCE_2, SESSION_2, *EVERON)
    more = everon_rows(100)
    assert census.accept_frame(page(more, 0, instance=INSTANCE_2, session=SESSION_2))["next_offset"] == 48
    upload(census, more, instance=INSTANCE_2, session=SESSION_2)
    saved = json.loads(census.path_for(*EVERON).read_text())
    assert saved["digest"] == digest_of(more) and saved["enumerated"] == 100


def test_a_restart_restores_verdicts_and_the_batch_counter(tmp_path):
    rows = everon_rows()
    census = make(tmp_path)
    census.queue_probes(SESSION, probes(30))
    reply = upload(census, rows)
    assert reply["probe_seq"] == 1 and len(reply["probes"]) == 24
    answered = [verdict_row(site, use, 47) for site, use in keys(reply)]
    reply = census.accept_frame(verdicts(rows, answered, 1))
    assert reply["probe_seq"] == 2 and len(reply["probes"]) == 6
    before = census.usable(SESSION, "post")

    restarted = make(tmp_path)
    assert restarted.usable(SESSION, "post") == before
    assert restarted.complete(SESSION) and restarted.summary(SESSION)["confirmed_seq"] == 1
    restarted.queue_probes(SESSION, probes(30))                                  # the exchange asks again
    assert restarted.summary(SESSION)["new_probes"] == 30
    again = restarted.accept_frame(header(rows))                                 # batch 2 was never answered
    assert again["probe_seq"] == 2 and keys(again) == keys(reply)
    rest = [verdict_row(site, use, 47) for site, use in keys(again)]
    assert restarted.accept_frame(verdicts(rows, rest, 2, offset=96 + 24))["probes"] == []
    assert len(restarted.usable(SESSION, "post")) == 30
    assert not restarted.wants_pages(SESSION)


def test_an_inconsistent_saved_batch_is_asked_again_not_lost(tmp_path):
    rows = everon_rows()
    census = make(tmp_path)
    census.queue_probes(SESSION, probes(5))
    first = upload(census, rows)
    path = census.path_for(*EVERON)
    saved = json.loads(path.read_text())
    saved["sessions"][0]["batch"]["pending"] = [list(keys(first)[0])]              # inconsistent partial write
    path.write_text(json.dumps(saved))
    restarted = make(tmp_path)
    reply = restarted.accept_frame(header(rows))
    wire.assert_game_readable(reply)
    assert reply["probe_seq"] == 1 and keys(reply) == keys(first)
    assert restarted.summary(SESSION)["unanswered"] == 0


def test_an_empty_census_is_complete_before_and_after_restart(tmp_path):
    census = make(tmp_path)
    assert upload(census, [])["next_offset"] == -1
    assert census.complete(SESSION) and census.digest(SESSION) == 1
    restarted = make(tmp_path)
    assert restarted.complete(SESSION) and not restarted.wants_pages(SESSION)
    restarted.pair(INSTANCE_2, SESSION_2, *EVERON)
    assert restarted.accept_frame(header([], instance=INSTANCE_2, session=SESSION_2))["next_offset"] == -1
    assert restarted.complete(SESSION_2)


def test_mirror_does_not_adopt_rows_that_disagree_with_the_current_page(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    upload(census, rows)
    moved = [{**rows[0], "x": rows[0]["x"] + 20}, *rows[1:]]
    assert digest_of(moved) == digest_of(rows)   # coordinates deliberately aren't part of the fold
    new = make(tmp_path, instance=INSTANCE_2, session=SESSION_2)
    assert new.accept_frame(page(moved, 0, instance=INSTANCE_2, session=SESSION_2))["next_offset"] == 48
    assert new.accept_frame(page(moved, 48, instance=INSTANCE_2, session=SESSION_2))["next_offset"] == -1
    assert new.verdict(SESSION_2, moved[0]["site_id"]).x == moved[0]["x"]


def test_a_state_dir_named_opening_state_is_used_as_it_is(tmp_path):
    census = OpeningCensus(tmp_path / "opening_state", read_json, write_json)
    census.pair(INSTANCE, SESSION, *EVERON)
    upload(census, everon_rows(5))
    assert (tmp_path / "opening_state" / "census-everon-ai_war_everon.json").is_file()
    assert not (tmp_path / "opening_state" / "opening_state").exists()


def test_a_corrupt_mirror_is_ignored_and_replaced(tmp_path):
    path = tmp_path / "opening_state" / "census-everon-ai_war_everon.json"
    path.parent.mkdir(parents=True)
    for junk in (b"{broken", b"[1, 2]", json.dumps({"schema_version": 99}).encode(),
                 json.dumps({"schema_version": 1, "terrain": "everon", "scenario": "ai_war_everon",
                             "rows": [{"site_id": "X"}]}).encode()):
        path.write_bytes(junk)
        census = make(tmp_path)
        assert census.accept_frame(page(everon_rows(), 0))["next_offset"] == 48
    upload(census, everon_rows())
    assert json.loads(path.read_text())["enumerated"] == 96


def test_a_tampered_mirror_is_not_adopted(tmp_path):
    rows = everon_rows()
    census = make(tmp_path)
    upload(census, rows)
    path = census.path_for(*EVERON)
    saved = json.loads(path.read_text())
    saved["rows"][0]["site_id"] = "base_aaa_tampered"
    path.write_text(json.dumps(saved))
    restarted = make(tmp_path, instance=INSTANCE_2, session=SESSION_2)
    assert restarted.accept_frame(page(rows, 0, instance=INSTANCE_2, session=SESSION_2))["next_offset"] == 48


def test_an_unwritable_store_never_fails_the_route(tmp_path):
    def broken(path, data):
        raise OSError("disk full")

    census = OpeningCensus(tmp_path, read_json, broken)
    census.pair(INSTANCE, SESSION, *EVERON)
    assert upload(census, everon_rows())["next_offset"] == -1
    assert census.summary(SESSION)["store"] == "error"
    oversized = OpeningCensus(tmp_path, read_json, lambda path, data: False)
    oversized.pair(INSTANCE_2, SESSION_2, *EVERON)
    oversized.queue_probes(SESSION_2, probes(3))
    assert oversized.summary(SESSION_2)["store"] == "error"


def test_unknown_terrains_and_scenarios_stay_in_memory(tmp_path):
    census = make(tmp_path, ("malden", "ai_war_everon"))
    rows = everon_rows(4)
    assert census.accept_frame(page(rows, 0, identity=("malden", "ai_war_everon")))["next_offset"] == -1
    assert census.complete(SESSION) and census.summary(SESSION)["store"] == "memory"
    assert not list(tmp_path.rglob("*.json"))


def server_state_helpers():
    """``_read_state_json`` and ``_write_state_json`` compiled from server.py's own source, so the
    census is tested against the exact callables the server passes without importing the server."""
    source = (HERE / "server.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    wanted = [node for node in tree.body if isinstance(node, ast.FunctionDef)
              and node.name in ("_read_state_json", "_write_state_json")]
    limit = next(node for node in tree.body if isinstance(node, ast.Assign)
                 and any(getattr(target, "id", "") == "_STATE_JSON_LIMIT" for target in node.targets))
    assert len(wanted) == 2
    namespace = {"json": json, "tempfile": __import__("tempfile"), "Path": Path,
                 "log": __import__("logging").getLogger("test.census")}
    exec(compile(ast.Module(body=[limit, *wanted], type_ignores=[]), "server.py", "exec"), namespace)
    return namespace["_read_state_json"], namespace["_write_state_json"]


def test_the_real_server_state_helpers_round_trip_the_mirror(tmp_path):
    read_state, write_state = server_state_helpers()
    census = OpeningCensus(tmp_path, read_state, write_state)
    census.pair(INSTANCE, SESSION, *ARLAND)
    rows = everon_rows(300)
    census.queue_probes(SESSION, probes(24, "hold"))
    reply = upload(census, rows, identity=ARLAND)
    census.accept_frame(verdicts(rows, [verdict_row(s, u, 47, x=3000.0, z=4000.0) for s, u in keys(reply)], 1,
                                 identity=ARLAND))
    restarted = OpeningCensus(tmp_path, read_state, write_state)
    restarted.pair(INSTANCE, SESSION, *ARLAND)
    assert restarted.usable(SESSION, "hold") == census.usable(SESSION, "hold")
    assert len(restarted.usable(SESSION, "hold")) == 24
    assert restarted.verdict(SESSION, "cand_1000_7000").r == 30


def test_the_mirror_is_deterministic(tmp_path):
    texts = []
    for name in ("one", "two"):
        census = make(tmp_path / name)
        census.queue_probes(SESSION, probes(10) + probes(4, "hold", start=50))
        reply = upload(census, everon_rows())
        census.accept_frame(verdicts(everon_rows(), [verdict_row(s, u, 47) for s, u in reversed(keys(reply))], 1))
        texts.append(census.path_for(*EVERON).read_bytes())
    assert texts[0] == texts[1]


def test_the_mirror_holds_no_player_data(tmp_path):
    census = make(tmp_path, RELAY)
    census.queue_probes(SESSION, probes(5))
    census.observe_relay_anchors(SESSION, [(5100.0, 3200.0)])
    reply = upload(census, everon_rows(), identity=RELAY)
    census.accept_frame(verdicts(everon_rows(), [verdict_row(s, u, 47) for s, u in keys(reply)], 1, identity=RELAY))
    text = census.path_for(*RELAY).read_text()
    for word in ("player", "name", "steam", "identity", "uid", "guid", "pos\""):
        assert word not in text.lower()
    saved = json.loads(text)
    assert set(saved) == {"schema_version", "terrain", "scenario", "digest", "digest_order", "enumerated", "rows",
                          "sessions"}


def test_the_largest_mirror_fits_the_server_state_limit(tmp_path):
    """1,024 enumerated rows and two saved sessions with 512 answered probes each, every id 40
    characters and every number at its widest, still fit ``_write_state_json``'s 1 MiB limit."""
    read_state, write_state = server_state_helpers()
    far = 99999.9
    rows = sorted(({**row((f"nsp_{index:04d}_" + "a" * 40)[:40], "native_spawn", far, -far, y=-far),
                    "r": wire.MAX_ZONE_RADIUS, "flags": wire.INT32_MAX} for index in range(wire.MAX_ENUMERATED)),
                  key=lambda item: item["site_id"])
    census = OpeningCensus(tmp_path, read_state, write_state)
    for instance, session in ((INSTANCE, SESSION), (INSTANCE_2, SESSION_2)):
        census.pair(instance, session, *RELAY)
        census.observe_relay_anchors(session, [(-far + 10.0 * index, far) for index in range(oc.MAX_ANCHORS)])
        census.queue_probes(session, [Probe((f"cand_{index:04d}_" + "z" * 40)[:40], far, -far, "waypoint", 0)
                                      for index in range(oc.NEW_PROBE_CAP)])
        reply = upload(census, rows, identity=RELAY, instance=instance, session=session)
        cursor = len(rows)
        while reply["probes"]:
            answer = [{**verdict_row(s, u, wire.INT32_MAX, x=far, z=-far, reason="x" * 40, off=40), "y": -far}
                      for s, u in keys(reply)]
            reply = census.accept_frame(verdicts(rows, answer, reply["probe_seq"], offset=cursor, identity=RELAY,
                                                 instance=instance, session=session))
            cursor += len(answer)
        assert census.summary(session)["verdicts"] == oc.NEW_PROBE_CAP and census.complete(session)
    assert census.summary(SESSION_2)["store"] == "ok"
    size = census.path_for(*RELAY).stat().st_size
    assert 500_000 < size < 1024 * 1024
    restarted = OpeningCensus(tmp_path, read_state, write_state)
    restarted.pair(INSTANCE, SESSION, *RELAY)
    assert restarted.complete(SESSION) and restarted.summary(SESSION)["verdicts"] == oc.NEW_PROBE_CAP
    assert len(restarted.keep_clear(SESSION)) == oc.MAX_ANCHORS


# ── Probes and batches ──

def test_the_contract_11_flow(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    census.queue_probes(SESSION, [Probe("cand_1650_5723", 1650.1, 5722.7, "post", 0),
                                  Probe("cand_2094_5435", 2093.8, 5435.1, "post", 0)])
    assert census.accept_frame(page(rows, 0))["probes"] == []                    # probes wait for the last page
    reply = census.accept_frame(page(rows, 48))
    assert reply == {"next_offset": -1, "probe_seq": 1, "probes": [
        {"site_id": "cand_1650_5723", "pos": "1650.1,5722.7", "use": "post", "r": "0"},
        {"site_id": "cand_2094_5435", "pos": "2093.8,5435.1", "use": "post", "r": "0"}]}
    answer = [verdict_row("cand_1650_5723", "post", 47, x=1650.1, z=5722.7),
              verdict_row("cand_2094_5435", "post", 303, x=2093.8, z=5435.1, reason="native_spawn")]
    assert census.accept_frame(verdicts(rows, answer, 1, offset=96)) == {"next_offset": -1, "probe_seq": 0,
                                                                         "probes": []}
    assert list(census.usable(SESSION, "post")) == ["cand_1650_5723"]
    assert census.verdict(SESSION, "cand_2094_5435").reason == "native_spawn"
    summary = census.summary(SESSION)
    assert (summary["verdicts"], summary["usable_post"], summary["queued"], summary["in_flight"]) == (2, 1, 0, 0)
    assert not census.wants_pages(SESSION)


def test_at_most_24_probes_a_reply_and_the_next_batch_after_an_answer(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    census.queue_probes(SESSION, probes(60))
    reply = upload(census, rows)
    assert reply["probe_seq"] == 1 and len(reply["probes"]) == 24
    first = keys(reply)
    half = [verdict_row(s, u, 47) for s, u in first[:12]]
    assert census.accept_frame(verdicts(rows, half, 1))["probes"] == []          # batch 1 still answering
    reply = census.accept_frame(verdicts(rows, [verdict_row(s, u, 47) for s, u in first[12:]], 1, offset=108))
    assert reply["probe_seq"] == 2 and len(reply["probes"]) == 24 and not set(keys(reply)) & set(first)
    assert census.summary(SESSION)["in_flight"] == 24


def test_an_unanswered_batch_is_attached_again_until_core_answers_it(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    census.queue_probes(SESSION, probes(5))
    first = upload(census, rows)
    for _ in range(3):                                                           # the reply was lost
        assert census.accept_frame(header(rows)) == first
    assert census.accept_frame(verdicts(rows, [verdict_row(*keys(first)[0], 47)], 1))["probes"] == []
    # One header frame may be Core's loop re-opening while it still validates: the batch stays.
    assert census.accept_frame(header(rows))["probes"] == []
    retry = census.accept_frame(header(rows))                                    # consumed: closed on idle
    assert retry["probe_seq"] == 2 and keys(retry) == keys(first)[1:]            # the four missing ones again
    assert census.summary(SESSION)["unanswered"] == 0


def test_a_consumed_batch_closes_when_core_goes_idle_and_retries_its_missing_probes(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    census.queue_probes(SESSION, probes(10))
    first = upload(census, rows)
    census.accept_frame(verdicts(rows, [verdict_row(s, u, 47) for s, u in keys(first)[:7]], 1))
    assert census.accept_frame(header(rows))["probes"] == []
    reply = census.accept_frame(header(rows))
    assert reply["probe_seq"] == 2 and keys(reply) == keys(first)[7:]
    for attempt in range(oc.MAX_RETRIES):
        assert len(reply["probes"]) == 3                     # the first close already retried them once
        consumed = [verdict_row("cand_9999_1", "post", 47)]  # Core consumed the batch, answered none of it
        census.accept_frame(frame(consumed, 103 + attempt, enumerated=96, digest=digest_of(rows),
                                  probe_seq=reply["probe_seq"]))
        assert census.accept_frame(header(rows))["probes"] == []
        reply = census.accept_frame(header(rows))
    assert reply["probes"] == []
    summary = census.summary(SESSION)
    assert summary["unanswered"] == 3 and summary["queued"] == 0 and summary["ignored"] >= 1
    assert not census.wants_pages(SESSION)


def test_answers_from_memory_are_not_counted_and_never_asked_again(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    asked = probes(3)
    census.queue_probes(SESSION, asked)
    reply = upload(census, rows)
    census.accept_frame(verdicts(rows, [verdict_row(s, u, 47) for s, u in keys(reply)], 1))
    census.queue_probes(SESSION, asked * 5)
    assert census.summary(SESSION)["new_probes"] == 3
    assert census.probe_budget(SESSION) == oc.NEW_PROBE_CAP - 3
    assert census.accept_frame(header(rows))["probes"] == []
    census.queue_probes(SESSION, [Probe(asked[0].site_id, asked[0].x, asked[0].z, "waypoint", 0)])   # errata E6
    assert census.summary(SESSION)["new_probes"] == 4
    assert keys(census.accept_frame(header(rows))) == [(asked[0].site_id, "waypoint")]


def test_at_most_512_new_probes_a_session(tmp_path):
    census = make(tmp_path)
    census.queue_probes(SESSION, probes(600))
    summary = census.summary(SESSION)
    assert (summary["new_probes"], summary["refused"], summary["queued"]) == (512, 88, 512)
    assert census.probe_budget(SESSION) == 0
    census.queue_probes(SESSION, probes(1, start=900))
    assert census.summary(SESSION)["refused"] == 89


def test_hold_probes_go_first_on_stock_conflict(tmp_path):
    for identity, first_use in ((ARLAND, "hold"), (EVERON, "post")):
        census = make(tmp_path / identity[1], identity)
        census.queue_probes(SESSION, probes(30) + probes(5, "hold", start=100))
        census.queue_probes(SESSION, probes(2, "hold", start=200))
        reply = upload(census, everon_rows(), identity=identity)
        uses = [use for _, use in keys(reply)]
        if first_use == "hold":
            assert uses[:7] == ["hold"] * 7 and uses[7:] == ["post"] * 17
            assert reply["probes"][0]["r"] == "30"
        else:
            assert uses == ["post"] * 24


def test_retried_probes_stay_behind_hold_probes_on_stock_conflict(tmp_path):
    for identity, expected in ((ARLAND, ["hold"] * 3 + ["post"] * 10), (EVERON, ["post"] * 10 + ["hold"] * 3)):
        census = make(tmp_path / identity[1], identity)
        rows = everon_rows()
        census.queue_probes(SESSION, probes(30))
        first = upload(census, rows, identity=identity)
        census.queue_probes(SESSION, probes(3, "hold", start=100))                # the starter's candidates arrive late
        answered = [verdict_row(s, u, 47) for s, u in keys(first)[:20]]
        census.accept_frame(verdicts(rows, answered, 1, identity=identity))
        census.accept_frame(header(rows, identity=identity))
        reply = census.accept_frame(header(rows, identity=identity))           # batch 1 closed; four posts retried
        assert reply["probe_seq"] == 2
        assert [use for _, use in keys(reply)] == expected


def test_one_site_may_be_asked_for_two_uses(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    site = probes(1)[0]
    census.queue_probes(SESSION, [site, Probe(site.site_id, site.x, site.z, "waypoint", 0)])
    reply = upload(census, rows)
    assert keys(reply) == [(site.site_id, "post"), (site.site_id, "waypoint")]
    census.accept_frame(verdicts(rows, [verdict_row(site.site_id, "post", 47),
                                        verdict_row(site.site_id, "waypoint", 47 + 1024)], 1))
    assert site.site_id in census.usable(SESSION, "post")
    assert site.site_id not in census.usable(SESSION, "waypoint")
    assert census.verdict(SESSION, site.site_id, "waypoint").flags == 47 + 1024


def test_verdict_rows_for_probes_never_asked_are_ignored(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    upload(census, rows)
    census.accept_frame(verdicts(rows, [verdict_row("cand_5555_5555", "post", 47)], 1))
    assert census.usable(SESSION, "post") == {} and census.summary(SESSION)["ignored"] == 1


def test_a_batch_numbered_below_core_moves_up_on_evidence(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    census.queue_probes(SESSION, probes(4))
    assert upload(census, rows)["probe_seq"] == 1
    assert census.accept_frame(verdicts(rows, [], 3, offset=120))["probe_seq"] == 1   # no row: no evidence
    stale = [verdict_row("cand_4242_4242", "post", 47)]                          # a row from an earlier life
    reply = census.accept_frame(verdicts(rows, stale, 3, offset=120))            # Core is answering batch 3
    assert reply["probe_seq"] == 4 and len(reply["probes"]) == 4
    assert census.summary(SESSION)["confirmed_seq"] == 3


def test_a_batch_without_any_answer_alternates_numbers_then_is_given_up(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    census.queue_probes(SESSION, probes(4))
    upload(census, rows)
    seen = []
    for _ in range(oc.MAX_IDLE * oc.MAX_STALLS + 2):
        reply = census.accept_frame(header(rows))
        seen.append(reply["probe_seq"])
    assert seen[:oc.MAX_IDLE - 1] == [1] * (oc.MAX_IDLE - 1)
    assert seen[oc.MAX_IDLE - 1:2 * oc.MAX_IDLE - 1] == [2] * oc.MAX_IDLE
    assert seen[2 * oc.MAX_IDLE - 1] == 1
    assert seen[-1] == 0
    summary = census.summary(SESSION)
    assert summary["stalled"] == 1 and summary["unanswered"] == 4
    assert not census.wants_pages(SESSION)


def test_probes_never_ride_a_page_reply(tmp_path):
    census = make(tmp_path)
    rows = everon_rows(200)
    census.queue_probes(SESSION, probes(5))
    for offset in (0, 48, 96, 144):
        assert census.accept_frame(page(rows, offset))["probes"] == []
    assert census.accept_frame(page(rows, 192))["probe_seq"] == 1


def test_wants_pages_until_complete_and_while_probes_wait(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    assert not census.wants_pages(SESSION_2)
    assert census.wants_pages(SESSION)
    upload(census, rows)
    assert not census.wants_pages(SESSION)
    census.queue_probes(SESSION, probes(1))
    assert census.wants_pages(SESSION)
    reply = census.accept_frame(header(rows))
    assert census.wants_pages(SESSION)                                           # in flight: sites 0 would strand it
    census.accept_frame(verdicts(rows, [verdict_row(*keys(reply)[0], 47)], 1))
    assert not census.wants_pages(SESSION)


def test_known_sites_and_the_probe_budget(tmp_path):
    census = make(tmp_path)
    census.queue_probes(SESSION, probes(3) + probes(2, "hold", start=10))
    assert census.known(SESSION) == {p.site_id for p in probes(3) + probes(2, "hold", start=10)}
    assert census.known(SESSION, "hold") == {p.site_id for p in probes(2, "hold", start=10)}
    assert census.known(SESSION_2) == set() and census.probe_budget(SESSION_2) == 0
    census.queue_probes(SESSION, ["not a probe", None])
    assert census.summary(SESSION)["ignored"] == 2


# ── The usable rules (contract 5.3) ──

def test_the_contract_flag_arithmetic():
    assert 47 == 1 + 2 + 4 + 8 + 32 and 303 == 47 + 256
    assert flags_usable(47, "post") and flags_usable(47, "waypoint")
    assert not flags_usable(303, "post")
    assert flags_usable(303, "vehicle")


@pytest.mark.parametrize("flags, use, expected", [
    (1 + 2 + 4 + 8 + 32, "post", True),
    (1 + 2 + 4 + 16 + 32, "post", True),                     # nav_unresolved: spawn and verify
    (1 + 2 + 4 + 32, "post", False),                         # neither 8 nor 16
    (2 + 4 + 8 + 32, "post", False),                         # out of bounds
    (1 + 4 + 8 + 32, "post", False),                         # not dry
    (1 + 2 + 8 + 32, "post", False),                         # too steep
    (1 + 2 + 4 + 8, "post", False),                          # no free space
    (47 + 64, "post", True),                                 # in a base radius is descriptive only
    (47 + 128, "post", False),
    (47 + 256, "post", False),
    (47 + 512, "post", False),
    (47 + 1024, "post", False),
    (47 + 2048, "post", True),                               # relocated
    (47 + 128, "waypoint", False),
    (1 + 2 + 4 + 8, "hold", True),                           # hold does not need free space
    (1 + 2 + 4 + 8 + 128, "hold", True),                     # the hold circle replaces bit 128
    (1 + 2 + 4 + 8 + 256, "hold", False),
    (1 + 2 + 4 + 8 + 512, "hold", False),
    (1 + 2 + 4 + 8 + 1024, "hold", False),
    (47 + 256 + 1024, "vehicle", True),
    (1 + 2 + 4 + 8, "vehicle", False),                       # 32 tested with a 3 m cylinder
    (47 + 128, "vehicle", False),
    (47 + 512, "vehicle", False),
    (47 + 256, "unknown_use", False),                        # an unknown use gets the strictest rule
    (-1, "post", False),
])
def test_flags_usable_per_use(flags, use, expected):
    assert flags_usable(flags, use) is expected


def test_the_hold_circle_is_measured_from_every_hq_capable_base(tmp_path):
    bases = [Verdict("base_hqnorth", "base", "game", *HQ_NORTH[:1], 37.8, HQ_NORTH[1], 150, 4096, "", "", 0)]
    assert not hold_circle_clear(HQ_NORTH[0] + 334.9, HQ_NORTH[1], 30, bases)
    assert hold_circle_clear(HQ_NORTH[0] + 335.0, HQ_NORTH[1], 30, bases)
    census = make(tmp_path)
    rows = everon_rows()
    census.queue_probes(SESSION, [Probe("obj_near_hq", HQ_NORTH[0] + 330, HQ_NORTH[1], "hold", 30),
                                  Probe("obj_clear", HQ_NORTH[0] + 400, HQ_NORTH[1], "hold", 30),
                                  Probe("obj_wide", HQ_NORTH[0] + 400, HQ_NORTH[1], "hold", 120)])
    reply = census.accept_frame(page(rows, 0))
    assert reply["probes"] == []
    reply = census.accept_frame(page(rows, 48))
    rows_back = [verdict_row("obj_near_hq", "hold", 15 + 128, x=HQ_NORTH[0] + 330, z=HQ_NORTH[1]),
                 verdict_row("obj_clear", "hold", 15, x=HQ_NORTH[0] + 400, z=HQ_NORTH[1]),
                 verdict_row("obj_wide", "hold", 15, x=HQ_NORTH[0] + 400, z=HQ_NORTH[1])]
    census.accept_frame(verdicts(rows, rows_back, 1))
    assert list(census.usable(SESSION, "hold")) == ["obj_clear"]
    assert census.usable(SESSION, "hold")["obj_clear"].r == 30


def test_unnamed_bases_keep_cores_position_ids(tmp_path):
    """Contract errata E1: a base whose entity has no name is ``base_<x>_<z>`` in whole metres,
    built by Core. The mirror takes Core's ids as they are (it never rebuilds one), so an unnamed
    HQ-capable base is listed, looked up and measured for the hold circle like a named one."""
    rows = sorted([row("base_2595_5385", "base", 2595.4, 5384.6, r=150, flags=4096),
                   row("base_hqsouth", "base", *HQ_SOUTH, r=150, flags=4096),
                   row("base_1000_1000", "base", 999.5, 1000.4, r=100, flags=8192),
                   row("nsp_2094_5435", "native_spawn", 2094.0, 5435.0)], key=lambda item: item["site_id"])
    census = make(tmp_path, ARLAND)
    census.queue_probes(SESSION, [Probe("obj_e_near", 2595.4 + 330, 5384.6, "hold", 30),
                                  Probe("obj_e_clear", 2595.4 + 340, 5384.6, "hold", 30)])
    reply = upload(census, rows, identity=ARLAND)
    assert census.complete(SESSION) and census.digest(SESSION) == digest_of(rows)
    census.accept_frame(verdicts(rows, [verdict_row(s, u, 15, x=2595.4 + (330 if s == "obj_e_near" else 340),
                                                    z=5384.6) for s, u in keys(reply)], 1, identity=ARLAND))
    assert [base.site_id for base in census.bases(SESSION)] == ["base_1000_1000", "base_2595_5385", "base_hqsouth"]
    assert census.verdict(SESSION, "base_2595_5385").flags == 4096
    assert list(census.usable(SESSION, "hold")) == ["obj_e_clear"]


def test_a_hold_needs_the_complete_census(tmp_path):
    census = make(tmp_path)
    rows = everon_rows(30)
    census.queue_probes(SESSION, probes(1, "hold"))
    reply = census.accept_frame(page(rows, 0, digest=0))                         # all rows held, digest unknown
    census.accept_frame(verdicts(rows, [verdict_row(*keys(reply)[0], 15)], 1, digest=0))
    assert census.usable(SESSION, "hold") == {}
    census.accept_frame(header(rows))
    assert list(census.usable(SESSION, "hold")) == [keys(reply)[0][0]]


def test_a_reason_or_an_enumerated_row_is_never_usable():
    good = Verdict("cand_1_2", "probe", "probe", 1.0, 2.0, 3.0, 0, 47, "", "post", 0)
    assert is_usable(good)
    assert not is_usable(Verdict("cand_1_2", "probe", "probe", 1.0, 2.0, 3.0, 0, 47, "site_hazard", "post", 0))
    assert not is_usable(Verdict("base_hqnorth", "base", "game", 1.0, 2.0, 3.0, 150, 47, "", "post", 0))
    assert not is_usable(Verdict("cand_1_2", "probe", "probe", 1.0, 2.0, 3.0, 0, 47, "", "", 0))


def test_usable_is_exact_use_and_sorted(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    asked = list(reversed(probes(6)))
    census.queue_probes(SESSION, asked)
    reply = upload(census, rows)
    census.accept_frame(verdicts(rows, [verdict_row(s, u, 47) for s, u in keys(reply)], 1))
    usable = census.usable(SESSION, "post")
    assert list(usable) == sorted(usable) and len(usable) == 6
    assert census.usable(SESSION, "waypoint") == {} and census.usable(SESSION, "vehicle") == {}
    assert census.usable(SESSION, "nonsense") == {} and census.usable(SESSION_2, "post") == {}
    sample = usable[asked[0].site_id]
    assert (sample.kind, sample.src, sample.use, sample.y) == ("probe", "probe", "post", 55.0)


# ── Queries ──

def test_bases_side_operation_sites_and_lookups(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    assert census.bases(SESSION) == [] and census.side_op_sites(SESSION) == {}
    upload(census, rows)
    bases = census.bases(SESSION)
    assert [base.site_id for base in bases] == sorted(base.site_id for base in bases) and len(bases) == 13
    north = census.verdict(SESSION, "base_hqnorth")
    assert (north.kind, north.x, north.z, north.r, north.flags, north.y) == ("base", 1293.5, 6025.0, 150, 4096, 37.8)
    assert census.side_op_sites(SESSION) == {"sop_sawmill_resupply_delivery": (3900.0, 3000.0, 45.0),
                                             "sop_sawmill_resupply_pickup": (3120.0, 4410.0, 60.0)}
    assert census.verdict(SESSION, "post_longhill_road").kind == "post_authored"
    assert census.verdict(SESSION, "base_hqnorth", "post") is None
    assert census.verdict(SESSION, "nowhere") is None and census.verdict(SESSION_2, "base_hqnorth") is None
    summary = census.summary(SESSION)
    assert (summary["bases"], summary["side_ops"], summary["authored_posts"]) == (13, 2, 1)
    assert summary["native_spawns"] + summary["anchors"] + 16 == 96


def test_the_summary_is_flat_scalars(tmp_path):
    census = make(tmp_path)
    for summary in (census.summary(SESSION), census.summary(SESSION_2)):
        assert all(isinstance(value, (str, int, bool)) for value in summary.values())
    assert set(census.summary(SESSION)) == set(census.summary(SESSION_2))


# ── Relay Rush keep-clear circles ──

def test_relay_rush_active_points_become_150_m_keep_clear_circles(tmp_path):
    census = make(tmp_path, RELAY)
    report = [{"anchor_id": "relay-alpha", "position": [5120.4, 31.0, 3201.06], "anchor_type": "neutral_base"},
              {"anchor_id": "relay-bravo", "position": [6200.0, 12.0, 4100.0]},
              {"anchor_id": "relay-broken", "position": [float("nan"), 0.0, 1.0]},
              {"anchor_id": "relay-short", "position": [1.0]}, "junk",
              {"anchor_id": "relay-too-large", "position": [10 ** 1000, 0.0, 3.0]},
              {"anchor_id": "relay-default", "position": [0.0, 0.0, 0.0]},             # the model's default
              {"anchor_id": "relay-origin", "position": [0.6, 40.0, -0.9]}]
    points = relay_anchor_points(report)
    assert points == [(5120.4, 3201.06), (6200.0, 4100.0)]
    census.observe_relay_anchors(SESSION, points)
    census.observe_relay_anchors(SESSION, [(5120.7, 3201.4), (6200.0, 4100.0)])   # the same points again
    zones = census.keep_clear(SESSION)
    assert zones == [Zone("keep_clear", 5120.4, 3201.1, 150), Zone("keep_clear", 6200.0, 4100.0, 150)]
    assert zones[0].wire() == {"kind": "keep_clear", "pos": "5120.4,3201.1", "r": "150"}
    census.observe_relay_anchors(SESSION, [(5140.0, 3201.1)])                     # a distinct point 20 m away
    zones = census.keep_clear(SESSION)
    assert [(zone.x, zone.z) for zone in zones] == [(5120.4, 3201.1), (5140.0, 3201.1), (6200.0, 4100.0)]
    assert census.summary(SESSION)["keep_clear"] == 3
    restarted = make(tmp_path, RELAY)
    assert restarted.keep_clear(SESSION) == zones


def test_spawn_anchors_off_relay_rush_are_not_circles(tmp_path):
    census = make(tmp_path)
    census.observe_relay_anchors(SESSION, [(2210.0, 5300.0)])
    assert census.keep_clear(SESSION) == [] and census.keep_clear(SESSION_2) == []
    assert relay_anchor_points(None) == [] and relay_anchor_points({"position": [1, 2, 3]}) == []


def test_relay_rush_circles_are_bounded(tmp_path):
    census = make(tmp_path, RELAY)
    census.observe_relay_anchors(SESSION, [(100.0 * index, 50.0) for index in range(80)] + [(1e9, 0.0), "x"])
    assert len(census.keep_clear(SESSION)) == oc.MAX_ANCHORS


# ── Core's end of the loop ──

def default_judge(probe: dict) -> tuple[int, str]:
    if probe["site_id"].endswith("_native"):
        return 303, "native_spawn"
    return 47, ""


class CoreDouble:
    """Core's end of the sites loop as ``GM_SiteCensus`` implements it: pages start at the server's
    cursor; a reply acknowledges the frame in flight; a batch numbered one above the last answered
    is taken only while no batch is active, a lower number is answered from memory and a higher one
    ignored; probes past Core's own cap are dropped without a row; a loop that ended is re-opened
    with a header-only frame. With ``reopen_header`` it also sends the game runtime's own
    header-only frame whenever the loop re-opens and nothing else is ready, even while probes are
    still being validated (``GM_CoreRuntime.NextSitesFrame``)."""

    def __init__(self, rows, *, identity=EVERON, instance=INSTANCE, session=SESSION, judge=default_judge,
                 per_tick=5, new_cap=512, reopen_header=False):
        self.rows = rows
        self.ident = {"version": 1, "instance": instance, "session_id": session, "terrain_id": identity[0],
                      "scenario_id": identity[1]}
        self.digest = digest_of(rows)
        self.judge, self.per_tick, self.new_cap = judge, per_tick, new_cap
        self.next_offset = 0
        self.last = 0
        self.active = 0
        self.queue: list = []
        self.outbox: list = []
        self.memory: dict = {}
        self.new = 0
        self.sent = 0
        self.loop_ended = False
        self.in_flight = None
        self.ignored = 0
        self.max_offset = 0
        self.max_probes = 0
        self.batches: list[list] = []
        self.pages = 0
        self.reopen_header = reopen_header
        self.reopening = False
        self.reopen_headers = 0

    def reopen(self):
        self.reopening = True

    def tick(self):
        for _ in range(min(self.per_tick, len(self.queue))):
            key, probe, seq = self.queue.pop(0)
            flags, reason = self.judge(probe)
            x, z = (float(part) for part in probe["pos"].split(","))
            verdict = row(key[0], "probe", x, z, src="probe", flags=flags, reason=reason, use=key[1], y=60.0)
            self.memory[key] = verdict
            self.outbox.append((verdict, seq))

    def frame(self):
        sent = self._frame()
        if sent is None and self.reopen_header and self.reopening:
            self.in_flight = ("header", 0)
            self.reopen_headers += 1
            sent = {**self.ident, "digest": self.digest, "enumerated": len(self.rows), "offset": -1, "probe_seq": 0,
                    "sites": []}
        if sent is not None:
            self.reopening = False
        return sent

    def _frame(self):
        base = {**self.ident, "digest": self.digest, "enumerated": len(self.rows)}
        if self.next_offset >= 0:
            start = min(self.next_offset, len(self.rows))
            sites = self.rows[start:start + 48]
            self.in_flight = ("page", len(sites))
            self.pages += 1
            return {**base, "offset": start, "probe_seq": 0, "sites": sites}
        if self.outbox:
            seq = self.outbox[0][1]
            sites = []
            for verdict, tagged in self.outbox:
                if tagged != seq or len(sites) >= 48:
                    break
                sites.append(verdict)
            offset = len(self.rows) + self.sent
            self.max_offset = max(self.max_offset, offset)
            self.in_flight = ("verdicts", len(sites))
            return {**base, "offset": offset, "probe_seq": seq, "sites": sites}
        if self.loop_ended:
            self.in_flight = ("header", 0)
            return {**base, "offset": -1, "probe_seq": 0, "sites": []}
        return None

    def lost(self):
        self.in_flight = None

    def reply(self, reply):
        if self.in_flight and self.in_flight[0] == "verdicts":
            del self.outbox[:self.in_flight[1]]
            self.sent += self.in_flight[1]
        self.in_flight = None
        following = reply["next_offset"]
        self.next_offset = -1 if following >= len(self.rows) else following
        self._done()
        self.max_probes = max(self.max_probes, len(reply["probes"]))
        if reply["probe_seq"] > 0 and reply["probes"]:
            self._batch(reply["probe_seq"], reply["probes"])
        self._done()
        self.loop_ended = self.next_offset == -1 and not self.queue and not self.outbox

    def _batch(self, seq, asked):
        if seq == self.active:
            return
        if seq <= self.last:
            for probe in asked[:24]:
                known = self.memory.get((probe["site_id"], probe["use"]))
                if known is not None and not any(item is known and tag == seq for item, tag in self.outbox):
                    self.outbox.append((known, seq))
            return
        if seq != self.last + 1 or self.active:
            self.ignored += 1
            return
        self.active = seq
        self.batches.append([(probe["site_id"], probe["use"]) for probe in asked])
        seen = set()
        for probe in asked[:24]:
            key = (probe["site_id"], probe["use"])
            if key in seen:
                continue
            seen.add(key)
            if key in self.memory:
                self.outbox.append((self.memory[key], seq))
            elif self.new < self.new_cap:
                self.new += 1
                self.queue.append((key, probe, seq))

    def _done(self):
        if not self.active:
            return
        if any(tag == self.active for _, _, tag in self.queue) or any(tag == self.active for _, tag in self.outbox):
            return
        self.last, self.active = self.active, 0


def drive(census, core, *, session=SESSION, steps=20000, lose=lambda step: False, swap=None,
          close=lambda step: False, slow=1):
    """Run the loop the way Core's bridge does: a full report whose sync carries ``sites: 1``
    re-opens it; a reply with ``next_offset: -1``, no probes and nothing pending ends it.
    ``close`` closes the loop between frames (a kill switch, a failed header frame); ``slow``
    validates only every ``slow`` steps (navmesh tile waits)."""
    open_loop = False
    for step in range(steps):
        if swap is not None:
            census = swap(step, census) or census
        if step % slow == 0:
            core.tick()
        if open_loop and core.in_flight is None and close(step):
            open_loop = False
        if not open_loop:
            if not census.wants_pages(session):
                # Core may still hold the last verdict frame unacknowledged (its reply was lost);
                # the census already has those rows, and the next reply acknowledges them.
                if not core.queue and all(census.verdict(session, item["site_id"], item["use"]) is not None
                                          for item, _ in core.outbox):
                    return census, step
                continue
            open_loop = True
            core.reopen()
        sent = core.frame()
        if sent is None:
            continue
        # A generated frame is valid. Only the explicit hooks model a transport failure;
        # do not hide a real middleware rejection by silently reconnecting the double.
        reply = census.accept_frame(sent)
        wire.assert_game_readable(reply)
        assert set(reply) == {"next_offset", "probe_seq", "probes"}
        if lose(step):
            core.lost()
            open_loop = False
            continue
        core.reply(reply)
        if core.loop_ended:
            open_loop = False
    raise AssertionError("the sites loop did not terminate")


def test_core_double_census_and_150_probes(tmp_path):
    rows = everon_rows()
    census = make(tmp_path)
    asked = probes(140) + probes(10, "post", start=500)
    asked = [Probe(p.site_id + ("_native" if index % 10 == 0 else ""), p.x, p.z, p.use, p.r)
             for index, p in enumerate(asked)]
    census.queue_probes(SESSION, asked)
    core = CoreDouble(rows)
    census, steps = drive(census, core)
    assert census.complete(SESSION) and census.digest(SESSION) == core.digest
    assert core.new == 150 and core.ignored == 0 and core.max_probes <= 24
    assert len(census.usable(SESSION, "post")) == 135
    summary = census.summary(SESSION)
    assert (summary["verdicts"], summary["unanswered"], summary["queued"], summary["in_flight"]) == (150, 0, 0, 0)
    assert core.pages == 2


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5])
def test_core_double_with_lost_replies(tmp_path, seed):
    rng = random.Random(seed)
    rows = everon_rows(130)
    census = make(tmp_path)
    census.queue_probes(SESSION, probes(100))
    core = CoreDouble(rows, per_tick=3)
    census, _ = drive(census, core, lose=lambda step: rng.random() < 0.25)
    assert census.complete(SESSION)
    assert len(census.usable(SESSION, "post")) == 100
    assert census.summary(SESSION)["unanswered"] == 0 and core.new == 100


@pytest.mark.parametrize("keep_mirror", [True, False])
@pytest.mark.parametrize("at", [3, 40, 90])
def test_core_double_middleware_restart(tmp_path, keep_mirror, at):
    rows = everon_rows()
    census = make(tmp_path)
    asked = probes(120)
    census.queue_probes(SESSION, asked)
    core = CoreDouble(rows, per_tick=2)

    def swap(step, current):
        if step != at:
            return None
        if not keep_mirror:
            current.path_for(*EVERON).unlink(missing_ok=True)
        fresh = make(tmp_path)
        fresh.queue_probes(SESSION, asked)                    # the exchange asks for its candidates again
        return fresh

    census, _ = drive(census, core, swap=swap)
    assert census.complete(SESSION)
    assert len(census.usable(SESSION, "post")) == 120
    assert core.new == 120                                     # nothing validated twice by Core


def test_total_mirror_loss_with_disjoint_candidates_stalls_cleanly(tmp_path):
    rows = everon_rows()
    census = make(tmp_path)
    census.queue_probes(SESSION, probes(72))
    core = CoreDouble(rows)
    census, _ = drive(census, core)
    assert core.last == 3 and not core.outbox
    census.path_for(*EVERON).unlink()
    restarted = make(tmp_path)
    restarted.queue_probes(SESSION, probes(6, start=200))
    restarted, _ = drive(restarted, core)
    # A header-only frame has no Core counter and these probes cannot solicit cached rows.
    # Fail boundedly rather than claim a verdict or keep the sites loop open forever.
    summary = restarted.summary(SESSION)
    assert restarted.complete(SESSION) and core.new == 72
    assert (summary["confirmed_seq"], summary["unanswered"], summary["stalled"]) == (0, 6, 1)
    assert not restarted.wants_pages(SESSION)


def test_core_double_600_probes(tmp_path):
    rows = everon_rows()
    census = make(tmp_path)
    census.queue_probes(SESSION, probes(600))
    core = CoreDouble(rows, per_tick=8)
    census, _ = drive(census, core)
    summary = census.summary(SESSION)
    assert (summary["new_probes"], summary["refused"], summary["verdicts"]) == (512, 88, 512)
    assert core.new == 512 and core.ignored == 0


def test_core_double_when_core_reaches_its_own_cap_first(tmp_path):
    rows = everon_rows()
    census = make(tmp_path)
    census.queue_probes(SESSION, probes(30))
    core = CoreDouble(rows, new_cap=10)
    census, _ = drive(census, core)
    summary = census.summary(SESSION)
    assert summary["verdicts"] == 10 and summary["unanswered"] == 20
    assert summary["queued"] == 0 and summary["in_flight"] == 0
    assert not census.wants_pages(SESSION)


def test_core_double_holds_first_on_arland(tmp_path):
    rows = everon_rows(160)
    census = make(tmp_path, ARLAND)
    census.queue_probes(SESSION, probes(40))
    census.queue_probes(SESSION, probes(6, "hold", start=300))
    core = CoreDouble(rows, identity=ARLAND)
    census, _ = drive(census, core)
    assert [use for _, use in core.batches[0][:6]] == ["hold"] * 6
    assert census.summary(SESSION)["verdicts"] == 46


def test_core_double_new_world_reuses_the_mirror(tmp_path):
    rows = everon_rows(300)
    census = make(tmp_path)
    census, _ = drive(census, CoreDouble(rows))
    census.pair(INSTANCE_2, SESSION_2, *EVERON)
    census.retire(SESSION)
    census.queue_probes(SESSION_2, probes(10))
    core = CoreDouble(rows, instance=INSTANCE_2, session=SESSION_2)
    census, _ = drive(census, core, session=SESSION_2)
    assert core.pages == 1 and census.complete(SESSION_2) and len(census.usable(SESSION_2, "post")) == 10


def test_core_double_through_a_large_upload(tmp_path):
    rows = everon_rows(1000)
    census = make(tmp_path, ARLAND)
    census.queue_probes(SESSION, probes(200))
    core = CoreDouble(rows, identity=ARLAND, per_tick=8)
    census, _ = drive(census, core)
    assert core.max_offset > wire.MAX_ENUMERATED                                  # errata E5: the cursor passes 1,024
    assert census.summary(SESSION)["verdicts"] == 200


@pytest.mark.parametrize("seed", range(1, 9))
def test_core_double_reopen_headers_while_core_still_validates(tmp_path, seed):
    """The game runtime sends its own header-only frame whenever the loop re-opens with nothing
    else ready, also while probes are still being validated. Lost replies and loop closes during
    slow validation must not lose a verdict, stall a batch or leave rows stranded in Core."""
    rng = random.Random(seed)
    rows = everon_rows(130)
    census = make(tmp_path)
    census.queue_probes(SESSION, probes(100))
    core = CoreDouble(rows, per_tick=1, reopen_header=True)
    census, _ = drive(census, core, steps=40000, slow=8, lose=lambda step: rng.random() < 0.25,
                      close=lambda step: rng.random() < 0.25)
    summary = census.summary(SESSION)
    assert core.reopen_headers > 20                                               # the case was exercised
    assert (summary["verdicts"], summary["unanswered"], summary["stalled"]) == (100, 0, 0)
    assert len(census.usable(SESSION, "post")) == 100 and core.new == 100     # nothing validated twice
    # Core may still hold the last verdict row whose reply was lost (sites: 0 stopped the loop);
    # the census has it, and the next batch is taken once that row is acknowledged.
    assert not core.queue and all(census.verdict(SESSION, item["site_id"], item["use"]) is not None
                                  for item, _ in core.outbox)
    census.queue_probes(SESSION, probes(30, start=400))
    census, _ = drive(census, core, steps=40000, slow=8, lose=lambda step: rng.random() < 0.25,
                      close=lambda step: rng.random() < 0.25)
    summary = census.summary(SESSION)
    assert (summary["verdicts"], summary["unanswered"], summary["stalled"]) == (130, 0, 0) and core.new == 130


def test_a_header_while_core_still_validates_keeps_the_started_batch(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    census.queue_probes(SESSION, probes(30))
    first = upload(census, rows)
    batch = keys(first)
    offset = 96
    for index in range(0, 24, 3):                    # Core answers three at a time; its loop re-opens between
        part = [verdict_row(s, u, 47) for s, u in batch[index:index + 3]]
        assert census.accept_frame(verdicts(rows, part, 1, offset=offset))["probes"] == [] or index == 21
        offset += 3
        if index < 21:
            assert census.accept_frame(header(rows))["probes"] == []              # never closed, never re-asked
    summary = census.summary(SESSION)
    assert summary["verdicts"] == 24 and summary["unanswered"] == 0 and summary["probe_seq"] == 2
    assert all(count == 0 for count in census._sessions[SESSION].retries.values())


def test_rows_of_an_earlier_batch_are_not_a_stall_of_the_next(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    census.queue_probes(SESSION, probes(30))
    first = upload(census, rows)
    batch = keys(first)
    census.accept_frame(verdicts(rows, [verdict_row(*batch[0], 47)], 1))
    census.accept_frame(header(rows))
    reply = census.accept_frame(header(rows))       # closed on idle: the 23 missing probes are asked again as batch 2
    assert reply["probe_seq"] == 2 and keys(reply)[:23] == batch[1:]
    offset = 97
    for key in batch[1:]:                           # Core was still validating batch 1: it ignores batch 2 meanwhile
        for _ in range(oc.MAX_IDLE - 1):
            assert census.accept_frame(header(rows))["probe_seq"] == 2
        census.accept_frame(verdicts(rows, [verdict_row(*key, 47)], 1, offset=offset))
        offset += 1
    summary = census.summary(SESSION)
    assert summary["stalled"] == 0 and summary["unanswered"] == 0 and summary["verdicts"] == 24
    reply = census.accept_frame(header(rows))
    assert reply["probe_seq"] == 2 and keys(reply) == [(probes(30)[24].site_id, "post")]   # only the unanswered one


def test_a_verdict_after_a_given_up_probe_counts_as_answered(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    census.queue_probes(SESSION, probes(4))
    first = upload(census, rows)
    for _ in range(oc.MAX_IDLE * oc.MAX_STALLS):
        census.accept_frame(header(rows))
    assert census.summary(SESSION)["unanswered"] == 4 and census.summary(SESSION)["stalled"] == 1
    late = [verdict_row(s, u, 47) for s, u in keys(first)[:3]]                  # Core delivers after all
    census.accept_frame(verdicts(rows, late, 1))
    summary = census.summary(SESSION)
    assert summary["unanswered"] == 1 and summary["verdicts"] == 3 and len(census.usable(SESSION, "post")) == 3
    restarted = make(tmp_path)
    assert restarted.summary(SESSION)["unanswered"] == 1


def test_a_refused_page_keeps_nothing(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    census.accept_frame(page(rows, 0))
    bad = page(rows, 48)
    bad["sites"][5] = dict(rows[3])                                               # a site already held, mid-page
    with pytest.raises(CensusError) as error:
        census.accept_frame(bad)
    assert error.value.status == 422
    assert census.summary(SESSION)["rows"] == 48
    assert census.accept_frame(header(rows))["next_offset"] == 48                # the cursor did not move
    twice = page(rows, 48)
    twice["sites"][7] = {**twice["sites"][6], "use": "post"}                     # one site twice among new rows
    with pytest.raises(CensusError):
        census.accept_frame(twice)
    assert census.summary(SESSION)["rows"] == 48
    assert census.accept_frame(page(rows, 48))["next_offset"] == -1 and census.complete(SESSION)


def test_enum_overlap_must_be_an_exact_replay_and_a_refusal_keeps_the_header(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    census.accept_frame(page(rows, 0))
    before = census.summary(SESSION)
    changed = frame([{**rows[47], "x": rows[47]["x"] + 1}, rows[48]], 47,
                    enumerated=len(rows), digest=digest_of(rows))
    with pytest.raises(CensusError, match="changed a held row"):
        census.accept_frame(changed)
    wrong_header = frame([rows[1], rows[0]], 0, enumerated=len(rows) + 1, digest=digest_of(rows) + 1)
    with pytest.raises(CensusError, match="ASCII"):
        census.accept_frame(wrong_header)
    assert census.summary(SESSION) == before
    across_boundary = frame([rows[1]], 48, enumerated=len(rows), digest=digest_of(rows))
    with pytest.raises(CensusError, match="Duplicate"):
        census.accept_frame(across_boundary)
    assert census.accept_frame(page(rows, 48))["next_offset"] == -1


@pytest.mark.parametrize("failure", ["offset", "zero-seq", "game-source", "enum-seq", "enum-use", "header-seq"])
def test_malformed_frame_roles_leave_the_accepted_state_unchanged(tmp_path, failure):
    census = make(tmp_path)
    rows = everon_rows()
    census.queue_probes(SESSION, probes(1))
    reply = upload(census, rows)
    answer = verdict_row(*keys(reply)[0], 47)
    bad = verdicts(rows, [answer], 1)
    if failure == "offset":
        bad["offset"] = len(rows) - 1
    elif failure == "zero-seq":
        bad["probe_seq"] = 0
    elif failure == "game-source":
        answer["src"] = "game"
    elif failure == "enum-seq":
        bad = page(rows, 0, probe_seq=1)
    elif failure == "enum-use":
        bad = page(rows, 0)
        bad["sites"][0] = {**rows[0], "use": "post"}
    else:
        bad = header(rows, probe_seq=1)
    before = census.summary(SESSION)
    with pytest.raises(CensusError) as error:
        census.accept_frame(bad)
    assert error.value.status == 422
    assert census.summary(SESSION) == before


def test_mutated_wire_model_must_still_pass_frame_validation(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    parsed = parse_frame(page(rows, 0))
    parsed.sites[1] = parsed.sites[0]
    with pytest.raises(CensusError) as error:
        census.accept_frame(parsed)
    assert error.value.status == 422 and census.summary(SESSION)["state"] == "waiting"
    with pytest.raises(CensusError) as error:
        parse_frame(chr(0xD800))
    assert error.value.status == 422


def test_repeated_verdict_cannot_overwrite_static_result_or_the_asked_radius(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    asked = Probe("obj_e_hold", 2000.0, 6025.0, "hold", 50)
    census.queue_probes(SESSION, [asked])
    assert upload(census, rows)["probe_seq"] == 1
    # At 330 m the reply's r=1 would pass; the actual asked circle needs 355 m.
    answer = verdict_row(asked.site_id, "hold", 15, x=HQ_NORTH[0] + 330, z=HQ_NORTH[1], r=1)
    census.accept_frame(verdicts(rows, [answer], 1))
    original = census.verdict(SESSION, asked.site_id, "hold")
    assert original.r == 50 and not census.usable(SESSION, "hold")
    before = census.summary(SESSION)
    persisted = census.path_for(*EVERON).read_bytes()
    duplicate = {**answer, "x": answer["x"] + 70}
    assert census.accept_frame(verdicts(rows, [answer], 1))["probes"] == []
    assert census.accept_frame(verdicts(rows, [duplicate], 1))["probes"] == []
    assert census.summary(SESSION) == before and census.path_for(*EVERON).read_bytes() == persisted
    restarted = make(tmp_path)
    assert restarted.verdict(SESSION, asked.site_id, "hold") == original
    assert not restarted.usable(SESSION, "hold")


def test_unknown_verdict_source_does_not_become_batch_evidence(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    census.queue_probes(SESSION, probes(1))
    reply = upload(census, rows)
    row_ = verdict_row(*keys(reply)[0], 47)
    census.accept_frame(verdicts(rows, [{**row_, "src": "future"}], 10))
    assert census.summary(SESSION)["confirmed_seq"] == 0
    assert not census.usable(SESSION, "post")
    census.accept_frame(verdicts(rows, [row_], 1, offset=97))
    assert len(census.usable(SESSION, "post")) == 1


def test_a_forged_probe_seq_cannot_overflow_the_batch_number(tmp_path):
    census = make(tmp_path)
    rows = everon_rows()
    census.queue_probes(SESSION, probes(30))
    first = upload(census, rows)
    forged = [verdict_row(*keys(first)[0], 47)]
    census.accept_frame(verdicts(rows, forged, wire.INT32_MAX))
    reply = census.accept_frame(verdicts(rows, [verdict_row(s, u, 47) for s, u in keys(first)[1:]], 1, offset=97))
    wire.assert_game_readable(reply)
    assert reply["probe_seq"] == 2 and len(reply["probes"]) == 6
    assert census.summary(SESSION)["queued"] == 0 and census.summary(SESSION)["unanswered"] == 0


# ── Hygiene ──

def test_the_module_loads_no_model_server_or_network_code():
    script = ("import sys, opening_census; "
              "bad = sorted(m for m in sys.modules if m.split('.')[0] in "
              "{'server', 'agents', 'openai', 'anthropic', 'httpx', 'requests', 'aiohttp', 'urllib3', 'socket'}); "
              "print(','.join(bad))")
    result = subprocess.run([sys.executable, "-B", "-c", script], cwd=HERE, capture_output=True, text=True,
                            timeout=60, check=True)
    assert result.stdout.strip() in ("", "socket")
    tree = ast.parse((HERE / "opening_census.py").read_text(encoding="utf-8"))
    imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                for alias in node.names}
    imported |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                 and node.module}
    assert imported <= {"__future__", "json", "logging", "math", "re", "dataclasses", "pathlib", "typing",
                        "pydantic", "opening_wire"}


def test_the_frozen_verdict_shape():
    names = [item for item in Verdict.__dataclass_fields__]
    assert names == ["site_id", "kind", "src", "x", "y", "z", "r", "flags", "reason", "use", "off"]
    with pytest.raises(Exception):
        Verdict("a_b", "probe", "probe", 0.0, 0.0, 0.0, 0, 0, "", "post", 0).x = 1.0
    assert CensusError(409, "x").status == 409


def test_accept_frame_raises_only_census_errors(tmp_path):
    census = make(tmp_path)
    rng = random.Random(7)
    rows = everon_rows()
    census.queue_probes(SESSION, probes(30))
    for _ in range(400):
        candidate = page(rows, rng.choice([0, 48, 96]))
        mutation = rng.randrange(6)
        if mutation == 0:
            candidate["offset"] = rng.randrange(-1, 2000)
        elif mutation == 1:
            candidate["digest"] = rng.randrange(0, 2 ** 31)
        elif mutation == 2:
            candidate["sites"] = [verdict_row(f"cand_{rng.randrange(10)}_x", rng.choice(["post", "hold", "zz"]), 47)]
            candidate["probe_seq"] = rng.randrange(0, 5)
            candidate["offset"] = rng.randrange(96, 200)
        elif mutation == 3:
            candidate["enumerated"] = rng.randrange(0, 1100)
        elif mutation == 4:
            candidate["sites"] = candidate["sites"][::-1]
        try:
            reply = census.accept_frame(candidate)
        except CensusError as error:
            assert error.status in (409, 413, 422)
            continue
        wire.assert_game_readable(reply)
