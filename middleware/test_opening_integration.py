"""Offline Core, HTTP, and persistence integration. No engine or provider is used."""

import asyncio
import importlib.util
import itertools
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

import auth
from opening_exchange import REPLY_CHARS
from test_runtime_security import ADMIN_HEADER, EMPTY_BATCH, GAME_HEADER, runtime
from test_dynamic_world import fields as dynamic_fields
from test_dynamic_world import report as dynamic_report
from test_match_director import extension as director_extension
from test_side_operations import operation as side_operation, outcome as side_outcome
from test_side_operations import report as side_report, route as side_route


_fake = importlib.util.spec_from_file_location("readiness_fake_core", Path(__file__).parents[1] / "tests" / "fake_core.py")
fake = importlib.util.module_from_spec(_fake)
_fake.loader.exec_module(fake)

REPORT = "/api/game-master"
SITES = REPORT + "/sites"
READ = "/api/dashboard/opening"
WRITE = READ + "/action"
SCOPED = "/api/dashboard/games/primary/field/"
FLAG = "core_runtime_v1"
SYNC = "core_opening_sync"
ROWS = "core_opening_rows"
ZONES = "core_opening_zones"


def no_provider(*args, **kwargs):
    pytest.fail("a local Readiness test requested a model")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def app_factory(runtime, monkeypatch):
    tick = itertools.count(0, 11)
    monkeypatch.setattr(auth, "time", SimpleNamespace(monotonic=lambda: next(tick)))
    for name, value in {
        "GODMODE_GAME_ID": "primary", "GODMODE_DIRECTOR_START_MODE": "off", "GODMODE_OPENING_MODE": "maintain",
        "GODMODE_LEDGER_MODE": "guard", "GODMODE_OPENING_LEARNING": "on", "GODMODE_OPENING_LATE_SCALE": "off",
        "GODMODE_OPENING_CLEAR_WIRE": "off", "GODMODE_STARTER_KEEPER": "on", "GODMODE_STARTER_LEGACY_ARM": "off",
        "GODMODE_DIRECTOR_DRAW_SECTORS": "off", "GODMODE_SIDE_OPERATION_RULES": "on",
        "GODMODE_SIDE_OPERATION_BLIND_ROUTES": "none",
    }.items():
        monkeypatch.setenv(name, value)

    def new_app():
        module = runtime()
        monkeypatch.setattr(module, "_get_llm", no_provider)
        return module
    return new_app


def everon(**options):
    return fake.FakeCore(terrain="everon", scenario="ai_war_everon", draw="us_north", host="component", **options)


def view(client):
    response = client.get(READ, headers=ADMIN_HEADER)
    assert response.status_code == 200, response.text
    return response.json()


def request_report(core, client, *, change=None):
    query, report = core.report()
    body = json.loads(report)
    if change:
        change(body)
        report = json.dumps(body, separators=(",", ":")).encode()
    response = client.post(f"{REPORT}?{query}", content=report, headers=GAME_HEADER)
    assert response.status_code == 200, response.text
    return response.json(), body, report


def sites(client, core):
    replies = []
    for _ in range(64):
        body = core.sites_frame()
        if body is None:
            return replies
        response = client.post(SITES, content=body, headers=GAME_HEADER)
        assert response.status_code == 200, response.text
        reply = response.json()
        replies.append(reply)
        # The callback is scheduled 250 ms apart on Core. Stop on an idle response
        # rather than cycling if this model has no new page or verdict to upload.
        core.apply_sites_reply(response.status_code, reply)
    pytest.fail("sites did not become idle")


def cycle(core, client, *, apply=True, change=None):
    reply, body, raw = request_report(core, client, change=change)
    if apply:
        core.apply_reply(200, reply)
        sites(client, core)
    return reply, body, raw


def drive_to_plan(core, client, *, apply=True, change=None):
    actions = []
    for _ in range(25):
        core.tick(30)
        reply, _, _ = cycle(core, client, apply=False, change=change)
        action = reply.get(SYNC, {}).get("action")
        actions.append(action)
        if action != "plan" or apply:
            core.apply_reply(200, reply)
            sites(client, core)
        if action == "plan":
            assert "policy" in actions, actions
            return reply
    pytest.fail(f"No plan after actions {actions}. Readiness: {view(client)}")


def frame(core, **fields):
    return {"version": 1, "instance": core.instance, "session_id": core.session_id,
            "terrain_id": core.terrain, "scenario_id": core.scenario, "digest": core.digest,
            "enumerated": len(core.enumerated), "offset": -1, "probe_seq": 0, "sites": [], **fields}


def test_fake_core_full_handler_negotiates_probes_acks_and_reaches_steady(app_factory):
    module = app_factory()
    client = TestClient(module.app)
    core = everon()
    hello, report, _ = cycle(core, client)
    assert report["core_runtime"]["stage"] == "hello"
    assert hello[FLAG] is True and SYNC not in hello
    plan = drive_to_plan(core, client)
    assert plan[FLAG] is True and plan[ROWS] and ZONES not in plan
    assert all(type(field) is str for row in plan[ROWS] for field in row.values())
    assert core.state()["ack"]["status"] == "applied", core.state()["ack"]
    assert core.new_probes and core.verdicts
    core.tick(120)
    reply, _, _ = cycle(core, client)
    assert reply[SYNC]["action"] == "none"
    readiness = view(client)
    assert readiness["exchange"] == "steady" and readiness["operation"]["state"] == "applied"
    assert readiness["opening"]["plan"]["plan_id"] == plan[SYNC]["plan_id"]
    assert readiness["opening"]["posts"]
    assert readiness["report_age_s"] < 75 and readiness["runtime"]["ledger"]["limit"] > 0
    telemetry = client.get("/api/game-state", headers=ADMIN_HEADER).json()["state"]
    assert not {"core_runtime", "core_opening"} & telemetry.keys()
    h = client.get("/api/health", headers=ADMIN_HEADER).json()
    assert h["director"] == {"mode": "off", "live": False, "connection": "none"}
    assert h["starter"] == {"state": "unsupported", "site": "", "age_s": -1, "ops_used": 0}
    assert h["opening"]["keeper"] == "maintain" and h["opening"]["core_build"] == core.build
    assert core.session_id not in json.dumps({k: h[k] for k in ("director", "starter", "opening")})


def test_middleware_restart_resends_exact_pending_plan_and_core_restart_retires_world(app_factory):
    core = everon()
    client = TestClient(app_factory().app)
    plan = drive_to_plan(core, client, apply=False)
    next_middleware = app_factory()
    restarted = TestClient(next_middleware.app)
    assert restarted.post(SITES, headers=GAME_HEADER, json=frame(core)).status_code == 409
    core.tick(30)
    replay, _, _ = cycle(core, restarted)
    assert replay[SYNC]["operation_id"] == plan[SYNC]["operation_id"]
    assert replay[SYNC]["revision"] == plan[SYNC]["revision"] and replay[ROWS] == plan[ROWS]
    core.tick(30)
    cycle(core, restarted)
    assert view(restarted)["operation"]["state"] == "applied"
    new = core.next_world()
    reply, _, _ = cycle(new, restarted)
    assert reply[FLAG] and SYNC not in reply
    assert restarted.post(SITES, headers=GAME_HEADER, json=frame(core)).status_code == 200
    new.tick(30)
    reply, _, _ = cycle(new, restarted)
    assert reply[SYNC]["session_id"] == new.session_id
    assert restarted.post(SITES, headers=GAME_HEADER, json=frame(core)).status_code == 409
    late, _, _ = cycle(core, restarted, apply=False)
    assert late[FLAG] and SYNC not in late
    assert view(restarted)["runtime"]["session_id"] == new.session_id


def test_opted_in_core_meets_off_start_and_never_seeds_its_stored_plan(app_factory, monkeypatch):
    old_core = everon()
    drive_to_plan(old_core, TestClient(app_factory().app))
    old_core.tick(120)
    core = old_core.next_world()
    assert core.armed and core.state()["marker"]
    monkeypatch.setenv("GODMODE_OPENING_MODE", "off")
    client = TestClient(app_factory().app)
    for n in (30, 30, 30, 30):
        core.tick(n)
        reply, _, _ = cycle(core, client)
        assert set(reply).isdisjoint({FLAG, SYNC, ROWS, ZONES})
        assert core.state()["plan"]["source"] != "stored"
    assert not core.state()["armed"] and not core.state()["marker"]
    assert any("standdown reason=helloless" in row for row in core.log_lines())


def test_fake_core_populated_report_sheds_opening_but_acks_outcomes(app_factory):
    client = TestClient(app_factory().app)
    core = everon()
    drive_to_plan(core, client)
    core.tick(120)
    core.event("deploy", pos=core._start())
    for _ in range(7):
        core.event("deploy", pos=core._start())
    core.event("wipe", row="r01", cause="self")
    _, report, _ = cycle(core, client)
    assert report["core_opening"]["outcome_seq"] > 0
    ack = core.state()["outcomes"]["ack"]
    assert ack > 0

    core.options.update(host_bytes=28_700, squads=30)
    core.tick(30)
    reply, report, raw = cycle(core, client)
    assert len(report["players"]) == 8 and len(report["enemy_units"]) >= 30
    assert report["core_runtime"]["shed"] == 7 and "core_opening" not in report
    assert len(raw) <= core.state()["policy"]["max_body"]
    assert reply[FLAG] and reply[SYNC]["outcome_ack"] >= ack and reply[SYNC]["action"] == "none"
    assert ROWS not in reply and ZONES not in reply and view(client)["opening"] is None


def test_sites_requires_flagged_full_scope_and_e5_e6_parsing(app_factory):
    client = TestClient(app_factory().app)
    core = everon()
    assert client.post(SITES, headers=GAME_HEADER, json=frame(core)).status_code == 409
    cycle(core, client)
    assert client.post(SITES, headers=GAME_HEADER, json=frame(core)).status_code == 409
    core.tick(30)
    cycle(core, client, change=lambda report: report.update(core_runtime={"version": 2}))
    assert client.post(SITES, headers=GAME_HEADER, json=frame(core)).status_code == 409
    cycle(core, client)
    for change in ({"session_id": "core_other_world"}, {"instance": "other_instance_01"},
                   {"scenario_id": "relay_rush"}, {"terrain_id": "arland"}):
        assert client.post(SITES, headers=GAME_HEADER, json=frame(core, **change)).status_code == 409
    assert client.post(SITES, headers=GAME_HEADER, json=frame(core)).status_code == 200
    assert client.post(SITES, headers=GAME_HEADER, content=b"{" + b" " * 65536).status_code == 413
    assert client.post(SITES, headers=GAME_HEADER, content=b"{").status_code == 422
    item = dict(site_id="cand_1000_1000", kind="probe", src="probe", x=1000, y=20, z=1000, r=0,
                flags=47, reason="", use="post", off=0)
    # The live mirror ignores unasked answers to a non-existent batch. The E5-bound
    # parser must still admit both frames, and E6 allows two uses of the same site.
    for cursor in (1025, 1048576):
        assert client.post(SITES, headers=GAME_HEADER, json=frame(core, offset=cursor, probe_seq=999,
                                                                sites=[item])).status_code == 200
    for cursor, rows in ((1048577, [item]), (1025, [item, item])):
        assert client.post(SITES, headers=GAME_HEADER, json=frame(core, offset=cursor, probe_seq=999,
                                                                sites=rows)).status_code == 422
    assert client.post(SITES, headers=GAME_HEADER, json=frame(core, offset=1025, probe_seq=999,
                                    sites=[item, dict(item, use="waypoint")])).status_code == 200


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["resetting", "parse", "old_epoch", "stale_director", "director", "disabled",
                                  "no_players", "old_delivery", "final_delivery"])
async def test_all_nine_reply_paths_negotiate_only_on_exact_flag(app_factory, monkeypatch, path):
    module = app_factory()
    if path == "resetting":
        module._resetting = True
    if path in {"stale_director", "director"}:
        module._director.mode = "auto"
    if path in {"no_players", "old_delivery", "final_delivery"}:
        # Exercise these legacy routing paths without creating a provider or running an LLM cycle.
        monkeypatch.setattr(module, "_llm_enabled", lambda: True)
        monkeypatch.setattr(module, "_process_sitrep_background", AsyncMock())
    if path == "old_delivery":
        monkeypatch.setattr(module, "_observe_delivery", lambda *args: object())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=module.app), base_url="http://fixture.test") as client:
        body = {"mission_id": "test_bridge", "mission_time_seconds": 40, "player_count": 0}
        if path in {"old_delivery", "final_delivery"}:
            body["player_count"] = 1
        if path in {"stale_director", "director"}:
            world = dynamic_report(terrain="arland")
            body.update(dynamic_world=world, director_runtime=director_extension(world))
        if path == "stale_director":
            fixture = await client.post(REPORT, headers=GAME_HEADER, json=body)
            assert fixture.status_code == 200 and module._director.writing
            body["mission_time_seconds"] = 10

        async def stale_upload():
            # The entry epoch is captured before consuming the streamed request.
            module._session_epoch += 1
            yield json.dumps(body).encode()

        def payload():
            if path == "old_epoch":
                return stale_upload()
            return b"not-a-report" if path == "parse" else json.dumps(body).encode()

        # Make the final branch exercise the existing command-pickup hello too.
        query = "?pickup_id=fixture_delivery_001" if path == "final_delivery" else ""
        legacy = await client.post(REPORT + query, headers=GAME_HEADER, content=payload())
        modern = await client.post(REPORT + query + ("&" if query else "?") + f"{FLAG}=1",
                                   headers=GAME_HEADER, content=payload())
        assert legacy.status_code == modern.status_code == 200
        assert modern.json().pop(FLAG) is True
        assert modern.json() == {**legacy.json(), FLAG: True}
        if path == "final_delivery":
            assert legacy.json() == {**EMPTY_BATCH, "command_pickup_v1": True}
        if path not in {"director", "final_delivery"}:
            assert legacy.content == json.dumps(EMPTY_BATCH, separators=(",", ":")).encode()
        if path == "disabled":
            for suffix in (f"?{FLAG}=0", f"?{FLAG}=1&{FLAG}=1", f"?{FLAG}=true"):
                assert (await client.post(REPORT + suffix, headers=GAME_HEADER, content=payload())).content == legacy.content


@pytest.mark.anyio
async def test_report_ingress_order_and_sites_upload_epoch(app_factory):
    module = app_factory()
    core = everon()
    client = TestClient(module.app)
    cycle(core, client)
    core.tick(30)
    cycle(core, client)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=module.app), base_url="http://fixture.test") as peer:
        queued, release = asyncio.Event(), asyncio.Event()

        async def held(raw):
            queued.set()
            await release.wait()
            yield raw

        old_query, old_body = core.report()
        first = asyncio.create_task(peer.post(f"{REPORT}?{old_query}", headers=GAME_HEADER, content=held(old_body)))
        await asyncio.wait_for(queued.wait(), 2)
        core.tick(30)
        new_q, new_body = core.report()
        next_report = await peer.post(f"{REPORT}?{new_q}", headers=GAME_HEADER, content=new_body)
        assert next_report.json()[SYNC]["session_id"] == core.session_id
        release.set()
        older = await first
        assert older.json() == {**EMPTY_BATCH, FLAG: True}
        assert module.game_history[-1]["state"]["mission_time_seconds"] == core.now

        queued.clear()
        release.clear()
        upload = asyncio.create_task(peer.post(SITES, headers=GAME_HEADER, content=held(json.dumps(frame(core)).encode())))
        await asyncio.wait_for(queued.wait(), 2)
        assert (await peer.post("/api/reset", headers=ADMIN_HEADER)).status_code == 200
        release.set()
        assert (await upload).status_code == 409
        assert (await peer.post(SITES, headers=GAME_HEADER, json=frame(core))).status_code == 409


@pytest.mark.anyio
async def test_superseded_reply_does_not_consume_newer_manual_batch(app_factory, monkeypatch):
    module = app_factory()
    queued, release = asyncio.Event(), asyncio.Event()
    take = module._take_pending_commands

    async def held(*args, **kwargs):
        if not queued.is_set():
            queued.set()
            await release.wait()
        return await take(*args, **kwargs)

    monkeypatch.setattr(module, "_take_pending_commands", held)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=module.app), base_url="http://fixture.test") as client:
        first = asyncio.create_task(client.post(REPORT, headers=GAME_HEADER, json={"mission_id": "first"}))
        try:
            await asyncio.wait_for(queued.wait(), 2)
            second = await client.post(REPORT, headers=GAME_HEADER, json={"mission_id": "second"})
            assert second.json() == EMPTY_BATCH
            note = {"narrative_broadcast": "Current world fixture"}
            assert (await client.post("/api/manual-command", headers=ADMIN_HEADER, json=note)).status_code == 200
        finally:
            release.set()
        assert (await first).json() == EMPTY_BATCH
        assert (await client.post(REPORT, headers=GAME_HEADER, json={"mission_id": "second"})).json() == {**EMPTY_BATCH, **note}


@pytest.mark.parametrize(("character", "length"), [("x", 130_900), ("é", 65_400)])
def test_http_measures_whole_reply_and_defers_same_queued_operation(app_factory, monkeypatch, character, length):
    module = app_factory()
    client = TestClient(module.app)
    core = everon()
    cycle(core, client)
    core.tick(30)
    cycle(core, client)
    core.tick(30)
    original = module._game_command_batch

    def padded(batch):
        return {**original(batch), "narrative_broadcast": character * length}

    monkeypatch.setattr(module, "_game_command_batch", padded)
    first, _, _ = cycle(core, client, apply=False)
    assert first[FLAG] and not {SYNC, ROWS, ZONES} & first.keys()
    assert len(json.dumps(first, ensure_ascii=False, separators=(",", ":")).encode()) <= REPLY_CHARS
    queued = view(client)["operation"]
    assert queued["state"] == "queued" and queued["action"] == "policy"
    monkeypatch.setattr(module, "_game_command_batch", original)
    final, _, _ = cycle(core, client)
    assert final[FLAG] and final[SYNC]["operation_id"] == queued["operation_id"] and ZONES in final


def test_http_forwards_the_observed_exchange_result_by_identity(app_factory, monkeypatch):
    module = app_factory()
    client = TestClient(module.app)
    core = everon()
    cycle(core, client)
    core.tick(30)
    observe, attach = module._opening.observe, module._opening.attach_reply
    observed = []

    def record(*args, **kwargs):
        result = observe(*args, **kwargs)
        observed.append(result)
        return result

    def check(batch, *, flagged, result=None):
        assert result is observed[-1] and result.runtime_live
        return attach(batch, flagged=flagged, result=result)

    monkeypatch.setattr(module._opening, "observe", record)
    monkeypatch.setattr(module._opening, "attach_reply", check)
    assert cycle(core, client)[0][SYNC]["session_id"] == core.session_id


def test_dashboard_world_actions_are_strict_scoped_and_compare_and_set(app_factory, monkeypatch):
    module = app_factory()
    client = TestClient(module.app)
    core = everon()
    drive_to_plan(core, client)
    core.tick(30)
    cycle(core, client)
    direct = view(client)
    assert client.get(SCOPED + "opening", headers=ADMIN_HEADER).json()["runtime"] == direct["runtime"]
    post = lambda data: client.post(SCOPED + "opening_action", headers=ADMIN_HEADER, json=data)
    revision = direct["mode"]["revision"]
    for malformed in (dict(action="set_mode", mode="off", revision=str(revision)),
                      dict(action="set_mode", mode="off", revision=False),
                      dict(action="set_mode", mode="off", revision=revision, game_id="primary"),
                      dict(action="ban", site_id="not a site")):
        assert post(malformed).status_code == 422
    assert post(dict(action="restore", site_id="some_site")).status_code == 409
    assert post(dict(action="replan", revision=revision, session_id="other_world")).status_code == 409
    assert post(dict(action="export", terrain_id="arland", scenario_id="conflict")).status_code == 409
    assert post(dict(action="export", terrain_id="everon", scenario_id="ai_war_everon")).status_code == 200
    core.event("connect")
    cycle(core, client)
    assert post(dict(action="replan", revision=revision, session_id=core.session_id)).status_code == 409
    assert post(dict(action="stand_down", revision=revision, session_id=core.session_id)).json()["source"] == "dashboard"
    assert post(dict(action="set_mode", mode="maintain", revision=revision)).status_code == 409
    reply, _, _ = cycle(core, client)
    assert reply[FLAG] and reply[SYNC]["action"] == "stand_down"
    cycle(core, client)
    assert view(client)["mode"]["stood_down"] is True
    assert client.post("/api/reset", headers=ADMIN_HEADER).status_code == 200
    assert view(client)["runtime"] is None
    assert client.post(SITES, headers=GAME_HEADER, json=frame(core)).status_code == 409
    monkeypatch.setenv("GODMODE_OPENING_MODE", "full")
    restarted = TestClient(app_factory().app)
    assert view(restarted)["mode"]["mode"] == "off"
    assert view(restarted)["mode"]["source"] == "dashboard"


@pytest.mark.anyio
async def test_dashboard_write_cannot_cross_world_while_uploading(app_factory):
    module = app_factory()
    core = everon()
    client = TestClient(module.app)
    cycle(core, client)
    cycle(core, client)
    entered, release = asyncio.Event(), asyncio.Event()

    async def held():
        entered.set()
        await release.wait()
        yield b'{"action":"set_mode","mode":"off","revision":0}'

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=module.app), base_url="http://fixture.test") as peer:
        write = asyncio.create_task(peer.post(SCOPED + "opening_action", headers=ADMIN_HEADER, content=held()))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            replacement = core.next_world()
            q, raw = replacement.report()
            advert = await peer.post(f"{REPORT}?{q}", content=raw, headers=GAME_HEADER)
            replacement.apply_reply(advert.status_code, advert.json())
            q, raw = replacement.report()
            assert (await peer.post(f"{REPORT}?{q}", content=raw, headers=GAME_HEADER)).json()[SYNC]["session_id"] == replacement.session_id
        finally:
            release.set()
        assert (await write).status_code == 409
    assert view(client)["mode"]["mode"] == "maintain"


def test_dashboard_and_sites_expire_the_paired_world(app_factory, monkeypatch):
    module = app_factory()
    client = TestClient(module.app)
    core = everon()
    cycle(core, client)
    cycle(core, client)
    age = [module._opening._seen_at + module.LIVE_SECONDS]
    monkeypatch.setattr(module._opening, "_clock", lambda: age[0])
    assert client.post(WRITE, headers=ADMIN_HEADER,
                       json={"action": "export", "terrain_id": "everon", "scenario_id": "ai_war_everon"}).status_code == 409
    age[0] += 1
    assert client.post(SITES, headers=GAME_HEADER, json=frame(core)).status_code == 409


@pytest.mark.parametrize("key", ["GODMODE_OPENING_MODE", "GODMODE_LEDGER_MODE", "GODMODE_OPENING_LEARNING",
    "GODMODE_OPENING_LATE_SCALE", "GODMODE_OPENING_CLEAR_WIRE", "GODMODE_STARTER_KEEPER",
    "GODMODE_STARTER_LEGACY_ARM", "GODMODE_DIRECTOR_DRAW_SECTORS", "GODMODE_SIDE_OPERATION_BLIND_ROUTES"])
def test_opening_startup_rejects_invalid_settings(app_factory, monkeypatch, key):
    monkeypatch.setenv(key, "invalid setting")
    with pytest.raises(ValueError, match=key):
        app_factory()


def test_opening_policy_uses_startup_settings(app_factory, monkeypatch):
    for key, value in {"GODMODE_OPENING_MODE": "full", "GODMODE_LEDGER_MODE": "enforce",
                       "GODMODE_OPENING_CLEAR_WIRE": "on", "GODMODE_OPENING_LEARNING": "frozen",
                       "GODMODE_OPENING_LATE_SCALE": "on",
                       "GODMODE_STARTER_KEEPER": "off", "GODMODE_DIRECTOR_DRAW_SECTORS": "on"}.items():
        monkeypatch.setenv(key, value)
    module = app_factory()
    client = TestClient(module.app)
    core = everon()
    for _ in range(8):
        core.tick(30)
        reply, _, _ = cycle(core, client)
        if reply.get(SYNC, {}).get("action") == "policy":
            assert (reply[SYNC]["keeper"], reply[SYNC]["ledger"], reply[SYNC]["clear_wire"], reply[SYNC]["scale_s"]) == (
                "full", "enforce", 1, 600)
            break
    else:
        pytest.fail("did not receive the configured policy")
    assert module._director.draw_sectors and view(client)["learning"]["mode"] == "frozen"
    assert client.get("/api/health", headers=ADMIN_HEADER).json()["starter"]["state"] == "off"


def test_verified_old_arland_has_only_partial_inferred_readiness(app_factory):
    module = app_factory()
    client = TestClient(module.app)
    world = dynamic_report(terrain="arland")
    response = client.post(REPORT, headers=GAME_HEADER, json={"dynamic_world": world, "player_count": 0})
    assert response.json() == EMPTY_BATCH
    readiness = view(client)
    assert readiness["runtime"] is None and readiness["profile"]["terrain"] == "arland"
    assert {check["grade"] for check in readiness["profile"]["checks"]} == {"inferred"}
    assert readiness["profile"]["state"] in {"unsupported", "degraded"}
    assert {row["id"]: row["reason"] for row in readiness["profile"]["checks"]}["director"] == "director_off"


def test_lifespan_flushes_learning_and_reset_does_not_remove_mode(app_factory, monkeypatch):
    module = app_factory()
    calls = []
    original = module._opening.flush

    def flushed():
        calls.append("flush")
        original()

    monkeypatch.setattr(module._opening, "flush", flushed)
    with TestClient(module.app) as client:
        action = client.post(WRITE, headers=ADMIN_HEADER, json={"action": "set_mode", "mode": "off", "revision": 0})
        assert action.status_code == 200
        assert client.post("/api/reset", headers=ADMIN_HEADER).status_code == 200
        assert view(client)["mode"]["mode"] == "off" and not calls
    assert calls == ["flush"]


def test_scoped_dashboard_proxy_uses_fixed_peer_paths_and_never_changes_local_mode(app_factory, monkeypatch):
    module = app_factory()
    client = TestClient(module.app)
    peer = SimpleNamespace(id="selected", kind="remote", configured=True)
    remote = AsyncMock(return_value=(200, {"fixture": "peer"}, None))
    monkeypatch.setattr(module, "_resolve_registered_game", lambda ident: peer if ident == "selected"
                        else pytest.fail("unexpected registry selection"))
    monkeypatch.setattr(module._game_registry, "remote_request", remote)
    root = "/api/dashboard/games/selected/field/"
    assert client.get(root + "opening", headers=ADMIN_HEADER).json() == {"fixture": "peer"}
    remote.assert_awaited_once_with(peer, "GET", READ, timeout=6.0)
    remote.reset_mock()
    body = {"action": "set_mode", "mode": "off", "revision": 0}
    assert client.post(root + "opening_action", headers=ADMIN_HEADER, json={**body, "revision": "0"}).status_code == 422
    remote.assert_not_awaited()
    assert client.post(root + "opening_action", headers=ADMIN_HEADER, json=body).status_code == 200
    assert remote.await_args.args == (peer, "POST", WRITE)
    assert json.loads(remote.await_args.kwargs["body"]) == body
    assert view(client)["mode"]["mode"] == "maintain"
    assert client.post(root + "opening", headers=ADMIN_HEADER, json=body).status_code == 404


def test_current_arland_starter_precedes_director_and_intel_excludes_only_current_keeper(app_factory, monkeypatch):
    monkeypatch.setenv("GODMODE_DIRECTOR_START_MODE", "observe")
    module = app_factory()
    client = TestClient(module.app)
    core = fake.FakeCore(terrain="arland", scenario="conflict", draw="E", host="hook")
    world = dynamic_report(terrain="arland", session="dw-arland")
    director = director_extension(world, "guard")
    calls = []
    original_step, original_plan = module._starter.step, module._director.plan

    def step(*args, **kwargs):
        assert module._director.view()["live"]["session_id"] == world["session_id"]
        original_step(*args, **kwargs)
        calls.append("starter")

    def plan(*args, **kwargs):
        assert calls[-1] == "starter"
        calls.append("director")
        return original_plan(*args, **kwargs)

    monkeypatch.setattr(module._starter, "step", step)
    monkeypatch.setattr(module._director, "plan", plan)
    def with_world(report):
        report.update(dynamic_world=world, director_runtime=director)

    plan_reply = drive_to_plan(core, client, change=with_world)
    assert calls and calls == ["starter", "director"] * (len(calls) // 2)
    readiness = view(client)
    assert readiness["starter"]["site"] and readiness["starter"]["state"] == "issued"
    assert plan_reply[SYNC]["action"] == "plan"
    core.tick(120)
    row = next(row for row in core.state()["rows"].values() if row["state"] == "ready")
    x, z = row["x"], row["z"]
    tracks = [{"track_id": f"native_ai_{i}", "side": "enemy", "faction": "FIA", "position": [x + dx, 40, z]}
              for i, dx in ((1, 0), (2, 100))]

    def with_tracks(report):
        with_world(report)
        report["native_ai_tracks"] = tracks

    cycle(core, client, change=with_tracks)
    assert [track["track_id"] for track in module._intel_orders.view()["native_ai_tracks"]] == ["native_ai_2"]
    cycle(core, client, change=lambda report: (with_tracks(report), report.pop("core_opening")))
    assert len(module._intel_orders.view()["native_ai_tracks"]) == 2
    health = client.get("/api/health", headers=ADMIN_HEADER).json()
    assert health["director"] == {"mode": "observe", "live": True, "connection": "live"}


def test_arland_starter_revalidates_before_relay_on_rejected_full(app_factory):
    module = app_factory()
    client = TestClient(module.app)
    core = fake.FakeCore(terrain="arland", scenario="conflict", draw="E", host="hook")
    world = dynamic_report(terrain="arland", session="dw-arland")

    def with_world(report):
        report["dynamic_world"] = world

    drive_to_plan(core, client, change=with_world)
    assert view(client)["starter"]["site"]
    original = [d for d in module._dynamic_world.view()["drafts"] if d.get("delivery")]
    assert len(original) == 1 and original[0]["delivery"]["state"] in {"queued", "sent"}
    _, raw = core.report()
    body = json.loads(raw)
    with_world(body)
    # No pickup means this report is not authoritative for the runtime lane,
    # even though its calibrated Dynamic World observation can be accepted.
    reply = client.post(REPORT + f"?{FLAG}=1", headers=GAME_HEADER, json=body)
    assert reply.status_code == 200 and reply.json()[FLAG] is True
    assert SYNC not in reply.json() and "dynamic_world_sync" not in reply.json()
    latest = next((d for d in module._dynamic_world.view()["drafts"] if d["node_id"] == original[0]["node_id"]), None)
    assert latest is None or latest["delivery"]["state"] == "stale"


def test_non_full_readiness_does_not_project_previous_world_live_details(app_factory, monkeypatch):
    module = app_factory()
    client = TestClient(module.app)
    core = fake.FakeCore(terrain="arland", scenario="conflict", draw="E", host="hook")
    world = dynamic_report(terrain="arland", session="dw-arland")
    drive_to_plan(core, client, change=lambda report: report.update(dynamic_world=world))
    assert view(client)["starter"]["site"]
    assert client.post(REPORT, headers=GAME_HEADER, json={"mission_id": "new-legacy"}).json() == EMPTY_BATCH
    data = view(client)
    assert data["runtime"] is None and data["last_runtime"]["session_id"] == core.session_id
    assert data["starter"] is data["director_leased"] is data["decision"] is data["operation"] is None
    assert data["sites"] == data["zones"] == data["frontier"] == data["log"] == []
    observed = module.time.monotonic()
    legacy_world = dict(world, session_id="dw-old-peer")
    assert client.post(REPORT, headers=GAME_HEADER, json={"mission_id": "new-legacy",
                       "dynamic_world": legacy_world, "player_count": 0}).json() == EMPTY_BATCH
    assert view(client)["profile"]["terrain"] == "arland"
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: observed + 100))
    aged = view(client)
    assert aged["report_age_s"] >= 75 and aged["starter"] is None


def test_stale_director_report_in_observe_mode_cannot_refresh_opening_authority(app_factory):
    module = app_factory()
    module._director.mode = "observe"
    client = TestClient(module.app)
    core = fake.FakeCore(terrain="arland", scenario="conflict", draw="E", host="hook")
    world = dynamic_report(terrain="arland", session="dw-arland")
    director = director_extension(world, "guard")

    def with_world(report, time_s):
        report.update(dynamic_world=world, director_runtime=director,
                      mission_id="arland-fixture", mission_time_seconds=time_s)

    cycle(core, client, change=lambda report: with_world(report, 100))
    core.tick(30)
    cycle(core, client, change=lambda report: with_world(report, 130))
    accepted = module._opening._seen_at
    core.tick(30)
    reply, _, _ = cycle(core, client, apply=False, change=lambda report: with_world(report, 120))
    assert reply[FLAG] and SYNC not in reply and module._opening._seen_at == accepted


def test_director_active_lease_joins_both_sitrep_lists_without_duplicates(app_factory, monkeypatch):
    module = app_factory()
    module._director.mode = "observe"
    client = TestClient(module.app)
    core = fake.FakeCore(terrain="arland", scenario="conflict", draw="E", host="hook")
    world = dynamic_report(terrain="arland", session="dw-arland")
    assignment = dict(operation_id="a" * 32, group_id="squad_1", role="guard",
                      state="started", seconds_remaining=50, reason="")
    director = director_extension(world, "guard", assignments=[assignment])
    unit = dict(unit_id="squad_1", unit_type="infantry_squad", faction="FIA",
                position=[1200, 40, 1200], strength=3, health_pct=1.0)
    observed = []
    observe = module._opening.observe

    def capture(*args, **kwargs):
        observed.append(kwargs["director_content"])
        return observe(*args, **kwargs)

    def with_group(body, *, duplicated=False):
        body.update(dynamic_world=world, director_runtime=director, friendly_units=[unit],
                    enemy_units=[unit] if duplicated else [])

    monkeypatch.setattr(module._opening, "observe", capture)
    cycle(core, client, change=with_group)
    core.tick(30)
    cycle(core, client, change=with_group)
    assert view(client)["director_leased"] == 3
    assert (1200, 1200) in observed[-1]
    core.tick(30)
    cycle(core, client, change=lambda body: with_group(body, duplicated=True))
    assert view(client)["director_leased"] is None
    assert (1200, 1200) not in observed[-1]


def test_current_dynamic_world_nodes_count_without_director_assignments(app_factory, monkeypatch):
    module = app_factory()
    client = TestClient(module.app)
    core = fake.FakeCore(terrain="arland", scenario="conflict", draw="E", host="hook")
    node = dynamic_fields()
    draft = client.post("/api/dashboard/content/drafts", headers=ADMIN_HEADER,
                        json={"terrain_id": "arland", "node": node})
    assert draft.status_code == 200, draft.text
    world = dynamic_report(terrain="arland", session="dw-arland",
                           nodes=[{"node_id": draft.json()["node_id"], "state": "active", "progress_pct": 0}])
    observe = module._opening.observe
    observed = []

    def record(*args, **kwargs):
        observed.append(kwargs["director_content"])
        return observe(*args, **kwargs)

    monkeypatch.setattr(module._opening, "observe", record)
    cycle(core, client, change=lambda report: report.update(dynamic_world=world))
    core.tick(30)
    reply, _, _ = cycle(core, client, change=lambda report: report.update(dynamic_world=world))
    assert SYNC in reply
    assert observed[-1] == [(node["x"], node["z"])]
    assert view(client)["director_leased"] is None


def test_draw_sector_provider_checks_each_current_census_anchor_before_planning(app_factory, monkeypatch):
    module = app_factory()
    client = TestClient(module.app)
    module._director.mode = "observe"
    core = fake.FakeCore(terrain="arland", scenario="conflict", draw="E", host="hook")
    world = dynamic_report(terrain="arland", session="dw-arland")
    ext = director_extension(world, "guard")
    atlas = module.load_atlas("arland")
    all_sites = {site.wire_id: site for site in atlas.all_sites()}
    expected = atlas.sectors("E", set(all_sites))
    assert expected and len(expected) == 2
    chosen = [next(site for site in all_sites.values() if (site.x, site.z) == sector.anchor)
              for sector in expected]
    verdicts = {site.wire_id: SimpleNamespace(x=site.x, z=site.z, off=0, has=lambda _: False)
                for site in chosen}
    requested = []
    find_usable = module._opening_census.usable
    plan_scoped = module._plan_scoped_director

    def usable(session, use):
        if use != "post":
            return find_usable(session, use)
        requested.append((session, use))
        return verdicts

    def plan(*args, **kw):
        provider = module._director._sector_provider
        observed.append(provider("arland", kw["draw"]) if provider else None)
        return set()

    def scoped(*args):
        with monkeypatch.context() as patch:
            patch.setattr(module._opening_census, "usable", usable)
            return plan_scoped(*args)

    monkeypatch.setattr(module, "_plan_scoped_director", scoped)
    monkeypatch.setattr(module._director, "plan", plan)
    observed = []

    def with_world(body):
        body.update(dynamic_world=world, director_runtime=ext)

    cycle(core, client, change=with_world)
    core.tick(30)
    cycle(core, client, change=with_world)
    assert observed == [None, None] and requested == []
    module._director.draw_sectors = True
    core.tick(30)
    cycle(core, client, change=with_world)
    assert observed[-1] == expected and requested == [(core.session_id, "post")]
    assert module._director._sector_provider is None
    # A zero offset alone is insufficient if the verdict was measured elsewhere.
    verdicts[chosen[0].wire_id].x += 20
    core.tick(30)
    cycle(core, client, change=with_world)
    assert observed[-1] is None and requested[-1] == (core.session_id, "post")


def test_old_side_draw_is_sticky_and_records_routes_but_modern_missing_facts_do_not_use_private(app_factory, monkeypatch):
    module = app_factory()
    client = TestClient(module.app)
    atlas = module.load_atlas("everon")
    clock = [100.0]
    monkeypatch.setattr(module._side_operations, "_clock", lambda: clock[0])
    start = atlas.draw("us_north").us_xyz
    key = "fixture_supply"
    route = side_route(key, defense=False)
    private = {sid: (start[0] + delta, start[2], 5) for sid, delta in
               ((route["pickup_site_id"], 100), (route["delivery_site_id"], 180))}
    reads = []

    def private_data(*args):
        reads.append(args)
        return SimpleNamespace(side_sites=private)

    monkeypatch.setattr(module, "load_private", private_data)
    learned = []
    monkeypatch.setattr(module._opening_learner, "record_route", lambda *args: learned.append(args))

    def post(side, *, players=0, position=None, pickup="fixture_pickup_001", modern=None):
        body = {"mission_id": "fixture_side", "player_count": players, "side_operations": side}
        if position is not None:
            body["players"] = [{"id": 1, "position": position, "faction": "US", "health": 1.0}]
        if modern is not None:
            body["core_runtime"] = modern
        response = client.post(REPORT + "?pickup_id=" + pickup, headers=GAME_HEADER, json=body)
        assert response.status_code == 200
        return response.json()

    empty = side_report(routes=[dict(route, eligible_players=0)])
    first = side_report(routes=[route])
    assert "side_operation_start" not in post(empty)
    assert "side_operation_start" not in post(first, players=1, position=list(start))
    clock[0] += 180
    start_reply = post(first, players=1, position=list(start))
    operation = start_reply["side_operation_start"]
    assert operation["route_id"] == key and reads
    post(side_report(1, routes=[route], active=side_operation(operation, "active")), players=1, position=list(start))
    post(side_report(2, routes=[route], outcomes=[side_outcome(operation, 2, "completed", "")]),
         players=1, position=list(start))
    assert learned == [("everon", "ai_war_everon", key, "started"), ("everon", "ai_war_everon", key, "completed")]

    reads.clear()
    modern_empty = dict(empty, session_id="fixture-modern")
    modern_first = dict(first, session_id="fixture-modern")
    assert "side_operation_start" not in post(modern_empty, pickup="fixture_pickup_002", modern={"version": 2})
    assert "side_operation_start" not in post(modern_first, players=1, position=list(start), pickup="fixture_pickup_002")
    assert not reads
    status = client.get("/api/health", headers=ADMIN_HEADER).json()["side_operations"]
    assert status["model"] == "disabled" and status["valid_routes"] == 0 and status["placed_routes"] == 0


def test_modern_side_ownership_survives_shedding_but_not_a_new_world(app_factory):
    client = TestClient(app_factory().app)
    core = everon()
    route = dict(side_route("test_route"), pickup_site_id="test_route_pickup", delivery_site_id="test_route_delivery")

    def fresh_sites(core):
        x, z = core._start()
        for row in core.enumerated:
            if row["kind"] == "side_op":
                row.update(x=x + 50, z=z + 50, r=5)

    def with_side(report, *, shed_bases=False):
        report["side_operations"] = side_report(session="side_" + core.instance, routes=[route])
        if shed_bases and "core_runtime" in report:
            report["core_runtime"].pop("bases", None)

    def status():
        return client.get("/api/health", headers=ADMIN_HEADER).json()["side_operations"]

    fresh_sites(core)
    cycle(core, client)
    core.tick(30)
    cycle(core, client, change=with_side)
    core.tick(30)
    cycle(core, client, change=lambda report: with_side(report, shed_bases=True))
    assert status()["placed_routes"] == status()["valid_routes"] == 1

    core = core.next_world()
    fresh_sites(core)
    cycle(core, client)
    for _ in range(2):
        core.tick(30)
        cycle(core, client, change=lambda report: with_side(report, shed_bases=True))
    assert status()["routes"] == 1 and status()["placed_routes"] == status()["valid_routes"] == 0


@pytest.mark.parametrize("scenario", ["ai_war_everon", "relay_rush", "conflict"])
def test_reference_keeper_random_scripts_preserve_design_invariants(scenario):
    for seed in range(700):
        result = fake.play(fake.random_script(seed, scenario=scenario, marker=seed % 2 == 0))
        assert not result["violations"], (scenario, seed, result["violations"])


def test_reference_keeper_idle_connection_for_six_hours():
    result = fake.run_script("idle_6h")
    assert not result["violations"] and result["core"].state()["phase"] == "unattended"
