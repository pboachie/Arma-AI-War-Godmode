"""In-game track metadata and map orders on the authenticated game bridge."""

from fastapi.testclient import TestClient

from test_dynamic_world import dynamic_app, post, report
from test_runtime_security import ADMIN_HEADER, GAME_HEADER, EMPTY_BATCH, runtime


INTEL = "/api/dashboard/intel"
GAME = "/api/game-master"


def unit(unit_id="map-squad", unit_type="infantry_squad", strength=3):
    return {"unit_id": unit_id, "unit_type": unit_type, "strength": strength, "health_pct": 1,
            "position": [2700, 73, 1690]}


def payload(session_id="match-a", terrain_id="arland", **fields):
    return {"session_id": session_id, "terrain_id": terrain_id, "group_id": "map-squad",
            "order": "move", "x": 2690, "z": 1600, **fields}


def game(client, world, units=(), **fields):
    result = post(client, GAME, {"mission_id": "conflict-sitrep", "dynamic_world": world,
                                "friendly_units": list(units), **fields}, GAME_HEADER)
    assert result.status_code == 200
    return result.json()


def state(client):
    return client.get(INTEL, headers=ADMIN_HEADER).json()


def order(client, **fields):
    return post(client, INTEL + "/order", payload(**fields))


def test_control_is_admin_only_and_only_for_current_engine_squads(dynamic_app):
    with TestClient(dynamic_app().app) as client:
        assert client.get(INTEL, headers=GAME_HEADER).status_code == 401
        assert post(client, INTEL + "/order", payload(), GAME_HEADER).status_code == 401
        world = report("arland")
        assert order(client).status_code == 409
        assert game(client, world, [
            unit(), unit("veh_old", "vehicle"), unit("dead", strength=0), unit("scenery", "civilian"),
        ]) == EMPTY_BATCH
        assert state(client)["live"]["groups"] == ["map-squad"]
        for invalid in ({"group_id": "veh_old"}, {"group_id": "unknown"}, {"group_id": "dead"},
                        {"terrain_id": "everon"}, {"session_id": "wrong-match"}):
            assert order(client, **invalid).status_code == 409
        for invalid in ({"x": 5000}, {"order": "patrol", "z": 25}, {"order": "spawn_vehicle"}, {"parameters": "raw"}):
            assert order(client, **invalid).status_code == 422


def test_scoped_order_dispatches_once_with_model_off_and_does_not_claim_arrival(dynamic_app):
    with TestClient(dynamic_app().app) as client:
        world = report("arland")
        assert game(client, world, [unit()]) == EMPTY_BATCH
        receipt = order(client, order="defend").json()
        assert receipt["state"] == "queued"
        assert order(client).status_code == 409
        assert client.get("/api/pending-commands", headers=GAME_HEADER).json() == EMPTY_BATCH
        assert state(client)["orders"][0]["state"] == "queued"
        reply = game(client, world, [unit()])
        assert reply["commands"] == [{"command_type": "defend", "unit_id": "map-squad",
            "target_position": "2690.0,0,1600.0", "parameters": "", "narrative": "", "reasoning": ""}]
        assert state(client)["orders"][0]["state"] == "dispatched"
        assert game(client, world, [unit()]) == EMPTY_BATCH


def test_missing_group_and_mismatched_match_dont_receive_an_order(dynamic_app):
    with TestClient(dynamic_app().app) as client:
        first = report("arland")
        assert game(client, first, [unit()]) == EMPTY_BATCH
        assert order(client).is_success
        assert game(client, first) == EMPTY_BATCH
        assert state(client)["orders"][0]["state"] == "unavailable"
        assert game(client, first, [unit()]) == EMPTY_BATCH
        assert order(client).is_success
        assert game(client, report("everon", "match-b"), [unit()]) == EMPTY_BATCH
        assert state(client)["orders"][0]["state"] == "stale"
        assert game(client, first, [unit()]) == EMPTY_BATCH
        assert state(client)["live"]["session_id"] == "match-b"
        # The browser gets the coordinates' actual scope separately so it
        # can't treat a late Arland snapshot as an Everon group to command.
        snapshot = client.get("/api/game-state", headers=ADMIN_HEADER).json()
        assert snapshot["map_scope"] == {"session_id": "match-a", "terrain_id": "arland", "calibrated": True}


def test_player_display_name_is_admin_map_only_and_mount_fields_are_reported(dynamic_app):
    module = dynamic_app()
    with TestClient(module.app) as client:
        game(client, None, players=[
            {"id": 1, "name": "Torque\u202e", "is_in_vehicle": True, "vehicle_label": "M1025",
             "vehicle_seat": "operator", "faction": "US", "position": [2700, 73, 1690]},
            {"id": 2, "position": [2600, 62, 1590]},
        ], player_count=2)
        assert client.get("/api/game-state", headers=GAME_HEADER).status_code == 401
        mounted, unknown = client.get("/api/game-state", headers=ADMIN_HEADER).json()["state"]["players"]
        assert mounted["name"] == "Torque" and mounted["is_in_vehicle"] is True
        assert (mounted["vehicle_label"], mounted["vehicle_seat"], mounted["faction"]) == ("M1025", "operator", "US")
        assert unknown["name"] == "" and "is_in_vehicle" not in unknown
        assert "Torque" not in str(module.game_history[-1]["state"])
        assert "Torque" not in module._build_compact_sitrep(module.game_history[-1]["state"])
