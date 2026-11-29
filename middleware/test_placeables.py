"""The library has a separate game channel and fleet-scoped admin controls."""

from fastapi.testclient import TestClient
import pytest

from placeables import CatalogFrame, LibraryQuery, PlaceableLibrary, PlacementError, PlacementRequest
from test_runtime_security import ADMIN_HEADER, EMPTY_BATCH, GAME_HEADER, runtime


SESSION = "test-match-placement-01"
REPLACEMENT = "test-match-placement-02"
RES = "{0000000000000001}Prefabs/Example Van.et"
ASSET = {"kind": "vehicle", "name": "Courier Van", "source": "Test faction", "resource": RES}
COMPONENT = {"kind": "component", "name": "TestDirectorComponent", "source": "Active GameMode", "resource": ""}
DEFAULT = {"instance": SESSION, "map_id": "everon", "world": "worlds/MP/MP_Everon.ent", "bounds": [0, 0, 12800, 12800],
           "total": 2, "offset": 0, "entries": [ASSET, COMPONENT]}


def frame(**values):
    return CatalogFrame.model_validate({**DEFAULT, **values})


def placement(**values):
    return PlacementRequest.model_validate({"instance": SESSION, "asset_id": 0, "x": 100, "z": 200, "yaw": 90, **values})


def test_catalog_upload_search_and_native_receipt():
    lib = PlaceableLibrary()
    with pytest.raises(PlacementError, match="authenticated report"):
        lib.sync(frame())
    assert lib.announce(SESSION)
    assert lib.sync(frame(entries=[ASSET])) == {"next_offset": 1}
    assert lib.view()["state"] == "indexing"
    with pytest.raises(PlacementError, match="current catalog"):
        lib.queue(placement())
    assert lib.sync(frame(offset=1, entries=[COMPONENT])) == {"next_offset": -1}
    assert lib.sync(frame(offset=1, entries=[COMPONENT])) == {"next_offset": -1}
    assert lib.search(LibraryQuery(query="faction courier"))["items"][0]["resource"] == RES
    assert lib.search(LibraryQuery(kind="component"))["items"][0]["placeable"] is False
    with pytest.raises(PlacementError, match="not a placeable"):
        lib.queue(placement(asset_id=1))
    with pytest.raises(PlacementError, match="inside"):
        lib.queue(placement(z=12800))
    request = lib.queue(placement())
    assert lib.view()["placements"][0]["status"] == "queued"
    reply = lib.sync(frame(offset=-1, entries=[]))
    assert reply == {"next_offset": -1, "request_id": request["request_id"], "asset_id": 0, "x": 100, "z": 200, "yaw": 90}
    assert lib.view()["placements"][0]["status"] == "delivered"
    assert lib.sync(frame(offset=-1, entries=[])) == {"next_offset": -1}
    lib.sync(frame(offset=-1, entries=[], results=[{"request_id": request["request_id"], "status": "placed"}]))
    assert lib.view()["placements"][0]["status"] == "placed"


def test_session_replacement_and_expiry():
    now = [0.0]
    lib = PlaceableLibrary(clock=lambda: now[0])
    lib.announce(SESSION)
    lib.sync(frame())
    request = lib.queue(placement())
    assert lib.sync(frame(offset=-1, entries=[]))["request_id"] == request["request_id"]
    now[0] = 31
    assert lib.view()["state"] == "offline"
    assert lib.view()["placements"][0]["status"] == "unconfirmed"
    assert lib.sync(frame(offset=-1, entries=[])) == {"next_offset": -1}
    assert lib.announce(REPLACEMENT)
    assert lib.view()["placements"] == []
    assert not lib.announce(SESSION)
    with pytest.raises(PlacementError):
        lib.sync(frame())
    assert lib.sync(frame(instance=REPLACEMENT, offset=-1, entries=[])) == {"next_offset": 0}


def test_only_a_live_game_can_offer_the_library(runtime, monkeypatch):
    monkeypatch.setenv("GODMODE_GAMES_JSON", '{"include_local":true,"games":[]}')
    monkeypatch.setenv("GODMODE_GAMES_FILE", "")
    monkeypatch.setenv("GODMODE_GAME_ID", "asset-fixture")
    server = runtime()
    report = {"mission_id": "asset-fixture", "player_count": 0}
    channel = "/api/game-master/placeables"
    query = "/api/dashboard/games/asset-fixture/field/placeables-search"
    action = "/api/dashboard/games/asset-fixture/field/placeables-place"
    with TestClient(server.app) as client:
        assert "Placeable assets" in client.get("/dashboard").text
        for headers in ({}, ADMIN_HEADER):
            assert client.post(channel, headers=headers, json=DEFAULT).status_code == 401
        assert client.post(query, headers=GAME_HEADER, json={}).status_code == 401
        assert client.post(action, headers=GAME_HEADER, json=placement().model_dump()).status_code == 401
        assert client.post(channel, headers=GAME_HEADER, json=DEFAULT).status_code == 409
        assert client.post("/api/game-master", headers=GAME_HEADER, json=report).json() == EMPTY_BATCH
        reply = client.post("/api/game-master", headers=GAME_HEADER, json=report,
                            params={"pickup_id": SESSION, "placeables_v1": 1})
        assert reply.json() == {**EMPTY_BATCH, "placeables_v1": True}
        assert client.post(channel, headers=GAME_HEADER, json=DEFAULT).status_code == 200
        result = client.post(query, headers=ADMIN_HEADER, json={"kind": "vehicle"}).json()
        assert result["state"] == "ready" and result["items"][0]["name"] == "Courier Van"
        assert client.post(action.replace("asset-fixture", "wrong"), headers=ADMIN_HEADER,
                           json=placement().model_dump()).status_code == 404
        assert client.post(action, headers=ADMIN_HEADER, json=placement().model_dump()).json()["status"] == "queued"
        reply = client.post(channel, headers=GAME_HEADER, json=frame(offset=-1, entries=[]).model_dump()).json()
        assert reply["asset_id"] == 0
        assert client.post("/api/reset", headers=ADMIN_HEADER).status_code == 200
        assert client.post(channel, headers=GAME_HEADER, json=DEFAULT).status_code == 409


def test_duplicate_catalog_entry_and_invalid_records_are_refused():
    lib = PlaceableLibrary()
    lib.announce(SESSION)
    with pytest.raises(PlacementError, match="Duplicate"):
        lib.sync(frame(entries=[ASSET, ASSET]))
    assert lib.view()["indexed"] == 0
    with pytest.raises(ValueError):
        frame(entries=[{**COMPONENT, "resource": RES}])
    with pytest.raises(ValueError):
        placement(x=float("nan"))
