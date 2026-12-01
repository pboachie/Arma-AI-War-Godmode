"""Multi-game tactical dashboard, isolation, security, and live two-backend tests."""

from __future__ import annotations

import ast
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
        "GODMODE_OPENING_MODE", "GODMODE_LEDGER_MODE", "GODMODE_OPENING_LEARNING",
        "GODMODE_OPENING_LATE_SCALE", "GODMODE_OPENING_CLEAR_WIRE",
        "GODMODE_STARTER_KEEPER", "GODMODE_STARTER_LEGACY_ARM", "GODMODE_DIRECTOR_DRAW_SECTORS",
        "GODMODE_SIDE_OPERATION_RULES", "GODMODE_SIDE_OPERATION_MODEL_DEADLINE_S",
        "GODMODE_SIDE_OPERATION_ROUTES", "GODMODE_SIDE_OPERATION_BLIND_ROUTES",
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
            "dashboard-placeables.css", "dashboard-placeables.js",
            "dashboard-opening.html", "dashboard-opening.css", "dashboard-opening.js", "dashboard.js")}
        for name, text in assets.items():
            assert html.count(text) == 1, name
        style = html[html.index("<style"):html.index("</style>")]
        assert assets["tactical-map.css"] in style and assets["dashboard-author.css"] in style
        assert assets["dashboard-opening.css"] in style
        script = "\n".join(assets[name] for name in (
            "tactical-map.js", "dashboard-author.js", "dashboard-director.js", "dashboard-placeables.js",
            "dashboard-opening.js", "dashboard.js"))
        inline_script = re.search(r"<script\b[^>]*>(.*?)</script>", html, flags=re.DOTALL)
        assert inline_script and script in inline_script.group(1)
        for marker in ("GODMODE_CSP_NONCE", "GODMODE_DASHBOARD_SCRIPT", "GODMODE_TACTICAL_MAP_",
                       "GODMODE_DASHBOARD_AUTHOR_", "GODMODE_DASHBOARD_DIRECTOR_", "GODMODE_DASHBOARD_OPENING_"):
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


# Packaging. The files that must ship are derived from what the middleware loads at run
# time, so a new module, dashboard asset or data file cannot be left out of the image
# (Dockerfile COPY lines), its build context (.dockerignore) or the release bundle
# (VPS_FILES) without this test naming it. Whatever the derivation cannot follow (a module
# loaded by name, a package directory, an ADD, a wildcard ignore rule) is reported as well,
# so the check fails closed instead of passing on a file it never saw.
MIDDLEWARE = ROOT / "middleware"
# Image files stay readable by the non-root user whatever the checkout umask.
IMAGE_COPY_FLAG = "--chmod=0444"
# The hosted build reads these from the release bundle besides the files it copies.
BUILD_INPUTS = ("compose.yml", "middleware/Dockerfile", "middleware/.dockerignore")
# Calls that load a module by a name the import walk cannot follow.
DYNAMIC_IMPORT_CALLS = ("import_module", "__import__", "spec_from_file_location")


def _parse_module(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _call_name(func) -> str | None:
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else None


def _runtime_modules(middleware: Path) -> tuple[set[str], list[str]]:
    """server.py and every middleware module it imports, followed transitively (optional and
    function-level imports included), plus every module load the walk cannot follow."""
    found, pending, problems = set(), ["server"], set()
    while pending:
        module = pending.pop()
        if module in found:
            continue
        found.add(module)
        for node in ast.walk(_parse_module(middleware / f"{module}.py")):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names = [node.module]
            else:
                if isinstance(node, ast.Call) and _call_name(node.func) in DYNAMIC_IMPORT_CALLS:
                    problems.add(f"{module}.py: loads a module by name with {_call_name(node.func)}(); "
                                 "import it statically so packaging can follow it")
                continue
            for name in (name.partition(".")[0] for name in names):
                if (middleware / f"{name}.py").is_file():
                    pending.append(name)
                elif (middleware / name / "__init__.py").is_file():
                    problems.add(f"{name}/: a package imported by {module}.py; packaging follows single-file modules only")
    return {f"{module}.py" for module in found}, sorted(problems)


def _module_literal(tree: ast.Module, name: str):
    """The value server.py binds to name, read without importing it. Exactly one plain
    module-level binding: a second or augmented binding would hide files from this test."""
    bindings = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        else:
            continue
        if any(isinstance(target, ast.Name) and target.id == name for target in targets):
            bindings.append(node)
    assert (len(bindings) == 1 and any(node is bindings[0] for node in tree.body)
            and not isinstance(bindings[0], ast.AugAssign) and bindings[0].value is not None), (
        f"server.py must bind {name} exactly once, at module level, so packaging can be checked")
    try:
        return ast.literal_eval(bindings[0].value)
    except ValueError as exc:
        raise AssertionError(f"{name} in server.py must stay a literal so packaging can be checked") from exc


def _dashboard_files(server: ast.Module) -> set[str]:
    """The shell plus every fragment and script that _render_dashboard() inlines."""
    fragments = _module_literal(server, "_DASHBOARD_FRAGMENTS")
    scripts = _module_literal(server, "_DASHBOARD_SCRIPTS")
    return {"dashboard.html", *(name for _marker, name in fragments), *scripts}


def _is_bare_file_name(name) -> bool:
    """A plain name in middleware/: no directory part and no wildcard."""
    return isinstance(name, str) and name not in ("", ".", "..") and not any(char in name for char in "/\\*?[")


def _atlas_files(value) -> set[str]:
    assert isinstance(value, tuple) and value, "terrain_atlas.ATLAS_FILES must be a non-empty tuple"
    for name in value:
        assert _is_bare_file_name(name), f"terrain_atlas.ATLAS_FILES entry {name!r} must be a bare file name"
    return set(value)


def _data_files() -> set[str]:
    """Static files read at run time: the terrain map images and, once the module exists, the terrain atlases."""
    from terrain_maps import TERRAINS

    files = {profile.image for profile in TERRAINS.values() if profile.image}
    if (MIDDLEWARE / "terrain_atlas.py").is_file():
        files |= _atlas_files(importlib.import_module("terrain_atlas").ATLAS_FILES)
    return files


def _dockerfile_copies(text: str) -> tuple[list[tuple[bool, list[str], list[str]]], list[str]]:
    """(in the final stage, flags, sources) for every COPY that reads the build context, plus
    every instruction that would put a file somewhere this check cannot see."""
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    instructions = [line.split() for line in re.sub(r"\\[ \t]*\n", " ", "\n".join(lines)).splitlines()]
    instructions = [words for words in instructions if words]
    stages = [index for index, words in enumerate(instructions) if words[0].upper() == "FROM"]
    assert stages, "middleware/Dockerfile has no FROM instruction"
    # hypercorn imports server.py from the final working directory, and server.py reads
    # every asset beside itself (_SOURCE_DIR), so every shipped file must land there.
    workdirs = [words[-1].rstrip("/") or "/" for index, words in enumerate(instructions)
                if index > stages[-1] and words[0].upper() == "WORKDIR"]
    app_dir = workdirs[-1] if workdirs else None
    copies, problems, workdir = [], [], None
    if app_dir is None:
        problems.append("middleware/Dockerfile: the final stage sets no WORKDIR")
    for index, words in enumerate(instructions):
        keyword, final = words[0].upper(), index > stages[-1]
        if keyword == "WORKDIR" and final:
            workdir = words[-1].rstrip("/") or "/"
        elif keyword == "ADD":
            problems.append(f"ADD {' '.join(words[1:])}: use COPY in middleware/Dockerfile so packaging can be checked")
        elif keyword == "COPY":
            flags = [word for word in words[1:] if word.startswith("--")]
            paths = [word for word in words[1:] if not word.startswith("--")]
            if any(flag.startswith("--from=") for flag in flags):
                continue
            if len(paths) < 2:
                problems.append(f"COPY {' '.join(words[1:])}: needs sources and a destination in middleware/Dockerfile")
                continue
            if final and app_dir is not None:
                target = workdir if paths[-1] in (".", "./") else paths[-1].rstrip("/") or "/"
                if target != app_dir:
                    problems.append(f"COPY to {paths[-1]}: lands in {target or 'no WORKDIR'}, "
                                    f"not {app_dir} where server.py runs")
            copies.append((final, flags, paths[:-1]))
    return copies, problems


def _dockerignore_allowed(text: str) -> tuple[list[str], list[str]]:
    """Names admitted by the deny-all .dockerignore, one per `!name` line, plus every rule this
    check cannot evaluate. After the leading `**` only exact names may follow (`!name` admits
    it, a bare `name` excludes it again): a wildcard could exclude a shipped file again
    without naming it, so it is refused."""
    rules = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
    problems = []
    if rules[:1] == ["**"]:
        rules = rules[1:]
    else:
        problems.append("middleware/.dockerignore: must start with ** (exclude everything)")
    state, admitted = {}, []
    for rule in rules:
        allow = rule.startswith("!")
        name = rule[1:].strip() if allow else rule
        if not _is_bare_file_name(name):
            problems.append(f"{rule}: only exact names may follow ** in middleware/.dockerignore")
            continue
        state[name] = allow
        if allow:
            admitted.append(name)
    return [name for name in admitted if state[name]], problems


def _load_packager(path: Path):
    spec = importlib.util.spec_from_file_location("_mg_package_release", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _duplicates(names) -> list[str]:
    seen, repeated = set(), set()
    for name in names:
        (repeated if name in seen else seen).add(name)
    return sorted(repeated)


def _packaging_problems(root: Path, data: set[str]) -> list[str]:
    """Every gap between what the middleware at root loads and the three allowlists, one line each."""
    middleware = root / "middleware"
    server = _parse_module(middleware / "server.py")
    modules, problems = _runtime_modules(middleware)
    notices = {path.name for path in middleware.glob("*.NOTICE.md")}
    required = modules | _dashboard_files(server) | data | notices

    copies, dockerfile_problems = _dockerfile_copies((middleware / "Dockerfile").read_text(encoding="utf-8"))
    allowed, ignore_problems = _dockerignore_allowed((middleware / ".dockerignore").read_text(encoding="utf-8"))
    problems += dockerfile_problems + ignore_problems
    packager = _load_packager(root / "scripts" / "package_release.py")
    image = [name for final, _flags, sources in copies if final for name in sources]
    context = [name for _final, _flags, sources in copies for name in sources]
    bundle = [path.removeprefix("middleware/") for path in packager.VPS_FILES if path.startswith("middleware/")]

    for final, flags, sources in copies:
        if final and IMAGE_COPY_FLAG not in flags:
            problems.append(f"COPY {' '.join(sources)}: missing {IMAGE_COPY_FLAG} in middleware/Dockerfile")
    for label, names in (("the middleware/Dockerfile COPY lines", context),
                         ("middleware/.dockerignore", allowed), ("VPS_FILES", packager.VPS_FILES)):
        problems.extend(f"{name}: listed twice in {label}" for name in _duplicates(names))
    for name in sorted(required):
        if not (middleware / name).is_file():
            problems.append(f"{name}: missing from middleware/")
        if name not in image:
            problems.append(f"{name}: missing from the middleware/Dockerfile COPY lines")
    # Everything the Dockerfile reads from the build context, the builder's requirements.txt included.
    for name in sorted({*required, *context}):
        if name not in allowed:
            problems.append(f"{name}: missing from middleware/.dockerignore (!{name})")
        if name not in bundle:
            problems.append(f"{name}: missing from VPS_FILES in scripts/package_release.py (middleware/{name})")
    problems.extend(f"{name}: not a plain file name in the middleware/Dockerfile COPY lines"
                    for name in sorted(set(context)) if not _is_bare_file_name(name))
    # A notice listed among the data files is already required above.
    for name in sorted(name for name in data if not name.endswith(".NOTICE.md")):
        notice = f"{Path(name).stem}.NOTICE.md"
        if notice not in notices:
            problems.append(f"{name}: missing its co-located middleware/{notice}")
    problems.extend(f"{path}: missing from VPS_FILES in scripts/package_release.py (the hosted build reads it)"
                    for path in BUILD_INPUTS if path not in packager.VPS_FILES)
    for path in packager.VPS_FILES:
        if not (root / path).is_file():
            problems.append(f"{path}: listed in VPS_FILES but missing from the repository")
        lowered = path.lower()
        if (lowered in packager.ADDON_BUILD_FILES or lowered.startswith(packager.ADDON_PREFIXES)
                or lowered.endswith(packager.ADDON_SUFFIXES)):
            problems.append(f"{path}: the release packager refuses addon sources and build assets")
    return problems


def test_packaged_files_are_complete():
    """Every file the middleware loads at run time ships in the image, its build context and the release bundle."""
    problems = _packaging_problems(ROOT, _data_files())
    assert not problems, "Packaging allowlists are incomplete:\n" + "\n".join(problems)

    dockerfile = (MIDDLEWARE / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (MIDDLEWARE / ".dockerignore").read_text(encoding="utf-8")
    packager_text = (ROOT / "scripts" / "package_release.py").read_text(encoding="utf-8")
    # The old address only redirects, so its page assets no longer ship.
    for name in ("field-intelligence.html", "field-intelligence.js"):
        assert name not in dockerfile and name not in dockerignore and name not in packager_text

    assert "middleware/games.example.json" in _load_packager(ROOT / "scripts" / "package_release.py").VPS_FILES
    assert (MIDDLEWARE / "games.example.json").is_file()
    # Ensure games.example.json is valid JSON.
    example = json.loads((MIDDLEWARE / "games.example.json").read_text(encoding="utf-8"))
    assert isinstance(example.get("games"), list) and len(example["games"]) == 2


# A small complete tree for the cases below: an optional import inside a module server.py
# imports, a function-level import, a fragment, a script, a map image with its notice, a
# builder stage, and a module nothing imports (it must not be required).
_SHIPPED = ("server.py", "auth.py", "extra.py", "director.py", "terrain_maps.py", "dashboard.html",
            "panel.html", "panel.js", "dashboard.js", "map.png", "map.NOTICE.md")


def _packaging_tree(root: Path) -> Path:
    files = {
        "middleware/server.py": (
            "import json\nimport auth\nfrom terrain_maps import TERRAINS\n\n\n"
            "def _late():\n    from director import plan\n    return plan\n\n\n"
            '_DASHBOARD_FRAGMENTS = (("<!-- PANEL -->", "panel.html"),)\n'
            '_DASHBOARD_SCRIPTS = ("panel.js", "dashboard.js")\n'
        ),
        "middleware/auth.py": "try:\n    import extra\nexcept ImportError:\n    extra = None\n",
        "middleware/extra.py": "",
        "middleware/director.py": "plan = None\n",
        "middleware/terrain_maps.py": "TERRAINS = {}\n",
        "middleware/unused_tool.py": "import server\n",
        "middleware/requirements.txt": "",
        "middleware/Dockerfile": (
            "FROM python AS builder\nWORKDIR /build\nCOPY requirements.txt .\n"
            "FROM python\nCOPY --from=builder /install /usr/local\nWORKDIR /app\n"
            "# Shipped files.\n"
            "COPY --chmod=0444 server.py auth.py extra.py director.py terrain_maps.py \\\n"
            "     dashboard.html panel.html panel.js dashboard.js map.png map.NOTICE.md ./\n"
            'CMD ["hypercorn", "server:app"]\n'
        ),
        "middleware/.dockerignore": "# Deny all.\n**\n!requirements.txt\n" + "".join(f"!{name}\n" for name in _SHIPPED),
        "scripts/package_release.py": (
            'ADDON_PREFIXES = ("scripts/game/",)\nADDON_SUFFIXES = (".pak",)\n'
            'ADDON_BUILD_FILES = {"middleware/docker-compose.yml"}\nVPS_FILES = (\n'
            + "".join(f'    "{path}",\n' for path in (*BUILD_INPUTS, "middleware/requirements.txt",
                                                       *(f"middleware/{name}" for name in _SHIPPED)))
            + ")\n"
        ),
        "compose.yml": "services: {}\n",
    }
    files.update({f"middleware/{name}": "x\n" for name in _SHIPPED if not name.endswith(".py")})
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text, encoding="utf-8")
    return root


def _edit_tree(root: Path, edits) -> None:
    """Apply (path, old, new) edits: old None writes new as the whole file, new None deletes it."""
    for path, old, new in edits:
        target = root / path
        if new is None:
            target.unlink()
        elif old is None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(new, encoding="utf-8")
        else:
            text = target.read_text(encoding="utf-8")
            assert text.count(old) == 1, (path, old)
            target.write_text(text.replace(old, new), encoding="utf-8")


def test_packaging_check_passes_a_complete_tree_and_requires_only_loaded_files(tmp_path):
    root = _packaging_tree(tmp_path)
    assert _packaging_problems(root, {"map.png"}) == []
    modules, problems = _runtime_modules(root / "middleware")
    assert modules == {"server.py", "auth.py", "extra.py", "director.py", "terrain_maps.py"} and problems == []


_SHIPPED_COPY = " ".join(_SHIPPED)
_PACKAGING_GAPS = {
    "optional import not copied": (
        [("middleware/Dockerfile", " extra.py ", " ")], set(),
        ["extra.py: missing from the middleware/Dockerfile COPY lines"]),
    "function-level import not admitted": (
        [("middleware/.dockerignore", "!director.py\n", "")], set(),
        ["director.py: missing from middleware/.dockerignore (!director.py)"]),
    "fragment not bundled": (
        [("scripts/package_release.py", '    "middleware/panel.html",\n', "")], set(),
        ["panel.html: missing from VPS_FILES in scripts/package_release.py (middleware/panel.html)"]),
    "builder input not bundled": (
        [("scripts/package_release.py", '    "middleware/requirements.txt",\n', "")], set(),
        ["requirements.txt: missing from VPS_FILES in scripts/package_release.py (middleware/requirements.txt)"]),
    "new script registered nowhere": (
        [("middleware/server.py", '("panel.js", ', '("panel.js", "late.js", '),
         ("middleware/late.js", None, "x\n")], set(),
        ["late.js: missing from the middleware/Dockerfile COPY lines",
         "late.js: missing from middleware/.dockerignore (!late.js)",
         "late.js: missing from VPS_FILES in scripts/package_release.py (middleware/late.js)"]),
    "new module imported optionally, registered nowhere": (
        [("middleware/director.py", "plan = None\n", "try:\n    import opening\nexcept ImportError:\n    pass\nplan = None\n"),
         ("middleware/opening.py", None, "")], set(),
        ["opening.py: missing from the middleware/Dockerfile COPY lines",
         "opening.py: missing from middleware/.dockerignore (!opening.py)",
         "opening.py: missing from VPS_FILES in scripts/package_release.py (middleware/opening.py)"]),
    "stray notice registered nowhere": (
        [("middleware/other.NOTICE.md", None, "x\n")], set(),
        ["other.NOTICE.md: missing from the middleware/Dockerfile COPY lines",
         "other.NOTICE.md: missing from middleware/.dockerignore (!other.NOTICE.md)",
         "other.NOTICE.md: missing from VPS_FILES in scripts/package_release.py (middleware/other.NOTICE.md)"]),
    "notice deleted": (
        [("middleware/map.NOTICE.md", None, None)], set(),
        ["map.png: missing its co-located middleware/map.NOTICE.md",
         "middleware/map.NOTICE.md: listed in VPS_FILES but missing from the repository"]),
    "atlas data registered without its notice": (
        [("middleware/atlas.json", None, "{}\n"),
         ("middleware/Dockerfile", " map.NOTICE.md ./", " map.NOTICE.md atlas.json ./"),
         ("middleware/.dockerignore", "!map.NOTICE.md\n", "!map.NOTICE.md\n!atlas.json\n"),
         ("scripts/package_release.py", '    "middleware/map.png",\n', '    "middleware/map.png",\n    "middleware/atlas.json",\n')],
        {"atlas.json"},
        ["atlas.json: missing its co-located middleware/atlas.NOTICE.md"]),
    "atlas data registered nowhere": (
        [("middleware/atlas.json", None, "{}\n"), ("middleware/atlas.NOTICE.md", None, "x\n")], {"atlas.json"},
        [f"{name}: missing from {where}" for name in ("atlas.NOTICE.md", "atlas.json") for where in (
            "the middleware/Dockerfile COPY lines", f"middleware/.dockerignore (!{name})",
            f"VPS_FILES in scripts/package_release.py (middleware/{name})")]),
    "exact exclusion after the allow lines": (
        [("middleware/.dockerignore", "!map.NOTICE.md\n", "!map.NOTICE.md\npanel.js\n")], set(),
        ["panel.js: missing from middleware/.dockerignore (!panel.js)"]),
    "wildcard exclusion after the allow lines": (
        [("middleware/.dockerignore", "!map.NOTICE.md\n", "!map.NOTICE.md\n*.js\n")], set(),
        ["*.js: only exact names may follow ** in middleware/.dockerignore"]),
    "wildcard admission": (
        [("middleware/.dockerignore", "!panel.js\n", "!panel.*\n")], set(),
        ["!panel.*: only exact names may follow ** in middleware/.dockerignore",
         "panel.js: missing from middleware/.dockerignore (!panel.js)"]),
    "ignore file not deny-all": (
        [("middleware/.dockerignore", "**\n", "")], set(),
        ["middleware/.dockerignore: must start with ** (exclude everything)"]),
    "ADD instruction": (
        [("middleware/Dockerfile", "CMD [", "ADD extra.cfg ./\nCMD [")], set(),
        ["ADD extra.cfg ./: use COPY in middleware/Dockerfile so packaging can be checked"]),
    "copied outside the working directory": (
        [("middleware/Dockerfile", " map.NOTICE.md ./", " map.NOTICE.md /srv/")], set(),
        ["COPY to /srv/: lands in /srv, not /app where server.py runs"]),
    "copied before the working directory is set": (
        [("middleware/Dockerfile", "WORKDIR /app\n# Shipped files.\n", "# Shipped files.\n"),
         ("middleware/Dockerfile", "CMD [", "WORKDIR /app\nCMD [")], set(),
        ["COPY to ./: lands in no WORKDIR, not /app where server.py runs"]),
    "copy without the read-only mode": (
        [("middleware/Dockerfile", "COPY --chmod=0444 server.py", "COPY server.py")], set(),
        [f"COPY {_SHIPPED_COPY}: missing --chmod=0444 in middleware/Dockerfile"]),
    "name copied twice": (
        [("middleware/Dockerfile", " extra.py ", " extra.py extra.py ")], set(),
        ["extra.py: listed twice in the middleware/Dockerfile COPY lines"]),
    "module loaded by name": (
        [("middleware/auth.py", "try:", "import importlib\nhidden = importlib.import_module('hidden')\ntry:")], set(),
        ["auth.py: loads a module by name with import_module(); import it statically so packaging can follow it"]),
    "package directory imported": (
        [("middleware/server.py", "import json\n", "import json\nimport panels\n"),
         ("middleware/panels/__init__.py", None, "")], set(),
        ["panels/: a package imported by server.py; packaging follows single-file modules only"]),
    "build input not bundled": (
        [("scripts/package_release.py", '    "middleware/.dockerignore",\n', "")], set(),
        ["middleware/.dockerignore: missing from VPS_FILES in scripts/package_release.py (the hosted build reads it)"]),
    "addon build asset bundled": (
        [("middleware/terrain.pak", None, "x\n"),
         ("scripts/package_release.py", '    "middleware/map.png",\n', '    "middleware/map.png",\n    "middleware/terrain.pak",\n')],
        set(),
        ["middleware/terrain.pak: the release packager refuses addon sources and build assets"]),
}


@pytest.mark.parametrize("case", sorted(_PACKAGING_GAPS))
def test_packaging_check_names_each_gap(tmp_path, case):
    edits, data, expected = _PACKAGING_GAPS[case]
    root = _packaging_tree(tmp_path)
    _edit_tree(root, edits)
    assert sorted(_packaging_problems(root, {"map.png", *data})) == sorted(expected)


@pytest.mark.parametrize("old, new, message", [
    ('_DASHBOARD_SCRIPTS = ("panel.js", "dashboard.js")\n',
     '_DASHBOARD_SCRIPTS = ("panel.js", "dashboard.js")\n_DASHBOARD_SCRIPTS += ("late.js",)\n',
     "must bind _DASHBOARD_SCRIPTS exactly once"),
    ('_DASHBOARD_FRAGMENTS = (', '_DASHBOARD_FRAGMENTS = tuple(', "_DASHBOARD_FRAGMENTS in server.py must stay a literal"),
    ('_DASHBOARD_SCRIPTS = ("panel.js", "dashboard.js")\n', "", "must bind _DASHBOARD_SCRIPTS exactly once"),
])
def test_packaging_check_refuses_dashboard_tuples_it_cannot_read(tmp_path, old, new, message):
    root = _packaging_tree(tmp_path)
    _edit_tree(root, [("middleware/server.py", old, new)])
    with pytest.raises(AssertionError, match=message):
        _packaging_problems(root, {"map.png"})


def test_atlas_file_names_must_be_a_tuple_of_bare_names():
    assert _atlas_files(("everon-atlas.json", "everon-atlas.NOTICE.md")) == {"everon-atlas.json", "everon-atlas.NOTICE.md"}
    for value in ((), ["everon-atlas.json"], ("data/everon-atlas.json",), ("*.json",), (None,)):
        with pytest.raises(AssertionError, match="ATLAS_FILES"):
            _atlas_files(value)
