#!/usr/bin/env python3
"""Exercise the real middleware and exact private game pack in empty local matches."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
CORE_ID = "68EB7BF2F5940DD9"
WORLD_ID = "144133450A9678A7"
CORE_VERSION = "1.0.11"
WORLD_VERSION = "1.1.0"
SCENARIOS = {
    "everon": ("{ECC61978EDCC2B5A}Missions/23_Campaign.conf", (4505.33, 4658.63)),
    "arland": ("{C41618FD18E9D714}Missions/23_Campaign_Arland.conf", (2861.96, 1699.02)),
}
DIRECTOR = "/api/dashboard/director"
CONTENT = "/api/dashboard/content"
INTEL = "/api/dashboard/intel"


def sha256(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def check_files(root, expected):
    for name, digest in expected.items():
        file = (root / name).resolve(strict=True)
        if not file.is_relative_to(root) or not file.is_file() or sha256(file) != digest:
            raise RuntimeError("Private pack file does not match its pinned receipt")


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def assert_game_port_available():
    # The engine's local -server mode can use UDP 2001 regardless of -bindPort.
    # Never reuse a running server or try to stop it.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind(("0.0.0.0", 2001))
    except OSError as exc:
        raise RuntimeError("UDP 2001 is already in use; no local game server was started") from exc


class Trial:
    def __init__(self, args, terrain, receipt, core_files):
        self.args = args
        self.terrain = terrain
        self.scenario, self.pin = SCENARIOS[terrain]
        self.root = Path(tempfile.mkdtemp(prefix=f"{terrain}-", dir=args.output))
        self.profile = self.root / "profile"
        self.profile.mkdir()
        self.addons = self.root / "local-addons"
        self.port = free_port()
        self.admin, self.game = secrets.token_urlsafe(33), secrets.token_urlsafe(33)
        self.processes = []
        self.proof = {"terrain": terrain, "scenario": self.scenario, "llm_provider": "disabled",
                      "pack_sha256": receipt["sha256"]["data.pak"], "addon_version": WORLD_VERSION,
                      "core_sha256": core_files["data.pak"], "core_version": CORE_VERSION,
                      "players": 0, "checks": []}
        core = self.addons / "AIWar"
        addon = self.addons / "AIWarDynamicWorld"
        shutil.copytree(args.core_pack, core)
        shutil.copytree(args.addon_pack, addon)
        check_files(core, core_files)
        check_files(addon, receipt["sha256"])

    def start(self, command, cwd, log_name, env=None):
        with (self.root / log_name).open("w", encoding="utf-8") as log:
            self.processes.append(subprocess.Popen(
                command, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW,
            ))

    def api(self, route, body=None):
        request = Request(
            f"http://127.0.0.1:{self.port}{route}",
            headers={"X-API-Key": self.admin, "Content-Type": "application/json"},
            data=json.dumps(body).encode() if body is not None else None,
        )
        try:
            with urlopen(request, timeout=5) as reply:
                return json.load(reply)
        except HTTPError as exc:
            raise RuntimeError(f"{route} returned HTTP {exc.code}") from None

    def until(self, label, check, seconds=90):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if any(process.poll() is not None for process in self.processes):
                raise RuntimeError(f"Private test process exited before {label}")
            try:
                value = check()
            except URLError:
                value = None
            if value:
                return value
            time.sleep(.5)
        raise RuntimeError(f"Did not observe {label}")

    def console(self):
        return "\n".join(file.read_text(encoding="utf-8", errors="replace")
                         for file in self.root.glob("logs/*/console.log"))

    def run(self):
        x, z = self.pin
        started = time.monotonic()
        print(f"Private {self.terrain} trial at {self.root}", flush=True)
        env = dict(os.environ, LLM_PROVIDER="disabled", FALLBACK_PROVIDER="", AGENTS_ENABLED="false",
                   GODMODE_API_KEY=self.admin, GODMODE_GAME_API_KEY=self.game,
                   GODMODE_STATE_DIR=str(self.root / "state"), GODMODE_RECORD_REPLAYS="false",
                   SERVER_CONTROL_ENABLED="false", RCON_ENABLED="false", PYTHONDONTWRITEBYTECODE="1")
        keys = (self.profile / "godmode_server_url.txt", self.profile / "godmode_api_key.txt")
        keys[0].write_text(f"http://127.0.0.1:{self.port}", encoding="ascii")
        keys[1].write_text(self.game, encoding="ascii")
        try:
            self.start([sys.executable, "-m", "hypercorn", "server:app", "--bind", f"127.0.0.1:{self.port}"],
                       ROOT / "middleware", "middleware.log", env)
            self.until("middleware health", lambda: self.api("/health"), 20)
            assert self.api(DIRECTOR)["mode"] == "off"
            assert self.api(DIRECTOR + "/action", {"action": "set_mode", "mode": "observe"})
            staged = self.api(CONTENT + "/drafts", {"terrain_id": self.terrain, "node": {
                "kind": "hold_zone", "title": "Private rehearsal objective", "briefing": "",
                "x": x, "z": z, "radius_m": 12, "duration_s": 8, "timeout_s": 900, "faction": "US",
            }})
            self.api(CONTENT + "/action", {"action": "stage", "node_id": staged["node_id"],
                     "draft_revision": staged["draft_revision"], "terrain_id": self.terrain})
            assert_game_port_available()
            self.start([str(self.args.engine), "-server", self.scenario, "-addonsDir", str(self.addons),
                        "-addons", f"{CORE_ID},{WORLD_ID}", "-profile", str(self.root),
                        "-bindIP", "127.0.0.1",
                        "-maxFPS", "25", "-noThrow", "-backendDisableStorage"],
                       self.args.engine.parent, "engine.log")

            def live():
                info = self.api(DIRECTOR).get("live")
                return info if info and info["terrain_id"] == self.terrain else None

            match = self.until("real director and content report", live, 130)
            sid = match["session_id"]
            assert "reserve_group" in match["capabilities"]
            console = self.console().replace("\\", "/")
            assert "OnGameStateChanged = GAME" in console
            assert any("Adding package" in line and "/local-addons/AIWarDynamicWorld/" in line for line in console.splitlines())
            assert self.api("/api/game-state")["state"]["player_count"] == 0
            self.proof["checks"].append("exact pack and session-scoped report on stock terrain")
            self.proof["capabilities"] = match["capabilities"]

            # An empty isolated game is sufficient for transport, role and
            # native task admission checks. It is not a player activity fixture.
            command = {"command_type": "spawn_infantry", "unit_id": "new", "parameters": "us_fire_team",
                       "target_position": f"{x},0,{z}"}
            self.api("/api/manual-command", {"commands": [command]})

            def ready_hold():
                for row in self.api(CONTENT)["drafts"]:
                    if row["node_id"] == staged["node_id"] and (row.get("runtime") or {}).get("state") == "active":
                        return (row.get("delivery") or {}).get("state") == "applied"
                return False

            self.until("native acknowledgement of staged hold", ready_hold)
            self.proof["checks"].append("existing authoring path remains active in Observe mode")
            self.proof["seconds_until_staged_hold_observed"] = round(time.monotonic() - started, 1)

            def squad():
                view = self.api(INTEL).get("live") or {}
                return next(iter(view.get("groups", [])), None) if view.get("session_id") == sid else None

            group = self.until("Core-managed group", squad)
            self.api(DIRECTOR + "/action", {"action": "set_mode", "mode": "assist"})
            self.api(DIRECTOR + "/action", {"action": "reserve", "session_id": sid, "group_id": group, "ttl_s": 300})

            def group_state(role, state):
                return next((row for row in self.api(DIRECTOR)["groups"]
                             if row["group_id"] == group and row["role"] == role and row["state"] == state), None)

            self.until("game-started manual reservation", lambda: group_state("manual", "started"))
            self.proof["checks"].append("engine acknowledged an exclusive expiring manual reservation")
            self.api(INTEL + "/order", {"session_id": sid, "terrain_id": self.terrain,
                     "group_id": group, "order": "move", "x": x + 25, "z": z + 20})
            self.until("manual Core order while reserved", lambda: any(
                row["unit_id"] == group and row["current_order"] == "move"
                for row in self.api("/api/game-state")["state"]["friendly_units"]
            ))
            self.proof["checks"].append("manual waypoint remains usable during reservation")
            self.api(DIRECTOR + "/action", {"action": "release", "session_id": sid, "group_id": group})
            self.until("game-terminal release receipt", lambda: group_state("manual", "released"))
            self.proof["checks"].append("game reported explicit reservation release")
            self.api(DIRECTOR + "/action", {"action": "set_mode", "mode": "off"})
            assert ready_hold()
            assert self.api("/api/game-state")["state"]["player_count"] == 0
            self.proof["checks"].append("pausing does not terminate live authored content")
            (self.root / "proof.json").write_text(json.dumps(self.proof, indent=2) + "\n", encoding="utf-8")
        finally:
            for process in reversed(self.processes):
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
            for key in keys:
                key.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", type=Path, required=True)
    parser.add_argument("--core-pack", type=Path, required=True)
    parser.add_argument("--addon-pack", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--terrain", choices=(*SCENARIOS, "both"), default="both")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("This harness targets the Windows Reforger dedicated server")
    for attr in ("engine", "core_pack", "addon_pack", "receipt"):
        setattr(args, attr, getattr(args, attr).resolve(strict=True))
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    receipt = read_json(args.receipt)
    core = read_json(args.core_pack / "manifest.json")
    if (receipt["guid"].upper() != WORLD_ID or receipt["version"] != WORLD_VERSION
            or core["asset"]["id"].upper() != CORE_ID or core["asset"]["version"] != CORE_VERSION):
        parser.error(f"Expected the Dynamic World {WORLD_VERSION} pack and Core {CORE_VERSION}")
    core_files = {row["name"]: row["sha256"] for row in core["files"]}
    check_files(args.core_pack, core_files)
    check_files(args.addon_pack, receipt["sha256"])
    for terrain in SCENARIOS if args.terrain == "both" else (args.terrain,):
        trial = Trial(args, terrain, receipt, core_files)
        try:
            trial.run()
        except Exception as exc:
            raise SystemExit(f"{terrain} fixture failed: {exc}. Evidence is in {trial.root}") from None
        print(json.dumps(trial.proof, indent=2), flush=True)


if __name__ == "__main__":
    main()
