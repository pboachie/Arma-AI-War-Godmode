"""Integration regressions across SITREP, game receipts and the admin view."""

from fastapi.testclient import TestClient
import pytest

from match_director import SECTORS
from terrain_maps import TERRAINS
from test_dynamic_world import dynamic_app, node_report, post, receipt, report
from test_runtime_security import ADMIN_HEADER, GAME_HEADER, runtime


DIRECTOR = "/api/dashboard/director"


def send(client, world, players, **fields):
    response = post(client, "/api/game-master", {
        "mission_id": "stock-conflict",
        "dynamic_world": world,
        "director_runtime": {
            "version": 1, "session_id": world["session_id"], "terrain_id": world["terrain_id"],
            "scenario_id": "conflict", "revision": 0, "assignments": [],
            "capabilities": ["player_guidance", "recovery"],
            "budget": {"group_limit": 8, "groups_in_use": 0, "assignment_limit": 4, "assignments_in_use": 0},
        },
        "players": [
            {"id": ident, "name": "Fixture private display name", "faction": "US", "position": [x, 80, z]}
            for ident, (x, z) in enumerate(players, 1)
        ],
        "player_count": len(players), **fields,
    }, GAME_HEADER)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("terrain", ["everon", "arland"])
def test_guidance_uses_bundled_game_landmarks_and_observation_shows_only_public_objectives(dynamic_app, terrain):
    with TestClient(dynamic_app().app) as client:
        world = report(terrain)
        anchor = SECTORS[terrain][0].anchor
        assert post(client, DIRECTOR + "/action", {"action": "set_mode", "mode": "auto"}).is_success
        hold = send(client, world, [anchor])["dynamic_world_sync"]
        assert hold["node"]["kind"] == "hold_zone"
        guide = send(client, report(terrain, revision=hold["revision"], ack=receipt(hold), nodes=[
            node_report(hold, "active", 30),
        ]), [anchor, anchor])["director_sync"]
        assert guide["action"] == "guide" and guide["guide_kind"] == "rally" and guide["player_id"] == 2
        assert (guide["x"], guide["z"]) in {(x, z) for _, x, z in TERRAINS[terrain].places}

        before = client.get(DIRECTOR, headers=ADMIN_HEADER).json()
        assert before["objectives"] == [{"id": hold["node_id"], "kind": "hold_zone", "state": "active",
                                         "sector_id": SECTORS[terrain][0].id, "progress_pct": 30}]
        assert "Fixture private display name" not in str(before)
        hidden = send(client, report(terrain, revision=hold["revision"], ack=receipt(hold), nodes=[
            node_report(hold, "completed", 100),
        ]), [anchor])["dynamic_world_sync"]
        assert hidden["node"]["kind"] == "hidden_discovery"
        send(client, report(terrain, revision=hidden["revision"], ack=receipt(hidden), nodes=[
            node_report(hidden, "hidden", 10), node_report(hold, "completed", 100),
        ]), [anchor])
        after = client.get(DIRECTOR, headers=ADMIN_HEADER).json()
        assert all(row["kind"] != "hidden_discovery" for row in after["objectives"])
        assert hidden["node_id"] not in str(after)
        assert hidden["node"]["briefing"] not in str(after)


def test_recent_local_gameplay_pressure_does_not_stack_a_hold_on_the_busy_sector(dynamic_app):
    with TestClient(dynamic_app().app) as client:
        assert post(client, DIRECTOR + "/action", {"action": "set_mode", "mode": "observe"}).is_success
        busy, quiet = SECTORS["everon"]
        x, z = busy.anchor
        send(client, report(), [busy.anchor, quiet.anchor], contacts=[{
            "confidence": 1.0, "seconds_since_seen": 1, "last_known_position": [x, 80, z],
        }])
        view = client.get(DIRECTOR, headers=ADMIN_HEADER).json()
        assert [p["sector_id"] for p in view["proposals"] if p["state"] == "available"] == [quiet.id]


@pytest.mark.parametrize("terrain", ["everon", "arland"])
def test_128_reported_players_open_two_sectors_without_overrunning_content_budget(dynamic_app, terrain):
    with TestClient(dynamic_app().app) as client:
        assert post(client, DIRECTOR + "/action", {"action": "set_mode", "mode": "auto"}).is_success
        players = [point for sector in SECTORS[terrain] for point in [sector.anchor] * 64]
        first = send(client, report(terrain), players)["dynamic_world_sync"]
        active = [node_report(first, "active", 10)]
        second = send(client, report(terrain, revision=first["revision"], ack=receipt(first), nodes=active),
                      players)["dynamic_world_sync"]
        assert second["node"]["kind"] == first["node"]["kind"] == "hold_zone"
        assert (second["node"]["x"], second["node"]["z"]) != (first["node"]["x"], first["node"]["z"])
        active.append(node_report(second, "active", 10))
        reply = send(client, report(terrain, revision=second["revision"], ack=receipt(second), nodes=active), players)
        assert "dynamic_world_sync" not in reply
        view = client.get(DIRECTOR, headers=ADMIN_HEADER).json()
        assert len(view["objectives"]) == 2
        assert [row["players"] for row in view["sectors"]] == [64, 64]
