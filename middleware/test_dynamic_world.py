"""Authoring and negotiated bridge checks with synthetic game reports."""

from itertools import count
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import auth
from terrain_maps import TERRAINS
from test_runtime_security import ADMIN_HEADER, GAME_HEADER, EMPTY_BATCH, runtime


REGISTRY = "/api/dashboard/maps"
CONTENT = "/api/dashboard/content"
GAME = "/api/game-master"


@pytest.fixture
def dynamic_app(runtime, monkeypatch):
    # Each report remains inside its own admission window. Tests of the real
    # rate limits live in test_runtime_security.
    rate_clock = count(step=11)
    monkeypatch.setattr(auth, "time", SimpleNamespace(monotonic=lambda: next(rate_clock)))
    return runtime


def post(client, path, payload, headers=ADMIN_HEADER):
    return client.post(path, json=payload, headers=headers)


def report(terrain="everon", session="match-a", revision=0, nodes=(), ack=None, **extra):
    return {
        "version": 1, "terrain_id": terrain, "scenario_id": "conflict", "session_id": session,
        "bounds": TERRAINS[terrain].describe()["bounds"], "revision": revision, "nodes": list(nodes),
        **({"ack": ack} if ack else {}), **extra,
    }


def sitrep(client, world=None):
    data = {"mission_id": "legacy-mission", "player_count": 0}
    if world is not None:
        data["dynamic_world"] = world
    response = post(client, GAME, data, GAME_HEADER)
    assert response.status_code == 200, response.text
    return response.json()


def fields(kind="hold_zone", **extra):
    return {"kind": kind, "x": 2506.8, "z": 2267.2, "faction": "US", "title": "Authored objective",
            "briefing": "Hold the position", "radius_m": 10, "duration_s": 6, "timeout_s": 90, **extra}


def save(client, terrain="everon", **node):
    response = post(client, CONTENT + "/drafts", {"terrain_id": terrain, "node": fields(**node)})
    assert response.status_code == 200, response.text
    return response.json()


def action(client, draft, name, session=None):
    return post(client, CONTENT + "/action", {
        "terrain_id": draft["terrain_id"], "node_id": draft["node_id"],
        "draft_revision": draft["draft_revision"], "action": name, "session_id": session,
    })


def snapshot(client, private=False):
    return client.get(CONTENT + ("/secrets" if private else ""), headers=ADMIN_HEADER).json()


def receipt(sync, state="applied", reason=""):
    return {"operation_id": sync["operation_id"], "revision": sync["revision"], "status": state, "reason": reason}


def node_report(draft, state, progress=0):
    return {"node_id": draft["node_id"], "state": state, "progress_pct": progress}


def test_start_the_caos_creates_one_queued_native_hold_without_a_model(dynamic_app):
    world = report("arland", "chat-world")
    body = {"messages": [{"role": "user", "text": "Start the caos"}], "mode": "command",
            "match": {"mission_id": "legacy-mission", "dynamic_session_id": "chat-world"}}
    with TestClient(dynamic_app().app) as client:
        assert sitrep(client, world) == EMPTY_BATCH
        chat = "/api/dashboard/games/primary/chat"
        response = post(client, chat, body)
        assert response.status_code == 200, response.text
        assert response.json()["queued"] is True
        assert post(client, chat, body).json()["queued"] is False
        draft, = snapshot(client)["drafts"]
        assert draft["node"]["kind"] == "hold_zone" and draft["node"]["title"].startswith("Chaos")
        assert draft["delivery"]["state"] == "queued"
        sync = sitrep(client, world)["dynamic_world_sync"]
        assert sync["node_id"] == draft["node_id"]
        applied = report("arland", "chat-world", revision=sync["revision"],
                         nodes=[node_report(draft, "active", 25)], ack=receipt(sync))
        sitrep(client, applied)
        assert snapshot(client)["drafts"][0]["runtime"]["state"] == "active"


def test_chat_does_not_save_an_extra_hold_when_the_current_slots_are_reserved(dynamic_app):
    world = report("arland", "chat-full")
    with TestClient(dynamic_app().app) as client:
        assert sitrep(client, world) == EMPTY_BATCH
        existing = save(client, "arland", title="Already queued hold")
        assert action(client, existing, "activate", "chat-full").json()["status"] == "queued"
        result = post(client, "/api/dashboard/chat", {
            "messages": [{"role": "user", "text": "Start the chaos"}], "mode": "command",
            "match": {"mission_id": "legacy-mission", "dynamic_session_id": "chat-full"},
        }).json()
        assert result["queued"] is False and "hold slots" in result["reply"]
        assert [draft["node_id"] for draft in snapshot(client)["drafts"]] == [existing["node_id"]]


def test_maps_and_author_routes_are_admin_only(dynamic_app):
    with TestClient(dynamic_app().app) as client:
        for path in (REGISTRY, CONTENT, CONTENT + "/secrets"):
            assert client.get(path).status_code == 401
            assert client.get(path, headers=GAME_HEADER).status_code == 401
        for suffix in ("/drafts", "/action", "/suggest"):
            assert post(client, CONTENT + suffix, {}, GAME_HEADER).status_code == 401
        profiles = {p["id"]: p for p in client.get(REGISTRY, headers=ADMIN_HEADER).json()["terrains"]}
        assert set(profiles) == {"everon", "arland"}
        assert profiles["everon"]["grid_m"] == 1000
        assert profiles["arland"]["grid_m"] == 500
        assert {name for name, _, _ in profiles["arland"]["places"]} >= {"Signal Hill", "Arleville"}
        assert profiles["arland"]["image_type"] == "image/png"
        relief = client.get(REGISTRY + "/arland", headers=ADMIN_HEADER)
        assert relief.headers["content-type"] == "image/png"
        assert relief.content[:8] == b"\x89PNG\r\n\x1a\n"
        assert client.get(REGISTRY + "/nonesuch", headers=ADMIN_HEADER).status_code == 404


def test_staged_arland_draft_waits_until_the_correct_next_match_and_survives_restart(dynamic_app):
    with TestClient(dynamic_app().app) as client:
        assert sitrep(client, report("arland", "arland-old")) == EMPTY_BATCH
        staged = save(client, "arland")
        assert action(client, staged, "stage").json()["status"] == "staged"
        assert sitrep(client, report("arland", "arland-old")) == EMPTY_BATCH
        assert sitrep(client, report("everon", "everon-now")) == EMPTY_BATCH
    with TestClient(dynamic_app().app) as client:
        assert snapshot(client)["drafts"][0]["stage"]["after_session"] == "arland-old"
        # A retired match cannot steal the staged draft, even after restart.
        assert sitrep(client, report("arland", "arland-old")) == EMPTY_BATCH
        current = report("arland", "arland-next")
        sync = sitrep(client, current)["dynamic_world_sync"]
        assert sync["node_id"] == staged["node_id"] and sync["terrain_id"] == "arland"
        assert sync["revision"] == 1 and sync["session_id"] == "arland-next"
        assert snapshot(client)["drafts"][0]["delivery"]["state"] == "sent"
    with TestClient(dynamic_app().app) as client:
        assert sitrep(client, current)["dynamic_world_sync"] == sync
        assert sitrep(client, report("arland", "arland-next", 1, [node_report(staged, "active")], receipt(sync))) == EMPTY_BATCH
        result = snapshot(client)["drafts"][0]
        assert result["delivery"]["state"] == "applied" and result["runtime"]["state"] == "active"
        assert result["stage"] is None


def test_live_hidden_discovery_is_isolated_and_cancel_requires_an_ack(dynamic_app):
    with TestClient(dynamic_app().app) as client:
        hidden = save(client, kind="hidden_discovery", title="Only authors see this", briefing="Never in a SITREP")
        assert snapshot(client)["drafts"] == []
        assert snapshot(client, True)["drafts"][0]["node"]["briefing"] == "Never in a SITREP"
        assert action(client, hidden, "activate", "match-a").status_code == 409
        assert sitrep(client, report()) == EMPTY_BATCH
        assert action(client, hidden, "activate", "wrong-match").status_code == 409
        assert action(client, hidden, "activate", "match-a").json()["status"] == "queued"
        assert client.get("/api/pending-commands", headers=GAME_HEADER).json() == EMPTY_BATCH
        sync = sitrep(client, report())["dynamic_world_sync"]
        assert sync["node"]["title"] == "Only authors see this"
        assert sitrep(client, report())["dynamic_world_sync"] == sync
        armed = report(revision=1, nodes=[node_report(hidden, "hidden")], ack=receipt(sync))
        assert sitrep(client, armed) == EMPTY_BATCH
        assert snapshot(client, True)["drafts"][0]["runtime"]["state"] == "hidden"
        telemetry = client.get("/api/game-state", headers=ADMIN_HEADER).text
        assert all(value not in telemetry for value in ("dynamic_world", hidden["node_id"], "Never in a SITREP"))
        assert post(client, CONTENT + "/drafts", {
            "terrain_id": "everon", "node_id": hidden["node_id"], "draft_revision": 1, "node": fields(),
        }).status_code == 409
        assert action(client, hidden, "cancel", "match-a").json()["status"] == "queued"
        cancel = sitrep(client, armed)["dynamic_world_sync"]
        assert cancel["action"] == "cancel" and cancel["revision"] == 2 and "node" not in cancel
        assert sitrep(client, report(revision=2, nodes=[node_report(hidden, "cancelled")], ack=receipt(cancel))) == EMPTY_BATCH
        assert snapshot(client, True)["drafts"][0]["runtime"]["state"] == "cancelled"
        assert action(client, hidden, "activate", "match-a").status_code == 409


def test_bad_negotiation_wrong_map_gaps_and_outdated_reports_fail_closed(dynamic_app):
    with TestClient(dynamic_app().app) as client:
        draft = save(client)
        assert sitrep(client, report(version=2)) == EMPTY_BATCH
        # Extra hidden data is discarded with the whole extension, not retained in general telemetry.
        assert sitrep(client, report(nodes=[{**node_report(draft, "hidden"), "title": "should not persist"}])) == EMPTY_BATCH
        assert snapshot(client)["live"] is None
        assert sitrep(client, report(bounds={"min_x": 0, "min_z": 0, "max_x": 12799, "max_z": 12800})) == EMPTY_BATCH
        assert snapshot(client)["live"]["calibrated"] is False
        assert action(client, draft, "activate", "match-a").status_code == 409
        assert sitrep(client, report()) == EMPTY_BATCH
        assert action(client, draft, "activate", "match-a").status_code == 200
        assert sitrep(client, report("arland")) == EMPTY_BATCH  # Same session cannot change terrain.
        sync = sitrep(client, report())["dynamic_world_sync"]
        assert sitrep(client, report("arland", "match-b")) == EMPTY_BATCH
        assert snapshot(client)["drafts"][0]["delivery"]["state"] == "stale"
        assert sitrep(client, report(revision=1, ack=receipt(sync))) == EMPTY_BATCH
        assert snapshot(client)["live"]["session_id"] == "match-b"


def test_rejection_does_not_count_as_active_or_block_the_next_queued_operation(dynamic_app, monkeypatch):
    module = dynamic_app()
    monkeypatch.setattr(module, "_llm_enabled", lambda: True)
    with TestClient(module.app) as client:
        first, second = save(client), save(client)
        assert sitrep(client, report())["commands"] == []
        for draft in (first, second):
            assert action(client, draft, "activate", "match-a").status_code == 200
        sync1 = sitrep(client, report())["dynamic_world_sync"]
        assert sync1["node_id"] == first["node_id"]
        latest = report(revision=1, ack=receipt(sync1, "rejected", "non_dry_terrain"))
        sync2 = sitrep(client, latest)["dynamic_world_sync"]
        assert sync2["node_id"] == second["node_id"] and sync2["revision"] == 2
        assert "dynamic_world_sync" not in sitrep(client, report())  # Regression cannot redeliver.
        result = snapshot(client)["drafts"][0]
        assert result["delivery"]["state"] == "rejected" and result["runtime"] is None
        assert result["delivery"]["reason"] == "non_dry_terrain"


def test_draft_validation_optimistic_revision_and_suggestions(dynamic_app):
    with TestClient(dynamic_app().app) as client:
        for invalid in (fields(title=" "), fields(x=2), fields(duration_s=360), fields(prefab="not allowed")):
            assert post(client, CONTENT + "/drafts", {"terrain_id": "arland", "node": invalid}).status_code == 422
        assert client.post(CONTENT + "/drafts", headers=ADMIN_HEADER, content=b"{" * 8193).status_code == 413
        suggestion = post(client, CONTENT + "/suggest", {
            "terrain_id": "arland", "kind": "hidden_discovery", "faction": "US", "x": 2506.83, "z": 2267.231,
        }).json()
        assert suggestion["origin"] == "local_template" and "Signal Hill" in suggestion["node"]["title"]
        assert snapshot(client, True)["drafts"] == []
        original = save(client, "arland")
        update = {"terrain_id": "arland", "node_id": original["node_id"], "draft_revision": 1, "node": suggestion["node"]}
        assert post(client, CONTENT + "/drafts", update).json()["draft_revision"] == 2
        assert action(client, original, "stage").status_code == 409
        assert post(client, CONTENT + "/drafts", update).status_code == 409
        assert snapshot(client)["drafts"] == []


def test_legacy_operator_orders_coexist_with_dynamic_delivery(dynamic_app):
    with TestClient(dynamic_app().app) as client:
        staged = save(client)
        assert action(client, staged, "stage").status_code == 200
        assert post(client, "/api/manual-command", {"commands": [], "time_override": 9.25}).status_code == 200
        reply = sitrep(client, report())
        assert reply["commands"] == [] and reply["time_override"] == 9.25
        assert reply["dynamic_world_sync"]["node_id"] == staged["node_id"]
        retry = sitrep(client, report())
        assert retry["time_override"] == -1 and retry["dynamic_world_sync"] == reply["dynamic_world_sync"]


def test_corrupt_storage_keeps_legacy_play_available(dynamic_app):
    module = dynamic_app()
    target = module._STATE_DIR / "dynamic_world_state" / "drafts.json"
    target.parent.mkdir(parents=True)
    target.write_text("not valid JSON")
    with TestClient(module.app) as client:
        assert sitrep(client, report()) == EMPTY_BATCH
        assert client.get(CONTENT, headers=ADMIN_HEADER).status_code == 503
        assert target.read_text() == "not valid JSON"
