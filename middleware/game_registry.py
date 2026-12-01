"""Server-side multi-game registry and trusted private proxy for the tactical dashboard."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import os
import re
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

from auth import API_KEY_PATTERN

log = logging.getLogger("godmode.registry")

GAME_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
TERRAIN_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_SINGLE_LABEL_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_DNS_NAME = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$")
_PRIVATE_HOST_SUFFIXES = (".local", ".internal", ".lan", ".home.arpa")
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")

MAX_REGISTRY_GAMES = 16
MAX_REGISTRY_FILE_BYTES = 64 * 1024
MAX_KEY_FILE_BYTES = 1024
MAX_UPSTREAM_RESPONSE_BYTES = 2 * 1024 * 1024
STALE_AFTER_SECONDS = 75.0

# Fixed read-only diagnostic endpoint allowlist. Never build upstream paths from user text.
DIAGNOSTIC_VIEWS: dict[str, str] = {
    "game": "/api/game-state",
    "commands": "/api/command-log?limit=50",
    "tactical": "/api/tactical-intel",
    "plan": "/api/battle-plan",
    "campaign": "/api/campaign",
    "health": "/api/health",
    "stats": "/stats",
    "metrics": "/api/metrics",
    "server": "/api/server/status",
    "serverMetrics": "/api/server/metrics",
    "rcon": "/api/rcon/status",
    "behavior": "/api/behavior-config",
    "logs": "/api/server/log?lines=100",
    "agents": "/api/agents",
    "replays": "/api/replays",
    "reports": "/api/battle-summaries",
}

# Fixed terrain presets. Everon has satellite imagery; Arland has engine-sampled relief.
TERRAIN_PRESETS: dict[str, dict[str, Any]] = {
    "everon": {
        "id": "everon",
        "name": "Everon",
        "size_m": 12800,
        "basemap": "everon",
        "grid_step_m": 1000,
    },
    "arland": {
        "id": "arland",
        "name": "Arland",
        "size_m": 4096,
        "basemap": "arland",
        "grid_step_m": 500,
    },
    "kolguyev": {
        "id": "kolguyev",
        "name": "Kolguyev",
        "size_m": 12800,
        "basemap": "grid",
        "grid_step_m": 1000,
    },
}


@dataclass(frozen=True)
class TerrainConfig:
    id: str
    name: str
    size_m: int
    basemap: str  # "everon" | "arland" | "grid" | "none"
    grid_step_m: int

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "size_m": self.size_m,
            "basemap": self.basemap,
            "grid_step_m": self.grid_step_m,
        }


@dataclass(frozen=True)
class GameEntry:
    id: str
    name: str
    kind: str  # "local" | "remote"
    is_default: bool
    scenario: str
    terrain: TerrainConfig
    max_players: int | None
    base_url: str | None = None
    admin_api_key: str | None = None
    config_error: str | None = None

    @property
    def configured(self) -> bool:
        return self.config_error is None

    def to_public_dict(self) -> dict[str, Any]:
        """Safe discovery representation — never includes URLs, keys, or file paths."""
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "is_default": self.is_default,
            "scenario": self.scenario,
            "terrain": self.terrain.to_public_dict(),
            "max_players": self.max_players,
            "configured": self.configured,
            "config_error": self.config_error,
        }


@dataclass(frozen=True)
class GameRegistry:
    games: tuple[GameEntry, ...]
    default_game_id: str
    registry_error: str | None = None

    def get(self, game_id: str) -> GameEntry | None:
        for entry in self.games:
            if entry.id == game_id:
                return entry
        return None

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "default_game_id": self.default_game_id,
            "games": [entry.to_public_dict() for entry in self.games],
            "registry_error": self.registry_error,
        }


def _clean_text(value: Any, max_len: int = 100) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = re.sub(r"\s+", " ", "".join(ch if ch.isprintable() and ch not in "\r\n\t" else " " for ch in value)).strip()
    return cleaned[:max_len]


def _side_operation_status(value: Any) -> dict[str, Any] | None:
    """Why side operations are or are not starting, from a peer's health. Older peers omit it."""
    if not isinstance(value, dict):
        return None
    rules = value.get("rules")
    return {
        "state": _clean_text(value.get("state"), 32) or None,
        "rules": rules if isinstance(rules, bool) else None,
        "model": _clean_text(value.get("model"), 16) or None,
        "routes": _parse_int_opt(value.get("routes"), 0, 128),
        "eligible_routes": _parse_int_opt(value.get("eligible_routes"), 0, 128),
    }


# Fleet status objects from a peer's /api/health (opening wire contract, section 12): flat
# scalars only, each copied field by field. A missing or malformed object means an older peer
# (None, shown as a dash); a malformed field is None; unknown keys are dropped, so nothing a
# newer peer adds (or a player field) reaches the fleet view. A well-formed code this hub does
# not know is shown as "unknown", never guessed.
_STATUS_CODE = re.compile(r"[a-z0-9_]{1,40}")
_STATUS_SITE_ID = re.compile(r"[a-z0-9_]{3,40}")
_STATUS_CORE_BUILD = re.compile(r"[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}")
_STATUS_INT32_MAX = 2_147_483_647
_STATUS_COUNT_MAX = 4096  # ledger counts and post counts (contract 2.2 and 3.1)
_STARTER_OPS_MAX = 4096  # Dynamic World operations in one match

_DIRECTOR_MODES = frozenset({"off", "observe", "assist", "auto"})
_DIRECTOR_CONNECTIONS = frozenset({"live", "stale", "none"})
_OPENING_MODES = frozenset({"off", "observe", "maintain", "full"})
_OPENING_MODE_SOURCES = frozenset({"env", "dashboard"})
_OPENING_KEEPERS = frozenset({"none", "observe", "maintain", "full", "halt"})
_OPENING_STATES = frozenset({"ready", "preparing", "degraded", "unsupported", "stale", "off"})
_OPENING_PHASES = frozenset({"starting", "empty", "cooldown", "staging", "unattended", "live", "ended"})
_OPENING_ATLAS = frozenset({"ok", "missing"})
_STARTER_STATES = frozenset({"off", "unsupported", "issued", "active", "refreshing", "done", "exhausted"})


def _status_code(value: Any, known: frozenset[str]) -> str | None:
    """A code: the value when known, "unknown" for any other well-formed code, None otherwise."""
    if not isinstance(value, str) or not _STATUS_CODE.fullmatch(value):
        return None
    return value if value in known else "unknown"


def _status_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _status_count(value: Any, hi: int) -> int | None:
    """A JSON integer in 0..hi. Booleans, strings and floats are not counts."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= hi else None


def _status_seconds(value: Any) -> int | None:
    """Whole seconds in 0..2^31-1 from a JSON number, or -1 ("not yet", the contract's seconds
    type); anything else is None. Integers are compared as integers: a huge one must not reach
    math.isfinite, whose OverflowError would fail the whole fleet probe."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value == -1 or 0 <= value <= _STATUS_INT32_MAX else None
    if not isinstance(value, float) or not math.isfinite(value):
        return None
    if value == -1:
        return -1
    return int(value) if 0 <= value <= _STATUS_INT32_MAX else None


def _status_site(value: Any) -> str | None:
    """A site id, or the empty string the contract uses for "none yet"."""
    if not isinstance(value, str):
        return None
    return value if value == "" or _STATUS_SITE_ID.fullmatch(value) else None


def _director_status(payload: Any) -> dict[str, Any] | None:
    """The peer's Match Director setting and whether a Director runtime is live (contract 12)."""
    if not isinstance(payload, dict):
        return None
    return {
        "mode": _status_code(payload.get("mode"), _DIRECTOR_MODES),
        "live": _status_bool(payload.get("live")),
        "connection": _status_code(payload.get("connection"), _DIRECTOR_CONNECTIONS),
    }


def _opening_status(payload: Any) -> dict[str, Any] | None:
    """The peer's opening readiness scalars (contract 12), revision 2 fields included."""
    if not isinstance(payload, dict):
        return None
    build = payload.get("core_build")
    return {
        "mode": _status_code(payload.get("mode"), _OPENING_MODES),
        "mode_source": _status_code(payload.get("mode_source"), _OPENING_MODE_SOURCES),
        "keeper": _status_code(payload.get("keeper"), _OPENING_KEEPERS),
        "state": _status_code(payload.get("state"), _OPENING_STATES),
        "phase": _status_code(payload.get("phase"), _OPENING_PHASES),
        "posts_ready": _status_count(payload.get("posts_ready"), _STATUS_COUNT_MAX),
        "posts_planned": _status_count(payload.get("posts_planned"), _STATUS_COUNT_MAX),
        "posts_bleeding": _status_count(payload.get("posts_bleeding"), _STATUS_COUNT_MAX),
        "plan_revision": _status_count(payload.get("plan_revision"), _STATUS_INT32_MAX),
        "draw": _status_site(payload.get("draw")),
        "ledger_total": _status_count(payload.get("ledger_total"), _STATUS_COUNT_MAX),
        "ledger_limit": _status_count(payload.get("ledger_limit"), _STATUS_COUNT_MAX),
        "core_build": build if isinstance(build, str) and _STATUS_CORE_BUILD.fullmatch(build) else None,
        "atlas": _status_code(payload.get("atlas"), _OPENING_ATLAS),
    }


def _starter_status(payload: Any) -> dict[str, Any] | None:
    """The peer's Arland starter objective keeper (contract 12)."""
    if not isinstance(payload, dict):
        return None
    return {
        "state": _status_code(payload.get("state"), _STARTER_STATES),
        "site": _status_site(payload.get("site")),
        "age_s": _status_seconds(payload.get("age_s")),
        "ops_used": _status_count(payload.get("ops_used"), _STARTER_OPS_MAX),
    }


def _parse_int_opt(value: Any, lo: int, hi: int) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    try:
        num = int(str(value).strip())
    except (ValueError, TypeError):
        return None
    return num if lo <= num <= hi else None


def _is_trusted_private_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Allow loopback, RFC1918, RFC6598/Tailscale, and IPv6 ULA; block metadata & public IPs."""
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.is_unspecified or addr.is_multicast or addr.is_link_local:
        return False
    if addr.is_loopback:
        return True
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NETWORK:
        return True
    return bool(addr.is_private and not addr.is_reserved)


def validate_remote_base_url(raw_url: Any) -> tuple[str | None, str | None]:
    """Validate that a remote target URL points only to a trusted private host."""
    if not isinstance(raw_url, str):
        return None, "Missing target URL"
    text = raw_url.strip()
    if not text or len(text) > 256:
        return None, "Invalid target URL"
    try:
        parsed = urlsplit(text)
    except ValueError:
        return None, "Invalid target URL"
    if parsed.scheme not in ("http", "https"):
        return None, "Target URL must use http or https"
    if parsed.username is not None or parsed.password is not None:
        return None, "Target URL must not contain credentials"
    if parsed.query or parsed.fragment:
        return None, "Target URL must not contain query or fragment"
    if parsed.path not in ("", "/"):
        return None, "Target URL must not include a path prefix"
    try:
        port = parsed.port
    except ValueError:
        return None, "Invalid target port"
    if port is not None and not (1 <= port <= 65535):
        return None, "Invalid target port"

    host = (parsed.hostname or "").strip().lower()
    if not host:
        return None, "Missing target host"

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None

    if ip is not None:
        if not _is_trusted_private_ip(ip):
            return None, "Target host is not a trusted private address"
    else:
        if host == "localhost" or _SINGLE_LABEL_HOST.fullmatch(host):
            pass
        elif _DNS_NAME.fullmatch(host) and any(host.endswith(suffix) for suffix in _PRIVATE_HOST_SUFFIXES):
            pass
        else:
            return None, "Target host is not a trusted private hostname"

    origin = f"{parsed.scheme}://{parsed.netloc}"
    return origin, None


async def _verify_host_resolution(base_url: str) -> str | None:
    """Resolve non-literal hostnames and verify every returned IP is trusted private."""
    parsed = urlsplit(base_url)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return "Target host is invalid"
    try:
        ip = ipaddress.ip_address(host)
        return None if _is_trusted_private_ip(ip) else "Target host is not a trusted private address"
    except ValueError:
        pass

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
    except OSError:
        return "Target host could not be resolved"
    if not infos:
        return "Target host could not be resolved"
    for family, _type, _proto, _canon, sockaddr in infos:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        raw_ip = sockaddr[0].split("%", 1)[0]
        try:
            resolved = ipaddress.ip_address(raw_ip)
        except ValueError:
            return "Target host resolved to an invalid address"
        if not _is_trusted_private_ip(resolved):
            return "Target host resolved outside trusted private addresses"
    return None


def _resolve_admin_api_key(item: dict[str, Any]) -> tuple[str | None, str | None]:
    raw_key: str | None = None
    key_file = item.get("admin_api_key_file")
    key_env = item.get("admin_api_key_env")
    key_inline = item.get("admin_api_key")

    if isinstance(key_file, str) and key_file.strip():
        path = Path(key_file.strip())
        try:
            if path.is_symlink() or not path.is_file():
                return None, "Admin credential file is unavailable"
            raw_bytes = path.read_bytes()
            if len(raw_bytes) > MAX_KEY_FILE_BYTES:
                return None, "Admin credential file exceeds size limit"
            raw_key = raw_bytes.decode("ascii", errors="replace").strip()
        except OSError:
            return None, "Admin credential file could not be read"
    elif isinstance(key_env, str) and key_env.strip():
        env_name = key_env.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", env_name):
            return None, "Invalid admin credential environment variable name"
        raw_key = os.getenv(env_name, "").strip()
    elif isinstance(key_inline, str) and key_inline.strip():
        raw_key = key_inline.strip()

    if not raw_key:
        return None, "Missing server-side admin credential"
    raw_ascii = raw_key.encode("ascii", errors="replace")
    if not API_KEY_PATTERN.fullmatch(raw_ascii):
        return None, "Invalid server-side admin credential"
    return raw_key, None


def _parse_terrain(raw: Any, fallback_map: str = "") -> TerrainConfig:
    if isinstance(raw, str):
        slug = raw.strip().lower()
        if slug in TERRAIN_PRESETS:
            preset = TERRAIN_PRESETS[slug]
            return TerrainConfig(**preset)
        if slug and TERRAIN_ID_PATTERN.fullmatch(slug):
            return TerrainConfig(
                id=slug,
                name=slug.replace("_", " ").replace("-", " ").title(),
                size_m=12800,
                basemap="grid",
                grid_step_m=1000,
            )
    elif isinstance(raw, dict):
        slug = str(raw.get("id") or "").strip().lower()
        if slug and not TERRAIN_ID_PATTERN.fullmatch(slug):
            slug = ""
        preset = TERRAIN_PRESETS.get(slug, {})
        name = _clean_text(raw.get("name"), 64) or preset.get("name") or (
            slug.replace("_", " ").replace("-", " ").title() if slug else ""
        )
        size_m = _parse_int_opt(raw.get("size_m"), 500, 50000) or preset.get("size_m") or 12800
        requested_basemap = str(raw.get("basemap") or "").strip().lower()
        if requested_basemap == "everon" or (not requested_basemap and slug == "everon"):
            basemap = "everon"
            size_m = 12800
        elif slug == "arland" and requested_basemap in ("", "arland"):
            basemap = "arland"
            size_m = 4096
        elif requested_basemap in ("grid", "none"):
            basemap = requested_basemap
        else:
            basemap = preset.get("basemap") or ("grid" if (slug or name) else "none")
        default_step = preset.get("grid_step_m") or (500 if size_m <= 6000 else 1000)
        grid_step_m = _parse_int_opt(raw.get("grid_step_m"), 100, 5000) or default_step
        return TerrainConfig(
            id=slug or ("everon" if basemap == "everon" else ""),
            name=name or ("Everon" if basemap == "everon" else ""),
            size_m=size_m,
            basemap=basemap,
            grid_step_m=grid_step_m,
        )

    fb = fallback_map.strip().lower()
    if fb in TERRAIN_PRESETS:
        return TerrainConfig(**TERRAIN_PRESETS[fb])
    if fb and TERRAIN_ID_PATTERN.fullmatch(fb):
        return TerrainConfig(
            id=fb,
            name=fb.replace("_", " ").replace("-", " ").title(),
            size_m=12800,
            basemap="grid",
            grid_step_m=1000,
        )
    return TerrainConfig(id="", name="", size_m=12800, basemap="none", grid_step_m=1000)


def _local_entry_from_env() -> GameEntry:
    raw_id = os.getenv("GODMODE_GAME_ID", "").strip().lower()
    game_id = raw_id if GAME_ID_PATTERN.fullmatch(raw_id) else "primary"
    map_env = os.getenv("GODMODE_DASHBOARD_MAP", "").strip().lower()
    terrain_name = _clean_text(os.getenv("GODMODE_TERRAIN_NAME", ""), 64)
    terrain_size = _parse_int_opt(os.getenv("GODMODE_TERRAIN_SIZE", ""), 500, 50000)
    grid_step = _parse_int_opt(os.getenv("GODMODE_TERRAIN_GRID_STEP", ""), 100, 5000)

    if terrain_name or terrain_size or grid_step:
        terrain = _parse_terrain({
            "id": map_env,
            "name": terrain_name,
            "size_m": terrain_size,
            "grid_step_m": grid_step,
            "basemap": map_env if map_env in ("everon", "arland") else "grid",
        })
    else:
        terrain = _parse_terrain(None, fallback_map=map_env)

    default_name = terrain.name if terrain.name else "Primary Server"
    name = _clean_text(os.getenv("GODMODE_GAME_NAME", ""), 80) or default_name
    scenario = _clean_text(os.getenv("GODMODE_SCENARIO_NAME", ""), 100)
    max_players = _parse_int_opt(os.getenv("GODMODE_MAX_PLAYERS", ""), 1, 200)

    return GameEntry(
        id=game_id,
        name=name,
        kind="local",
        is_default=True,
        scenario=scenario,
        terrain=terrain,
        max_players=max_players,
    )


def load_game_registry() -> GameRegistry:
    """Build the server-side game registry from environment / JSON file."""
    local_default = _local_entry_from_env()
    games_file = os.getenv("GODMODE_GAMES_FILE", "").strip()
    games_json = os.getenv("GODMODE_GAMES_JSON", "").strip()

    if not games_file and not games_json:
        return GameRegistry(games=(local_default,), default_game_id=local_default.id)

    raw_payload: Any = None
    registry_error: str | None = None

    if games_file:
        path = Path(games_file)
        try:
            if not path.is_file():
                registry_error = "Configured games registry file was not found"
            else:
                raw_bytes = path.read_bytes()
                if len(raw_bytes) > MAX_REGISTRY_FILE_BYTES:
                    registry_error = "Configured games registry file exceeds size limit"
                else:
                    raw_payload = json.loads(raw_bytes.decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            log.warning("Failed to load GODMODE_GAMES_FILE")
            registry_error = "Configured games registry file could not be parsed"
    else:
        if len(games_json.encode("utf-8")) > MAX_REGISTRY_FILE_BYTES:
            registry_error = "Configured games registry exceeds size limit"
        else:
            try:
                raw_payload = json.loads(games_json)
            except ValueError:
                log.warning("Failed to parse GODMODE_GAMES_JSON")
                registry_error = "Configured games registry JSON is invalid"

    if registry_error is not None:
        return GameRegistry(
            games=(local_default,),
            default_game_id=local_default.id,
            registry_error=registry_error,
        )

    include_local = True
    if isinstance(raw_payload, list):
        raw_items = raw_payload
    elif isinstance(raw_payload, dict) and isinstance(raw_payload.get("games"), list):
        raw_items = raw_payload["games"]
        if isinstance(raw_payload.get("include_local"), bool):
            include_local = raw_payload["include_local"]
    else:
        return GameRegistry(
            games=(local_default,),
            default_game_id=local_default.id,
            registry_error="Games registry must be a JSON array or an object with a games array",
        )

    entries: list[GameEntry] = []
    seen_ids: set[str] = set()
    has_local = False

    for index, item in enumerate(raw_items[:MAX_REGISTRY_GAMES]):
        if not isinstance(item, dict):
            synthetic_id = f"invalid-{index + 1}"
            while synthetic_id in seen_ids:
                synthetic_id += "x"
            seen_ids.add(synthetic_id)
            entries.append(GameEntry(
                id=synthetic_id,
                name=f"Invalid game #{index + 1}",
                kind="remote",
                is_default=False,
                scenario="",
                terrain=TerrainConfig("", "", 12800, "none", 1000),
                max_players=None,
                config_error="Malformed game entry",
            ))
            continue

        raw_id = str(item.get("id") or "").strip().lower()
        id_error: str | None = None
        if not GAME_ID_PATTERN.fullmatch(raw_id):
            raw_id = f"invalid-{index + 1}"
            while raw_id in seen_ids:
                raw_id += "x"
            id_error = "Invalid game identifier"
        elif raw_id in seen_ids:
            log.warning("Duplicate game id %r in registry; ignoring duplicate", raw_id)
            continue
        seen_ids.add(raw_id)

        raw_kind = str(item.get("kind") or "").strip().lower()
        if not raw_kind:
            raw_kind = "remote" if "base_url" in item else "local"

        name = _clean_text(item.get("name"), 80) or raw_id
        scenario = _clean_text(item.get("scenario"), 100)
        terrain = _parse_terrain(item.get("terrain"), fallback_map=str(item.get("map") or ""))
        max_players = _parse_int_opt(item.get("max_players"), 1, 200)
        wants_default = item.get("default") is True

        if id_error is not None:
            entries.append(GameEntry(
                id=raw_id,
                name=name,
                kind="remote",
                is_default=False,
                scenario=scenario,
                terrain=terrain,
                max_players=max_players,
                config_error=id_error,
            ))
            continue

        if raw_kind == "local":
            if has_local:
                entries.append(GameEntry(
                    id=raw_id,
                    name=name,
                    kind="local",
                    is_default=False,
                    scenario=scenario,
                    terrain=terrain,
                    max_players=max_players,
                    config_error="Only one local game instance may be configured",
                ))
                continue
            has_local = True
            entries.append(GameEntry(
                id=raw_id,
                name=name,
                kind="local",
                is_default=wants_default,
                scenario=scenario,
                terrain=terrain,
                max_players=max_players,
            ))
            continue

        if raw_kind != "remote":
            entries.append(GameEntry(
                id=raw_id,
                name=name,
                kind="remote",
                is_default=False,
                scenario=scenario,
                terrain=terrain,
                max_players=max_players,
                config_error="Unsupported game kind",
            ))
            continue

        base_url, url_err = validate_remote_base_url(item.get("base_url"))
        admin_key, key_err = _resolve_admin_api_key(item)
        config_error = url_err or key_err
        entries.append(GameEntry(
            id=raw_id,
            name=name,
            kind="remote",
            is_default=wants_default and config_error is None,
            scenario=scenario,
            terrain=terrain,
            max_players=max_players,
            base_url=base_url if config_error is None else None,
            admin_api_key=admin_key if config_error is None else None,
            config_error=config_error,
        ))

    if include_local and not has_local and local_default.id not in seen_ids:
        entries.insert(0, GameEntry(
            id=local_default.id,
            name=local_default.name,
            kind="local",
            is_default=not any(e.is_default for e in entries),
            scenario=local_default.scenario,
            terrain=local_default.terrain,
            max_players=local_default.max_players,
        ))
        has_local = True

    if not entries:
        return GameRegistry(
            games=(local_default,),
            default_game_id=local_default.id,
            registry_error="No valid games configured; using local primary game",
        )

    # Ensure exactly one default game (prefer explicit default, else first configured, else first).
    chosen_default: GameEntry | None = next((e for e in entries if e.is_default and e.configured), None)
    if chosen_default is None:
        chosen_default = next((e for e in entries if e.configured), entries[0])

    normalized = tuple(
        GameEntry(
            id=e.id,
            name=e.name,
            kind=e.kind,
            is_default=(e.id == chosen_default.id),
            scenario=e.scenario,
            terrain=e.terrain,
            max_players=e.max_players,
            base_url=e.base_url,
            admin_api_key=e.admin_api_key,
            config_error=e.config_error,
        )
        for e in entries
    )
    return GameRegistry(games=normalized, default_game_id=chosen_default.id)


class RegistryManager:
    """Caches parsed registry and executes strict allowlisted local/remote requests."""

    def __init__(self, transport_factory: Callable[[GameEntry], httpx.AsyncBaseTransport | None] | None = None):
        self._cache_key: tuple[Any, ...] | None = None
        self._cached: GameRegistry | None = None
        self._transport_factory = transport_factory
        self._remote_loop = None
        self._remote_slots: dict[str, asyncio.Semaphore] = {}

    def _env_signature(self) -> tuple[Any, ...]:
        games_file = os.getenv("GODMODE_GAMES_FILE", "").strip()
        file_sig: tuple[int, int] | None = None
        if games_file:
            try:
                st = Path(games_file).stat()
                file_sig = (st.st_mtime_ns, st.st_size)
            except OSError:
                file_sig = (-1, -1)
        return (
            os.getenv("GODMODE_GAME_ID", ""),
            os.getenv("GODMODE_GAME_NAME", ""),
            os.getenv("GODMODE_SCENARIO_NAME", ""),
            os.getenv("GODMODE_DASHBOARD_MAP", ""),
            os.getenv("GODMODE_TERRAIN_NAME", ""),
            os.getenv("GODMODE_TERRAIN_SIZE", ""),
            os.getenv("GODMODE_TERRAIN_GRID_STEP", ""),
            os.getenv("GODMODE_MAX_PLAYERS", ""),
            os.getenv("GODMODE_GAMES_JSON", ""),
            games_file,
            file_sig,
        )

    def get_registry(self) -> GameRegistry:
        sig = self._env_signature()
        if self._cached is None or self._cache_key != sig:
            self._cached = load_game_registry()
            self._cache_key = sig
        return self._cached

    async def remote_request(
        self,
        entry: GameEntry,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        timeout: float = 5.0,
    ) -> tuple[int, Any, str | None]:
        """Perform an allowlisted HTTP call to a configured private remote middleware.

        Returns ``(status_code, parsed_json_or_none, safe_error_reason)``.
        Never follows redirects, never trusts ambient proxy env vars, and never leaks credentials.
        """
        if not entry.configured or not entry.base_url or not entry.admin_api_key:
            return 503, None, entry.config_error or "Game is misconfigured"

        custom_transport = self._transport_factory(entry) if self._transport_factory else None
        if custom_transport is None:
            dns_err = await _verify_host_resolution(entry.base_url)
            if dns_err is not None:
                return 502, None, dns_err

        headers = {
            "X-API-Key": entry.admin_api_key,
            "Accept": "application/json",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"

        client_kwargs: dict[str, Any] = {
            "base_url": entry.base_url,
            "timeout": httpx.Timeout(timeout, connect=min(3.0, timeout)),
            "follow_redirects": False,
            "trust_env": False,
        }
        if custom_transport is not None:
            client_kwargs["transport"] = custom_transport

        loop = asyncio.get_running_loop()
        if self._remote_loop is not loop:
            self._remote_loop = loop
            self._remote_slots = {}
        # Fleet, selected snapshot and tactical panels can refresh together.
        # Bound that fan-out per peer so a slow instance does not starve others.
        slots = self._remote_slots.get(entry.base_url)
        if slots is None:
            slots = self._remote_slots[entry.base_url] = asyncio.Semaphore(3)
        try:
            async with asyncio.timeout(timeout), slots, httpx.AsyncClient(**client_kwargs) as client:
                async with client.stream(method, path, headers=headers, content=body) as resp:
                    if 300 <= resp.status_code < 400:
                        return 502, None, "Upstream redirect rejected"
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes():
                        if len(buf) + len(chunk) > MAX_UPSTREAM_RESPONSE_BYTES:
                            return 502, None, "Upstream response exceeded size limit"
                        buf.extend(chunk)
                    status = resp.status_code
        except (TimeoutError, httpx.TimeoutException):
            return 504, None, "Target middleware timed out"
        except httpx.HTTPError:
            return 502, None, "Target middleware is unreachable"

        parsed: Any = None
        if buf:
            try:
                parsed = json.loads(buf.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                parsed = None

        if status == 401:
            return 401, None, "Upstream admin credential rejected"
        return status, parsed, None


def _safe_upstream_detail(payload: Any, fallback: str) -> str:
    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, str):
            cleaned = _clean_text(detail, 200)
            if cleaned:
                return cleaned
    return fallback


async def probe_game_summary(
    entry: GameEntry,
    manager: RegistryManager,
    local_get: Callable[[str], Awaitable[tuple[int, Any]]],
    *,
    timeout: float = 3.5,
) -> dict[str, Any]:
    """Build a truthful fleet-overview summary for a single game entry."""
    base: dict[str, Any] = {
        **entry.to_public_dict(),
        "reachability": "misconfigured" if not entry.configured else "unreachable",
        "telemetry_state": "unavailable",
        "overall_state": "misconfigured" if not entry.configured else "offline",
        "status_reason": entry.config_error or "",
        "probe_latency_ms": None,
        "report_age_seconds": None,
        "players": None,
        "slots_source": "config" if entry.max_players is not None else None,
        "friendly_ai": None,
        "enemy_ai": None,
        "vehicles": None,
        "server_fps": None,
        "weather": None,
        "time_of_day": None,
        "mission_id": None,
        "mission_name": None,
        "objective_summary": None,
        "side_operation": None,
        "side_operation_status": None,
        "director_status": None,
        "opening_status": None,
        "starter_status": None,
        "llm_provider": None,
        "model": None,
        "planner_busy": None,
        "circuit_breaker_open": None,
        "total_errors": None,
        "total_commands_issued": None,
        "commands_executed": None,
        "uptime_seconds": None,
    }
    if not entry.configured:
        return base

    async def fetch(path: str) -> tuple[int, Any, str | None]:
        if entry.kind == "local":
            status, data = await local_get(path)
            return status, data, None
        return await manager.remote_request(entry, "GET", path, timeout=timeout)

    t0 = time.perf_counter()
    results = await asyncio.gather(
        fetch("/api/health"),
        fetch("/api/game-state"),
        fetch("/api/server/status"),
        return_exceptions=True,
    )
    latency_ms = round((time.perf_counter() - t0) * 1000, 1)
    base["probe_latency_ms"] = latency_ms

    def unpack(res: Any) -> tuple[int, Any, str | None]:
        if isinstance(res, Exception):
            return 502, None, "Probe failed"
        return res

    h_status, h_data, h_err = unpack(results[0])
    g_status, g_data, g_err = unpack(results[1])
    s_status, s_data, _ = unpack(results[2])

    if h_status == 401 or g_status == 401:
        base["reachability"] = "auth_error"
        base["overall_state"] = "offline"
        base["status_reason"] = "Upstream admin credential rejected"
        return base

    if h_status != 200 or not isinstance(h_data, dict):
        base["reachability"] = "unreachable"
        base["overall_state"] = "offline"
        base["status_reason"] = h_err or f"Health probe failed (HTTP {h_status})"
        return base

    base["reachability"] = "online"
    base["llm_provider"] = h_data.get("llm_provider")
    base["model"] = h_data.get("model")
    base["planner_busy"] = bool(
        h_data.get("game_master_processing") or (h_data.get("inflight_calls") or 0) > 0
    )
    base["circuit_breaker_open"] = bool(h_data.get("circuit_breaker_open"))
    base["side_operation_status"] = _side_operation_status(h_data.get("side_operations"))
    base["director_status"] = _director_status(h_data.get("director"))
    base["opening_status"] = _opening_status(h_data.get("opening"))
    base["starter_status"] = _starter_status(h_data.get("starter"))
    base["total_errors"] = h_data.get("total_errors")
    base["total_commands_issued"] = h_data.get("total_commands_issued")
    base["uptime_seconds"] = h_data.get("uptime_seconds")

    # Optional A2S slot/player enrichment when server integration reports it
    a2s = s_data.get("a2s") if (s_status == 200 and isinstance(s_data, dict)) else None
    a2s_online = isinstance(a2s, dict) and a2s.get("online") is True
    if a2s_online:
        a2s_max = a2s.get("max_players")
        if isinstance(a2s_max, int) and a2s_max > 0:
            base["max_players"] = a2s_max
            base["slots_source"] = "a2s"

    if g_status != 200 or not isinstance(g_data, dict):
        base["telemetry_state"] = "unavailable"
        base["overall_state"] = "offline"
        base["status_reason"] = g_err or "Game state unavailable"
        if a2s_online and isinstance(a2s.get("player_count"), int):
            base["players"] = a2s["player_count"]
        return base

    state = g_data.get("state")
    if not isinstance(state, dict):
        base["telemetry_state"] = "waiting"
        base["overall_state"] = "waiting"
        base["status_reason"] = "Waiting for first game report"
        if a2s_online and isinstance(a2s.get("player_count"), int):
            base["players"] = a2s["player_count"]
        return base

    age = g_data.get("age_seconds")
    age_val = float(age) if isinstance(age, (int, float)) else None
    base["report_age_seconds"] = age_val
    if age_val is not None and age_val >= STALE_AFTER_SECONDS:
        base["telemetry_state"] = "stale"
        base["overall_state"] = "stale"
        base["status_reason"] = f"Last SITREP {int(age_val)}s ago"
    else:
        base["telemetry_state"] = "live"
        base["overall_state"] = "live"
        base["status_reason"] = f"SITREP {int(age_val)}s ago" if age_val is not None else "Receiving game reports"

    base["players"] = state.get("player_count")
    base["friendly_ai"] = len(state.get("friendly_units") or [])
    base["enemy_ai"] = len(state.get("enemy_units") or [])
    base["vehicles"] = len(state.get("vehicle_states") or [])
    base["server_fps"] = state.get("server_fps")
    base["weather"] = state.get("current_weather")
    base["time_of_day"] = state.get("time_of_day")
    base["mission_id"] = _clean_text(state.get("mission_id"), 80) or None
    base["mission_name"] = _clean_text(state.get("mission_name"), 100) or None
    base["objective_summary"] = _clean_text(state.get("objective"), 220) or None
    base["commands_executed"] = state.get("commands_executed")
    active_side = (state.get("side_operations") or {}).get("active") if isinstance(state.get("side_operations"), dict) else None
    if isinstance(active_side, dict):
        base["side_operation"] = {
            "kind": _clean_text(active_side.get("kind"), 32),
            "status": _clean_text(active_side.get("status"), 32),
            "route_id": _clean_text(active_side.get("route_id"), 64),
        }
    return base


async def fetch_game_snapshot(
    entry: GameEntry,
    manager: RegistryManager,
    local_get: Callable[[str], Awaitable[tuple[int, Any]]],
    *,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Fetch a single aggregated tactical snapshot for one selected game."""
    if not entry.configured:
        return {
            "game": entry.to_public_dict(),
            "reachability": "misconfigured",
            "status_reason": entry.config_error or "Game is misconfigured",
            "probe_latency_ms": None,
            "fetched_at": time.time(),
            "sections": {
                name: {"ok": False, "data": None}
                for name in ("health", "game", "activity", "plan", "stats", "metrics", "server")
            },
        }

    section_paths = (
        ("health", "/api/health"),
        ("game", "/api/game-state"),
        ("activity", "/api/command-log?limit=20"),
        ("plan", "/api/battle-plan"),
        ("stats", "/stats"),
        ("metrics", "/api/metrics"),
        ("server", "/api/server/status"),
    )

    async def fetch(path: str) -> tuple[int, Any, str | None]:
        if entry.kind == "local":
            status, data = await local_get(path)
            return status, data, None
        return await manager.remote_request(entry, "GET", path, timeout=timeout)

    t0 = time.perf_counter()
    raw_results = await asyncio.gather(
        *(fetch(path) for _, path in section_paths),
        return_exceptions=True,
    )
    latency_ms = round((time.perf_counter() - t0) * 1000, 1)

    sections: dict[str, dict[str, Any]] = {}
    auth_failed = False
    first_error: str | None = None

    for (name, _path), res in zip(section_paths, raw_results):
        if isinstance(res, Exception):
            sections[name] = {"ok": False, "data": None}
            first_error = first_error or "Target middleware probe failed"
            continue
        status, data, err = res
        if status == 401:
            auth_failed = True
            sections[name] = {"ok": False, "data": None}
            first_error = "Upstream admin credential rejected"
        elif status == 200 and isinstance(data, dict):
            sections[name] = {"ok": True, "data": data}
        else:
            sections[name] = {"ok": False, "data": None}
            if name in ("health", "game") and not first_error:
                first_error = err or f"Upstream returned HTTP {status}"

    if auth_failed:
        reachability = "auth_error"
        status_reason = "Upstream admin credential rejected"
    elif not sections["health"]["ok"] and not sections["game"]["ok"]:
        reachability = "unreachable"
        status_reason = first_error or "Target middleware is unreachable"
    else:
        reachability = "online"
        status_reason = ""

    return {
        "game": entry.to_public_dict(),
        "reachability": reachability,
        "status_reason": status_reason,
        "probe_latency_ms": latency_ms,
        "fetched_at": time.time(),
        "sections": sections,
    }


def raise_for_upstream_error(status: int, payload: Any, err: str | None, *, action: str) -> None:
    """Translate upstream error codes into safe hub HTTPExceptions (never leaking 401 or secrets)."""
    if status == 401:
        raise HTTPException(status_code=502, detail="Target game rejected the configured server-side admin credential")
    if err:
        code = status if status in (502, 503, 504) else 502
        raise HTTPException(status_code=code, detail=err)
    if status in (400, 409, 413, 422, 429, 503, 504):
        raise HTTPException(status_code=status, detail=_safe_upstream_detail(payload, f"{action} returned HTTP {status}"))
    raise HTTPException(status_code=502, detail=f"{action} failed upstream (HTTP {status})")
