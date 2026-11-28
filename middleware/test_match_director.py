"""Offline tests for the negotiated, receipt-driven Match Director."""

import asyncio
import json
from threading import Event
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from director_choice import parse_choice
from match_director import MatchDirector, SECTORS
from test_dynamic_world import CONTENT, GAME, action as content_action, dynamic_app, post, receipt, report, save
from test_intel_orders import INTEL, unit
from test_runtime_security import ADMIN_HEADER, EMPTY_BATCH, GAME_HEADER, runtime


DIRECTOR = "/api/dashboard/director"
REPLAY = DIRECTOR + "/replay"
SCOPE = ("version", "session_id", "terrain_id", "scenario_id")


@pytest.fixture
def director_app(dynamic_app, monkeypatch):
    module = dynamic_app()
    clock = [100.0]
    module._director = MatchDirector(clock=lambda: clock[0])
    monkeypatch.setattr(module, "_build_chat_model", lambda *args: pytest.fail("Network provider constructed"))
    return module, clock


def extension(world, *caps, revision=0, ack=None, assignments=(), **budget):
    return {**{k: world[k] for k in SCOPE}, "revision": revision, "capabilities": list(caps),
            "budget": {"group_limit": 8, "groups_in_use": 4, "assignment_limit": 3, "assignments_in_use": 0,
                       **budget}, "assignments": list(assignments), **({"ack": ack} if ack else {})}


def roster(terrain="everon", counts=(1, 0), start=1):
    rows = []
    for sector, count in zip(SECTORS[terrain], counts):
        for _ in range(count):
            rows.append({"id": start + len(rows), "name": "DISPLAYNAME-HIDE-ME", "faction": "US",
                         "position": [sector.anchor[0] + 67 + len(rows), 26, sector.anchor[1] + 17]})
    return rows


def sitrep(client, world, ext=None, *, players=(), groups=(), mission="stock-conflict", **extra):
    state = {"mission_id": mission, "player_count": len(players), "players": list(players),
             "friendly_units": list(groups), "dynamic_world": world, **extra}
    if ext is not None:
        state["director_runtime"] = ext
    response = post(client, GAME, state, GAME_HEADER)
    assert response.status_code == 200, response.text
    return response.json()


def change(client, action, **data):
    return post(client, DIRECTOR + "/action", {"action": action, **data})


def mode(client, value):
    assert change(client, "set_mode", mode=value).json() == {"status": "applied", "mode": value}


def view(client):
    return client.get(DIRECTOR, headers=ADMIN_HEADER).json()


def frames(client):
    result = client.get(REPLAY, headers=ADMIN_HEADER).json()
    assert result["schema_version"] == 1
    return result["frames"]


def nodes(*rows):
    return [{"node_id": node["node_id"], "state": state, "progress_pct": 100 if state == "completed" else 0}
            for node, state in rows]


def next_report(sync, state, *, status="applied", reason="", **extra):
    return report(sync["terrain_id"], sync["session_id"], sync["revision"],
                  nodes((sync, state)) if state else [], receipt(sync, status, reason), **extra)


def group(ident="alpha", terrain="everon", sector=0):
    x, z = SECTORS[terrain][sector].anchor
    return {**unit(ident), "faction": "US", "position": [x + 120, 31, z + 50]}


def assignment(sync, state="started", role=None):
    return {"operation_id": sync["operation_id"], "group_id": sync["group_id"],
            "role": role or sync.get("role", "manual"), "state": state,
            "seconds_remaining": 50 if state == "started" else 0, "reason": ""}


def test_auth_exact_actions_and_default(director_app):
    module, _ = director_app
    with TestClient(module.app) as client:
        for endpoint in (DIRECTOR, REPLAY):
            assert client.get(endpoint).status_code == 401
            assert client.get(endpoint, headers=GAME_HEADER).status_code == 401
        assert post(client, DIRECTOR + "/action", {"action": "set_mode", "mode": "auto"}, GAME_HEADER).status_code == 401
        assert view(client) == {"mode": "off", "live": None, "sectors": [], "proposals": [], "groups": [],
                                "log": [], "objectives": []}
        for data in ({"action": "pause"}, {"action": "set_mode", "mode": "auto", "ttl_s": 69},
                     {"action": "reserve", "session_id": "a", "group_id": "alpha", "ttl_s": "30"},
                     {"action": "approve", "session_id": "a", "proposal_id": "old"}):
            assert post(client, DIRECTOR + "/action", data).status_code == 422
        assert change(client, "reserve", session_id="a", group_id="alpha", ttl_s=40).status_code == 409


@pytest.mark.parametrize("terrain", ["everon", "arland"])
def test_rules_only_solo_assist_approval_and_pause(director_app, terrain):
    module, _ = director_app
    with TestClient(module.app) as client:
        world, players = report(terrain), roster(terrain)
        ext = extension(world)
        assert sitrep(client, world, ext, players=players) == EMPTY_BATCH
        assert frames(client) == []
        mode(client, "observe")
        assert sitrep(client, world, ext, players=players) == EMPTY_BATCH
        candidate = view(client)["proposals"][0]
        assert candidate["kind"] == "hold_zone" and candidate["state"] == "available"
        assert change(client, "approve", session_id="match-a", proposal_id=candidate["id"]).status_code == 409
        mode(client, "assist")
        assert sitrep(client, world, ext, players=players) == EMPTY_BATCH
        candidate = view(client)["proposals"][0]
        assert change(client, "approve", session_id="wrong-match", proposal_id=candidate["id"]).status_code == 409
        assert change(client, "approve", session_id="match-a", proposal_id=candidate["id"]).json()["status"] == "queued"
        assert change(client, "approve", session_id="match-a", proposal_id=candidate["id"]).status_code == 409
        command = sitrep(client, world, ext, players=players)["dynamic_world_sync"]
        assert command["terrain_id"] == terrain and (command["node"]["x"], command["node"]["z"]) == SECTORS[terrain][0].anchor
        assert "delivery_x" not in command["node"] and "delivery_z" not in command["node"]
        assert sitrep(client, world, ext, players=players)["dynamic_world_sync"] == command
        mode(client, "off")
        active = next_report(command, "active")
        assert sitrep(client, active, extension(active), players=players) == EMPTY_BATCH
        assert view(client)["proposals"][0]["state"] == "applied"
        assert view(client)["sectors"][0]["phase"] == "active"
        assert client.get("/api/pending-commands", headers=GAME_HEADER).json() == EMPTY_BATCH


def test_hidden_branch_requires_a_matching_completion_and_recovery_capability(director_app):
    module, _ = director_app
    with TestClient(module.app) as client:
        mode(client, "auto")
        world = report()
        players = roster()
        ext = extension(world, "player_guidance", "recovery")
        hold = sitrep(client, world, ext, players=players, mission_time=100)["dynamic_world_sync"]
        false_terminal = report(revision=1, nodes=nodes((hold, "completed")))
        assert sitrep(client, false_terminal, extension(false_terminal, "recovery"), players=players) == EMPTY_BATCH
        assert view(client)["proposals"][0]["state"] == "queued"
        assert sitrep(client, false_terminal, ext, mission="another-source", players=players) == EMPTY_BATCH
        completion = next_report(hold, "completed")
        assert sitrep(client, completion, ext, players=players, mission_time=90) == EMPTY_BATCH
        hidden = sitrep(client, completion, ext, players=players)["dynamic_world_sync"]
        assert hidden["revision"] == 2 and hidden["node"]["kind"] == "hidden_discovery"
        assert hidden["node_id"] != hold["node_id"]
        assert sitrep(client, completion, ext, players=players)["dynamic_world_sync"] == hidden
        armed = next_report(hidden, "hidden")
        clue = sitrep(client, armed, ext, players=players)["director_sync"]
        assert (clue["guide_kind"], clue["player_id"]) == ("solo_clue", 1)
        assert (clue["x"], clue["z"]) == SECTORS["everon"][0].landmark
        assert (clue["x"], clue["z"]) != (hidden["node"]["x"], hidden["node"]["z"])
        public = json.dumps([view(client), frames(client), *[
            client.get(path, headers=ADMIN_HEADER).json() for path in (CONTENT, CONTENT + "/secrets", "/api/game-state")
        ]])
        for secret in (hidden["node"]["title"], hidden["node"]["briefing"], hidden["node_id"],
                       '"director_runtime"', '"director_sync"', '"3852.58"', '"4447.33"'):
            assert secret not in public
        assert "DISPLAYNAME-HIDE-ME" not in json.dumps(frames(client))
        discovered = next_report(hidden, "completed")
        accepted_guide = {"revision": 1, "ack": receipt(clue)}
        assert sitrep(client, discovered, extension(discovered, "player_guidance", **accepted_guide), players=players) == EMPTY_BATCH
        recovery = sitrep(client, discovered, extension(discovered, "recovery", **accepted_guide),
                          players=players)["dynamic_world_sync"]
        assert recovery["node"]["kind"] == "recovery"
        assert (recovery["node"]["delivery_x"], recovery["node"]["delivery_z"]) == SECTORS["everon"][0].anchor
        # An old or non-capable client does not get new fields, even on retry.
        assert sitrep(client, discovered, extension(discovered, **accepted_guide), players=players) == EMPTY_BATCH
        assert sitrep(client, discovered, None, players=players) == EMPTY_BATCH
        assert sitrep(client, discovered, extension(discovered, "recovery", **accepted_guide),
                      players=players)["dynamic_world_sync"] == recovery
        finished = next_report(recovery, "completed")
        assert sitrep(client, finished, extension(finished, "recovery", **accepted_guide), players=players) == EMPTY_BATCH
        assert sitrep(client, completion, ext, players=players) == EMPTY_BATCH


@pytest.mark.parametrize("outcome", ["failed", "cancelled", "expired"])
def test_unsuccessful_hold_never_unlocks_and_has_a_bounded_fallback(director_app, outcome):
    module, clock = director_app
    with TestClient(module.app) as client:
        mode(client, "auto")
        world, players = report(), roster()
        hold = sitrep(client, world, extension(world), players=players)["dynamic_world_sync"]
        terminal = next_report(hold, outcome)
        assert sitrep(client, terminal, extension(terminal), players=players) == EMPTY_BATCH
        assert view(client)["sectors"][0]["cooldown_s"] >= 90
        contradictory = next_report(hold, "completed")
        assert sitrep(client, contradictory, extension(contradictory), players=players) == EMPTY_BATCH
        assert [log["state"] for log in view(client)["log"]].count(outcome) == 1
        clock[0] += 120
        relaunch = sitrep(client, contradictory, extension(contradictory), players=players)["dynamic_world_sync"]
        assert relaunch["node"]["kind"] == "hold_zone" and relaunch["node_id"] != hold["node_id"]


def test_content_and_stale_session_dont_borrow_manual_placement_or_scope(director_app):
    module, _ = director_app
    with TestClient(module.app) as client:
        mode(client, "auto")
        world = report()
        players = roster(counts=(3, 3))
        x, z = SECTORS["everon"][0].anchor
        draft = save(client, x=x, z=z)
        assert content_action(client, draft, "stage").is_success
        authored = sitrep(client, world, extension(world), players=players)["dynamic_world_sync"]
        assert authored["node_id"] == draft["node_id"]
        acknowledged = next_report(authored, "active")
        generated = sitrep(client, acknowledged, extension(acknowledged), players=players)["dynamic_world_sync"]
        assert generated["node_id"] != authored["node_id"] and (generated["node"]["x"], generated["node"]["z"]) == SECTORS["everon"][1].anchor
        wrong_map = report("arland")
        assert sitrep(client, wrong_map, extension(wrong_map), players=roster("arland")) == EMPTY_BATCH
        assert sitrep(client, acknowledged, extension(acknowledged), mission="new-writer", players=players) == EMPTY_BATCH
        next_match = report("arland", "match-b")
        assert sitrep(client, next_match, extension(next_match)) == EMPTY_BATCH
        assert sitrep(client, next_report(generated, "completed"), extension(acknowledged), players=players) == EMPTY_BATCH
        assert view(client)["live"]["session_id"] == "match-b"
        assert frames(client)[0]["offers"] == [] and frames(client)[0]["rule_choice"] == "wait"
        assert post(client, "/api/reset", {}).is_success
        assert frames(client) == [] and view(client)["live"] is None


@pytest.mark.parametrize("population", [1, 4])
def test_authored_hold_reserves_native_roster_capacity_then_releases_it(director_app, population):
    module, _ = director_app
    with TestClient(module.app) as client:
        draft = save(client, "arland", x=1400, z=3200)
        assert content_action(client, draft, "stage").is_success
        players = roster("arland", (population, 0))
        world = report("arland")
        manual = sitrep(client, world, extension(world), players=players)["dynamic_world_sync"]
        assert manual["node_id"] == draft["node_id"]
        mode(client, "auto")
        active = next_report(manual, "active")
        result = sitrep(client, active, extension(active), players=players)
        if population == 1:
            assert result == EMPTY_BATCH
            assert view(client)["log"][0]["reason"] == "hold_capacity_in_use"
            assert not view(client)["proposals"]
            expired = next_report(manual, "expired")
            result = sitrep(client, expired, extension(expired), players=players)
        assert result["dynamic_world_sync"]["node"]["kind"] == "hold_zone"
        assert result["dynamic_world_sync"]["node_id"] != draft["node_id"]


def test_unknown_active_node_reserves_a_hold_slot_but_an_unknown_hidden_node_does_not(director_app):
    module, _ = director_app
    with TestClient(module.app) as client:
        mode(client, "auto")
        player = roster("arland")
        metadata = {"node_id": "a" * 32, "progress_pct": 0}
        active = report("arland", nodes=[{**metadata, "state": "active"}])
        assert sitrep(client, active, extension(active), players=player) == EMPTY_BATCH
        assert view(client)["log"][0]["reason"] == "hold_capacity_in_use"
        hidden = report("arland", nodes=[{**metadata, "state": "hidden"}])
        assert sitrep(client, hidden, extension(hidden), players=player)["dynamic_world_sync"]["node"]["kind"] == "hold_zone"


def test_crowd_has_separate_sector_capacity_and_local_cooldowns(director_app):
    module, _ = director_app
    with TestClient(module.app) as client:
        mode(client, "auto")
        world, players = report("arland"), roster("arland", (3, 3))
        first = sitrep(client, world, extension(world), players=players)["dynamic_world_sync"]
        first_active = next_report(first, "active")
        second = sitrep(client, first_active, extension(first_active), players=players)["dynamic_world_sync"]
        assert second["node_id"] != first["node_id"]
        assert {(command["node"]["x"], command["node"]["z"]) for command in (first, second)} == {
            sector.anchor for sector in SECTORS["arland"]
        }
        both = report("arland", revision=2, nodes=nodes((first, "active"), (second, "active")), ack=receipt(second))
        assert sitrep(client, both, extension(both), players=players) == EMPTY_BATCH
        failed = {**both, "nodes": nodes((first, "failed"), (second, "active"))}
        assert sitrep(client, failed, extension(failed), players=players) == EMPTY_BATCH
        sector_rows = view(client)["sectors"]
        assert {row["phase"] for row in sector_rows} == {"active", "cooldown"}
        assert sum(row["cooldown_s"] > 0 for row in sector_rows) == 1


def test_restart_preserves_durable_branch_and_rejects_old_world_revision(dynamic_app):
    world, players = report(), roster()
    ext = extension(world)
    with TestClient(dynamic_app().app) as client:
        mode(client, "auto")
        hold = sitrep(client, world, ext, players=players)["dynamic_world_sync"]
        completed = next_report(hold, "completed")
        hidden = sitrep(client, completed, ext, players=players)["dynamic_world_sync"]
    with TestClient(dynamic_app().app) as client:
        assert view(client)["mode"] == "off"
        mode(client, "auto")
        assert sitrep(client, world, ext, players=players) == EMPTY_BATCH
        assert sitrep(client, completed, ext, players=players)["dynamic_world_sync"] == hidden
        armed = next_report(hidden, "hidden")
        assert sitrep(client, armed, ext, players=players) == EMPTY_BATCH
        assert sitrep(client, completed, ext, players=players) == EMPTY_BATCH


def test_unsafe_positions_unverified_roster_and_runtime_budget_abstain(director_app):
    module, _ = director_app
    with TestClient(module.app) as client:
        mode(client, "auto")
        world, players = report(), roster()
        ext = extension(world, "guard", server_fps=18)
        assert sitrep(client, world, ext, players=players, groups=[group()]) == EMPTY_BATCH
        x, z = SECTORS["everon"][0].anchor
        assert sitrep(client, world, extension(world), players=players, spawn_anchors=[{
            "position": [x, 26, z], "anchor_type": "protected_base", "tactical_radius": 150,
        }]) == EMPTY_BATCH
        assert sitrep(client, world, extension(world), players=[{**players[0], "id": 0}]) == EMPTY_BATCH
        assert sitrep(client, world, extension(world), players=players * 2) == EMPTY_BATCH
        assert all(frame["rule_choice"] == "wait" for frame in frames(client))


def test_guides_are_scoped_to_newcomer_then_coordinated_players(director_app):
    module, clock = director_app
    with TestClient(module.app) as client:
        mode(client, "auto")
        world, players = report(), roster(start=30)
        hold = sitrep(client, world, extension(world, "player_guidance"), players=players)["dynamic_world_sync"]
        active = next_report(hold, "active")
        ext = extension(active, "player_guidance")
        assert sitrep(client, active, ext, players=players) == EMPTY_BATCH
        assert sitrep(client, active, ext, players=players + [{**roster(start=31)[0], "faction": "USSR"}]) == EMPTY_BATCH
        players += roster(start=32)
        rally = sitrep(client, active, ext, players=players)["director_sync"]
        assert (rally["guide_kind"], rally["player_id"]) == ("rally", 32)
        assert sitrep(client, active, ext, players=players[:1]) == EMPTY_BATCH  # Target left before a retry.
        ack = extension(active, "player_guidance", revision=1, ack=receipt(rally))
        assert sitrep(client, active, ack, players=players) == EMPTY_BATCH
        clock[0] += 26
        coordinated = sitrep(client, active, ack, players=players)["director_sync"]
        assert (coordinated["guide_kind"], coordinated["player_id"]) == ("squad_contract", 30)


def test_assist_does_not_retry_an_auto_squad_operation(director_app):
    module, _ = director_app
    with TestClient(module.app) as client:
        mode(client, "auto")
        world, players, groups = report(), roster(), [group()]
        ext = extension(world, "guard")
        hold = sitrep(client, world, ext, players=players, groups=groups)["dynamic_world_sync"]
        live = next_report(hold, "active")
        at_limit = extension(live, "guard", assignment_limit=1, assignments_in_use=1)
        assert sitrep(client, live, at_limit, players=players, groups=groups) == EMPTY_BATCH
        guard = sitrep(client, live, ext, players=players, groups=groups)["director_sync"]
        assert guard["role"] == "guard"
        mode(client, "assist")
        assert sitrep(client, live, ext, players=players, groups=groups) == EMPTY_BATCH
        ack = extension(live, "guard", revision=1, ack=receipt(guard), assignments=[assignment(guard)])
        assert sitrep(client, live, ack, players=players, groups=groups) == EMPTY_BATCH
        assert view(client)["groups"][0]["state"] == "started"


def test_manual_wins_own_group_and_does_not_block_unrelated_orders(director_app):
    module, _ = director_app
    with TestClient(module.app) as client:
        mode(client, "auto")
        world, players = report(), roster()
        alpha, beta = group(), group("beta")
        caps = ("guard", "reserve_group")
        ext = extension(world, *caps)
        assert sitrep(client, world, ext, players=players, groups=[alpha, beta])["dynamic_world_sync"]
        assert change(client, "reserve", session_id="match-a", group_id="alpha", ttl_s=60).is_success
        launch = sitrep(client, world, ext, players=players, groups=[alpha, beta])
        reserve = launch["director_sync"]
        assert reserve["action"] == "reserve" and reserve["group_id"] == "alpha"
        assert sitrep(client, world, ext, players=players, groups=[alpha, beta])["director_sync"] == reserve
        hold = launch["dynamic_world_sync"]
        active = next_report(hold, "active")
        reserved = assignment(reserve)
        delayed = extension(active, *caps, revision=1, assignments=[reserved])
        assert sitrep(client, active, delayed, players=players, groups=[alpha, beta]) == EMPTY_BATCH
        assert not any(row["label"] == "Operator claim" and row["state"] == "applied" for row in view(client)["log"])
        acknowledged = extension(active, *caps, revision=1, ack=receipt(reserve), assignments=[reserved], assignments_in_use=1)
        guard = sitrep(client, active, acknowledged, players=players, groups=[alpha, beta])["director_sync"]
        assert guard["action"] == "assign" and guard["group_id"] == "beta" and guard["role"] == "guard"
        for gid in ("alpha", "beta"):
            assert post(client, INTEL + "/order", {"session_id": "match-a", "terrain_id": "everon", "group_id": gid,
                         "order": "move", "x": 4500, "z": 4600}).is_success
        guarded = extension(active, *caps, revision=2, ack=receipt(guard),
                            assignments=[reserved, assignment(guard)], assignments_in_use=2)
        handoff = sitrep(client, active, guarded, players=players, groups=[alpha, beta])
        assert [cmd["unit_id"] for cmd in handoff["commands"]] == ["alpha"]
        claim = handoff["director_sync"]
        assert claim["action"] == "reserve" and claim["group_id"] == "beta"
        acknowledged = extension(active, *caps, revision=3, ack=receipt(claim),
                                 assignments=[reserved, assignment(guard, "released"), assignment(claim)])
        assert [cmd["unit_id"] for cmd in sitrep(client, active, acknowledged, players=players,
                                                 groups=[alpha, beta])["commands"]] == ["beta"]
        assert change(client, "release", session_id="match-a", group_id="missing").status_code == 409
        assert change(client, "release", session_id="match-a", group_id="beta").is_success
        release = sitrep(client, active, acknowledged, players=players, groups=[alpha, beta])["director_sync"]
        assert release["action"] == "release" and "ttl_s" not in release
        wrong = extension(active, *caps, revision=4, ack={**receipt(release), "operation_id": "b" * 32},
                          assignments=[reserved, assignment(claim)])
        assert sitrep(client, active, wrong, players=players, groups=[alpha, beta]) == EMPTY_BATCH
        assert next(row for row in view(client)["groups"] if row["group_id"] == "beta")["state"] == "started"


def test_active_director_invalidates_ready_pickup_and_preserves_manual_commands(director_app, monkeypatch):
    module, _ = director_app
    auto = AsyncMock()
    monkeypatch.setattr(module, "_process_sitrep_background", auto)
    with TestClient(module.app) as client:
        monkeypatch.setattr(module, "_llm_enabled", lambda: True)
        world, players = report(), roster()
        ext = extension(world)
        mode(client, "observe")
        assert sitrep(client, world, ext, players=players) == EMPTY_BATCH
        assert auto.await_count == 1

        def seed():
            delivery = module._command_deliveries["stock-conflict"]
            delivery.client_id = "pickup-fixture-0001"
            delivery.batch = {**EMPTY_BATCH, "weather_command": "Rainy"}
            delivery.ready_at = module.time.monotonic()

        def ready():
            result = client.get(GAME + "/ready", headers=GAME_HEADER, params={"pickup_id": "pickup-fixture-0001"})
            assert result.is_success
            return result.json()

        seed()
        assert ready()["weather_command"] == "Rainy"
        seed()
        mode(client, "auto")
        assert ready() == EMPTY_BATCH and "stock-conflict" not in module._command_deliveries
        assert post(client, "/api/manual-command", {"time_override": 8.5}).is_success
        controlled = sitrep(client, world, ext, players=players)
        assert controlled["weather_command"] == "" and controlled["time_override"] == 8.5
        assert auto.await_count == 1 and "stock-conflict" not in module._command_deliveries
        assert sitrep(client, report(session="legacy"), None, players=players, mission="older-client") == EMPTY_BATCH
        assert auto.await_count == 2


def test_environment_start_mode_is_explicit_opt_in(runtime, monkeypatch):
    monkeypatch.setenv("GODMODE_DIRECTOR_START_MODE", "auto")
    monkeypatch.setenv("GODMODE_DIRECTOR_MODEL_DEADLINE_S", "10")
    module = runtime()
    with TestClient(module.app) as client:
        assert view(client)["mode"] == "auto"
        assert view(client)["live"] is None
        assert module._director._model_deadline_s == 10


@pytest.mark.parametrize("case", ["valid", "invalid", "deadline", "wait", "stale"])
def test_optional_model_is_nonblocking_and_finite(director_app, monkeypatch, case):
    module, clock = director_app
    entered = Event()
    events = []

    async def picker(payload):
        events.append(json.loads(payload))
        entered.set()
        if case in {"deadline", "stale"}:
            await asyncio.Future()
        if case == "invalid":
            return '{"choice":"invented","x":9}'
        if case == "wait":
            return '{"choice":"wait"}'
        return json.dumps({"choice": events[0]["offers"][1]["id"], "briefing": "A quiet watch turns tense."})

    monkeypatch.setattr(module, "_pick_director_offer", picker)
    with TestClient(module.app) as client:
        monkeypatch.setattr(module, "_llm_enabled", lambda: True)
        mode(client, "auto")
        world, players = report(), roster(counts=(3, 3))
        ext = extension(world)
        assert sitrep(client, world, ext, players=players) == EMPTY_BATCH
        assert entered.wait(1)
        frame = frames(client)[0]
        assert set(events[0]) == {"terrain_id", "player_count", "offers"}
        assert frame["offers"] == events[0]["offers"] and all(o["id"] != "wait" for o in frame["offers"])
        if case == "deadline":
            clock[0] += 3
        elif case == "stale":
            old_frame = frame["frame_id"]
            stale_reply = sitrep(client, world, ext, players=roster())
            assert stale_reply["dynamic_world_sync"]["node"]["kind"] == "hold_zone"
            assert frames(client)[-1]["frame_id"] != old_frame
            assert not any(row["source"] == "model" for row in view(client)["proposals"])
            return
        outcome = sitrep(client, world, ext, players=players)
        if case == "wait":
            assert outcome == EMPTY_BATCH
            assert any(row["reason"] == "model_abstained" for row in view(client)["log"])
        else:
            pick = frame["offers"][case == "valid"]
            sector = next(x for x in SECTORS["everon"] if x.id == pick["sector_id"])
            node = outcome["dynamic_world_sync"]["node"]
            assert (node["x"], node["z"]) == sector.anchor
            assert ("A quiet watch turns tense." in node["briefing"]) == (case == "valid")
            if case in {"invalid", "deadline"}:
                assert any(row["reason"] == ("model_deadline" if case == "deadline" else "model_unavailable")
                           for row in view(client)["log"])


def test_model_output_does_not_accept_duplicate_keys_geometry_or_private_text():
    for invalid in ('{"choice":"offered","choice":"wait"}', '{"choice":"other"}',
                    '{"choice":"offered","briefing":"Go north."}',
                    '{"choice":"offered","briefing":"Reach 23,5."}',
                    '{"choice":"offered","briefing":"The secret clue is behind the relay."}'):
        assert parse_choice(invalid, {"offered": "hold_zone"}) is None


def test_repeated_model_abstention_uses_rules_fallback(director_app, monkeypatch):
    module, clock = director_app
    picker = AsyncMock(return_value='{"choice":"wait"}')
    monkeypatch.setattr(module, "_pick_director_offer", picker)
    with TestClient(module.app) as client:
        monkeypatch.setattr(module, "_llm_enabled", lambda: True)
        mode(client, "auto")
        world, players = report(), roster(counts=(3, 3))
        ext = extension(world)
        assert sitrep(client, world, ext, players=players) == EMPTY_BATCH
        assert sitrep(client, world, ext, players=players) == EMPTY_BATCH
        clock[0] += 40
        assert sitrep(client, world, ext, players=players) == EMPTY_BATCH
        picked = sitrep(client, world, ext, players=players)["dynamic_world_sync"]
        assert picked["node"]["kind"] == "hold_zone" and picker.await_count == 2
        assert any(log["reason"] == "model_repeated_choice" for log in view(client)["log"])
