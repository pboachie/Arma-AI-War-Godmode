"""Offline contract tests for the authenticated Core v1 bridge."""

import asyncio
import json
import math
import re
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

import auth
import game_registry
import opening_wire
import side_operations
import terrain_atlas
from side_operations import (
    DrawInference,
    SideOperationLoop,
    SideOperationReport,
    band_reach_m,
    draw_hostile_sites,
    fill_route_facts,
    infer_draw,
    parse_blind_routes,
    parse_model_deadline_setting,
    parse_route_allow_list,
    parse_rules_setting,
    parse_side_operation_answer,
    parse_side_operation_choice,
    place_routes,
    side_site_id,
)
from test_dynamic_world import dynamic_app, report as world_report  # noqa: F401 (fixture)
from test_match_director import director_app, extension, mode as director_mode, roster  # noqa: F401 (fixture)
from test_match_director import sitrep as director_sitrep
from test_runtime_security import ADMIN_HEADER, EMPTY_BATCH, GAME_HEADER, runtime


pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def bridge(runtime, monkeypatch):
    module = runtime()
    monkeypatch.setattr(module, "LLM_PROVIDER", "ollama")
    legacy = AsyncMock()
    model = AsyncMock(return_value='{"choice":1}')
    monkeypatch.setattr(module, "_process_sitrep_background", legacy)
    monkeypatch.setattr(module, "_get_llm", lambda: SimpleNamespace(ainvoke=model))
    now = [1000.0]
    monkeypatch.setattr(module, "_side_operations", SideOperationLoop(clock=lambda: now[0]))
    # Simulate reports at regular intervals without wall-clock sleeps. The
    # side-operation clock is advanced separately to test acknowledgement TTLs.
    rate_time = count(step=11)
    monkeypatch.setattr(auth, "time", SimpleNamespace(monotonic=lambda: next(rate_time)))

    async with AsyncClient(transport=ASGITransport(app=module.app), base_url="http://test") as client:
        async def post(side=None, *, players=1, **fields):
            payload = {"mission_id": "everon", "player_count": players, **fields}
            if side is not None:
                payload["side_operations"] = side
            response = await client.post("/api/game-master", headers=GAME_HEADER, json=payload)
            assert response.status_code == 200, response.text
            return response.json()

        async def finish():
            await module._side_operation_task
            return json.loads(model.await_args.args[0][-1].content)

        try:
            yield SimpleNamespace(module=module, client=client, post=post, finish=finish,
                                  model=model, legacy=legacy, now=now)
        finally:
            await module._cancel_session_work()


def route(route_id, *, defense=True, players=1):
    return {
        "route_id": route_id, "pickup_site_id": f"{route_id}-pickup", "delivery_site_id": f"{route_id}-delivery",
        "pickup_name": "Depot", "delivery_name": "Forward base", "faction": "US",
        "allows_defense": defense, "eligible_players": players,
    }


def report(revision=0, *, session="core-map-a", routes=None, active=None, outcomes=()):
    result = {"version": 1, "session_id": session, "revision": revision, "outcomes": list(outcomes),
              "routes": [route("east"), route("west")] if routes is None else routes}
    if active is not None:
        result["active"] = active
    return result


def operation(start, status):
    return {**{field: start[field] for field in ("operation_id", "route_id", "kind")}, "status": status}


def outcome(start, revision, status, reason):
    return {**operation(start, status), "revision": revision, "reason": reason}


def options(context):
    return [(item["kind"], item["route_id"]) for item in context["opportunities"]]


async def test_supply_completion_offers_same_route_defense_once(bridge):
    initial = report(routes=[route("east"), route("west"), route("unavailable", players=0)])
    assert await bridge.post(initial) == EMPTY_BATCH
    assert options(await bridge.finish()) == [("supply_run", "east"), ("supply_run", "west")]

    # Neither another auth domain nor the legacy polling API can consume the start.
    denied = await bridge.client.post("/api/game-master", headers=ADMIN_HEADER, json={"side_operations": initial})
    assert denied.status_code == 401
    polled = await bridge.client.get("/api/pending-commands", headers=GAME_HEADER)
    assert polled.json() == EMPTY_BATCH

    bridge.module._last_good_responses["everon"] = bridge.module.parse_llm_response(json.dumps({
        "commands": [{"command_type": "move", "unit_id": "g1"}, {"command_type": "side_operation_start"}],
        "side_operation_start": {"operation_id": "model-invented"},
    }))
    replies = await asyncio.gather(bridge.post(initial), bridge.post(initial))
    delivered, = [reply for reply in replies if "side_operation_start" in reply]
    supply = delivered["side_operation_start"]
    assert delivered["commands"] == []  # the provider fallback is not a ready game batch
    assert supply == {"version": 1, "session_id": "core-map-a", "revision": 0, "route_id": "east",
                      "operation_id": supply["operation_id"], "kind": "supply_run"}
    assert re.fullmatch(r"[0-9a-f]{32}", supply["operation_id"])
    assert bridge.model.await_count == 1

    for revision, status in [(1, "active"), (2, "picked_up")]:
        assert "side_operation_start" not in await bridge.post(report(revision, active=operation(supply, status)))
    assert bridge.model.await_count == 1

    completed = outcome(supply, 3, "completed", "delivered")
    delivered_report = report(3, outcomes=[completed])
    assert "side_operation_start" not in await bridge.post(delivered_report)
    context = await bridge.finish()
    assert options(context) == [("defense", "east"), ("supply_run", "east"), ("supply_run", "west")]
    assert context["previous_outcomes"] == [{k: v for k, v in completed.items() if k != "operation_id"}]

    defense = (await bridge.post(delivered_report))["side_operation_start"]
    assert (defense["kind"], defense["route_id"], defense["revision"]) == ("defense", "east", 3)
    assert defense["operation_id"] != supply["operation_id"]
    assert await bridge.post(delivered_report) == EMPTY_BATCH

    defended = outcome(defense, 5, "completed", "held")
    # Outcomes are revision-ordered even if the producer serializes them in reverse.
    assert await bridge.post(report(5, outcomes=[defended, completed])) == EMPTY_BATCH
    assert options(await bridge.finish()) == [("supply_run", "east"), ("supply_run", "west")]
    assert await bridge.post(delivered_report) == EMPTY_BATCH  # replay cannot consume rev 5's choice


@pytest.mark.parametrize("status", ["failed", "expired", "rejected"])
async def test_core_failure_reroutes_to_an_alternative(bridge, status):
    initial = report()
    await bridge.post(initial)
    await bridge.finish()
    start = (await bridge.post(initial))["side_operation_start"]

    failed = outcome(start, 1, status, "delivery_unavailable")
    latest = report(1, outcomes=[failed])
    assert await bridge.post(latest) == EMPTY_BATCH
    context = await bridge.finish()
    assert options(context) == [("supply_run", "west")]
    assert context["previous_outcomes"][0]["status"] == status
    assert context["previous_outcomes"][0]["reason"] == "delivery_unavailable"
    assert await bridge.post(initial) == EMPTY_BATCH
    retry = (await bridge.post(latest))["side_operation_start"]
    assert (retry["route_id"], retry["revision"]) == ("west", 1)
    assert retry["operation_id"] != start["operation_id"]


async def test_republished_failure_does_not_extend_its_backoff(bridge):
    routes = [route("east")]
    state = report(routes=routes)
    await bridge.post(state)
    await bridge.finish()
    start = (await bridge.post(state))["side_operation_start"]
    failed = outcome(start, 1, "failed", "missed_delivery")
    state = report(1, routes=routes, outcomes=[failed])
    for advance in (0, 29):
        bridge.now[0] += advance
        assert await bridge.post(state) == EMPTY_BATCH
        assert bridge.model.await_count == 1
    bridge.now[0] += 1
    assert await bridge.post(state) == EMPTY_BATCH
    assert options(await bridge.finish()) == [("supply_run", "east")]

    start = (await bridge.post(state))["side_operation_start"]
    state = report(2, routes=routes, outcomes=[failed, outcome(start, 2, "failed", "missed_delivery")])
    for advance in (0, 59):
        bridge.now[0] += advance
        assert await bridge.post(state) == EMPTY_BATCH
        assert bridge.model.await_count == 2
    bridge.now[0] += 1
    await bridge.post(state)
    await bridge.finish()
    assert bridge.model.await_count == 3


async def test_ignored_start_waits_for_ack_then_reroutes_without_inventing_an_outcome(bridge):
    state = report()
    await bridge.post(state)
    await bridge.finish()
    first = (await bridge.post(state))["side_operation_start"]
    bridge.now[0] += 119
    assert await bridge.post(state) == EMPTY_BATCH
    assert bridge.model.await_count == 1
    bridge.now[0] += 1
    assert await bridge.post(state) == EMPTY_BATCH
    context = await bridge.finish()
    assert options(context) == [("supply_run", "west")]
    assert context["previous_outcomes"] == []
    second = (await bridge.post(state))["side_operation_start"]
    assert first["operation_id"] != second["operation_id"]
    assert first["revision"] == second["revision"] == 0


@pytest.mark.parametrize("later_operation", [False, True])
async def test_defense_requires_current_permission_and_no_later_operation(bridge, later_operation):
    delivery = outcome({"operation_id": "delivered", "route_id": "east", "kind": "supply_run"},
                       3, "completed", "delivered")
    outcomes = [delivery]
    if later_operation:
        outcomes.append(outcome({"operation_id": "later", "route_id": "west", "kind": "supply_run"},
                                4, "expired", "route_closed"))
    routes = [route("east", defense=later_operation), route("west")]
    assert await bridge.post(report(outcomes[-1]["revision"], routes=routes, outcomes=outcomes)) == EMPTY_BATCH
    assert all(kind == "supply_run" for kind, _ in options(await bridge.finish()))


async def test_model_context_limits_choices_and_keeps_the_latest_outcomes(bridge):
    routes = [route(f"route-{i}") for i in range(12)]
    outcomes = [outcome({"operation_id": f"core-{i}", "route_id": "retired", "kind": "defense"},
                        i, "completed", "held") for i in range(1, 13)]
    await bridge.post(report(12, routes=routes, outcomes=list(reversed(outcomes))))
    context = await bridge.finish()
    assert options(context) == [("supply_run", f"route-{i}") for i in range(8)]
    assert [item["revision"] for item in context["previous_outcomes"]] == list(range(5, 13))


@pytest.mark.parametrize("change", ["revision", "core_session", "mission", "campaign", "zero_players"])
async def test_inflight_model_decision_cannot_cross_a_context_change(bridge, change):
    started, release = asyncio.Event(), asyncio.Event()

    async def blocked(_messages):
        started.set()
        await release.wait()
        return '{"choice":1}'

    bridge.model.side_effect = blocked
    original, latest, fields = report(), report(), {}
    assert await bridge.post(original) == EMPTY_BATCH
    await asyncio.wait_for(started.wait(), timeout=3)
    if change == "revision":
        latest = report(1, routes=[route("west")])
    elif change == "core_session":
        latest = report(session="core-map-b")
    elif change == "mission":
        fields = {"mission_id": "another-mission"}
    elif change == "zero_players":
        fields = {"players": 0}
    if change == "campaign":
        assert (await bridge.client.post("/api/campaign/reset", headers=ADMIN_HEADER)).status_code == 200
    else:
        reply = await bridge.post(latest, **fields)
        assert "side_operation_start" not in reply
    release.set()
    await bridge.finish()

    bridge.model.side_effect = None
    if change in ("core_session", "revision"):
        assert await bridge.post(original) == EMPTY_BATCH
        assert bridge.model.await_count == 1
    if change == "zero_players":
        fields = {}
    assert await bridge.post(latest, **fields) == EMPTY_BATCH
    await bridge.finish()
    next_start = (await bridge.post(latest, **fields))["side_operation_start"]
    assert next_start["session_id"] == latest["session_id"]
    assert next_start["revision"] == latest["revision"]
    assert next_start["route_id"] == ("west" if change == "revision" else "east")


@pytest.mark.parametrize("change", ["revision", "core_session", "campaign", "api_reset", "stale", "route", "legacy"])
async def test_queued_start_requires_a_current_eligible_report(bridge, change):
    state = report()
    await bridge.post(state)
    await bridge.finish()
    if change == "revision":
        state = report(1)
    elif change == "core_session":
        state = report(session="core-map-b")
    elif change == "campaign":
        assert (await bridge.client.post("/api/campaign/reset", headers=ADMIN_HEADER)).status_code == 200
    elif change == "api_reset":
        assert (await bridge.client.post("/api/reset", headers=ADMIN_HEADER)).status_code == 200
    elif change == "stale":
        bridge.now[0] += 120
    elif change == "route":
        state = report(routes=[route("east", players=0), route("west")])
    elif change == "legacy":
        assert await bridge.post() == EMPTY_BATCH
    assert await bridge.post(state) == EMPTY_BATCH
    assert options(await bridge.finish())[0][1] == ("west" if change == "route" else "east")


@pytest.mark.parametrize("endpoint", ["/api/reset", "/api/campaign/reset"])
async def test_resets_do_not_release_an_already_issued_start(bridge, endpoint):
    state = report()
    await bridge.post(state)
    await bridge.finish()
    assert "side_operation_start" in await bridge.post(state)
    assert (await bridge.client.post(endpoint, headers=ADMIN_HEADER)).status_code == 200
    assert await bridge.post(state) == EMPTY_BATCH
    assert bridge.model.await_count == 1


@pytest.mark.parametrize("output", [
    '{"choice":0}', '{"choice":2}', '{"choice":1,"operation_id":"invented"}',
    '{"choice":1,"coords":[0,0,0],"resource":"fake","status":"completed"}',
    '{"side_operation_start":{"route_id":"east","kind":"defense"}}',
])
async def test_abstention_and_hostile_or_unsupported_proposals_do_not_start(bridge, output):
    bridge.model.return_value = output
    state = report(routes=[route("east")])
    assert await bridge.post(state) == EMPTY_BATCH
    assert options(await bridge.finish()) == [("supply_run", "east")]
    assert await bridge.post(state) == EMPTY_BATCH
    assert bridge.model.await_count == 1


def test_choice_parser_rejects_ambiguous_or_repaired_json():
    for bad in ('[ {"choice":1} ]', '{"choice":true}', '{"choice":"1"}', '{"choice":1.0}',
                '{"choice":0,"choice":1}', '{"choice":1', 'answer: {"choice":1}', '{"choice":1} {}'):
        assert parse_side_operation_choice(bad) == 0
    assert parse_side_operation_choice('{"choice":1}') == 1


async def test_disabled_and_old_clients_preserve_legacy_processing(bridge, monkeypatch):
    assert await bridge.post() == EMPTY_BATCH
    assert bridge.legacy.await_count == 1
    for ext in (report(routes=[]), report(routes=[route("east", players=0)]), {**report(), "version": 2}):
        assert await bridge.post(ext) == EMPTY_BATCH
    assert "side_operation_start" not in await bridge.post(report(), players=0)
    assert bridge.legacy.await_count == 4
    monkeypatch.setattr(bridge.module, "LLM_PROVIDER", "disabled")
    queued = await bridge.client.post("/api/manual-command", headers=ADMIN_HEADER, json={
        "narrative_broadcast": "Fixture", "side_operation_start": {"operation_id": "forged"},
    })
    assert queued.status_code == 200
    assert await bridge.post(report()) == {**EMPTY_BATCH, "narrative_broadcast": "Fixture"}
    assert bridge.module._side_operation_task is None
    bridge.model.assert_not_awaited()


async def test_mission_fields_are_bounded_preserved_and_shared_with_the_choice_model(bridge):
    mission_state = {
        "active_scenario_id": "convoy", "active_archetype": "convoy_escort", "escalation_curve": "standard_bell",
        "current_phase": "contact", "phase_intensity": 0.75, "mission_progress_pct": 0.4, "alert_level": "yellow",
        "waves_completed": 2, "total_player_kills": 4, "total_player_deaths": 1, "total_opfor_spawned": 9,
        "total_opfor_destroyed": 5, "opfor_casualty_rate": 0.55, "player_casualty_rate": 0.2,
        "force_ratio_assessment": "balanced", "completed_objectives": ["first"], "failed_objectives": [],
        "active_minefields": ["mine_1"], "recommended_next_archetype": "fob_defense",
    }
    oversized = {**mission_state, "completed_objectives": ["older"] * 40 + ["x" * 129, {"id": "bad"}, "latest"],
                 "phase_intensity": 1.1, "waves_completed": True, "unknown": "strip me"}
    assert await bridge.post(report(), mission_state=oversized) == EMPTY_BATCH
    context = await bridge.finish()
    observed = (await bridge.client.get("/api/game-state", headers=ADMIN_HEADER)).json()["state"]
    expected = {**mission_state, "completed_objectives": ["older"] * 29 + ["latest"]}
    del expected["phase_intensity"], expected["waves_completed"]
    assert observed["mission_state"] == context["mission_state"] == expected

    bad_side = report(routes=[route(f"route-{i}") for i in range(129)])
    assert await bridge.post(bad_side, mission_state=mission_state) == EMPTY_BATCH
    stored = (await bridge.client.get("/api/game-state", headers=ADMIN_HEADER)).json()["state"]
    assert "side_operations" not in stored
    assert stored["mission_state"] == mission_state


# Deterministic rules fallback (GODMODE_SIDE_OPERATION_RULES, on by default in the server).
# The bridge fixture above builds a rules=False loop, so the cases above pin the model-only mode.

SETTLE = side_operations._RULES_SETTLE_SECONDS
START_FIELDS = {"version", "session_id", "revision", "operation_id", "route_id", "kind"}
# The fixture routes carry no route facts, as from Core 1.0.14 without the private site file. The rules
# offer such a route only when GODMODE_SIDE_OPERATION_BLIND_ROUTES lists it, so the cases below that
# exercise the rules on fact-less routes list them explicitly.
BLIND = frozenset({"east", "west"})


@pytest.fixture(params=["disabled", "ollama"])
def provider(request):
    return request.param


async def _bridge(runtime, monkeypatch, provider, deadline=30.0, routes=None, blind=BLIND):
    module = runtime()
    monkeypatch.setattr(module, "LLM_PROVIDER", provider)
    legacy = AsyncMock()
    model = AsyncMock(side_effect=RuntimeError("provider down"))
    monkeypatch.setattr(module, "_process_sitrep_background", legacy)
    monkeypatch.setattr(module, "_get_llm", lambda: SimpleNamespace(ainvoke=model))
    monkeypatch.setattr(module, "LLM_MAX_RETRIES", 1)
    now = [1000.0]
    monkeypatch.setattr(module, "_side_operations",
                        SideOperationLoop(clock=lambda: now[0], rules=True, model_deadline=deadline, routes=routes,
                                          blind_routes=blind))
    rate_time = count(step=11)
    monkeypatch.setattr(auth, "time", SimpleNamespace(monotonic=lambda: next(rate_time)))
    client = AsyncClient(transport=ASGITransport(app=module.app), base_url="http://test")

    async def post(side=None, *, players=1, **fields):
        payload = {"mission_id": "everon", "player_count": players, **fields}
        if side is not None:
            payload["side_operations"] = side
        response = await client.post("/api/game-master", headers=GAME_HEADER, json=payload)
        assert response.status_code == 200, response.text
        return response.json()

    async def settle():
        task = module._side_operation_task
        if task is not None:
            await task

    async def health():
        response = await client.get("/api/health", headers=ADMIN_HEADER)
        assert response.status_code == 200, response.text
        return response.json()["side_operations"]

    return SimpleNamespace(module=module, client=client, post=post, settle=settle, model=model, now=now,
                           legacy=legacy, health=health)


@pytest.fixture
async def rules(runtime, monkeypatch, provider):
    bridge = await _bridge(runtime, monkeypatch, provider)
    try:
        yield bridge
    finally:
        await bridge.module._cancel_session_work()
        await bridge.client.aclose()


@pytest.fixture
async def offline(runtime, monkeypatch):
    bridge = await _bridge(runtime, monkeypatch, "disabled")
    try:
        yield bridge
    finally:
        await bridge.client.aclose()


@pytest.fixture
async def online(runtime, monkeypatch):
    bridge = await _bridge(runtime, monkeypatch, "ollama")
    try:
        yield bridge
    finally:
        await bridge.module._cancel_session_work()
        await bridge.client.aclose()


async def first_start(bridge, state):
    """Post reports until the fallback issues a start. Returns (start, seconds waited)."""
    waited = 0
    for _ in range(40):
        reply = await bridge.post(state)
        await bridge.settle()
        if "side_operation_start" in reply:
            return reply["side_operation_start"], waited
        bridge.now[0] += 5
        waited += 5
    raise AssertionError("The fallback never started an operation")


async def test_rules_start_a_supply_run_without_a_working_model(rules, provider):
    state = report()
    assert await rules.post(state) == EMPTY_BATCH  # deployed players get a moment before the first task
    await rules.settle()
    start, waited = await first_start(rules, state)
    assert SETTLE <= waited <= SETTLE + 10
    assert set(start) == START_FIELDS
    assert (start["version"], start["session_id"], start["revision"], start["kind"]) == (1, "core-map-a", 0, "supply_run")
    assert start["route_id"] in ("east", "west") and re.fullmatch(r"[0-9a-f]{32}", start["operation_id"])
    assert rules.module._side_operations.last_start["source"] == "rules"
    # Returned once. The acknowledgement window is unchanged.
    assert await rules.post(state) == EMPTY_BATCH
    if provider == "disabled":
        assert rules.module._side_operation_task is None
        rules.model.assert_not_awaited()


async def test_no_start_without_players_or_eligibility(offline):
    offline.now[0] += 600
    assert await offline.post(report(), players=0) == EMPTY_BATCH
    assert await offline.post(report(routes=[route("east", players=0)])) == EMPTY_BATCH
    assert await offline.post(report(routes=[])) == EMPTY_BATCH
    assert await offline.post() == EMPTY_BATCH
    offline.now[0] += 600
    assert await offline.post(report(routes=[route("east", players=0)])) == EMPTY_BATCH
    # Eligibility restarts the settle period; the old idle time does not count.
    assert await offline.post(report()) == EMPTY_BATCH
    offline.now[0] += SETTLE
    assert "side_operation_start" in await offline.post(report())


async def test_manual_batch_and_start_share_the_disabled_reply(offline):
    await offline.post(report())
    offline.now[0] += SETTLE
    queued = await offline.client.post("/api/manual-command", headers=ADMIN_HEADER, json={
        "narrative_broadcast": "Fixture", "side_operation_start": {"operation_id": "forged"},
    })
    assert queued.status_code == 200
    reply = await offline.post(report())
    start = reply.pop("side_operation_start")
    assert reply == {**EMPTY_BATCH, "narrative_broadcast": "Fixture"}
    assert set(start) == START_FIELDS and start["operation_id"] != "forged"
    polled = await offline.client.get("/api/pending-commands", headers=GAME_HEADER)
    assert polled.json() == EMPTY_BATCH


async def test_completion_earns_one_same_route_defense_then_rest_and_rotation(offline):
    await offline.post(report())
    offline.now[0] += SETTLE
    supply = (await offline.post(report()))["side_operation_start"]
    for revision, status in [(1, "active"), (2, "picked_up")]:
        assert await offline.post(report(revision, active=operation(supply, status))) == EMPTY_BATCH
    delivered = outcome(supply, 3, "completed", "cargo_delivered")
    defense = (await offline.post(report(3, outcomes=[delivered])))["side_operation_start"]
    assert (defense["kind"], defense["route_id"], defense["revision"]) == ("defense", supply["route_id"], 3)
    assert await offline.post(report(3, outcomes=[delivered])) == EMPTY_BATCH
    held = outcome(defense, 5, "completed", "hold_verified")
    after = report(5, outcomes=[delivered, held])
    assert await offline.post(after) == EMPTY_BATCH
    offline.now[0] += side_operations._RULES_REST_SECONDS - 1
    assert await offline.post(after) == EMPTY_BATCH
    offline.now[0] += 1
    following = (await offline.post(after))["side_operation_start"]
    other = {"east": "west", "west": "east"}[supply["route_id"]]
    assert (following["kind"], following["route_id"], following["revision"]) == ("supply_run", other, 5)


async def test_failed_delivery_never_earns_a_defense(offline):
    await offline.post(report())
    offline.now[0] += SETTLE
    supply = (await offline.post(report()))["side_operation_start"]
    failed = report(1, outcomes=[outcome(supply, 1, "failed", "carrier_unavailable")])
    assert await offline.post(failed) == EMPTY_BATCH
    offline.now[0] += side_operations._RULES_RETRY_REST_SECONDS
    retry = (await offline.post(failed))["side_operation_start"]
    assert retry["kind"] == "supply_run" and retry["route_id"] != supply["route_id"]


async def test_untouched_expiries_slow_the_rules_down(offline):
    routes = [route("east")]
    state = report(routes=routes)
    await offline.post(state)
    offline.now[0] += SETTLE
    history = []
    for attempt, rest in enumerate((300, 600, 1200, 1800, 1800), 1):
        start = (await offline.post(state))["side_operation_start"]
        history.append(outcome(start, attempt, "expired", "time_limit"))
        state = report(attempt, routes=routes, outcomes=history)
        assert await offline.post(state) == EMPTY_BATCH
        offline.now[0] += rest - 1
        assert await offline.post(state) == EMPTY_BATCH
        offline.now[0] += 1


async def test_unacknowledged_rules_start_reroutes_without_inventing_an_outcome(offline):
    state = report()
    await offline.post(state)
    offline.now[0] += SETTLE
    first = (await offline.post(state))["side_operation_start"]
    offline.now[0] += 119
    assert await offline.post(state) == EMPTY_BATCH
    offline.now[0] += 1
    second = (await offline.post(state))["side_operation_start"]
    assert second["route_id"] != first["route_id"] and second["operation_id"] != first["operation_id"]
    assert first["revision"] == second["revision"] == 0


async def test_resets_do_not_duplicate_a_rules_start(offline):
    state = report()
    await offline.post(state)
    offline.now[0] += SETTLE
    assert "side_operation_start" in await offline.post(state)
    for endpoint in ("/api/reset", "/api/campaign/reset"):
        assert (await offline.client.post(endpoint, headers=ADMIN_HEADER)).status_code == 200
        assert await offline.post(state) == EMPTY_BATCH


async def test_working_model_overrides_the_rules_pick_and_pacing(online):
    online.model.side_effect = None
    online.model.return_value = '{"choice":2}'
    state = report()
    assert await online.post(state) == EMPTY_BATCH
    await online.settle()
    context = json.loads(online.model.await_args.args[0][-1].content)
    assert options(context) == [("supply_run", "east"), ("supply_run", "west")]
    assert context["recommended_choice"] in (1, 2)
    start = (await online.post(state))["side_operation_start"]  # no settle period for a model's choice
    assert start["route_id"] == "west"
    assert online.module._side_operations.last_start["source"] == "model"


@pytest.mark.parametrize("output", [
    '{"choice":3}', '{"choice":1,"operation_id":"invented"}', "```json\n{\"choice\":1}\n```",
    '{"side_operation_start":{"route_id":"east","kind":"defense"}}', "",
])
async def test_unusable_model_output_falls_back_to_rules_and_cannot_shape_the_start(online, output):
    online.model.side_effect = None
    online.model.return_value = output
    state = report(routes=[route("east")])
    start, _ = await first_start(online, state)
    assert set(start) == START_FIELDS
    assert (start["kind"], start["route_id"], start["revision"]) == ("supply_run", "east", 0)
    assert online.module._side_operations.last_start["source"] == "rules"


async def test_explicit_abstention_is_bounded(online):
    online.model.side_effect = None
    online.model.return_value = '{"choice":0}'
    state = report(routes=[route("east")])
    for asked in (1, 2):
        assert await online.post(state) == EMPTY_BATCH
        await online.settle()
        assert online.model.await_count == asked
        assert await online.post(state) == EMPTY_BATCH  # not asked again inside the retry window
        online.now[0] += 60
    assert await online.post(state) == EMPTY_BATCH
    await online.settle()
    assert online.model.await_count == 3
    start = (await online.post(state))["side_operation_start"]
    assert start["route_id"] == "east"
    assert online.module._side_operations.last_start["source"] == "rules"


async def test_hung_model_loses_to_the_deadline_and_its_late_answer_is_ignored(online):
    started, release = asyncio.Event(), asyncio.Event()

    async def blocked(_messages):
        started.set()
        await release.wait()
        return '{"choice":2}'

    online.model.side_effect = blocked
    state = report()
    assert await online.post(state) == EMPTY_BATCH
    await asyncio.wait_for(started.wait(), timeout=3)
    online.now[0] += 29
    assert await online.post(state) == EMPTY_BATCH
    online.now[0] += SETTLE
    start = (await online.post(state))["side_operation_start"]
    assert online.module._side_operations.last_start["source"] == "rules"
    release.set()
    await online.settle()
    assert await online.post(state) == EMPTY_BATCH
    assert start["revision"] == 0


async def test_repeated_model_failures_stop_spending_model_calls(online):
    state = report()
    await online.post(state)
    await online.settle()
    assert online.model.await_count == 1  # failed before the settle period ended
    online.now[0] += SETTLE
    assert await online.post(state) == EMPTY_BATCH
    await online.settle()
    assert online.model.await_count == 2  # failed again: the rules pick is queued and the model is paused
    assert online.module._side_model_retry_at > 0
    assert (await online.health())["model"] == "paused"
    first = (await online.post(state))["side_operation_start"]
    failed = report(1, outcomes=[outcome(first, 1, "failed", "drop_outside_delivery")])
    assert await online.post(failed) == EMPTY_BATCH
    online.now[0] += side_operations._RULES_RETRY_REST_SECONDS
    second = (await online.post(failed))["side_operation_start"]  # rules answer inside the request
    assert second["route_id"] != first["route_id"]
    assert online.model.await_count == 2 and online.module._side_operation_task.done()


def loop_with(report_data, *, now=1000.0, can_start=True, **options_):
    clock = [now]
    options_.setdefault("blind_routes", BLIND)
    loop = SideOperationLoop(clock=lambda: clock[0], rules=True, **options_)
    assert loop.observe(SideOperationReport.model_validate(report_data), ("everon", "c", 0), can_start=can_start) is can_start
    return loop, clock


def rules_pick(loop, clock, report_data):
    clock[0] += SETTLE
    loop.observe(SideOperationReport.model_validate(report_data), ("everon", "c", 0), can_start=True)
    decision = loop.begin_decision()
    loop.resolve(decision, None)
    return loop.take_start()


def test_first_route_is_stable_within_a_match_and_varies_between_matches():
    seen = set()
    for index in range(16):
        data = report(session=f"core-map-{index}")
        picks = {rules_pick(*loop_with(data), data)["route_id"] for _ in range(3)}
        assert len(picks) == 1
        seen |= picks
    assert seen == {"east", "west"}


def test_director_owned_or_playerless_reports_never_reach_the_rules():
    data = report()
    loop, clock = loop_with(data, can_start=False)
    clock[0] += 3600
    assert loop.observe(SideOperationReport.model_validate(data), ("everon", "c", 0), can_start=False) is False
    assert loop.begin_decision() is None and loop.take_start() is None


def test_optional_route_facts_steer_the_rules_and_old_core_reports_still_validate():
    near = {**route("near"), "nearest_player_m": 240, "hostile": False}
    far = {**route("far"), "nearest_player_m": 2400}
    enemy = {**route("enemy"), "nearest_player_m": 10, "hostile": True}
    remote = {**route("remote"), "nearest_player_m": 4500}
    for index in range(8):
        data = report(session=f"core-map-{index}", routes=[enemy, far, remote, near])
        blind = {r["route_id"] for r in data["routes"]}
        assert rules_pick(*loop_with(data, blind_routes=blind), data)["route_id"] == "near"
        data = report(session=f"core-map-{index}", routes=[enemy, remote])
        loop, clock = loop_with(data)
        assert rules_pick(loop, clock, data) is None
        assert loop.begin_decision() is None  # asks again later instead of spinning
    assert SideOperationReport.model_validate(report()).routes[0].nearest_player_m is None
    odd = SideOperationReport.model_validate(report(routes=[{**route("east"), "nearest_player_m": -1, "hostile": 1}]))
    assert (odd.routes[0].nearest_player_m, odd.routes[0].hostile) == (None, None)


def test_learned_weight_breaks_ties_but_never_beats_rotation():
    data = report()
    clock = [1000.0]
    loop = SideOperationLoop(clock=lambda: clock[0], rules=True, weight={"east": 0.9, "west": 0.2}.get,
                             blind_routes=BLIND)
    loop.observe(SideOperationReport.model_validate(data), ("everon", "c", 0), can_start=True)
    assert rules_pick(loop, clock, data)["route_id"] == "east"


def test_answer_parser_separates_abstention_from_unusable_text():
    assert parse_side_operation_answer('{"choice":0}') == 0
    assert parse_side_operation_answer('{"choice":8}') == 8
    for bad in ('{"choice":9}', '{"choice":-1}', '{"choice":true}', '{"choice":"1"}', '{"choice":1.0}',
                '[{"choice":1}]', '{"choice":1} {}', "", "x" * 257):
        assert parse_side_operation_answer(bad) is None


def test_operations_the_middleware_did_not_propose_are_followed_not_fought():
    data = report()
    loop, clock = loop_with(data)
    foreign = {"operation_id": "core-local-1", "route_id": "east", "kind": "supply_run"}
    active = report(1, active={**foreign, "status": "active"})
    assert loop.observe(SideOperationReport.model_validate(active), ("everon", "c", 0), can_start=True)
    assert loop.status()["state"] == "active" and loop.begin_decision() is None
    done = report(3, outcomes=[{**foreign, "status": "completed", "reason": "cargo_delivered", "revision": 3}])
    assert loop.observe(SideOperationReport.model_validate(done), ("everon", "c", 0), can_start=True)
    decision = loop.begin_decision()
    assert [(o.kind, o.route.route_id) for o in decision.options][0] == ("defense", "east")
    loop.resolve(decision, None)
    start = loop.take_start()
    assert (start["kind"], start["route_id"], start["revision"]) == ("defense", "east", 3)
    assert loop.status()["state"] == "awaiting_core" and loop.status()["last_start"]["source"] == "rules"


def test_status_names_why_nothing_is_running():
    loop = SideOperationLoop(clock=lambda: 0.0, rules=True)
    assert loop.status()["state"] == "unavailable"
    loop, clock = loop_with(report(routes=[route("east", players=0)]))
    assert loop.status()["state"] == "waiting_for_players"
    loop, clock = loop_with(report(routes=[route("east", players=0)]), can_start=False)  # an empty server
    assert loop.status()["state"] == "waiting_for_players"
    loop, clock = loop_with(report(), can_start=False)
    assert loop.status()["state"] == "not_permitted"
    loop, clock = loop_with(report())
    assert loop.status() == {"state": "ready", "rules": True, "routes": 2, "eligible_routes": 2, "allowed_routes": 2,
                             "placed_routes": 0, "valid_routes": 2, "revision": 0, "next_decision_in_s": 0,
                             "last_start": None}
    loop.resolve(loop.begin_decision(), None)
    assert loop.status()["state"] == "resting" and loop.status()["next_decision_in_s"] == SETTLE
    # A SITREP without a valid side-operation report leaves no map to describe.
    loop.observe(None, ("everon", "c", 0), can_start=True)
    assert loop.status() == {"state": "unavailable", "rules": True, "routes": 0, "eligible_routes": 0,
                             "allowed_routes": 0, "placed_routes": 0, "valid_routes": 0, "revision": None,
                             "next_decision_in_s": None, "last_start": None}
    loop, clock = loop_with(report(routes=[]))
    assert loop.status()["state"] == "unavailable"
    # A mistyped allow-list is visible instead of looking like an endless rest.
    loop, clock = loop_with(report(), routes={"lamentin-harbour"})
    assert (loop.status()["state"], loop.status()["allowed_routes"]) == ("routes_not_allowed", 0)


def decide(loop):
    """One rules decision on the loop's current report, as the server makes it with no model."""
    decision = loop.begin_decision()
    if decision is not None:
        loop.resolve(decision, None)
    return loop.take_start()


def observe(loop, report_data, *, can_start=True):
    return loop.observe(SideOperationReport.model_validate(report_data), ("everon", "c", 0), can_start=can_start)


@pytest.mark.parametrize("case", ["allow_list", "hostile"])
def test_rules_return_to_a_backed_off_route_when_no_other_route_is_theirs_to_start(case):
    if case == "allow_list":
        routes, extra, status, rest = [route("east"), route("west")], {"routes": {"east"}}, "expired", 300
    else:
        routes, extra, status, rest = [{**route("west"), "hostile": True}, route("east")], {}, "failed", 60
    data = report(routes=routes)
    loop, clock = loop_with(data, **extra)
    first = rules_pick(loop, clock, data)
    assert first["route_id"] == "east"
    after = report(1, routes=routes, outcomes=[outcome(first, 1, status, "time_limit")])
    observe(loop, after)
    assert decide(loop) is None  # the other route is not one the rules may start
    clock[0] += rest - 1
    observe(loop, after)
    assert decide(loop) is None
    clock[0] += 1
    observe(loop, after)
    retry = decide(loop)
    # Hiding the backed-off route here would stall supply runs for the rest of the match.
    assert (retry["kind"], retry["route_id"], retry["revision"]) == ("supply_run", "east", 1)


def test_allow_list_limits_rules_picks_and_their_defense():
    for index in range(8):
        data = report(session=f"core-map-{index}")
        assert rules_pick(*loop_with(data, routes={"west"}), data)["route_id"] == "west"
    # A completed run on an unlisted route (a model's pick, say) earns no rules defense there.
    loop, clock = loop_with(report(), routes={"west"})
    delivered = {"operation_id": "model-1", "route_id": "east", "kind": "supply_run",
                 "status": "completed", "reason": "cargo_delivered", "revision": 3}
    done = report(3, outcomes=[delivered])
    observe(loop, done)
    decision = loop.begin_decision()
    assert [(o.kind, o.route.route_id) for o in decision.options][0] == ("defense", "east")  # a model still sees it
    loop.resolve(decision, None)
    assert loop.take_start() is None
    clock[0] += side_operations._RULES_REST_SECONDS
    observe(loop, done)
    start = decide(loop)
    assert (start["kind"], start["route_id"]) == ("supply_run", "west")


async def test_allow_list_binds_the_rules_not_a_healthy_model(runtime, monkeypatch):
    bridge = await _bridge(runtime, monkeypatch, "ollama", routes={"west"})
    try:
        bridge.model.side_effect = None
        bridge.model.return_value = '{"choice":1}'
        state = report()
        assert await bridge.post(state) == EMPTY_BATCH
        await bridge.settle()
        context = json.loads(bridge.model.await_args.args[0][-1].content)
        assert options(context) == [("supply_run", "east"), ("supply_run", "west")]
        assert context["recommended_choice"] == 2
        start = (await bridge.post(state))["side_operation_start"]
        assert start["route_id"] == "east"
        assert bridge.module._side_operations.last_start["source"] == "model"
    finally:
        await bridge.module._cancel_session_work()
        await bridge.client.aclose()


SETTINGS = ("GODMODE_SIDE_OPERATION_RULES", "GODMODE_SIDE_OPERATION_MODEL_DEADLINE_S", "GODMODE_SIDE_OPERATION_ROUTES")


def test_side_operation_settings_are_read_at_startup(runtime, monkeypatch):
    for key in SETTINGS:
        monkeypatch.delenv(key, raising=False)
    loop = runtime()._side_operations
    assert (loop.rules, loop.model_deadline, loop.allowed_routes) == (True, 30.0, None)
    for key, value in zip(SETTINGS, ("off", "75", " sawmill_resupply, ,")):
        monkeypatch.setenv(key, value)
    loop = runtime()._side_operations
    assert (loop.rules, loop.model_deadline, loop.allowed_routes) == (False, 75.0, frozenset({"sawmill_resupply"}))
    for key in SETTINGS:
        monkeypatch.setenv(key, "")  # Compose passes an unset optional setting as an empty value
    loop = runtime()._side_operations
    assert (loop.rules, loop.model_deadline, loop.allowed_routes) == (True, 30.0, None)
    for key, value in zip(SETTINGS, ("maybe", "120", "lamentin harbour")):
        monkeypatch.setenv(key, value)
        with pytest.raises(ValueError, match=key):
            runtime()
        monkeypatch.setenv(key, "")


async def test_the_shipped_configuration_starts_supply_runs_without_a_model(runtime, monkeypatch):
    for key in (*SETTINGS, "GODMODE_SIDE_OPERATION_BLIND_ROUTES"):
        monkeypatch.delenv(key, raising=False)
    module = runtime()  # LLM_PROVIDER=disabled and every side-operation setting at its default
    def no_model():
        pytest.fail("the model client must not be constructed")

    monkeypatch.setattr(module, "_get_llm", no_model)
    now = [1000.0]
    monkeypatch.setattr(module._side_operations, "_clock", lambda: now[0])  # the server's own loop
    assert module._side_operations.blind_routes == frozenset()  # GODMODE_SIDE_OPERATION_BLIND_ROUTES: none
    rate_time = count(step=11)
    monkeypatch.setattr(auth, "time", SimpleNamespace(monotonic=lambda: next(rate_time)))
    hints = report(routes=[{**route("east"), "hostile": False, "nearest_player_m": 300},
                           {**route("west"), "hostile": False, "nearest_player_m": 900}])
    async with AsyncClient(transport=ASGITransport(app=module.app), base_url="http://test") as client:
        async def post(side, players=1):
            payload = {"mission_id": "everon", "player_count": players, "side_operations": side}
            response = await client.post("/api/game-master", headers=GAME_HEADER, json=payload)
            assert response.status_code == 200, response.text
            return response.json()

        async def state():
            return (await client.get("/api/health", headers=ADMIN_HEADER)).json()["side_operations"]["state"]

        # Routes the middleware cannot place against the draw: the default blind list offers none.
        assert await post(report(), players=0) == EMPTY_BATCH
        assert await post(report()) == EMPTY_BATCH
        now[0] += SETTLE
        assert await post(hints) == EMPTY_BATCH  # accepted wire hints are not placement evidence
        assert await state() == "routes_unplaced"
        # Inject WP-M14's seam before the real loop observes this report. Never serialize placement.
        observe_before_m14 = module._side_operations.observe

        def observe_placed(side, scope, *, can_start):
            enriched = fill_route_facts(side, site_positions={
                "east-pickup": (1000, 1000, 10), "east-delivery": (1100, 1000, 10),
                "west-pickup": (1800, 1000, 10), "west-delivery": (1900, 1000, 10),
            }, hostile_sites=frozenset(), keeper_points=(), player_positions=[(900, 1000)])
            return observe_before_m14(enriched, scope, can_start=can_start)

        monkeypatch.setattr(module._side_operations, "observe", observe_placed)
        now[0] += side_operations._NO_CHOICE_SECONDS
        start = (await post(report()))["side_operation_start"]
        assert set(start) == START_FIELDS and (start["kind"], start["route_id"]) == ("supply_run", "east")
        assert await post(report()) == EMPTY_BATCH
    assert module._side_operation_task is None


def test_side_operation_settings_reject_ambiguous_values():
    assert parse_rules_setting(None) and parse_rules_setting(" ON ") and not parse_rules_setting("Off")
    for bad in ("maybe", "disabled", "of"):
        with pytest.raises(ValueError):
            parse_rules_setting(bad)
    assert parse_model_deadline_setting(None) == 30.0 and parse_model_deadline_setting(" 1 ") == 1.0
    for bad in ("0", "0.5", "75.5", "abc", "nan", "inf", "-5"):
        with pytest.raises(ValueError):
            parse_model_deadline_setting(bad)
    assert parse_route_allow_list(None) is None and parse_route_allow_list(" , ") is None
    assert parse_route_allow_list("a.b,c:d-e_f,a.b") == frozenset({"a.b", "c:d-e_f"})
    for bad in ("lamentin harbour", "x" * 129, "route/1", ",".join(f"r{i}" for i in range(129))):
        with pytest.raises(ValueError):
            parse_route_allow_list(bad)
    with pytest.raises(ValueError):
        SideOperationLoop(model_deadline=76)


async def test_health_explains_side_operations_without_identifiers(offline):
    assert await offline.health() == {
        "state": "unavailable", "rules": True, "routes": 0, "eligible_routes": 0, "allowed_routes": 0,
        "placed_routes": 0, "valid_routes": 0, "revision": None, "next_decision_in_s": None, "last_start": None,
        "model": "disabled",
    }
    state = report(routes=[{**route("east"), "nearest_player_m": 240}, route("west")])
    assert await offline.post(state) == EMPTY_BATCH
    status = await offline.health()
    assert (status["state"], status["next_decision_in_s"], status["eligible_routes"]) == ("resting", SETTLE, 2)
    offline.now[0] += SETTLE
    start = (await offline.post(state))["side_operation_start"]
    status = await offline.health()
    assert status["state"] == "awaiting_core"
    assert status["last_start"] == {"source": "rules", "kind": "supply_run", "route_id": start["route_id"],
                                    "revision": 0}
    fleet = (await offline.client.get("/api/dashboard/fleet", headers=ADMIN_HEADER)).json()
    assert fleet["games"][0]["side_operation_status"] == {
        "state": "awaiting_core", "rules": True, "model": "disabled", "routes": 2, "eligible_routes": 2,
    }
    assert await offline.post(report(1, routes=state["routes"], active=operation(start, "active"))) == EMPTY_BATCH
    status = await offline.health()
    assert status["state"] == "active"
    text = json.dumps(status)
    for private in (start["operation_id"], "core-map-a", "nearest_player_m", "240", "player_id", "position"):
        assert private not in text
    assert await offline.post() == EMPTY_BATCH  # a SITREP without side operations
    assert (await offline.health())["state"] == "unavailable"


def test_fleet_summary_keeps_only_bounded_side_operation_fields_from_a_peer():
    assert game_registry._side_operation_status(None) is None  # an older peer
    assert game_registry._side_operation_status({
        "state": "ready\n" + "x" * 64, "rules": "yes", "model": ["available"], "routes": True,
        "eligible_routes": 500, "last_start": {"operation_id": "leak"}, "players": [1],
    }) == {"state": "ready " + "x" * 26, "rules": None, "model": None, "routes": None, "eligible_routes": None}


async def test_provider_timeout_is_a_failure_and_the_rules_decide(runtime, monkeypatch):
    bridge = await _bridge(runtime, monkeypatch, "ollama", deadline=1.0)

    async def hang(_messages):
        await asyncio.Event().wait()

    bridge.model.side_effect = hang
    try:
        state = report(routes=[route("east")])
        assert await bridge.post(state) == EMPTY_BATCH
        await asyncio.wait_for(bridge.settle(), timeout=10)  # ended by the configured model deadline
        assert bridge.module._side_model_failures == 1
        assert (await bridge.health())["model"] == "available"
        bridge.now[0] += SETTLE
        assert await bridge.post(state) == EMPTY_BATCH
        await asyncio.wait_for(bridge.settle(), timeout=10)
        assert (await bridge.health())["model"] == "paused"
        start = (await bridge.post(state))["side_operation_start"]
        assert start["route_id"] == "east" and bridge.module._side_operations.last_start["source"] == "rules"
        assert bridge.model.await_count == 2
        assert (await bridge.client.post("/api/reset", headers=ADMIN_HEADER)).status_code == 200
        assert (await bridge.health())["model"] == "available"  # a reset allows the model again
    finally:
        await bridge.module._cancel_session_work()
        await bridge.client.aclose()


@pytest.mark.parametrize("finished_while_down", [False, True])
async def test_a_restarted_middleware_follows_the_operation_core_is_running(offline, finished_while_down):
    # A fresh process (this fixture) meets an operation the previous process proposed.
    running = {"operation_id": "proposed-before-restart", "route_id": "west", "kind": "supply_run"}
    offline.now[0] += 3600
    if not finished_while_down:
        for revision, status in ((4, "active"), (5, "picked_up")):
            for _ in range(3):
                assert await offline.post(report(revision, active={**running, "status": status})) == EMPTY_BATCH
                assert (await offline.health())["state"] == status
                offline.now[0] += 300
    delivered = report(6, outcomes=[{**running, "status": "completed", "reason": "cargo_delivered", "revision": 6}])
    # The reported success earns its follow-up at once, on the same route, exactly once.
    defense = (await offline.post(delivered))["side_operation_start"]
    assert (defense["kind"], defense["route_id"], defense["revision"]) == ("defense", "west", 6)
    assert defense["operation_id"] != running["operation_id"]
    assert await offline.post(delivered) == EMPTY_BATCH
    assert (await offline.health())["state"] == "awaiting_core"
    holding = report(7, outcomes=delivered["outcomes"], active=operation(defense, "active"))
    offline.now[0] += 600
    assert await offline.post(holding) == EMPTY_BATCH
    assert (await offline.health())["state"] == "active"


def test_a_restart_rests_by_the_latest_outcome_not_by_replayed_history():
    def played(index, route_id, kind, status):
        return {"operation_id": f"core-{index}", "route_id": route_id, "kind": kind, "status": status,
                "reason": "replayed", "revision": index}

    ring = [played(1, "east", "supply_run", "expired"), played(2, "east", "supply_run", "expired"),
            played(3, "east", "supply_run", "expired"), played(4, "west", "supply_run", "completed"),
            played(6, "west", "defense", "completed")]
    data = report(6, outcomes=ring)
    loop, clock = loop_with(data)  # a fresh process meets Core's whole outcome ring at once
    clock[0] += side_operations._RULES_REST_SECONDS - 1
    observe(loop, data)
    assert decide(loop) is None
    clock[0] += 1
    observe(loop, data)
    assert decide(loop)["kind"] == "supply_run"  # not the 20 minutes the third old expiry would impose


async def test_stock_conflict_without_routes_keeps_its_legacy_replies(rules, provider):
    for _ in range(6):
        assert await rules.post() == EMPTY_BATCH
        await rules.settle()
        rules.now[0] += 600
    assert rules.module._side_operation_task is None
    rules.model.assert_not_awaited()
    assert rules.legacy.await_count == (6 if provider == "ollama" else 0)
    assert (await rules.health())["state"] == "unavailable"


def test_a_director_owned_match_never_reaches_the_rules(director_app, monkeypatch):
    module, _ = director_app
    now = [1000.0]
    monkeypatch.setattr(module, "_side_operations", SideOperationLoop(clock=lambda: now[0], rules=True,
                                                                      blind_routes=BLIND))
    with TestClient(module.app) as client:
        world, players = world_report("everon"), roster("everon")
        ext = extension(world)

        def sitrep():
            return director_sitrep(client, world, ext, players=players, side_operations=report())

        director_mode(client, "auto")
        for _ in range(4):
            assert "side_operation_start" not in sitrep()
            now[0] += 600
        assert client.get("/api/health", headers=ADMIN_HEADER).json()["side_operations"]["state"] == "not_permitted"
        director_mode(client, "off")  # hand the match back: the rules settle, then start
        assert "side_operation_start" not in sitrep()
        now[0] += SETTLE
        assert sitrep()["side_operation_start"]["kind"] == "supply_run"


async def test_concurrent_reports_cannot_take_a_rules_start_twice(offline):
    state = report()
    await offline.post(state)
    offline.now[0] += SETTLE
    replies = await asyncio.gather(*(offline.post(state) for _ in range(4)))
    assert len([reply for reply in replies if "side_operation_start" in reply]) == 1


def test_model_abstentions_are_bounded_per_operation():
    routes = [route("east")]
    data = report(routes=routes)
    loop, clock = loop_with(data)
    clock[0] += SETTLE
    for _ in range(2):
        observe(loop, data)
        loop.resolve(loop.begin_decision(), 0)
        assert loop.take_start() is None
        clock[0] += 60
    observe(loop, data)
    loop.resolve(loop.begin_decision(), 0)
    start = loop.take_start()
    assert start["route_id"] == "east" and loop.last_start["source"] == "rules"
    observe(loop, report(1, routes=routes, active=operation(start, "active")))
    failed = report(2, routes=routes, outcomes=[outcome(start, 2, "failed", "carrier_unavailable")])
    observe(loop, failed)
    clock[0] += 60
    observe(loop, failed)
    loop.resolve(loop.begin_decision(), 0)  # an operation ran since: the model may defer again
    assert loop.take_start() is None and loop.status()["state"] == "resting"


def test_model_prompt_gains_route_facts_and_a_recommendation_but_no_player_distance():
    data = report(routes=[{**route("east"), "nearest_player_m": 240, "hostile": False}, route("west")])
    loop, _ = loop_with(data)
    prompt = json.loads(loop.begin_decision().prompt_data(None))
    east, west = prompt["opportunities"]
    assert east["hostile"] is False and "hostile" not in west
    assert prompt["recommended_choice"] in (1, 2)
    assert "nearest_player_m" not in json.dumps(prompt) and "240" not in json.dumps(prompt)
    # With the rules off the model sees exactly the prompt it saw before.
    legacy = SideOperationLoop(clock=lambda: 1000.0)
    legacy.observe(SideOperationReport.model_validate(report()), ("everon", "c", 0), can_start=True)
    assert set(json.loads(legacy.begin_decision().prompt_data(None))) == {"opportunities", "previous_outcomes"}


@pytest.mark.parametrize("weight", [lambda _: 1 / 0, lambda _: math.nan, lambda _: None, lambda _: -3])
def test_a_faulty_learner_cannot_break_or_skew_the_rules(weight):
    for index in range(8):
        data = report(session=f"core-map-{index}")
        expected = rules_pick(*loop_with(data), data)["route_id"]
        assert rules_pick(*loop_with(data, weight=weight), data)["route_id"] == expected
    data = report()
    clamped = rules_pick(*loop_with(data, weight={"west": 7.5}.get), data)
    assert clamped["route_id"] == rules_pick(*loop_with(data, weight={"west": 1.0}.get), data)["route_id"] == "west"


# Route facts, the draw filter, reach by band and the blind-route rule (DESIGN.md 7.3, WP-M10).
# Site geometry is synthetic, built from the public atlas base coordinates: the real side-operation site
# coordinates are private run-time data and never appear in the repository.

EVERON = terrain_atlas.load_atlas("everon")
HQ_NORTH, HQ_SOUTH = EVERON.base("base_hqnorth"), EVERON.base("base_hqsouth")


def _along(fraction, dx=0.0, dz=0.0):
    return (HQ_NORTH.x + (HQ_SOUTH.x - HQ_NORTH.x) * fraction + dx,
            HQ_NORTH.z + (HQ_SOUTH.z - HQ_NORTH.z) * fraction + dz)


# harbour_run stands beside the north main base (delivery 192 m, pickup 484 m from its centre); inland_run
# lies between the two main bases (more than 1,800 m from either).
SITES = {
    side_site_id("harbour_run-pickup"): (HQ_NORTH.x + 300, HQ_NORTH.z - 380, 12.0),
    side_site_id("harbour_run-delivery"): (HQ_NORTH.x + 120, HQ_NORTH.z - 150, 22.0),
    side_site_id("inland_run-pickup"): (*_along(0.55), 12.0),
    side_site_id("inland_run-delivery"): (*_along(0.55, 100, 50), 22.0),
}
CENSUS_BASES = {base.game_id: (base.x, base.z, base.radius_m) for base in EVERON.bases()}


def at(base, dx=30.0, dz=20.0):
    return (base.x + dx, base.z + dz)


def everon_report(*, session="core-map-e", revision=0, players=1, active=None, outcomes=()):
    return report(revision, session=session, active=active, outcomes=outcomes,
                  routes=[route("harbour_run", players=players), route("inland_run", players=players)])


def draw_facts(draw, **changes):
    us, ussr = ("base_hqnorth", "base_hqsouth") if draw == "us_north" else ("base_hqsouth", "base_hqnorth")
    data = {"ready": True, "draw_unknown": False, "restored": False, "history_incomplete": False,
            "player_faction": "us", "post_faction": "ussr", "hq_us": us, "hq_ussr": ussr,
            "native": "off", "native_points": 0, "tod_h": 9.5, "night": False, "weather": "clear", **changes}
    return opening_wire.RuntimeFacts.model_validate(data)


def owners(draw):
    home = "base_hqnorth" if draw == "us_north" else "base_hqsouth"
    return {base: ("us" if base == home else "ussr") for base in ("base_hqnorth", "base_hqsouth")}


def filled(data, *, draw="us_north", players=(), keepers=(), **placement):
    """The report as the server hands it to the loop: placed with census facts unless told otherwise."""
    placement.setdefault("facts", draw_facts(draw))
    placement.setdefault("base_owners", owners(draw))
    placement.setdefault("base_positions", CENSUS_BASES)
    placement.setdefault("census_sites", SITES)
    sites, hostile = place_routes(atlas=EVERON, **placement)
    return fill_route_facts(SideOperationReport.model_validate(data), site_positions=sites, hostile_sites=hostile,
                            keeper_points=tuple(keepers), player_positions=list(players))


def facts_of(side):
    return {r.route_id: (r.hostile, r.nearest_player_m) for r in side.routes}


def facts_loop(side, *, now=1000.0, can_start=True, **options_):
    clock = [now]
    options_.setdefault("blind_routes", ())
    loop = SideOperationLoop(clock=lambda: clock[0], rules=True, **options_)
    loop.observe(side, ("everon", "c", 0), can_start=can_start)
    return loop, clock


def settle_and_decide(loop, clock, side):
    clock[0] += SETTLE
    loop.observe(side, ("everon", "c", 0), can_start=True)
    return decide(loop)


def offered(loop):
    decision = loop.begin_decision()
    return None if decision is None else [(o.kind, o.route.route_id) for o in decision.options]


def test_blind_route_setting_is_none_or_a_list_of_core_route_ids():
    for empty in (None, "", "  ", "none", " NONE ", "None"):
        assert parse_blind_routes(empty) == frozenset()
    assert parse_blind_routes("sawmill_resupply") == frozenset({"sawmill_resupply"})
    assert parse_blind_routes(" a.b , c:d-e_f,a.b,") == frozenset({"a.b", "c:d-e_f"})
    for bad in ("none,sawmill_resupply", "sawmill_resupply,NONE", "lamentin harbour", "x" * 129, "route/1",
                ",".join(f"r{i}" for i in range(129)), " , "):
        with pytest.raises(ValueError, match="GODMODE_SIDE_OPERATION_BLIND_ROUTES"):
            parse_blind_routes(bad)


def test_band_reach_is_the_atlas_band_reach_under_the_approach_cap():
    assert [band_reach_m(n) for n in (1, 2, 5, 6, 15, 16, 200)] == [1500, 2300, 2300, 3000, 3000, 3000, 3000]
    for terrain in ("everon", "arland"):
        bands = sorted(terrain_atlas.load_atlas(terrain).bands(), key=lambda band: band.players[0])
        table = [(None if band.players[1] >= 999 else band.players[1], band.reach_road_m) for band in bands]
        assert table == list(side_operations.BAND_REACH_M)


def test_fill_route_facts_places_a_route_only_when_both_sites_are_known():
    data = SideOperationReport.model_validate(report())
    assert fill_route_facts(data, site_positions={}, hostile_sites=frozenset({"x"}), keeper_points=((5.0, 5.0),),
                            player_positions=[(5.0, 5.0)]) is data
    assert fill_route_facts(None, site_positions={"a": (1, 2, 3)}, hostile_sites=frozenset(), keeper_points=(),
                            player_positions=[]) is None
    # Census ids are sop_ plus Core's site id in the wire alphabet: the fixture's hyphen becomes "_".
    assert side_site_id("east-pickup") == "sop_east_pickup"
    sites = {"sop_east_pickup": (1000.0, 1000.0, 12.0), "east-delivery": (1100.0, 1000.0, 22.0),
             "sop_west_pickup": (3000.0, 3000.0, 12.0)}  # west's delivery is unknown
    players = [(1000.0, 1300.0), (0.0, 0.0), (0.5, -0.5), (math.nan, 5.0), (True, 3.0),
               (10**400, 1000), (1e6, 0.0), "x", (1100.0)]
    side = fill_route_facts(data, site_positions=sites, hostile_sites=frozenset(), keeper_points=(),
                            player_positions=players)
    assert facts_of(side) == {"east": (False, 300), "west": (None, None)}
    assert side is not data and facts_of(data) == {"east": (None, None), "west": (None, None)}
    # The nearer site counts, whole metres rounded half up; nothing but the two facts changes.
    side = fill_route_facts(data, site_positions=sites, hostile_sites=frozenset(), keeper_points=(),
                            player_positions=[(1300.5, 1000.0), (1000.0, 700.0)])
    assert facts_of(side)["east"] == (False, 201)
    assert side.routes[0].model_dump(exclude={"hostile", "nearest_player_m"}) == data.routes[0].model_dump(
        exclude={"hostile", "nearest_player_m"})
    far = fill_route_facts(data, site_positions={"sop_east_pickup": (99999.0, 99999.0, 1.0),
                                                 "sop_east_delivery": (99990.0, 99999.0, 1.0)},
                           hostile_sites=frozenset(), keeper_points=(), player_positions=[(-99999.0, -99999.0)])
    assert facts_of(far)["east"] == (False, 100_000)
    # No player position: the route is placed, its distance stays unknown.
    assert facts_of(fill_route_facts(data, site_positions=sites, hostile_sites=frozenset(), keeper_points=(),
                                     player_positions=[]))["east"] == (False, None)
    # A malformed site entry is not a position.
    for bad in ((1000.0, 1000.0), (1000.0, 1000.0, math.nan), (1000.0, "z", 1.0), (1000.0, 1000.0, -1.0),
                (1000, 1000, 10**400), (1000, -10**400, 10)):
        broken = fill_route_facts(data, site_positions={**sites, "sop_east_pickup": bad}, hostile_sites=frozenset(),
                                  keeper_points=(), player_positions=players)
        assert facts_of(broken)["east"] == (None, None)


def test_fill_route_facts_marks_hostile_sites_and_living_keeper_posts():
    data = SideOperationReport.model_validate(report())
    sites = {"sop_east_pickup": (1000.0, 1000.0, 12.0), "sop_east_delivery": (1100.0, 1000.0, 22.0),
             "sop_west_pickup": (3000.0, 3000.0, 12.0), "sop_west_delivery": (3100.0, 3000.0, 22.0)}

    def hostile(**inputs):
        inputs.setdefault("hostile_sites", frozenset())
        inputs.setdefault("keeper_points", ())
        side = fill_route_facts(data, site_positions=sites, player_positions=[], **inputs)
        return {route.route_id: route.hostile for route in side.routes}

    assert hostile() == {"east": False, "west": False}
    assert hostile(hostile_sites=frozenset({"sop_east_delivery"})) == {"east": True, "west": False}
    assert hostile(hostile_sites=frozenset({"west-pickup"})) == {"east": False, "west": True}  # Core's own id
    # A living keeper post within the site's radius plus 60 m: the authored Sawmill post stands on the pickup.
    assert hostile(keeper_points=((1000.0, 1000.0),)) == {"east": True, "west": False}
    assert hostile(keeper_points=((1100.0 + 22 + 60, 1000.0),)) == {"east": True, "west": False}
    assert hostile(keeper_points=((1100.0 + 22 + 61, 1000.0),)) == {"east": False, "west": False}
    assert hostile(keeper_points=((0.0, 0.0), (math.inf, 1.0))) == {"east": False, "west": False}
    # A hostile route reported as such is never cleared.
    marked = SideOperationReport.model_validate(report(routes=[{**route("east"), "hostile": True}, route("west")]))
    side = fill_route_facts(marked, site_positions=sites, hostile_sites=frozenset(), keeper_points=(),
                            player_positions=[])
    assert facts_of(side) == {"east": (True, None), "west": (False, None)}


def test_draw_hostile_sites_measures_the_enemy_main_base_and_hostile_bases():
    sites = {"a": (0.0 + 2000, 2000.0, 10.0), "b": (2000.0 + 905, 2000.0, 10.0), "c": (2000.0 + 911, 2000.0, 10.0),
             "d": (5000.0, 5000.0, 20.0), "e": (5000.0, 5179.0, 20.0), "bad": (1.0, math.nan, 1.0)}
    assert draw_hostile_sites(sites, enemy_hq=(2000.0, 2000.0)) == {"a", "b", "bad"}
    assert draw_hostile_sites(sites, enemy_hq=None, hostile_bases=[(5000.0, 5160.0, 150.0)]) == {"d", "e", "bad"}
    assert draw_hostile_sites(sites, enemy_hq=None, hostile_bases=[(5000.0, 5200.0, 150.0)]) == {"e", "bad"}
    assert draw_hostile_sites({}, enemy_hq=(0.0, 5.0)) == frozenset()


def test_infer_draw_names_the_draw_from_the_first_deployed_position():
    assert infer_draw(EVERON, at(HQ_NORTH, 100, 100)) == "us_north"
    assert infer_draw(EVERON, at(HQ_SOUTH, -200, 300)) == "us_south"  # 360 m
    assert infer_draw(EVERON, (HQ_SOUTH.x + 400.5, HQ_SOUTH.z)) is None
    assert infer_draw(EVERON, (HQ_SOUTH.x + 399.5, HQ_SOUTH.z)) == "us_south"
    for bad in (None, (0.0, 0.0), (math.nan, HQ_SOUTH.z), "base"):
        assert infer_draw(EVERON, bad) is None
    assert infer_draw(None, at(HQ_NORTH)) is None
    arland = terrain_atlas.load_atlas("arland")
    assert infer_draw(arland, at(arland.base("base_hqeast"))) == "E"
    assert infer_draw(arland, at(arland.base("base_hqwest"))) == "W"


def watched(*sessions):
    """A DrawInference that saw these sessions before anyone deployed, as from the world's first empty reports."""
    draws = DrawInference()
    for session in sessions:
        assert draws.observe(session, EVERON, []) is None
    return draws


def test_the_inferred_draw_is_sticky_per_session_and_stores_no_position():
    draws = watched("map-1", "map-2", "map-3")
    assert draws.observe("map-1", EVERON, []) is None  # nobody deployed yet: still undecided
    assert draws.observe("map-1", EVERON, [(0.0, 0.0)]) is None
    assert draws.observe("map-1", EVERON, [at(HQ_SOUTH), (0.0, 0.0)]) == "us_south"
    # A later player near the other main base never flips it.
    assert draws.observe("map-1", EVERON, [at(HQ_NORTH)]) == "us_south"
    # A first position far from every main base, or one that names both, decides "unknown" for the session.
    assert draws.observe("map-2", EVERON, [_along(0.5)]) is None
    assert draws.observe("map-2", EVERON, [at(HQ_NORTH)]) is None
    assert draws.observe("map-3", EVERON, [at(HQ_NORTH), at(HQ_SOUTH)]) is None
    assert draws.observe("map-3", EVERON, [at(HQ_NORTH)]) is None
    assert draws.observe(None, EVERON, [at(HQ_NORTH)]) is None
    assert draws.observe("map-4", None, [at(HQ_NORTH)]) is None
    for index in range(10):
        draws.observe(f"map-{index + 10}", EVERON, [])
        draws.observe(f"map-{index + 10}", EVERON, [at(HQ_NORTH)])
    assert len(draws._draws) == 8 and "map-1" not in draws._draws and len(draws._watched) <= 8
    assert all(value in (None, "us_north", "us_south") for value in draws._draws.values())
    assert draws.observe("map-1", EVERON, []) is None
    assert draws.observe("map-1", EVERON, [at(HQ_NORTH)]) == "us_north"  # an evicted session decides afresh
    draws.reset()
    assert not draws._draws and not draws._watched


def test_a_session_first_seen_with_players_deployed_is_never_decided():
    # A middleware that starts mid-match cannot tell the first deployed position from a player who walked to the
    # enemy main base: the session stays undecided, so only the blind routes can start.
    draws = DrawInference()
    assert draws.observe("map-late", EVERON, [at(HQ_NORTH)]) is None
    assert draws.observe("map-late", EVERON, []) is None
    assert draws.observe("map-late", EVERON, [at(HQ_SOUTH)]) is None
    assert draws._draws == {"map-late": None} and not draws._watched
    side = legacy(everon_report(), SITES, draws, [at(HQ_NORTH)], session="map-late")
    assert facts_of(side) == {"harbour_run": (None, None), "inland_run": (None, None)}


def test_draw_inference_requires_observed_empty_and_agreement_of_all_valid_positions():
    draws = DrawInference()
    assert draws.observe("missing-rows", EVERON, [], confirmed_empty=False) is None
    assert draws.observe("missing-rows", EVERON, [], confirmed_empty=True) is None
    assert draws.observe("missing-rows", EVERON, [at(HQ_NORTH)]) is None
    assert draws.observe("invalid-rows", EVERON, [(0, 0)]) is None
    assert draws.observe("invalid-rows", EVERON, [at(HQ_NORTH)]) is None
    assert draws.observe("fresh", EVERON, [(0, 0)], confirmed_empty=True) is None
    assert draws.observe("fresh", EVERON, [at(HQ_NORTH), _along(0.5)]) is None
    assert draws.observe("fresh", EVERON, [at(HQ_NORTH)]) is None
    assert draws.observe("agree", EVERON, [], confirmed_empty=True) is None
    assert draws.observe("agree", EVERON, [at(HQ_SOUTH), at(HQ_SOUTH, 10, 10)]) == "us_south"


@pytest.mark.parametrize("draw", ["us_north", "us_south"])
def test_a_route_at_the_enemy_main_base_is_never_offered(draw):
    home = HQ_NORTH if draw == "us_north" else HQ_SOUTH
    side = filled(everon_report(), draw=draw, players=[at(home)])
    hostile, inland = facts_of(side)["harbour_run"], facts_of(side)["inland_run"]
    assert inland[0] is False and inland[1] > 1800
    if draw == "us_north":
        assert hostile[0] is False and hostile[1] < 500  # at home: valid for this draw
        loop, clock = facts_loop(side)
        assert offered(loop) == [("supply_run", "harbour_run"), ("supply_run", "inland_run")]
        assert settle_and_decide(loop, clock, side)["route_id"] == "harbour_run"  # inland is out of solo reach
        return
    assert hostile[0] is True  # 192 m from the centre of the enemy main base
    for session in range(8):
        side = filled(everon_report(session=f"core-map-{session}"), draw=draw, players=[at(home)])
        loop, clock = facts_loop(side)
        assert offered(loop) == [("supply_run", "inland_run")]  # not even a model is shown the hostile route
        loop.resolve(loop._decision, None)
        assert loop.take_start() is None and loop.status()["state"] == "out_of_reach"
        # A solo start at the south base gets no early supply task; walking inland brings one within reach.
        clock[0] += side_operations._NO_CHOICE_SECONDS
        side = filled(everon_report(session=f"core-map-{session}"), draw=draw, players=[_along(0.62)])
        assert settle_and_decide(loop, clock, side)["route_id"] == "inland_run"
    # A larger band reaches further: six players at the base are within 3,000 m of the inland route.
    side = filled(everon_report(players=6), draw=draw, players=[at(home)])
    loop, clock = facts_loop(side)
    assert settle_and_decide(loop, clock, side)["route_id"] == "inland_run"


def test_place_routes_reads_the_draw_and_base_owners_from_core_facts():
    sites, hostile = place_routes(facts=draw_facts("us_south"), base_owners=owners("us_south"),
                                  base_positions=CENSUS_BASES, census_sites=SITES, atlas=EVERON)
    assert sites == SITES and hostile == {side_site_id("harbour_run-pickup"), side_site_id("harbour_run-delivery")}
    # Positions from the atlas when the census has no base rows yet.
    assert place_routes(facts=draw_facts("us_south"), base_owners=owners("us_south"), census_sites=SITES,
                        atlas=EVERON) == (sites, hostile)
    # A base a hostile faction owns: the route inside its radius is hostile too.
    captured = {**owners("us_north"), "base_inland_test": "ussr"}
    bases = {**CENSUS_BASES, "base_inland_test": (*_along(0.55, 100, 150), 150)}
    _, hostile = place_routes(facts=draw_facts("us_north"), base_owners=captured, base_positions=bases,
                              census_sites=SITES, atlas=EVERON)
    assert hostile == {side_site_id("inland_run-delivery")}
    # FIA counts as hostile to US players; a base the players own does not.
    _, hostile = place_routes(facts=draw_facts("us_north"), base_owners={**captured, "base_inland_test": "us"},
                              base_positions=bases, census_sites=SITES, atlas=EVERON)
    assert hostile == frozenset()
    _, hostile = place_routes(facts=draw_facts("us_north"), base_owners={**captured, "base_inland_test": "fia"},
                              base_positions=bases, census_sites=SITES, atlas=EVERON)
    assert hostile == {side_site_id("inland_run-delivery")}
    # Whatever cannot be judged is not placed: the draw unknown or not ready, an unknown player faction, a hostile
    # base nobody can locate, no site positions.
    unplaced = ({}, frozenset())
    for facts in (draw_facts("us_north", draw_unknown=True), draw_facts("us_north", ready=False),
                  draw_facts("us_north", hq_ussr=""), draw_facts("us_north", player_faction="fia"),
                  draw_facts("us_north", hq_ussr="base_nowhere")):
        assert place_routes(facts=facts, base_owners=owners("us_north"), base_positions=CENSUS_BASES,
                            census_sites=SITES, atlas=EVERON) == unplaced
    assert place_routes(facts=draw_facts("us_north"), base_owners={"base_nowhere": "ussr"},
                        base_positions=CENSUS_BASES, census_sites=SITES, atlas=EVERON) == unplaced
    assert place_routes(facts=draw_facts("us_north"), base_owners=owners("us_north"), base_positions=CENSUS_BASES,
                        atlas=EVERON) == unplaced


def test_modern_incomplete_facts_never_use_legacy_geometry_or_draw():
    legacy_inputs = {"private_sites": SITES, "inferred_draw": "us_north", "atlas": EVERON}
    unknown = ({}, frozenset())
    for changes in ({"ready": False}, {"draw_unknown": True}, {"hq_ussr": ""}, {"hq_ussr": "base_hqnorth"}):
        assert place_routes(facts=draw_facts("us_north", **changes), census_sites=SITES,
                            base_owners=owners("us_north"), **legacy_inputs) == unknown
    assert place_routes(facts=draw_facts("us_south"), census_sites=SITES, **legacy_inputs) == unknown
    assert place_routes(facts=draw_facts("us_south"), base_owners=owners("us_south"), **legacy_inputs) == unknown
    assert place_routes(facts=None, census_sites=SITES, inferred_draw="us_north", atlas=EVERON) == unknown
    assert place_routes(facts=None, **legacy_inputs) == (SITES, frozenset())


@pytest.fixture
def private_sites(tmp_path):
    folder = tmp_path / "opening_state" / "private"
    folder.mkdir(parents=True)
    document = {"kind": "aiwar.side_sites", "version": 1,
                "sites": {key: {"x": x, "z": z, "r": r} for key, (x, z, r) in SITES.items()}}
    (folder / terrain_atlas.SIDE_SITES_FILE).write_text(json.dumps(document), encoding="utf-8")
    try:
        yield terrain_atlas.load_private(tmp_path, "everon", "ai_war_everon").side_sites
    finally:
        EVERON.attach_private("ai_war_everon", None)


def legacy(data, private, draws, players, session="map-1"):
    """The Core 1.0.14 path: no core_runtime facts, the private site file and the inferred draw."""
    sites, hostile = place_routes(facts=None, private_sites=private, atlas=EVERON,
                                  inferred_draw=draws.observe(session, EVERON, players))
    return fill_route_facts(SideOperationReport.model_validate(data), site_positions=sites, hostile_sites=hostile,
                            keeper_points=(), player_positions=players)


def test_core_1014_with_the_private_file_and_an_inferred_draw_filters_as_with_a_census(private_sites):
    assert private_sites == {key: (float(x), float(z), float(r)) for key, (x, z, r) in SITES.items()}
    for draw, home in (("us_north", HQ_NORTH), ("us_south", HQ_SOUTH)):
        draws = watched("map-1")
        side = legacy(everon_report(), private_sites, draws, [at(home)])
        assert facts_of(side) == facts_of(filled(everon_report(), draw=draw, players=[at(home)]))
    # Before anybody deploys there is no draw: nothing is placed and the blind list decides.
    side = legacy(everon_report(), private_sites, watched("map-1"), [])
    assert facts_of(side) == {"harbour_run": (None, None), "inland_run": (None, None)}


@pytest.mark.parametrize("blind", [(), ("inland_run",)])
def test_core_1014_without_the_private_file_offers_only_blind_routes(blind):
    draws = watched(*(f"map-{session}" for session in range(8)))
    for session in range(8):
        data = everon_report(session=f"core-map-{session}")
        side = legacy(data, {}, draws, [at(HQ_SOUTH)], session=f"map-{session}")
        assert side.routes == SideOperationReport.model_validate(data).routes  # nothing could be placed
        loop, clock = facts_loop(side, blind_routes=blind)
        # A model choice is unaffected: it is shown both routes, as today.
        assert offered(loop) == [("supply_run", "harbour_run"), ("supply_run", "inland_run")]
        loop.resolve(loop._decision, None)
        start = loop.take_start() or settle_and_decide(loop, clock, side)
        if not blind:
            assert start is None and loop.status()["state"] == "routes_unplaced"
            assert loop.status()["valid_routes"] == 0 and loop.status()["placed_routes"] == 0
        else:
            assert start["route_id"] == "inland_run" and loop.status()["valid_routes"] == 1
    # The allow-list still binds a blind route.
    loop, clock = facts_loop(SideOperationReport.model_validate(everon_report()), blind_routes={"inland_run"},
                             routes={"harbour_run"})
    assert settle_and_decide(loop, clock, SideOperationReport.model_validate(everon_report())) is None


def test_a_route_under_a_living_keeper_post_is_never_offered():
    keeper = SITES[side_site_id("inland_run-pickup")][:2]  # an authored post on the pickup, as at the Sawmill
    side = filled(everon_report(players=6), draw="us_north", players=[at(HQ_NORTH)], keepers=[keeper])
    assert facts_of(side)["inland_run"][0] is True and facts_of(side)["harbour_run"][0] is False
    loop, clock = facts_loop(side)
    assert offered(loop) == [("supply_run", "harbour_run")]
    loop.resolve(loop._decision, None)
    for _ in range(4):
        start = settle_and_decide(loop, clock, side)
        if start:
            assert start["route_id"] == "harbour_run"
            break
    # A delivered run on a route that is now under a keeper post earns no defence follow-up either.
    delivered = everon_report(revision=3, players=6, outcomes=[
        outcome({"operation_id": "op-1", "route_id": "inland_run", "kind": "supply_run"}, 3, "completed", "cargo_delivered")])
    loop, clock = facts_loop(filled(delivered, draw="us_north", players=[at(HQ_NORTH)], keepers=[keeper]))
    assert offered(loop) == [("supply_run", "harbour_run")]


@pytest.mark.parametrize("rules", [True, False])
def test_a_model_choice_of_an_invalid_route_falls_to_the_rules(rules):
    players = [at(HQ_NORTH)]
    side = filled(everon_report(players=6), draw="us_north", players=players)
    clock = [1000.0]
    loop = SideOperationLoop(clock=lambda: clock[0], rules=rules)
    loop.observe(side, ("everon", "c", 0), can_start=True)
    decision = loop.begin_decision()
    assert [o.route.route_id for o in decision.options] == ["harbour_run", "inland_run"]
    # While the model thinks, a keeper post appears at the harbour delivery: same Core revision, new facts.
    keeper = SITES[side_site_id("harbour_run-delivery")][:2]
    loop.observe(filled(everon_report(players=6), draw="us_north", players=players, keepers=[keeper]),
                 ("everon", "c", 0), can_start=True)
    clock[0] += SETTLE
    loop.resolve(decision, 1)  # the model's pick, harbour_run, is no longer on offer
    start = loop.take_start()
    if rules:
        assert (start["route_id"], loop.last_start["source"]) == ("inland_run", "rules")
    else:
        assert start is None and loop.status()["next_decision_in_s"] == 60
    # An out-of-range choice is unusable too.
    loop = SideOperationLoop(clock=lambda: clock[0], rules=rules)
    loop.observe(side, ("everon", "c", 1), can_start=True)
    clock[0] += SETTLE
    loop.resolve(loop.begin_decision(), 7)
    assert (loop.take_start() or {}).get("route_id") == ("harbour_run" if rules else None)


def test_a_rules_pick_is_checked_again_against_the_current_facts():
    players = [at(HQ_NORTH)]
    side = filled(everon_report(), draw="us_north", players=players)
    loop, clock = facts_loop(side)
    clock[0] += SETTLE
    loop.observe(side, ("everon", "c", 0), can_start=True)
    loop.resolve(loop.begin_decision(), None)
    assert loop._pending.option.route.route_id == "harbour_run"
    # The player walked away before the reply left: the queued pick is no longer within reach.
    loop.observe(filled(everon_report(), draw="us_north", players=[_along(0.5)]), ("everon", "c", 0), can_start=True)
    assert loop.take_start() is None


@pytest.mark.parametrize("rules", [True, False])
def test_queued_model_pick_falls_to_rules_if_it_becomes_hostile_on_the_delivery_report(rules):
    players = [at(HQ_NORTH)]
    scope = ("everon", "c", 0)
    clock = [1000.0]
    loop = SideOperationLoop(clock=lambda: clock[0], rules=rules)
    raw = everon_report(players=6)
    loop.observe(filled(raw, players=players), scope, can_start=True)
    clock[0] += SETTLE
    loop.resolve(loop.begin_decision(), 1)
    assert loop._pending.option.route.route_id == "harbour_run"
    keeper = SITES[side_site_id("harbour_run-delivery")][:2]
    loop.observe(filled(raw, players=players, keepers=[keeper]), scope, can_start=True)
    start = loop.take_start()
    if rules:
        assert (start["route_id"], loop.last_start["source"]) == ("inland_run", "rules")
    else:
        assert start is None


def test_reach_by_band_holds_back_a_far_route_until_a_player_comes_near():
    def placed(distance, players=1):
        return fill_route_facts(SideOperationReport.model_validate(report(routes=[
            {**route("east", players=players), "nearest_player_m": 0}])),
            site_positions={"east-pickup": (1000, 1000, 10), "east-delivery": (900, 1000, 10)},
            hostile_sites=frozenset(), keeper_points=(),
            player_positions=[] if distance is None else [(1000 + distance, 1000)])

    for distance, players, expected in ((1500, 1, "east"), (1501, 1, None), (2300, 2, "east"), (2301, 5, None),
                                        (3000, 6, "east"), (3001, 40, None), (None, 1, None)):
        loop, clock = facts_loop(placed(distance, players))
        start = settle_and_decide(loop, clock, placed(distance, players))
        assert (start or {}).get("route_id") == expected, (distance, players)
        if expected is None:
            assert loop.status()["state"] == "out_of_reach"


@pytest.mark.parametrize("hazard", ["enemy_hq", "keeper", "bad_geometry"])
def test_a_known_hostile_endpoint_blocks_a_partially_reported_blind_route_and_its_defense(hazard):
    hq = at(HQ_NORTH)
    known = side_site_id("east-pickup")
    sites = {known: (*hq, 12) if hazard != "bad_geometry" else (math.nan, 1000, 12)}
    hostile = draw_hostile_sites(sites, enemy_hq=hq if hazard == "enemy_hq" else None)
    delivery = {"operation_id": "partial-run", "route_id": "east", "kind": "supply_run"}
    data = SideOperationReport.model_validate(report(3, outcomes=[
        outcome(delivery, 3, "completed", "cargo_delivered")]))
    side = fill_route_facts(data, site_positions=sites, hostile_sites=hostile,
                            keeper_points=(hq,) if hazard == "keeper" else (), player_positions=[hq])
    assert facts_of(side)["east"] == (True, None)
    loop, clock = facts_loop(side, blind_routes={"east"}, routes={"east"})
    assert loop.status()["placed_routes"] == 0
    assert loop.status()["state"] == "routes_not_allowed"  # a model may still choose west
    assert offered(loop) == [("supply_run", "west")]
    loop.resolve(loop._decision, None)
    assert loop.take_start() is None


def test_rules_can_use_an_explicit_blind_route_beyond_the_model_menu():
    cap = side_operations._MAX_CHOICES
    side = SideOperationReport.model_validate(report(routes=[
        *[route(f"unplaced-{index}") for index in range(cap)], route("approved")]))
    loop, clock = facts_loop(side, blind_routes={"approved"}, routes={"approved"})
    clock[0] += SETTLE
    decision = loop.begin_decision()
    assert len(decision.options) == cap and decision.recommended == 0
    loop.resolve(decision, None)
    assert loop.take_start()["route_id"] == "approved"


def test_keeper_hazard_is_applied_without_treating_an_unknown_draw_as_safe():
    keeper = SITES[side_site_id("harbour_run-pickup")][:2]
    side = fill_route_facts(SideOperationReport.model_validate(everon_report()), site_positions=SITES,
                            hostile_sites=frozenset(), keeper_points=(keeper,), player_positions=[keeper],
                            hazards_only=True)
    assert facts_of(side) == {"harbour_run": (True, None), "inland_run": (None, None)}
    loop, clock = facts_loop(side, blind_routes={"harbour_run"})
    assert offered(loop) == [("supply_run", "inland_run")]
    assert loop.status()["placed_routes"] == 0
    clock[0] += SETTLE
    loop.resolve(loop._decision, None)
    assert loop.take_start() is None


def test_status_explains_the_draw_filter_without_distances():
    hostile = SideOperationReport.model_validate(report(routes=[{**route("east"), "hostile": True, "nearest_player_m": 40},
                                                                {**route("west"), "hostile": True}]))
    for rules in (True, False):
        clock = [1000.0]
        loop = SideOperationLoop(clock=lambda: clock[0], rules=rules)
        loop.observe(hostile, ("everon", "c", 0), can_start=True)
        assert loop.status()["state"] == "routes_hostile" and loop.begin_decision() is None
    mixed = filled(everon_report(), draw="us_south", players=[at(HQ_SOUTH)])
    loop, clock = facts_loop(mixed)
    status = loop.status()
    assert (status["state"], status["placed_routes"], status["valid_routes"], status["allowed_routes"]) == (
        "out_of_reach", 2, 1, 2)
    text = json.dumps(status)
    for private in ("nearest_player_m", str(facts_of(mixed)["inland_run"][1]), "core-map-e", "position"):
        assert private not in text
    loop, clock = facts_loop(SideOperationReport.model_validate(report()))
    assert loop.status()["state"] == "routes_unplaced"
    loop, clock = facts_loop(SideOperationReport.model_validate(report()), blind_routes={"west"})
    assert (loop.status()["state"], loop.status()["valid_routes"]) == ("ready", 1)
    # The allow-list check still comes first.
    loop, clock = facts_loop(SideOperationReport.model_validate(report()), routes={"north"})
    assert loop.status()["state"] == "routes_not_allowed"


def test_prompt_never_lists_a_hostile_route_or_a_player_distance():
    side = filled(everon_report(players=6), draw="us_south", players=[at(HQ_SOUTH)])
    loop, _ = facts_loop(side)
    prompt = loop.begin_decision().prompt_data(None)
    data = json.loads(prompt)
    assert [(o["route_id"], o["hostile"]) for o in data["opportunities"]] == [("inland_run", False)]
    assert "nearest_player_m" not in prompt and str(facts_of(side)["inland_run"][1]) not in prompt


def test_route_records_for_the_learner_are_counted_once():
    def played(index, route_id, kind, status, revision):
        return {"operation_id": f"core-{index}", "route_id": route_id, "kind": kind, "status": status,
                "reason": "fixture", "revision": revision}

    history = [played(1, "east", "supply_run", "completed", 1), played(2, "east", "defense", "completed", 2)]
    loop, clock = loop_with(report(2, outcomes=history))
    assert loop.take_route_events() == []  # what the first report shows is history (a restart re-reads the ring)
    running = {"operation_id": "core-3", "route_id": "west", "kind": "supply_run"}
    for revision, status in ((3, "active"), (4, "picked_up"), (4, "picked_up")):
        observe(loop, report(revision, outcomes=history, active={**running, "status": status}))
    assert loop.take_route_events() == [("west", "started")]
    assert loop.take_route_events() == []
    done = [*history, played(3, "west", "supply_run", "expired", 5)]
    for _ in range(3):
        observe(loop, report(5, outcomes=done))
    # An operation first seen as its outcome was started too; a rejection is not a played run; defence is not a
    # supply run.
    later = [*done, played(4, "east", "supply_run", "failed", 6), played(5, "west", "supply_run", "rejected", 7),
             played(6, "east", "defense", "failed", 8), played(7, "east", "supply_run", "completed", 9)]
    observe(loop, report(9, outcomes=later))
    assert loop.take_route_events() == [("west", "expired"), ("east", "started"), ("east", "failed"),
                                        ("east", "started"), ("east", "completed")]
    observe(loop, report(9, outcomes=later))
    assert loop.take_route_events() == []
    # A new world starts its own history; an active operation at its first report is history too.
    observe(loop, report(1, session="core-map-b", active={**running, "operation_id": "core-b1", "status": "active"}))
    observe(loop, report(2, session="core-map-b", outcomes=[{**running, "operation_id": "core-b1",
                                                              "status": "completed", "reason": "fixture", "revision": 2}]))
    events = loop.take_route_events()
    assert events == [("west", "completed")] and "core-" not in json.dumps(events)


def test_joining_mid_run_with_a_full_outcome_ring_does_not_record_a_second_start():
    cap = side_operations._MAX_SEEN_OPERATIONS
    active = {"operation_id": "already-started", "kind": "supply_run", "route_id": "east", "status": "active"}
    history = [outcome({"operation_id": f"history-{revision}", "kind": "supply_run", "route_id": "west"},
                       revision, "completed", "cargo_delivered") for revision in range(1, cap + 1)]
    snapshot = report(cap + 1, active=active, outcomes=history)
    loop, _ = loop_with(snapshot)
    assert loop.take_route_events() == []
    observe(loop, snapshot)
    assert loop.take_route_events() == []


@pytest.mark.skipif("GODMODE_SIDE_OPERATION_BLIND_ROUTES" not in open(
    side_operations.__file__.replace("side_operations.py", "server.py"), encoding="utf-8").read(),
    reason="server.py reads GODMODE_SIDE_OPERATION_BLIND_ROUTES once WP-M14 wires it")
def test_blind_route_setting_is_read_at_startup(runtime, monkeypatch):
    key = "GODMODE_SIDE_OPERATION_BLIND_ROUTES"
    monkeypatch.delenv(key, raising=False)
    assert runtime()._side_operations.blind_routes == frozenset()
    monkeypatch.setenv(key, " sawmill_resupply ,")
    assert runtime()._side_operations.blind_routes == frozenset({"sawmill_resupply"})
    monkeypatch.setenv(key, "none")
    assert runtime()._side_operations.blind_routes == frozenset()
    monkeypatch.setenv(key, "lamentin harbour")
    with pytest.raises(ValueError, match=key):
        runtime()
