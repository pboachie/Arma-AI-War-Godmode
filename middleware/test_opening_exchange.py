"""Offline exchange contract checks with real files, census, atlas and learner."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from copy import deepcopy
from dataclasses import astuple, replace
from pathlib import Path
from tempfile import NamedTemporaryFile

import pytest

import opening_exchange as exchange
import opening_profiles as profiles
import opening_wire as wire
from opening_census import CensusError, OpeningCensus
from opening_learner import OpeningLearner, decode_frames, wire_plan_signature
from opening_planner import OpeningPlan, PlanRefusal
from terrain_atlas import PrivateData, load_atlas
from test_opening_profiles import ARLAND, EVERON, RELAY_RUSH, SESSION, opening, post, runtime, side_ops


PICKUP = "2af4ea90-f0a5-4862-b761-19417c4a0bc4"
NEXT_PICKUP = "11111111-2222-4333-8444-555555555555"
NEXT_SESSION = "core_" + NEXT_PICKUP
OLD = {"commands": [], "narrative_broadcast": "", "weather_command": "", "time_override": -1}
UNKNOWN_ID = "a" * 32


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temporary = Path(f.name)
        f.write(json.dumps(data, sort_keys=True).encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return True


def action(result):
    return (result.sync or {}).get("action")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    profiles.reset_memory()
    monkeypatch.setenv("LLM_PROVIDER", "disabled")
    # No provider import, client or network is needed by the readiness lane.
    def fail(*args, **kwargs):
        pytest.fail("readiness used a network socket")
    monkeypatch.setattr("socket.create_connection", fail)
    yield
    profiles.reset_memory()


class Peer:
    def __init__(self, root, scenario=EVERON, *, mode="maintain", writer=write, private=None, learning="on"):
        self.root, self.scenario, self.wall = root, scenario, 1770000000.0
        self.sid, self.pickup, self.seq, self.writer = SESSION, PICKUP, 0, writer
        self.rt, self.op = runtime(scenario), opening(scenario, posts=[])
        atlas = load_atlas(scenario[0])
        self.atlas = atlas
        self.draw = "E" if scenario == ARLAND else "us_north"
        d = atlas.draw(self.draw)
        self.bases = [atlas.base(key) for key in (d.us_hq, d.enemy_hq)]
        self.rt["facts"].update(hq_us=self.bases[0].game_id, hq_ussr=self.bases[1].game_id)
        self.rt["bases"] = [dict(site_id=b.game_id, owner=f, spawn=f == "us")
                            for b, f in zip(self.bases, ("us", "ussr"))]
        faction = self.rt["facts"]["post_faction"]
        self.rt["forces"] = [{"force": k, "heads": v[faction]} for k, v in atlas.forces().items()
                             if v[faction] is not None]
        self.rt["limits"] = dict(max_rows=24, max_soldiers=60, max_waypoints=6, max_alternates=2,
                                 max_probes=512, max_zones=64)
        self.rt["armed"] = False
        self.op["revision"] = 0
        self.op["ack"].update(operation_id="", revision=0, status="", reason="")
        self.op["policy"].update(policy_id="", keeper="none", ledger="observe", zones=0)
        self.op["plan"].update(plan_id="", source="none", us_hq="", objective_site="")
        self.op["census"].update(digest=0, complete=False, enumerated=0, verdicts=0, usable=0, pending=0)
        self.op["episode"]["seq"] = 0
        self.private = private or PrivateData()
        self.learning = learning
        self.reopen(mode=mode)

    def reopen(self, mode="maintain"):
        self.census = OpeningCensus(self.root, read, self.writer)
        self.learner = OpeningLearner(self.root, read, self.writer, mode=self.learning)
        self.ex = exchange.OpeningExchange(self.root, read, self.writer, mode=mode, ledger_mode="guard",
            late_scale=False, clear_wire=False, census=self.census, learner=self.learner,
            private_loader=lambda *args: self.private, clock=lambda: self.wall)

    def observe(self, *, advance=1, no_opening=False, hello=False, flagged=True, order=None, **extra):
        self.wall += advance
        self.seq += 1
        rt = dict(self.rt, session_id=self.sid, stage="hello" if hello else "full")
        op = dict(self.op, session_id=self.sid)
        rt = wire.parse_core_runtime(rt)
        op = wire.parse_core_opening(op)
        assert rt is not None and op is not None
        return self.ex.observe(rt, None if no_opening or hello else op, flagged=flagged, instance_id=self.pickup,
            player_positions=[(23456.7891, 87654.1245)], dynamic_world_session="dw_demo",
            director_content=extra.pop("director_content", []), report_order=self.seq if order is None else order,
            now=self.wall, **extra)

    def frame(self, offset, rows=(), seq=0, **changes):
        return dict(version=1, instance=self.pickup, session_id=self.sid,
                    terrain_id=self.scenario[0], scenario_id=self.scenario[1],
                    digest=self.op["census"]["digest"], enumerated=self.op["census"]["enumerated"],
                    offset=offset, probe_seq=seq, sites=list(rows), **changes)

    def enumerate(self, additional=()):
        bases = [dict(site_id=b.game_id, kind="base", src="game", x=b.x, y=b.y, z=b.z,
                      r=b.radius_m, flags=4096, reason="", use="", off=0) for b in self.bases]
        rows = sorted(bases + list(additional), key=lambda r: r["site_id"])
        digest = wire.census_digest([(r["site_id"], r["kind"]) for r in rows])
        self.op["census"].update(digest=digest, enumerated=len(rows), complete=True)
        self.cursor = len(rows)
        return self.ex.sites(self.frame(0, rows))

    def answer(self, reply, *, pages=None, flags=47):
        seen = []
        while reply["probes"] and (pages is None or pages > 0):
            rows = []
            for item in reply["probes"]:
                x, z = map(float, item["pos"].split(","))
                rows.append(dict(site_id=item["site_id"], kind="probe", src="probe", x=x, y=100.0, z=z,
                                 r=0, flags=flags, reason="" if flags == 47 else "hazard_prop", use=item["use"], off=0))
                seen.append((item["site_id"], item["use"]))
            reply = self.ex.sites(self.frame(self.cursor, rows, reply["probe_seq"]))
            self.cursor += len(rows)
            self.op["census"]["verdicts"] += len(rows)
            if flags == 47:
                self.op["census"]["usable"] += len(rows)
            if pages is not None:
                pages -= 1
        return seen, reply

    def ack(self, result, status="applied", reason=""):
        body = result.sync
        self.op["revision"] = body["revision"]
        self.op["ack"] = {"operation_id": body["operation_id"], "revision": body["revision"],
                          "status": status, "reason": reason}
        if status == "applied" and body["action"] == "policy":
            self.op["policy"].update({k: body[k] for k in self.op["policy"]})
            self.rt["armed"] = body["keeper"] in ("maintain", "full")
        elif status == "applied" and body["action"] == "plan":
            self.op["posts"] = [post(r["row"], r["site_id"], int(r["tier"]),
                planned=next(f["heads"] for f in self.rt["forces"] if f["force"] == r["force"]),
                role=r["role"], force=r["force"]) for r in result.rows]
            self.op["posts_total"] = len(result.rows)
            live = sum(r["tier"] == "0" for r in result.rows)
            self.op["plan"].update(plan_id=body["plan_id"], source="wire", rows=len(result.rows),
                objective_site=body["objective_site"], us_hq=body["us_hq"], posts_live=live, posts_ready=live)

    def policy(self):
        self.observe()
        self.enumerate()
        result = self.observe()
        assert action(result) == "policy", (result, self.ex.view()["profile"])
        self.answer(self.ex.sites(self.frame(-1)))
        return result

    def plan(self):
        policy = self.policy()
        self.ack(policy)
        result = self.observe()
        assert action(result) == "plan", (result, self.ex.view()["profile"])
        return result

    def outcome(self, seq=1, **changes):
        item = dict(seq=seq, episode=self.op["episode"]["seq"], row="r01", site_id="cand_1650_5723", alt=0,
                    tier=0, force="sentry_team", result="lost_unseen", cause="self", alive_s=20, contact_s=-1,
                    clear_s=-1, latch="", kills_player=0, losses_other=2, downs_near=0, restores=0, hp_30s=84,
                    blood_min=0, heals=1, treated=0, attrition="bleed_out")
        self.op["outcome_seq"] = max(seq, self.op["outcome_seq"])
        self.op["outcomes"].append(dict(item, **changes))


@pytest.mark.parametrize("path", ["resetting", "parse_failure", "stale_epoch", "director_owns_not_current",
    "background_pending", "productive_rules", "productive_model_disabled", "productive_pickup", "productive_final"])
def test_hello_on_each_return_shape_and_legacy_identity(tmp_path, path):
    # Routes are owned by M14. Exercise their shared reply seam here, including bare returns.
    p = Peer(tmp_path)
    result = p.observe(hello=True) if path.startswith("productive_") else None
    for values in ([], ["0"], ["1", "1"], ["true"]):
        assert p.ex.attach_reply(OLD, flagged=wire.is_flagged(values), result=result) is OLD
        assert json.dumps(p.ex.attach_reply(OLD, flagged=False, result=result)) == json.dumps(OLD)
    assert p.ex.attach_reply(OLD, flagged=True, result=result) == {**OLD, "core_runtime_v1": True}
    assert not (p.root / "opening_state" / "outbox.json").exists()


def test_authenticated_scope_cannot_be_taken_by_advert_or_other_pickup(tmp_path):
    p = Peer(tmp_path)
    for opts in (dict(hello=True), dict(flagged=False)):
        assert p.observe(**opts).sync is None
        with pytest.raises(CensusError) as error:
            p.ex.sites(p.frame(-1))
        assert error.value.status == 409
    assert p.observe().sync["sites"] == 1
    assert p.ex.view()["exchange"] == "paired"
    for field, value in (("instance", NEXT_PICKUP), ("scenario_id", "relay_rush"), ("session_id", NEXT_SESSION)):
        with pytest.raises(CensusError) as error:
            p.ex.sites(dict(p.frame(-1), **{field: value}))
        assert error.value.status == 409
    p.ex.reset()
    with pytest.raises(CensusError):
        p.ex.sites(p.frame(-1))
    assert p.observe().runtime_live


def test_old_advert_does_not_evict_current_full_pickup_or_deliver_its_result(tmp_path):
    p = Peer(tmp_path)
    old_result = p.policy()
    p.pickup = NEXT_PICKUP
    current = p.observe()
    assert current.sync["operation_id"] == old_result.sync["operation_id"]
    assert p.ex.attach_reply(OLD, flagged=True, result=old_result) == {**OLD, wire.HELLO_KEY: True}
    p.pickup = PICKUP
    assert p.observe(hello=True).sync is None
    p.pickup = NEXT_PICKUP
    assert p.ex.sites(p.frame(-1))["next_offset"] == -1
    assert p.ex.attach_reply(OLD, flagged=True, result=current)[wire.SYNC_KEY] == current.sync


def test_armed_start_is_not_downgraded_during_transient_facts_bootstrap(tmp_path):
    p = Peer(tmp_path)
    p.rt["armed"] = True
    p.rt["facts"].update(ready=False, draw_unknown=False)
    p.rt["presence"]["phase"] = "starting"
    assert action(p.observe()) == "none"
    p.rt["facts"]["draw_unknown"] = True
    assert p.observe().sync["keeper"] == "observe"


def test_policy_plan_receipt_full_frame_and_wire_signature(tmp_path):
    p = Peer(tmp_path)
    result = p.plan()
    assert result.sync["revision"] == 2 and result.zones is None
    assert all(type(v) is str for item in result.rows for v in item.values())
    doc = read(p.root / "opening_state" / "outbox.json")
    assert doc["active"]["pending"]["rows"] == result.rows
    frames = decode_frames(read(p.root / "opening_state" / "frames-everon-ai_war_everon.json"), *p.scenario)
    frame = frames[-1]
    assert frame["seed"] == [SESSION, 0]
    assert frame["objective_site"] == result.sync["objective_site"]
    assert wire_plan_signature(frame) == frame["sig"]
    assert frame["arm"]["chosen"] == result.sync["theme"]
    assert len(frame["wire_rows"]) == len(result.rows)
    reply = p.ex.attach_reply(OLD, flagged=True, result=result)
    assert reply[wire.HELLO_KEY] is True and reply[wire.ROWS_KEY] == result.rows
    assert p.ex.view()["operation"]["state"] == "sent"
    p.ack(result)
    assert action(p.observe()) == "none"
    p.ex.set_readiness_context(side_ops=side_ops(eligible_routes=1, state="ready"))
    assert p.ex.view()["operation"]["state"] == "applied"
    assert p.ex.view()["exchange"] == "steady"
    assert p.ex.health()["plan_revision"] == 2
    assert p.ex.health()["posts_ready"] == p.op["plan"]["posts_ready"]
    p.wall += 76
    assert p.ex.health()["state"] == "stale"


def test_e13_defers_without_consuming_outbox_and_keep_hello(tmp_path):
    p = Peer(tmp_path)
    result = p.policy()
    huge = dict(OLD, narrative_broadcast="é" * 131000)
    reply = p.ex.attach_reply(huge, flagged=True, result=result)
    assert reply == {**huge, wire.HELLO_KEY: True}
    assert p.ex.view()["operation"]["state"] == "queued"
    retry = p.observe()
    assert ({k: v for k, v in result.sync.items() if k != "sites"}, result.zones) == (
        {k: v for k, v in retry.sync.items() if k != "sites"}, retry.zones)
    assert p.ex.attach_reply(OLD, flagged=True, result=retry)[wire.SYNC_KEY]["operation_id"] == result.sync["operation_id"]


def test_e13_gates_multibyte_wire_size(tmp_path):
    p = Peer(tmp_path)
    result = p.policy()
    huge = dict(OLD, narrative_broadcast="é" * 66000)
    assert len(json.dumps(huge, ensure_ascii=False)) < exchange.REPLY_CHARS
    assert p.ex.attach_reply(huge, flagged=True, result=result) == {**huge, wire.HELLO_KEY: True}
    assert p.ex.attach_reply(OLD, flagged=True, result=result)[wire.SYNC_KEY] == result.sync


def test_reply_lost_restart_replays_exact_operation_then_resolves(tmp_path):
    p = Peer(tmp_path)
    result = p.plan()
    p.reopen()
    got = p.observe()
    assert (got.sync, got.rows) == (result.sync, result.rows)
    p.ack(got)
    p.reopen()
    assert action(p.observe()) == "none"
    assert p.ex.view()["operation"]["state"] == "applied"
    assert read(p.root / "opening_state" / "outbox.json")["active"]["pending"] is None


def test_disk_outbox_reopens_in_a_distinct_process_after_a_lost_reply(tmp_path):
    p = Peer(tmp_path)
    plan = p.plan()
    command = """
import json, sys
from pathlib import Path
from test_opening_exchange import Peer
peer = Peer(Path(sys.argv[1]))
peer.rt, peer.op = json.load(sys.stdin)
got = peer.observe()
print(json.dumps({'sync': got.sync, 'rows': got.rows}))
"""
    got = subprocess.run([sys.executable, "-B", "-c", command, str(tmp_path)], cwd=Path(__file__).parent,
                         input=json.dumps([p.rt, p.op]), text=True, capture_output=True, check=True)
    assert json.loads(got.stdout) == {"sync": plan.sync, "rows": plan.rows}


def test_stale_mismatching_ack_and_out_of_order_do_not_regress(tmp_path):
    p = Peer(tmp_path)
    result = p.policy()
    before = deepcopy(p.op)
    p.ack(result)
    p.op["ack"]["operation_id"] = UNKNOWN_ID
    assert action(p.observe()) == "plan"  # stale policy reconciled, actual echo controls next action
    rec = read(p.root / "opening_state" / "outbox.json")["active"]
    assert rec["receipt"]["state"] == "stale"
    assert rec["receipt"]["reason"] == "revision_advanced"
    assert p.observe(order=1).sync is None
    p.op = before
    assert p.observe().sync is None
    assert p.ex.health()["plan_revision"] == 1


def test_restart_full_adopts_unknown_plan_and_window_is_not_learning(tmp_path, monkeypatch):
    p = Peer(tmp_path)
    p.op["plan"].update(plan_id=UNKNOWN_ID, source="stored")
    p.op["episode"].update(state="open", seq=3, first_deploy_s=10, window_s=500, deployed_s=300)
    got = p.observe()
    assert got.sync["sites"] == 1
    assert action(got) == "none"
    assert p.ex.view()["exchange"] == "paired"
    p.rt["forces"] = p.rt["limits"] = None
    p.reopen()
    got = p.observe()
    assert got.sync["want_facts"] == 1 and got.sync["sites"] == 1
    assert action(got) == "none"
    assert p.ex._episode.incomplete
    closed = []
    monkeypatch.setattr(p.learner, "close_episode", closed.append)
    p.op["episode"].update(state="idle", seq=4, first_deploy_s=-1, window_s=0, deployed_s=0, closed="redress")
    p.observe()
    assert len(closed) == 1 and closed[0].seq == 3 and closed[0].incomplete


@pytest.mark.parametrize("failure", ["return_false", "rename_error"])
def test_failed_learning_write_never_advances_ack_and_shed_recovers(tmp_path, failure):
    blocked = False
    def writer(path, doc):
        if blocked and path.name.startswith("learning-"):
            if failure == "rename_error":
                raise PermissionError("simulated atomic replacement denied")
            return False
        return write(path, doc)
    p = Peer(tmp_path, writer=writer)
    p.outcome()
    assert p.observe().sync["outcome_ack"] == 1
    p.outcome(2)
    blocked = True
    assert p.observe().sync["outcome_ack"] == 1
    p.reopen()  # discards both learners' process memory; file only has outcome 1
    assert p.observe(no_opening=True).sync["outcome_ack"] == 1
    assert p.observe().sync["outcome_ack"] == 1
    blocked = False
    assert p.observe(no_opening=True).sync["outcome_ack"] == 2
    p.reopen()
    assert p.observe(no_opening=True).sync["outcome_ack"] == 2
    assert "23456.7891" not in "".join(f.read_text() for f in p.root.rglob("*.json"))


def test_corrupt_learner_has_no_ack_and_is_not_overwritten(tmp_path):
    path = tmp_path / "opening_state" / "learning-everon-ai_war_everon.json"
    path.parent.mkdir()
    path.write_bytes(b'{broken snapshot')
    p = Peer(tmp_path)
    p.outcome()
    assert p.observe().sync["outcome_ack"] == 0
    assert path.read_bytes() == b'{broken snapshot'


def test_learning_off_never_acknowledges_a_discard_cursor(tmp_path):
    p = Peer(tmp_path, learning="off")
    p.outcome()
    assert p.observe().sync["outcome_ack"] == 0
    assert not list(p.root.rglob("learning-*"))


def test_gapped_outcome_requires_reported_ring_drop(tmp_path):
    p = Peer(tmp_path)
    p.outcome(3)
    assert p.observe().sync["outcome_ack"] == 0
    p.op["outcomes_dropped"] = 2
    assert p.observe().sync["outcome_ack"] == 3
    p.outcome(6)
    assert p.observe().sync["outcome_ack"] == 3


@pytest.mark.parametrize("restart_after_prepare", [False, True])
def test_gapped_ack_does_not_reuse_drop_credit_after_retry(tmp_path, restart_after_prepare):
    blocked = True
    def writer(path, doc):
        return False if blocked and path.name.startswith("learning-") else write(path, doc)
    p = Peer(tmp_path, writer=writer)
    p.outcome(2)
    p.op["outcomes_dropped"] = 1
    assert p.observe().sync["outcome_ack"] == 0
    assert read(p.root / "opening_state" / "outbox.json")["active"]["outcome_gaps"] == [[1, 1]]
    if restart_after_prepare:
        p.reopen()
    blocked = False
    assert p.observe(no_opening=not restart_after_prepare).sync["outcome_ack"] == 2
    p.reopen()
    p.op["outcomes"].clear()
    p.outcome(4)
    assert p.observe().sync["outcome_ack"] == 2
    p.op["outcomes_dropped"] = 2
    assert p.observe().sync["outcome_ack"] == 4
    rec = read(p.root / "opening_state" / "outbox.json")["active"]
    assert (rec["drops"], rec["outcome_gaps"]) == (2, [])


def test_gapped_ack_never_calls_learner_before_gap_is_journaled(tmp_path):
    def writer(path, doc):
        if path.name == "outbox.json" and doc["active"]["outcome_gaps"]:
            return False
        return write(path, doc)
    p = Peer(tmp_path, writer=writer)
    p.outcome(2)
    p.op["outcomes_dropped"] = 1
    assert p.observe().sync["outcome_ack"] == 0
    assert p.learner.record_outcomes(p.sid, []) == 0


def test_invalid_outcome_counters_do_not_poison_outbox_on_restart(tmp_path):
    p = Peer(tmp_path)
    p.outcome(1)
    assert p.observe().sync["outcome_ack"] == 1
    p.op.update(outcome_seq=-1, outcomes_dropped=-1, outcomes=[])
    assert p.observe().sync["outcome_ack"] == 1
    p.reopen()
    assert p.observe().sync["outcome_ack"] == 1
    assert p.ex.view()["store"] == {}


def test_mode_cas_and_durable_explicit_stand_down(tmp_path):
    p = Peer(tmp_path)
    policy = p.policy()
    assert p.ex.set_mode("off", source="dashboard", revision=0)["revision"] == 1
    with pytest.raises(exchange.ExchangeError) as stale:
        p.ex.set_mode("full", source="dashboard", revision=0)
    assert stale.value.status == 409
    assert wire.SYNC_KEY not in p.ex.attach_reply(OLD, flagged=True, result=policy)
    result = p.observe()
    assert action(result) == "stand_down"
    assert p.ex.wants_hello(True) and not p.ex.wants_hello(False)
    p.reopen(mode="full")
    assert p.ex.view()["mode"]["mode"] == "off"
    assert p.observe().sync == result.sync
    p.ack(result)
    assert p.observe().sync is None
    assert not p.ex.wants_hello(True)
    p.reopen(mode="maintain")
    assert p.ex.view()["mode"]["stood_down"]
    assert not p.ex.wants_hello(True)


def test_timeout_and_failed_mode_write_are_separate(tmp_path):
    failing = True
    def writer(path, value):
        if failing and path.name == "mode.json":
            raise PermissionError("mode file cannot be replaced")
        return write(path, value)
    p = Peer(tmp_path, writer=writer)
    with pytest.raises(exchange.ExchangeError) as error:
        p.ex.set_mode("off", source="dashboard", revision=0)
    assert error.value.status == 503 and p.ex.view()["mode"]["mode"] == "maintain"
    failing = False
    p.ex.set_mode("off", source="dashboard", revision=0)
    p.wall += 119
    assert p.ex.wants_hello(True)
    p.wall += 1
    assert not p.ex.wants_hello(True)
    p.reopen(mode="full")
    assert p.ex.view()["mode"]["stood_down"]


def test_atomic_outbox_failure_does_not_send_unpersisted_plan(tmp_path):
    failed = False
    def writer(path, value):
        if failed and path.name == "outbox.json":
            raise PermissionError("blocked atomic replacement")
        return write(path, value)
    p = Peer(tmp_path, writer=writer)
    policy = p.policy()
    p.ack(policy)
    failed = True
    assert action(p.observe()) == "none"
    assert not list(tmp_path.rglob("frames-*.json"))
    p.reopen()
    assert action(p.observe()) == "none"
    failed = False
    assert action(p.observe()) == "plan"


@pytest.mark.parametrize("phase,source,episode,expect", [
    ("staging", "wire", "idle", "none"), ("staging", "none", "idle", "plan"),
    ("live", "none", "idle", "none"), ("staging", "none", "open", "none"),
    ("empty", "none", "future_state", "none"), ("unattended", "none", "idle", "none"),
    ("cooldown", "none", "idle", "none"), ("ended", "none", "idle", "none"),
])
def test_phase_gates(tmp_path, phase, source, episode, expect):
    p = Peer(tmp_path)
    policy = p.policy()
    p.ack(policy)
    p.rt["presence"].update(phase=phase, connected=int(phase in ("staging", "live", "unattended")),
                            deployed=int(phase == "live"))
    p.op["plan"].update(source=source, plan_id=UNKNOWN_ID if source == "wire" else "")
    p.op["episode"]["state"] = episode
    assert action(p.observe()) == expect


def test_refusal_and_budget_empty_do_not_create_a_wire_plan_or_spin(tmp_path, monkeypatch):
    p = Peer(tmp_path)
    policy = p.policy()
    p.ack(policy)
    calls = []
    returns = [PlanRefusal("no_valid_opening"), OpeningPlan("empty", "", (), 0, {"source": "rules"}, ""),
               PlanRefusal("no_valid_opening")]
    def sample(*args, attempt):
        calls.append(attempt)
        return returns.pop(0)
    monkeypatch.setattr(exchange, "sample_opening", sample)
    for step in (1, 5, 60, 60, 360, 360):
        assert action(p.observe(advance=step)) == "none"
    assert calls == [0, 8, 16]
    assert not list(tmp_path.rglob("frames-*.json"))


def test_budget_unavailable_does_not_spend_all_plan_attempts(tmp_path):
    p = Peer(tmp_path)
    policy = p.policy()
    p.ack(policy)
    line = p.rt["ledger"]["line_post"]
    p.rt["ledger"]["line_post"] = 0
    for _ in range(exchange.MAX_ATTEMPTS + 1):
        assert action(p.observe(advance=61)) == "none"
    p.rt["ledger"]["line_post"] = line
    assert action(p.observe()) == "plan"


def test_minimal_fallback_empty_arm_writes_signed_frame_and_returns_plan(tmp_path, monkeypatch):
    p = Peer(tmp_path)
    policy = p.policy()
    p.ack(policy)
    original = exchange.sample_opening
    def fallback(*args, **kwargs):
        plan = original(*args, **kwargs)
        assert isinstance(plan, OpeningPlan) and plan.rows
        signature = wire_plan_signature({"arm": {"chosen": "minimal"}, "objective_site": plan.objective_site,
                                         "wire_rows": [astuple(r) for r in plan.rows]})
        return replace(plan, theme="minimal", propensity={"source": "fallback", "arm": {}, "slots": []},
                       signature=signature)
    monkeypatch.setattr(exchange, "sample_opening", fallback)
    plan = p.observe()
    assert action(plan) == "plan" and plan.sync["theme"] == "minimal"
    frames = decode_frames(read(next(tmp_path.rglob("frames-*.json"))), *p.scenario)
    assert frames[-1]["arm"]["chosen"] == "minimal"
    assert wire_plan_signature(frames[-1]) == frames[-1]["sig"]


def test_redress_uses_new_core_episode_and_not_during_suspension(tmp_path):
    p = Peer(tmp_path)
    plan = p.plan()
    p.ack(plan)
    p.op["episode"].update(state="suspended", seq=0, first_deploy_s=1, window_s=900, deployed_s=400)
    assert action(p.observe()) == "none"
    p.op["episode"].update(state="idle", seq=1, first_deploy_s=-1, window_s=0, deployed_s=0, closed="redress")
    redress = p.observe()
    assert redress.sync["episode_kind"] == "redress"
    p.ack(redress)
    assert action(p.observe()) == "none"
    frames = decode_frames(read(p.root / "opening_state" / "frames-everon-ai_war_everon.json"), *p.scenario)
    assert frames[-1]["seed"] == [SESSION, 1]


def test_refill_keeps_intact_rows_and_hour_survives_restart(tmp_path):
    p = Peer(tmp_path)
    plan = p.plan()
    p.ack(plan)
    assert action(p.observe()) == "none"
    failed = p.op["posts"][0]
    failed.update(state="retired", alive=0, staffed=0, reason="site_hazard")
    assert action(p.observe()) == "none"
    assert action(p.observe(advance=599)) == "none"
    refill = p.observe()
    assert refill.sync["episode_kind"] == "refill"
    assert refill.sync["theme"] == plan.sync["theme"]
    assert refill.rows[0]["site_id"] != plan.rows[0]["site_id"]
    assert refill.rows[1:] == plan.rows[1:]
    p.ack(refill)
    p.observe()
    p.reopen()
    p.op["posts"][1].update(state="blocked", alive=0, staffed=0, reason="budget")
    assert action(p.observe()) == "none"
    assert action(p.observe(advance=601)) == "none"
    assert read(p.root / "opening_state" / "outbox.json")["active"]["last_refill"] is not None


def test_absent_stalled_and_relay_private_gates(tmp_path):
    p = Peer(tmp_path / "absent")
    p.observe()
    p.observe(advance=121)
    assert p.ex.view()["census"]["mirror_state"] == "absent"
    assert p.ex.health()["state"] == "degraded"
    p = Peer(tmp_path / "stalled")
    p.observe()
    p.enumerate()
    p.observe()
    for _ in range(100):
        reply = p.ex.sites(p.frame(-1))
        if not reply["probes"]:
            break
    p.observe()
    assert p.ex.view()["census"]["mirror_state"] == "stalled"
    assert p.observe().sync["sites"] == 0
    p = Peer(tmp_path / "relay-missing", RELAY_RUSH)
    p.observe(spawn_anchors=[{"position": [5900.0, 10.0, 4500.0]}])
    p.enumerate()
    policy = p.observe()
    assert policy.sync["keeper"] == "observe"
    assert policy.zones == [{"kind": "keep_clear", "pos": "5900.0,4500.0", "r": "150"}]
    p.ack(policy)
    assert action(p.observe()) == "none"
    assert any(x["reason"] == "keep_clear_data_missing" for x in p.ex.view()["profile"]["checks"])


def test_relay_zones_are_layered_once_and_no_staging_plan(tmp_path):
    private = PrivateData((wire.Zone("keep_clear", 11000, 11000, 150), wire.Zone("keep_clear", 11150, 11000, 15)))
    p = Peer(tmp_path, RELAY_RUSH, private=private)
    anchor = {"position": [11000.0, 10.0, 11000.0]}
    p.observe(spawn_anchors=[anchor, {"position": [11500.0, 10.0, 11000.0]}])
    p.enumerate()
    policy = p.observe()
    assert policy.sync["zones"] == 3 and len(policy.zones) == 3
    assert policy.sync["scenario_reserve"] == 24
    p.reopen()
    assert p.observe().zones == policy.zones  # integers from private, decimals from live anchors
    p.answer(p.ex.sites(p.frame(-1)))
    p.ack(policy)
    p.rt["presence"].update(phase="staging", connected=1)
    assert action(p.observe()) == "none"


def test_arland_holds_first_and_native_reserve_clamped(tmp_path):
    p = Peer(tmp_path, ARLAND)
    p.observe()
    p.enumerate()
    policy = p.observe()
    assert policy.sync["native_reserve"] == 16
    batch = p.ex.sites(p.frame(-1))
    assert batch["probes"][0]["use"] == "hold"
    seen, _ = p.answer(batch, pages=1)
    assert seen[0][1] == "hold"
    result = p.observe()
    assert result.starter_objective is not None and result.starter_objective.use == "hold"


def test_retirement_discards_old_scope_even_when_pickup_is_reused(tmp_path):
    p = Peer(tmp_path)
    p.observe()
    old = p.frame(-1)
    p.sid = NEXT_SESSION
    assert p.observe(hello=True).sync is None
    assert p.observe().sync["session_id"] == NEXT_SESSION
    assert "next_offset" in p.ex.sites(p.frame(-1))
    with pytest.raises(CensusError) as stale:
        p.ex.sites(old)
    assert stale.value.status == 409
    p.reopen()
    p.sid = SESSION
    assert p.observe().sync is None


def test_replan_compare_and_set_refuses_connected_players(tmp_path):
    p = Peer(tmp_path)
    plan = p.plan()
    p.ack(plan)
    p.observe()
    call = dict(action="replan", session_id=p.sid, revision=0)
    p.rt["presence"].update(phase="staging", connected=1)
    p.observe()
    with pytest.raises(exchange.ExchangeError, match="replan_not_idle"):
        p.ex.action(call)
    p.rt["presence"].update(phase="empty", connected=0)
    p.observe()
    assert p.ex.action(call)["revision"] == 1
    with pytest.raises(exchange.ExchangeError, match="stale_revision"):
        p.ex.action(call)
    p.reopen()
    assert p.observe().sync["episode_kind"] == "operator"


def test_observe_mode_probes_and_samples_a_shadow_without_an_operation(tmp_path):
    p = Peer(tmp_path, mode="observe")
    policy = p.policy()
    assert policy.sync["keeper"] == "observe" and policy.sync["ledger"] == "observe"
    p.ack(policy)
    assert action(p.observe()) == "none"
    shadow = p.ex.view()["decision"]
    assert shadow["shadow"] and shadow["slots"]
    assert not list(p.root.rglob("frames-*.json"))


def test_lowering_to_observe_never_resends_a_queued_arming_plan(tmp_path):
    p = Peer(tmp_path)
    plan = p.plan()
    p.ex.set_mode("observe", revision=0, source="dashboard")
    assert wire.SYNC_KEY not in p.ex.attach_reply(OLD, flagged=True, result=plan)
    policy = p.observe()
    assert action(policy) == "policy" and policy.sync["keeper"] == "observe"


@pytest.mark.parametrize("problem", ["none", "report_gap", "missing_live_row", "missing_live_point", "director", "withdrawn"])
def test_window_completeness_and_contamination_use_only_game_counts(tmp_path, monkeypatch, problem):
    p = Peer(tmp_path)
    result = p.plan()
    p.ack(result)
    p.observe()
    outcomes = []
    close = p.learner.close_episode
    def check(summary):
        outcomes.append((summary, close(summary)))
    monkeypatch.setattr(p.learner, "close_episode", check)
    p.rt["presence"].update(phase="live", connected=1, deployed=1)
    p.op["episode"].update(state="open", first_deploy_s=10, left_start_s=45, peak_deployed=1, fps_min=30)
    live_row = next(row for row in p.op["posts"] if row["tier"] == 0)
    v = p.census.verdict(p.sid, live_row["site_id"], "post")
    for sec in range(30, 901, 30):
        p.op["episode"].update(window_s=sec, deployed_s=sec, populated_s=sec)
        if sec == 900 and problem == "missing_live_row":
            p.op["posts"].remove(live_row)
        if sec == 60 and problem == "missing_live_point":
            live_row["site_id"] = "missing_site"
        near = [(v.x + 50, v.z)] if problem == "director" and sec == 60 else []
        if problem == "missing_live_point" and sec == 60:
            near = [(99999, 99999)]
        p.observe(advance=120 if problem == "report_gap" and sec == 90 else 30, director_content=near)
        live_row["site_id"] = v.site_id
    p.rt["presence"].update(phase="empty", connected=0, deployed=0)
    p.op["episode"].update(state="idle", seq=1, first_deploy_s=-1, left_start_s=-1, peak_deployed=0,
                           window_s=0, deployed_s=0, populated_s=0,
                           closed="withdrawn" if problem == "withdrawn" else "redress")
    p.observe()
    assert len(outcomes) == 1
    summary, reward = outcomes[0]
    assert summary.seq == 0 and summary.window_s == 900 and summary.peak_deployed == 1
    assert summary.contaminated == (problem == "director")
    assert summary.incomplete == (problem in ("report_gap", "missing_live_row", "missing_live_point", "withdrawn"))
    if problem == "none":
        assert reward["observation"] == "episode" and reward["arm_updated"]
        assert len(summary.posts) == p.op["plan"]["posts_live"]
    else:
        assert reward is None
    p.observe()
    assert len(outcomes) == 1


def test_arland_native_tripwire_records_actual_first_keeper_contact(tmp_path):
    p = Peer(tmp_path, ARLAND)
    plan = p.plan()
    assert all(row["beat"] != "tripwire" for row in plan.rows)
    p.ack(plan)
    p.observe()
    p.reopen()
    p.observe()
    assert p.ex.view()["decision"]["first_contact_site"] in {r["site_id"] for r in plan.rows}
    first = p.ex.view()["decision"]["first_contact_site"]
    assert p.atlas.by_wire_id(first).info(p.draw).axis == p.atlas.draw(p.draw).main_axis
    p.rt["presence"].update(phase="live", connected=1, deployed=1)
    p.op["episode"].update(state="open", first_deploy_s=10, left_start_s=45, peak_deployed=1, fps_min=30)
    for sec in range(30, 901, 30):
        p.op["episode"].update(window_s=sec, deployed_s=sec, populated_s=sec)
        p.observe(advance=30)
    p.rt["presence"].update(phase="empty", connected=0, deployed=0)
    p.op["episode"].update(state="idle", seq=1, first_deploy_s=-1, left_start_s=-1, peak_deployed=0,
                           window_s=0, deployed_s=0, populated_s=0, closed="redress")
    p.observe()
    assert p.learner.view(*p.scenario, p.draw).last_tripwires() == (first,)
    frame = decode_frames(read(next(tmp_path.rglob("frames-*.json"))), *p.scenario)[0]
    assert wire_plan_signature(frame) == frame["sig"] and all(row[2] != "tripwire" for row in frame["wire_rows"])


def test_late_window_on_restart_is_incomplete_not_an_exception(tmp_path):
    p = Peer(tmp_path)
    p.op["episode"].update(state="open", first_deploy_s=5, window_s=901)
    p.rt["presence"].update(phase="live", connected=1, deployed=1)
    p.observe()
    assert p.ex._episode.incomplete and not p.ex._episode.contaminated


def test_redress_waits_for_durable_terminal_outcome(tmp_path):
    failed = False
    def writer(path, doc):
        if failed and path.name.startswith("learning-"):
            return False
        return write(path, doc)
    p = Peer(tmp_path, writer=writer)
    outgoing = p.plan()
    p.ack(outgoing)
    p.observe()
    p.outcome()
    p.op["episode"].update(seq=1, closed="redress")
    failed = True
    assert action(p.observe()) == "none"
    assert len(p.ex._closures) == 1
    failed = False
    result = p.observe(no_opening=True)
    assert result.sync["outcome_ack"] == 1 and action(result) == "none"
    assert p.observe().sync["episode_kind"] == "redress"


def test_redress_waits_for_failed_learner_close_without_counting_twice(tmp_path):
    failed = False
    episode_total = 0
    def writer(path, doc):
        nonlocal episode_total
        if path.name.startswith("learning-") and doc["episodes"]:
            if failed:
                return False
            episode_total = doc["episodes"]
        return write(path, doc)
    p = Peer(tmp_path, writer=writer)
    outgoing = p.plan()
    p.ack(outgoing)
    p.observe()
    p.op["episode"].update(seq=1, closed="redress")
    failed = True
    assert action(p.observe()) == "none" and episode_total == 0
    assert read(p.root / "opening_state" / "outbox.json")["active"]["closed"] == -1
    failed = False
    assert p.observe().sync["episode_kind"] == "redress" and episode_total == 1
    assert read(p.root / "opening_state" / "outbox.json")["active"]["closed"] == 0


def test_old_pickup_cannot_reclaim_session_after_remint_and_restart(tmp_path):
    p = Peer(tmp_path)
    p.observe()
    old = p.frame(-1)
    p.pickup = NEXT_PICKUP
    assert p.observe().runtime_live
    with pytest.raises(CensusError):
        p.ex.sites(old)
    p.reopen()
    p.pickup = PICKUP
    assert p.observe().sync is None
    with pytest.raises(CensusError):
        p.ex.sites(old)
    p.pickup = NEXT_PICKUP
    assert p.observe().runtime_live


def test_corrupt_outbox_remains_untouched_and_never_sends_unsaved_operation(tmp_path):
    p = Peer(tmp_path)
    p.plan()
    outbox = p.root / "opening_state" / "outbox.json"
    doc = read(outbox)
    doc["active"]["pending"]["rows"][0]["extra"] = "illegal"
    write(outbox, doc)
    before = outbox.read_bytes()
    p.reopen()
    assert p.observe().sync is None
    assert p.ex.view()["store"] == {"outbox": "corrupt"}
    assert outbox.read_bytes() == before
