"""In-game track metadata and map orders on the authenticated game bridge."""

import pytest
from fastapi.testclient import TestClient

from dynamic_world import LIVE_SECONDS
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


def test_native_ai_is_scoped_map_intelligence_not_a_game_command_or_model_input(dynamic_app):
    module = dynamic_app()
    with TestClient(module.app) as client:
        world = report("arland")
        track = {"track_id": "native_ai_1", "side": "enemy", "faction": "FIA", "position": [2840, 65, 1650]}
        outside = {**track, "track_id": "native_ai_2", "position": [5000, 5, 100]}
        assert game(client, world, [unit()], native_ai_tracks=[track, track, outside]) == EMPTY_BATCH
        assert state(client)["native_ai_tracks"] == [track]
        assert state(client)["live"]["groups"] == ["map-squad"]
        assert order(client, group_id="native_ai_1").status_code == 409
        assert client.get(INTEL, headers=GAME_HEADER).status_code == 401
        latest = client.get("/api/game-state", headers=ADMIN_HEADER).json()["state"]
        assert "native_ai_tracks" not in latest and "native_ai_1" not in str(module.game_history)
        assert "native_ai_1" not in module._build_compact_sitrep(module.game_history[-1]["state"])
        assert game(client, world, native_ai_tracks=[{**track, "side": "not-a-side"}]) == EMPTY_BATCH
        assert "native_ai_tracks" not in state(client)
        assert game(client, report("everon", "match-b")) == EMPTY_BATCH
        assert game(client, world, native_ai_tracks=[track]) == EMPTY_BATCH
        assert "native_ai_tracks" not in state(client)


def core_intel(scenario="ai_war_everon", nonce=1, tracks=None):
    return {"version": 1, "terrain_id": "everon", "scenario_id": scenario,
            "bounds": [0, 0, 12800, 12800], "session_id": f"core_00000000-0000-4000-8000-{nonce:012x}",
            "tracks": [] if tracks is None else tracks}


STOCK_CONTACT = {"track_id": "native_ai_17", "side": "enemy", "faction": "FIA", "position": [4510, 60, 4650]}


@pytest.mark.parametrize("scenario", ["ai_war_everon", "relay_rush"])
def test_core_telemetry_is_scoped_and_cannot_open_author_or_director_controls(dynamic_app, scenario):
    module = dynamic_app()
    intel = core_intel(scenario, tracks=[STOCK_CONTACT, STOCK_CONTACT, {**STOCK_CONTACT,
                      "track_id": "native_ai_19", "position": [50000, 65, 1690]}])
    with TestClient(module.app) as client:
        reply = game(client, None, [unit()], core_map_intel=intel)
        assert reply == EMPTY_BATCH
        assert client.get(INTEL, headers=GAME_HEADER).status_code == 401
        scope = {"session_id": intel["session_id"], "terrain_id": "everon", "calibrated": True}
        assert state(client) == {"live": None, "orders": [], "native_live": scope,
                                 "native_ai_tracks": [STOCK_CONTACT]}
        latest = client.get("/api/game-state", headers=ADMIN_HEADER).json()
        assert latest["native_map_scope"] == scope and "map_scope" not in latest
        assert "core_map_intel" not in latest["state"] and "native_ai_tracks" not in latest["state"]
        assert STOCK_CONTACT["track_id"] not in str(module.game_history)
        assert STOCK_CONTACT["track_id"] not in module._build_compact_sitrep(latest["state"])
        assert order(client, session_id=intel["session_id"], terrain_id="everon").status_code == 409
        assert order(client, session_id=intel["session_id"], terrain_id="everon",
                     group_id=STOCK_CONTACT["track_id"]).status_code == 409
        assert client.get("/api/dashboard/director", headers=ADMIN_HEADER).json()["live"] is None


def test_core_telemetry_retires_old_scopes_and_does_not_override_stock(dynamic_app):
    with TestClient(dynamic_app().app) as client:
        first = core_intel(tracks=[STOCK_CONTACT])
        second = core_intel(nonce=2)
        game(client, None, core_map_intel=first)
        assert state(client)["native_ai_tracks"] == [STOCK_CONTACT]
        game(client, None, core_map_intel=second)
        assert state(client)["native_live"]["session_id"] == second["session_id"]
        assert state(client)["native_ai_tracks"] == []
        game(client, None, core_map_intel=first)
        assert "native_ai_tracks" not in state(client)
        game(client, None, core_map_intel={**second, "bounds": [0, 0, 4096, 4096]})
        assert "native_live" not in state(client)
        world = report("arland", "stock-scope")
        arland_track = {**STOCK_CONTACT, "position": [2800, 27, 1800]}
        game(client, world, [unit()], core_map_intel=second, native_ai_tracks=[arland_track])
        assert state(client)["live"]["session_id"] == "stock-scope"
        assert state(client)["native_ai_tracks"] == [arland_track]
        assert "native_live" not in state(client)


def test_core_observations_expire_without_renewed_feed():
    from intel_orders import CoreMapIntel, IntelOrders

    now = [100.0]
    orders = IntelOrders(clock=lambda: now[0])
    orders.observe(None, {}, core_map_intel=CoreMapIntel.model_validate(core_intel(tracks=[STOCK_CONTACT])))
    assert orders.view()["native_ai_tracks"] == [STOCK_CONTACT]
    now[0] += LIVE_SECONDS
    assert orders.view() == {"live": None, "orders": []}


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


def squads(count=12):
    return [unit(f"squad-{index}") for index in range(count)]


def ids(count=12):
    return [f"squad-{index}" for index in range(count)]


def batch_payload(group_ids, **fields):
    body = payload()
    del body["group_id"]
    return {**body, "group_ids": group_ids, **fields}


def batch(client, group_ids, headers=ADMIN_HEADER, **fields):
    return post(client, INTEL + "/orders", batch_payload(group_ids, **fields), headers)


def dispatched(reply):
    return [command["unit_id"] for command in reply["commands"]]


def test_batch_is_admin_only_and_returns_one_receipt_per_group_in_order(dynamic_app):
    with TestClient(dynamic_app().app) as client:
        assert batch(client, ids(2)).status_code == 409  # nothing has reported yet
        game(client, report("arland"), squads())
        assert batch(client, ids(2), headers=GAME_HEADER).status_code == 401
        assert client.post(INTEL + "/orders", json=batch_payload(ids(2))).status_code == 401
        assert state(client)["orders"] == []
        response = batch(client, ["squad-3", "squad-1"], order="patrol")
        assert response.status_code == 200
        assert set(response.json()) == {"orders"}
        receipts = response.json()["orders"]
        assert [row["group_id"] for row in receipts] == ["squad-3", "squad-1"]
        assert len({row["id"] for row in receipts}) == 2
        assert all(set(row) == {"id", "session_id", "terrain_id", "group_id", "order", "x", "z", "state"}
                   and row["state"] == "queued" and row["order"] == "patrol" for row in receipts)
        # The singular route keeps its flat receipt and shares the pending check.
        single = order(client, group_id="squad-0")
        assert single.status_code == 200 and single.json()["group_id"] == "squad-0" and "orders" not in single.json()
        assert order(client, group_id="squad-3").status_code == 409


@pytest.mark.parametrize(("status", "group_ids", "fields"), [
    (409, ["squad-1", "unknown"], {}),
    (409, ["squad-1", "dead"], {}),
    (409, ["squad-1", "veh_old"], {}),
    (409, ["squad-1", "squad-0"], {}),  # squad-0 already has a queued order
    (409, ["squad-1"], {"session_id": "wrong-match"}),
    (409, ["squad-1"], {"terrain_id": "everon"}),
    (422, ["squad-1", "squad-2"], {"x": 5000}),
    (422, ["squad-1", "squad-2"], {"order": "patrol", "z": 25}),
    (422, [], {}),
    (422, ids(13), {}),
    (422, ["squad-1", "squad-1"], {}),
    (422, ["squad-1", "bad id"], {}),
    (422, ["squad-1", 2], {}),
    (422, "squad-1", {}),
    (422, ["squad-1"], {"group_id": "squad-2"}),
    (422, ["squad-1"], {"order": "spawn_vehicle"}),
    (422, ["squad-1"], {"parameters": "raw"}),
])
def test_rejected_batch_queues_nothing(dynamic_app, status, group_ids, fields):
    with TestClient(dynamic_app().app) as client:
        game(client, report("arland"), [
            *squads(), unit("dead", strength=0), unit("veh_old", "vehicle")])
        assert order(client, group_id="squad-0").is_success
        before = state(client)["orders"]
        assert batch(client, group_ids, **fields).status_code == status
        assert state(client)["orders"] == before


def test_batch_that_does_not_fit_the_queue_is_rejected_whole(dynamic_app):
    with TestClient(dynamic_app().app) as client:
        game(client, report("arland"), squads(13))
        assert batch(client, ids(10)).is_success
        before = state(client)["orders"]
        assert batch(client, ["squad-10", "squad-11", "squad-12"]).status_code == 429
        assert state(client)["orders"] == before
        assert batch(client, ["squad-10", "squad-11"]).is_success
        assert batch(client, ["squad-12"]).status_code == 429


def test_batch_dispatches_at_most_four_per_matching_report_with_model_off(dynamic_app, monkeypatch):
    module = dynamic_app()
    now = 100.0
    monkeypatch.setattr(module._intel_orders, "_clock", lambda: now)
    with TestClient(module.app) as client:
        world = report("arland")
        game(client, world, squads())
        assert batch(client, ids()).is_success
        assert client.get("/api/pending-commands", headers=GAME_HEADER).json() == EMPTY_BATCH
        for start in (0, 4, 8):
            now += 30.0
            assert dispatched(game(client, world, squads())) == ids()[start:start + 4]
        assert game(client, world, squads()) == EMPTY_BATCH
        assert [row["state"] for row in state(client)["orders"]] == ["dispatched"] * 12


def test_report_gap_expires_pending_waves_even_if_no_dashboard_reads_them(dynamic_app, monkeypatch):
    module = dynamic_app()
    now = 100.0
    monkeypatch.setattr(module._intel_orders, "_clock", lambda: now)
    with TestClient(module.app) as client:
        world = report("arland")
        game(client, world, squads())
        assert batch(client, ids()).is_success
        now += 30.0
        assert dispatched(game(client, world, squads())) == ids()[:4]
        now += LIVE_SECONDS
        assert game(client, world, squads()) == EMPTY_BATCH
        assert [row["state"] for row in state(client)["orders"]] == ["stale"] * 8 + ["dispatched"] * 4


def test_full_batches_keep_a_bounded_history(dynamic_app):
    module = dynamic_app()
    with TestClient(module.app) as client:
        world = report("arland")
        game(client, world, squads())
        for _ in range(3):
            assert batch(client, ids()).is_success
            for _ in range(3):
                game(client, world, squads())
        assert len(module._intel_orders._orders) == 30


def test_batch_respects_reset_and_report_freshness(dynamic_app, monkeypatch):
    module = dynamic_app()
    with TestClient(module.app) as client:
        game(client, report("arland"), squads())
        monkeypatch.setattr(module, "_resetting", True)
        response = batch(client, ids(2))
        assert response.status_code == 409 and response.json() == {"detail": "The match was reset."}
        monkeypatch.setattr(module, "_resetting", False)
        assert state(client)["orders"] == []
        now = module._intel_orders._clock()
        monkeypatch.setattr(module._intel_orders, "_clock", lambda: now + 76)
        assert batch(client, ids(2)).status_code == 409
        assert state(client)["orders"] == []
        assert client.post("/api/reset", headers=ADMIN_HEADER).is_success
        assert batch(client, ids(2)).status_code == 409


def test_batch_has_the_single_order_request_bound(dynamic_app):
    with TestClient(dynamic_app().app) as client:
        for path in ("/order", "/orders"):
            response = client.post(INTEL + path, content=b" " * 8193, headers=ADMIN_HEADER)
            assert response.status_code == 413, path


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
             "vehicle_seat": "operator", "faction": "US", "position": [2700, 73, 1690], "heading": 0},
            {"id": 2, "position": [2600, 62, 1590]},
        ], player_count=2)
        assert client.get("/api/game-state", headers=GAME_HEADER).status_code == 401
        mounted, unknown = client.get("/api/game-state", headers=ADMIN_HEADER).json()["state"]["players"]
        assert mounted["name"] == "Torque" and mounted["is_in_vehicle"] is True
        assert (mounted["vehicle_label"], mounted["vehicle_seat"], mounted["faction"]) == ("M1025", "operator", "US")
        assert mounted["heading"] == 0
        assert unknown["name"] == "" and "is_in_vehicle" not in unknown and "heading" not in unknown
        assert "Torque" not in str(module.game_history[-1]["state"])
        assert "Torque" not in module._build_compact_sitrep(module.game_history[-1]["state"])
