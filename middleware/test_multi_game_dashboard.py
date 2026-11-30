"""Multi-game tactical dashboard, isolation, security, and live two-backend tests."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import socket
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from hypercorn.asyncio import serve
from hypercorn.config import Config

import game_registry

ROOT = Path(__file__).resolve().parents[1]
SERVER_PATH = Path(__file__).with_name("server.py")

HUB_ADMIN = "hub_admin_fixture_key_" + "a" * 32
HUB_GAME = "hub_game_fixture_key_" + "g" * 32
PEER_ADMIN = "peer_admin_fixture_key_" + "b" * 32
PEER_GAME = "peer_game_fixture_key_" + "h" * 32

HUB_ADMIN_HEADER = {"X-API-Key": HUB_ADMIN}
HUB_GAME_HEADER = {"X-API-Key": HUB_GAME}
PEER_ADMIN_HEADER = {"X-API-Key": PEER_ADMIN}
PEER_GAME_HEADER = {"X-API-Key": PEER_GAME}
EMPTY_BATCH = {"commands": [], "narrative_broadcast": "", "weather_command": "", "time_override": -1}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _load_server_module(name: str, env: dict[str, str], monkeypatch):
    for key in (
        "GODMODE_API_KEY", "GODMODE_GAME_API_KEY", "GODMODE_STATE_DIR",
        "GODMODE_RECORD_REPLAYS", "LLM_PROVIDER", "FALLBACK_PROVIDER",
        "AGENTS_ENABLED", "RCON_ENABLED", "SERVER_CONTROL_ENABLED", "CORS_ORIGINS",
        "GODMODE_DASHBOARD_MAP", "GODMODE_GAME_ID", "GODMODE_GAME_NAME",
        "GODMODE_SCENARIO_NAME", "GODMODE_TERRAIN_NAME", "GODMODE_TERRAIN_SIZE",
        "GODMODE_TERRAIN_GRID_STEP", "GODMODE_MAX_PLAYERS",
        "GODMODE_GAMES_JSON", "GODMODE_GAMES_FILE",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, val in env.items():
        monkeypatch.setenv(key, val)
    spec = importlib.util.spec_from_file_location(name, SERVER_PATH)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


class _LiveMiddlewareServer:
    """Runs an isolated FastAPI middleware app on a real loopback TCP port."""

    def __init__(self, app, port: int):
        self.app = app
        self.port = port
        self.url = f"http://127.0.0.1:{port}"
        self._stop_event = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None

    def start(self):
        ready = threading.Event()

        def run():
            loop = asyncio.new_event_loop()
            self._loop = loop
            asyncio.set_event_loop(loop)
            stop_ev = asyncio.Event()
            self._stop_event = stop_ev
            cfg = Config()
            cfg.bind = [f"127.0.0.1:{self.port}"]
            cfg.loglevel = "WARNING"

            async def runner():
                ready.set()
                await serve(self.app, cfg, shutdown_trigger=stop_ev.wait)

            try:
                loop.run_until_complete(runner())
            finally:
                loop.close()

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()
        assert ready.wait(timeout=5)
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            try:
                resp = httpx.get(f"{self.url}/health", timeout=0.5)
                if resp.status_code == 200:
                    return
            except httpx.HTTPError:
                time.sleep(0.05)
        raise RuntimeError(f"Live fixture middleware on port {self.port} failed to start")

    def stop(self):
        if self._loop and self._stop_event:
            self._loop.call_soon_threadsafe(self._stop_event.set)
        if self._thread:
            self._thread.join(timeout=5)


def test_single_game_default_discovery_and_fleet_preserved(monkeypatch, tmp_path):
    mod = _load_server_module(
        "_mg_single_server",
        {
            "GODMODE_API_KEY": HUB_ADMIN,
            "GODMODE_GAME_API_KEY": HUB_GAME,
            "GODMODE_STATE_DIR": str(tmp_path / "single"),
            "GODMODE_DASHBOARD_MAP": "everon",
            "LLM_PROVIDER": "disabled",
            "AGENTS_ENABLED": "false",
        },
        monkeypatch,
    )
    with TestClient(mod.app) as client:
        # Public routes unchanged; discovery requires admin auth.
        assert client.get("/api/dashboard/games").status_code == 401
        assert client.get("/api/dashboard/games", headers=HUB_GAME_HEADER).status_code == 401
        assert client.get("/api/dashboard/fleet", headers=HUB_GAME_HEADER).status_code == 401

        games = client.get("/api/dashboard/games", headers=HUB_ADMIN_HEADER).json()
        assert games["default_game_id"] == "primary"
        assert len(games["games"]) == 1
        assert games["games"][0]["kind"] == "local"
        assert games["games"][0]["terrain"]["basemap"] == "everon"
        assert games["games"][0]["terrain"]["size_m"] == 12800

        fleet_before = client.get("/api/dashboard/fleet", headers=HUB_ADMIN_HEADER).json()
        assert fleet_before["games"][0]["reachability"] == "online"
        assert fleet_before["games"][0]["overall_state"] == "waiting"

        # Submit a single-game SITREP via the unchanged Core wire contract.
        sitrep = {
            "mission_id": "everon-single",
            "player_count": 2,
            "players": [{"player_id": 1, "name": "Alpha-1", "position": [4893, 30, 11801]}],
            "enemy_units": [{"unit_id": "opfor-1", "position": [5137, 44, 4010], "strength": 6}],
            "current_weather": "Cloudy",
            "time_of_day": 14.5,
            "commands_executed": 5,
        }
        assert client.post("/api/game-master", headers=HUB_GAME_HEADER, json=sitrep).json() == EMPTY_BATCH

        fleet_after = client.get("/api/dashboard/fleet", headers=HUB_ADMIN_HEADER).json()
        g = fleet_after["games"][0]
        assert g["overall_state"] == "live"
        assert g["players"] == 2
        assert g["enemy_ai"] == 1
        assert g["commands_executed"] == 5

        # Mark SITREP stale (> 75s) and verify truthful stale status.
        mod.game_history[-1]["timestamp"] = time.time() - 95
        fleet_stale = client.get("/api/dashboard/fleet", headers=HUB_ADMIN_HEADER).json()
        assert fleet_stale["games"][0]["overall_state"] == "stale"
        assert fleet_stale["games"][0]["telemetry_state"] == "stale"


def test_one_private_dashboard_shell_and_a_narrow_legacy_redirect(monkeypatch, tmp_path):
    mod = _load_server_module(
        "_mg_shell_server",
        {
            "GODMODE_API_KEY": HUB_ADMIN,
            "GODMODE_GAME_API_KEY": HUB_GAME,
            "GODMODE_STATE_DIR": str(tmp_path / "shell"),
            "LLM_PROVIDER": "disabled",
            "AGENTS_ENABLED": "false",
        },
        monkeypatch,
    )
    with TestClient(mod.app) as client:
        response = client.get("/dashboard")
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        html = response.text
        policy = response.headers["content-security-policy"]
        nonce = re.search(r"script-src 'nonce-([A-Za-z0-9_-]+)'", policy).group(1)
        assert f"style-src 'nonce-{nonce}'" in policy and "'unsafe-inline'" not in policy
        assert html.count(f'nonce="{nonce}"') == 2
        assert html.count("<script") == 1 and html.count("<style") == 1
        source = ROOT / "middleware"
        assets = {name: (source / name).read_text(encoding="utf-8") for name in (
            "tactical-map.html", "tactical-map.css", "tactical-map.js",
            "dashboard-author.html", "dashboard-author.css", "dashboard-author.js",
            "dashboard-director.html", "dashboard-director.js", "dashboard-placeables.html",
            "dashboard-placeables.css", "dashboard-placeables.js", "dashboard.js")}
        for name, text in assets.items():
            assert html.count(text) == 1, name
        style = html[html.index("<style"):html.index("</style>")]
        assert assets["tactical-map.css"] in style and assets["dashboard-author.css"] in style
        script = "\n".join(assets[name] for name in (
            "tactical-map.js", "dashboard-author.js", "dashboard-director.js", "dashboard-placeables.js", "dashboard.js"))
        assert script in html[html.index("<script"):]
        for marker in ("GODMODE_CSP_NONCE", "GODMODE_DASHBOARD_SCRIPT", "GODMODE_TACTICAL_MAP_",
                       "GODMODE_DASHBOARD_AUTHOR_", "GODMODE_DASHBOARD_DIRECTOR_"):
            assert marker not in html, marker
        for secret in (HUB_ADMIN, HUB_GAME):
            assert secret not in html

        # Public and data-free: only a well-formed id survives, registered or not.
        for query, location in (
            ("", "../dashboard"),
            ("?game=primary", "../dashboard?game=primary"),
            ("?game=not-registered_2", "../dashboard?game=not-registered_2"),
            ("?game=primary&api_key=secret&next=//evil.test", "../dashboard?game=primary"),
            ("?game=", "../dashboard"),
            ("?game=Upper", "../dashboard"),
            ("?game=a%0Ab", "../dashboard"),
            ("?game=primary%0A", "../dashboard"),
            ("?game=%3Cscript%3E", "../dashboard"),
            ("?game=" + "a" * 41, "../dashboard"),
            ("?game=one&game=two", "../dashboard"),
        ):
            alias = client.get("/dashboard/field-intelligence" + query, follow_redirects=False)
            assert alias.status_code == 307, query
            assert alias.headers["location"] == location, query
            assert alias.headers["cache-control"] == "no-store" and alias.content == b""
        followed = client.get("/dashboard/field-intelligence?game=primary")
        assert str(followed.url) == "http://testserver/dashboard?game=primary"

    # The relative Location keeps a mount or reverse-proxy prefix.
    parent = FastAPI()
    parent.mount("/middleware", mod.app)
    with TestClient(parent) as client:
        followed = client.get("/middleware/dashboard/field-intelligence?game=primary")
        assert followed.status_code == 200
        assert str(followed.url) == "http://testserver/middleware/dashboard?game=primary"


def test_trusted_private_target_validation_rejects_public_and_metadata():
    for allowed in (
        "http://127.0.0.1:8081",
        "http://[::1]:8081",
        "http://10.0.5.12:8080",
        "http://172.18.0.4:8000",
        "http://192.168.1.50:8081",
        "http://100.64.12.5:8081",
        "http://localhost:8081",
        "http://middleware-arland:8000",
        "https://arland.internal:8443",
    ):
        origin, err = game_registry.validate_remote_base_url(allowed)
        assert err is None, (allowed, err)
        assert origin is not None

    for rejected in (
        "http://8.8.8.8:8080",
        "https://1.1.1.1:8080",
        "http://169.254.169.254",
        "http://[::ffff:169.254.169.254]:80",
        "http://[::ffff:8.8.8.8]:8080",
        "http://0.0.0.0:8080",
        "https://example.com",
        "http://user:pass@127.0.0.1:8081",
        "http://127.0.0.1:8081/api/health",
        "http://127.0.0.1:8081?foo=bar",
        "ftp://127.0.0.1:8081",
        "file:///etc/passwd",
    ):
        origin, err = game_registry.validate_remote_base_url(rejected)
        assert origin is None and err is not None, rejected


def test_parallel_fleet_reads_are_bounded_per_peer():
    async def check():
        release_a, full_a = asyncio.Event(), asyncio.Event()
        in_flight_a = peak_a = 0

        async def handle(request):
            nonlocal in_flight_a, peak_a
            if request.url.port == 18001:
                in_flight_a += 1
                peak_a = max(peak_a, in_flight_a)
                if in_flight_a == 3:
                    full_a.set()
                try:
                    await release_a.wait()
                finally:
                    in_flight_a -= 1
            return httpx.Response(200, json={"ok": True})

        manager = game_registry.RegistryManager(lambda _: httpx.MockTransport(handle))
        terrain = game_registry.TerrainConfig("arland", "Arland", 4096, "arland", 500)
        a, b = (game_registry.GameEntry(str(port), "peer", "remote", False, "", terrain, None,
                                       f"http://127.0.0.1:{port}", PEER_ADMIN) for port in (18001, 18002))
        reads = [asyncio.create_task(manager.remote_request(a, "GET", "/api/health")) for _ in range(7)]
        try:
            await asyncio.wait_for(full_a.wait(), 2)
            assert (await asyncio.wait_for(manager.remote_request(b, "GET", "/api/health"), 2))[0] == 200
            assert peak_a == 3
        finally:
            release_a.set()
            await asyncio.gather(*reads)
        assert peak_a == 3

    asyncio.run(check())


def test_live_two_backend_isolation_auth_writes_outage_and_allowlist(monkeypatch, tmp_path):
    """Run two real isolated HTTP middleware backends (Everon hub + Arland peer) plus outage/bad entries."""
    peer_port = _free_port()
    dead_port = _free_port()

    peer_mod = _load_server_module(
        "_mg_live_peer",
        {
            "GODMODE_API_KEY": PEER_ADMIN,
            "GODMODE_GAME_API_KEY": PEER_GAME,
            "GODMODE_STATE_DIR": str(tmp_path / "peer_state"),
            "LLM_PROVIDER": "disabled",
            "AGENTS_ENABLED": "false",
        },
        monkeypatch,
    )
    # Enable advisory chat stub on peer ONLY so we can verify chat routing isolation.
    peer_chat_stub = AsyncMock(return_value=SimpleNamespace(content=json.dumps({"reply": "Arland GM advisory reply."})))
    monkeypatch.setattr(peer_mod, "_llm_enabled", lambda: True)
    monkeypatch.setattr(peer_mod, "_get_llm", lambda: object())
    monkeypatch.setattr(peer_mod, "_invoke_llm_with_retry", peer_chat_stub)

    peer_server = _LiveMiddlewareServer(peer_mod.app, peer_port)
    peer_server.start()
    try:
        peer_key_file = tmp_path / "arland_admin.key"
        peer_key_file.write_text(PEER_ADMIN + "\n", encoding="utf-8")

        games_file = tmp_path / "games.json"
        games_file.write_text(
            json.dumps({
                "include_local": True,
                "games": [
                    {
                        "id": "everon",
                        "name": "Everon Operations",
                        "kind": "local",
                        "default": True,
                        "scenario": "AI War - Everon",
                        "terrain": "everon",
                        "max_players": 24,
                    },
                    {
                        "id": "arland",
                        "name": "Arland Conflict",
                        "kind": "remote",
                        "base_url": peer_server.url,
                        "admin_api_key_file": str(peer_key_file),
                        "scenario": "AI War - Arland",
                        "terrain": {"id": "arland", "name": "Arland", "size_m": 4096, "basemap": "grid", "grid_step_m": 500},
                        "max_players": 16,
                    },
                    {
                        "id": "offline-srv",
                        "name": "Kolguyev Reserve",
                        "kind": "remote",
                        "base_url": f"http://127.0.0.1:{dead_port}",
                        "admin_api_key": PEER_ADMIN,
                        "terrain": "kolguyev",
                    },
                    {
                        "id": "wrong-key",
                        "name": "Arland Auth Mismatch",
                        "kind": "remote",
                        "base_url": peer_server.url,
                        "admin_api_key": "wrong_peer_admin_key_" + "z" * 32,
                        "terrain": "arland",
                    },
                    {
                        "id": "untrusted-host",
                        "name": "Blocked Public Target",
                        "kind": "remote",
                        "base_url": "http://169.254.169.254",
                        "admin_api_key": PEER_ADMIN,
                    },
                ],
            }),
            encoding="utf-8",
        )

        hub_mod = _load_server_module(
            "_mg_live_hub",
            {
                "GODMODE_API_KEY": HUB_ADMIN,
                "GODMODE_GAME_API_KEY": HUB_GAME,
                "GODMODE_STATE_DIR": str(tmp_path / "hub_state"),
                "GODMODE_GAMES_FILE": str(games_file),
                "LLM_PROVIDER": "disabled",
                "AGENTS_ENABLED": "false",
            },
            monkeypatch,
        )

        # Seed distinct SITREPs on Everon (hub) and Arland (peer) using their own game keys.
        everon_sitrep = {
            "mission_id": "everon-op",
            "mission_name": "Everon Campaign",
            "player_count": 3,
            "players": [{"player_id": 10, "name": "Everon-Lead", "position": [4893, 31, 11801], "health_pct": 0.9}],
            "enemy_units": [{"unit_id": "ev-opfor-1", "position": [5137, 44, 4010], "faction": "USSR", "strength": 5}],
            "current_weather": "Clear",
            "time_of_day": 9.5,
            "objective": "Hold Montignac",
            "commands_executed": 12,
        }
        arland_sitrep = {
            "mission_id": "arland-op",
            "mission_name": "Arland Skirmish",
            "player_count": 2,
            "players": [{"player_id": 21, "name": "Arland-Scout", "position": [2048, 22, 1800], "health_pct": 0.75}],
            "friendly_units": [{"unit_id": "ar-blu-1", "position": [1900, 18, 1750], "faction": "US", "strength": 4}],
            "current_weather": "Overcast",
            "time_of_day": 17.25,
            "objective": "Secure Arleville",
            "commands_executed": 7,
        }

        with TestClient(hub_mod.app) as hub_client:
            assert hub_client.post("/api/game-master", headers=HUB_GAME_HEADER, json=everon_sitrep).status_code == 200
            assert httpx.post(f"{peer_server.url}/api/game-master", headers=PEER_GAME_HEADER, json=arland_sitrep, timeout=5).status_code == 200

            # Auth boundary checks on hub.
            assert hub_client.get("/api/dashboard/games", headers=PEER_ADMIN_HEADER).status_code == 401
            assert hub_client.get("/api/dashboard/fleet", headers=HUB_GAME_HEADER).status_code == 401
            assert hub_client.post("/api/dashboard/games/arland/manual-command", headers=HUB_GAME_HEADER, json={}).status_code == 401

            # Discovery & HTML must contain zero secrets or raw remote URLs/file paths.
            html = hub_client.get("/dashboard").text
            discovery_resp = hub_client.get("/api/dashboard/games", headers=HUB_ADMIN_HEADER)
            assert discovery_resp.status_code == 200
            discovery_text = discovery_resp.text
            for secret in (HUB_ADMIN, HUB_GAME, PEER_ADMIN, PEER_GAME, str(peer_key_file), peer_server.url):
                assert secret not in html
                assert secret not in discovery_text

            # Fleet overview aggregates both live servers and isolates offline / auth-error / misconfigured peers.
            fleet = hub_client.get("/api/dashboard/fleet", headers=HUB_ADMIN_HEADER).json()
            by_id = {g["id"]: g for g in fleet["games"]}
            assert by_id["everon"]["overall_state"] == "live"
            assert by_id["everon"]["players"] == 3 and by_id["everon"]["max_players"] == 24
            assert by_id["everon"]["terrain"]["basemap"] == "everon"
            assert by_id["arland"]["overall_state"] == "live"
            assert by_id["arland"]["players"] == 2 and by_id["arland"]["max_players"] == 16
            assert by_id["arland"]["terrain"]["basemap"] == "grid"
            assert by_id["arland"]["terrain"]["size_m"] == 4096
            assert by_id["arland"]["commands_executed"] == 7
            assert by_id["offline-srv"]["reachability"] == "unreachable"
            assert by_id["offline-srv"]["overall_state"] == "offline"
            assert by_id["wrong-key"]["reachability"] == "auth_error"
            assert by_id["wrong-key"]["overall_state"] == "offline"
            assert by_id["untrusted-host"]["reachability"] == "misconfigured"
            assert by_id["untrusted-host"]["overall_state"] == "misconfigured"

            # Snapshots are strictly isolated per game.
            ev_snap = hub_client.get("/api/dashboard/games/everon/snapshot", headers=HUB_ADMIN_HEADER).json()
            ar_snap = hub_client.get("/api/dashboard/games/arland/snapshot", headers=HUB_ADMIN_HEADER).json()
            assert ev_snap["sections"]["game"]["data"]["state"]["objective"] == "Hold Montignac"
            assert ar_snap["sections"]["game"]["data"]["state"]["objective"] == "Secure Arleville"

            # Field Intelligence uses the selected target and the same hub auth boundary.
            field_path = "/api/dashboard/games/arland/field/"
            peer_only = {"terrain_id": "arland", "node": {
                "kind": "hold_zone", "title": "Arland fixture objective", "briefing": "Hold this point.",
                "faction": "US", "x": 2506, "z": 2267, "radius_m": 15, "duration_s": 10, "timeout_s": 90,
            }}
            alias = hub_client.get("/dashboard/field-intelligence?game=arland", follow_redirects=False)
            assert alias.status_code == 307 and alias.headers["location"] == "../dashboard?game=arland"
            shell = hub_client.get("/dashboard/field-intelligence?game=arland")
            assert shell.status_code == 200 and str(shell.url).endswith("/dashboard?game=arland")
            assert PEER_ADMIN not in shell.text and peer_server.url not in shell.text
            assert "nonce-" in shell.headers["Content-Security-Policy"]
            assert hub_client.get(field_path + "content", headers=HUB_GAME_HEADER).status_code == 401
            assert hub_client.post(field_path + "drafts", headers=PEER_ADMIN_HEADER, json=peer_only).status_code == 401
            assert hub_client.get(field_path + "unknown", headers=HUB_ADMIN_HEADER).status_code == 404
            assert hub_client.get("/api/dashboard/games/wrong-key/field/content", headers=HUB_ADMIN_HEADER).status_code == 502
            assert hub_client.post(field_path + "drafts", headers=HUB_ADMIN_HEADER, json=peer_only).status_code == 200
            peer_drafts = hub_client.get(field_path + "content", headers=HUB_ADMIN_HEADER).json()["drafts"]
            assert [draft["node"]["title"] for draft in peer_drafts] == ["Arland fixture objective"]
            assert hub_client.get("/api/dashboard/games/everon/field/content",
                                  headers=HUB_ADMIN_HEADER).json()["drafts"] == []

            # Map orders, single and batched, reach only the selected game's report reply.
            squad = {"unit_type": "infantry_squad", "strength": 4, "position": [1900, 18, 1750]}
            # No players, so the peer's stub model is not asked for commands of its own.
            arland_report = {**arland_sitrep, "player_count": 0, "players": [], "friendly_units": [
                {**squad, "unit_id": "ar-1"}, {**squad, "unit_id": "ar-2"}],
                "dynamic_world": {
                    "version": 1, "terrain_id": "arland", "scenario_id": "conflict", "session_id": "ar-match",
                    "bounds": {"min_x": 0, "min_z": 0, "max_x": 4096, "max_z": 4096}, "revision": 0, "nodes": []}}

            def peer_report():
                response = httpx.post(f"{peer_server.url}/api/game-master", headers=PEER_GAME_HEADER,
                                      json=arland_report, timeout=5)
                assert response.status_code == 200, response.text
                return response.json()

            peer_report()
            batch = {"session_id": "ar-match", "terrain_id": "arland", "group_ids": ["ar-1", "ar-2"],
                     "order": "defend", "x": 2000, "z": 1800}
            orders_path = field_path + "orders"
            for headers in ({}, HUB_GAME_HEADER, PEER_ADMIN_HEADER, PEER_GAME_HEADER):
                assert hub_client.post(orders_path, headers=headers, json=batch).status_code == 401
            assert hub_client.post("/api/dashboard/games/unknown-id/field/orders",
                                   headers=HUB_ADMIN_HEADER, json=batch).status_code == 404
            assert hub_client.post("/api/dashboard/games/untrusted-host/field/orders",
                                   headers=HUB_ADMIN_HEADER, json=batch).status_code == 503
            assert hub_client.post("/api/dashboard/games/wrong-key/field/orders",
                                   headers=HUB_ADMIN_HEADER, json=batch).status_code == 502
            assert hub_client.post("/api/dashboard/games/offline-srv/field/orders",
                                   headers=HUB_ADMIN_HEADER, json=batch).status_code == 502
            assert hub_client.post(orders_path, headers=HUB_ADMIN_HEADER, content=b" " * 8193).status_code == 413
            # The local game does not have the peer's match or groups.
            assert hub_client.post("/api/dashboard/games/everon/field/orders",
                                   headers=HUB_ADMIN_HEADER, json=batch).status_code == 409
            mixed = hub_client.post(orders_path, headers=HUB_ADMIN_HEADER,
                                    json={**batch, "group_ids": ["ar-1", "ev-opfor-1"]})
            assert mixed.status_code == 409
            assert mixed.json() == {"detail": "That group is not available in the latest Core report."}
            assert hub_client.post(orders_path, headers=HUB_ADMIN_HEADER,
                                   json={**batch, "group_ids": []}).status_code == 422
            assert hub_client.get(field_path + "intel", headers=HUB_ADMIN_HEADER).json()["orders"] == []
            queued = hub_client.post(orders_path, headers=HUB_ADMIN_HEADER, json=batch)
            assert queued.status_code == 200, queued.text
            assert [row["group_id"] for row in queued.json()["orders"]] == ["ar-1", "ar-2"]
            assert hub_client.post(orders_path, headers=HUB_ADMIN_HEADER, json=batch).status_code == 409
            assert hub_client.get("/api/dashboard/games/everon/field/intel",
                                  headers=HUB_ADMIN_HEADER).json()["orders"] == []
            assert hub_client.get("/api/pending-commands", headers=HUB_GAME_HEADER).json() == EMPTY_BATCH
            assert [(command["unit_id"], command["command_type"]) for command in peer_report()["commands"]] == [
                ("ar-1", "defend"), ("ar-2", "defend")]
            assert [row["state"] for row in hub_client.get(
                field_path + "intel", headers=HUB_ADMIN_HEADER).json()["orders"]] == ["dispatched", "dispatched"]

            # Director mode is an admin-only action on the selected game.
            director_write = {"action": "set_mode", "mode": "observe"}
            assert hub_client.post(field_path + "director-action", headers=HUB_GAME_HEADER,
                                   json=director_write).status_code == 401
            assert hub_client.post(field_path + "director-action", headers=HUB_ADMIN_HEADER,
                                   json=director_write).json()["mode"] == "observe"
            peer_director = hub_client.get(field_path + "director", headers=HUB_ADMIN_HEADER)
            assert peer_director.status_code == 200 and peer_director.json()["mode"] == "observe"
            assert hub_client.get("/api/dashboard/games/everon/field/director",
                                  headers=HUB_ADMIN_HEADER).json()["mode"] == "off"
            assert hub_client.get(field_path + "director-replay", headers=HUB_ADMIN_HEADER).json() == {
                "schema_version": 1, "frames": [],
            }

            # Writes to Arland ONLY affect Arland, never Everon!
            write_ar = hub_client.post(
                "/api/dashboard/games/arland/manual-command",
                headers=HUB_ADMIN_HEADER,
                json={"commands": [], "narrative_broadcast": "Arland storm inbound", "weather_command": "Rainy", "time_override": 6.5},
            )
            assert write_ar.status_code == 200
            assert hub_client.get("/api/pending-commands", headers=HUB_GAME_HEADER).json() == EMPTY_BATCH
            peer_pending = httpx.get(f"{peer_server.url}/api/pending-commands", headers=PEER_GAME_HEADER, timeout=5).json()
            assert peer_pending["narrative_broadcast"] == "Arland storm inbound"
            assert peer_pending["weather_command"] == "Rainy"
            assert peer_pending["time_override"] == 6.5

            # Writes to Everon ONLY affect Everon, never Arland!
            write_ev = hub_client.post(
                "/api/dashboard/games/everon/manual-command",
                headers=HUB_ADMIN_HEADER,
                json={"commands": [], "narrative_broadcast": "Everon broadcast"},
            )
            assert write_ev.status_code == 200
            assert httpx.get(f"{peer_server.url}/api/pending-commands", headers=PEER_GAME_HEADER, timeout=5).json() == EMPTY_BATCH
            assert hub_client.get("/api/pending-commands", headers=HUB_GAME_HEADER).json()["narrative_broadcast"] == "Everon broadcast"

            # Advisory chat routed to Arland hits peer LLM, never issues game commands.
            chat_ar = hub_client.post(
                "/api/dashboard/games/arland/chat",
                headers=HUB_ADMIN_HEADER,
                json={"messages": [{"role": "user", "text": "Status on Arland?"}]},
            )
            assert chat_ar.status_code == 200
            assert chat_ar.json()["reply"] == "Arland GM advisory reply."
            assert httpx.get(f"{peer_server.url}/api/pending-commands", headers=PEER_GAME_HEADER, timeout=5).json() == EMPTY_BATCH
            # Hub LLM is disabled -> Everon chat returns 503 cleanly.
            chat_ev = hub_client.post(
                "/api/dashboard/games/everon/chat",
                headers=HUB_ADMIN_HEADER,
                json={"messages": [{"role": "user", "text": "Status on Everon?"}]},
            )
            assert chat_ev.status_code == 503

            # Auth mismatch peer returns 502 (never 401 that would log out the hub browser!).
            bad_diag = hub_client.get("/api/dashboard/games/wrong-key/data/health", headers=HUB_ADMIN_HEADER)
            assert bad_diag.status_code == 502
            assert PEER_ADMIN not in bad_diag.text

            # Misconfigured untrusted host returns 503 and is never dialed.
            assert hub_client.get("/api/dashboard/games/untrusted-host/data/health", headers=HUB_ADMIN_HEADER).status_code == 503
            assert hub_client.post("/api/dashboard/games/untrusted-host/manual-command", headers=HUB_ADMIN_HEADER, json={"commands": []}).status_code == 503

            # Strict proxy allowlist rejects unknown games, unknown views, and bad methods.
            assert hub_client.get("/api/dashboard/games/unknown-id/snapshot", headers=HUB_ADMIN_HEADER).status_code == 404
            assert hub_client.get("/api/dashboard/games/arland/data/pending-commands", headers=HUB_ADMIN_HEADER).status_code == 404
            assert hub_client.get("/api/dashboard/games/arland/data/game-master", headers=HUB_ADMIN_HEADER).status_code == 404
            assert hub_client.post("/api/dashboard/games/arland/data/health", headers=HUB_ADMIN_HEADER).status_code == 405
            assert hub_client.get("/api/dashboard/games/arland/data/game", headers=HUB_ADMIN_HEADER).status_code == 200

            # Resetting Arland clears Arland ONLY; Everon keeps its SITREP!
            assert hub_client.post("/api/dashboard/games/arland/reset", headers=HUB_ADMIN_HEADER).status_code == 200
            ar_after = hub_client.get("/api/dashboard/games/arland/data/game", headers=HUB_ADMIN_HEADER).json()
            ev_after = hub_client.get("/api/dashboard/games/everon/data/game", headers=HUB_ADMIN_HEADER).json()
            assert ar_after["state"] is None
            assert ev_after["state"]["objective"] == "Hold Montignac"
    finally:
        peer_server.stop()


def test_packaging_and_docker_include_paths_match_dashboard_assets():
    """Verify Dockerfile, .dockerignore, and release packager all ship every required dashboard file."""
    dockerfile = (ROOT / "middleware" / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (ROOT / "middleware" / ".dockerignore").read_text(encoding="utf-8")
    packager_text = (ROOT / "scripts" / "package_release.py").read_text(encoding="utf-8")

    required_middleware_files = (
        "server.py",
        "auth.py",
        "game_registry.py",
        "match_director.py",
        "director_choice.py",
        "dashboard.html",
        "dashboard.js",
        "dashboard-author.css",
        "dashboard-author.html",
        "dashboard-author.js",
        "tactical-map.css",
        "tactical-map.html",
        "tactical-map.js",
        "dashboard-director.html",
        "dashboard-director.js",
        "director_choice.py",
        "match_director.py",
        "operator_chat_actions.py",
        "everon-map.jpg",
        "everon-map.NOTICE.md",
    )
    for name in required_middleware_files:
        assert name in dockerfile, f"Missing {name} in middleware/Dockerfile"
        assert f"!{name}" in dockerignore, f"Missing !{name} in middleware/.dockerignore"
        assert f'"middleware/{name}"' in packager_text, f"Missing middleware/{name} in scripts/package_release.py"
        assert (ROOT / "middleware" / name).is_file(), f"Missing middleware/{name}"

    # The old address only redirects, so its page assets no longer ship.
    for name in ("field-intelligence.html", "field-intelligence.js"):
        assert name not in dockerfile and name not in dockerignore and name not in packager_text

    assert '"middleware/games.example.json"' in packager_text
    assert (ROOT / "middleware" / "games.example.json").is_file()
    # Ensure games.example.json is valid JSON.
    example = json.loads((ROOT / "middleware" / "games.example.json").read_text(encoding="utf-8"))
    assert isinstance(example.get("games"), list) and len(example["games"]) == 2
