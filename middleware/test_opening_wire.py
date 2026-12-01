"""Wire models, builders and the fold of the Core opening runtime (contract sections 0 to 5, 8 and 11).

Every JSON example below is copied verbatim from the frozen opening wire contract (documented in
docs/OPENING_PROTOCOL.md); section numbers are the contract's. Model disabled, no network.
"""

import ast
import copy
import inspect
import json
import random
import subprocess
import sys
import typing
from pathlib import Path

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

import opening_wire as wire

SESSION = "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4"

# ── Contract examples (verbatim) ──

# contract 2.1
HELLO_ADVERT = """
{
  "version": 1,
  "session_id": "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4",
  "build": "1.0.15",
  "terrain_id": "everon",
  "scenario_id": "ai_war_everon",
  "host": "component",
  "stage": "hello",
  "armed": false,
  "capabilities": ["facts", "ledger", "census", "plan", "restore", "topup", "scale", "outcomes", "store", "hazard_query", "heal"]
}
"""

# contract 2.2
FULL_RUNTIME = """
{
  "version": 1,
  "session_id": "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4",
  "build": "1.0.15",
  "terrain_id": "everon",
  "scenario_id": "ai_war_everon",
  "host": "component",
  "stage": "full",
  "armed": true,
  "capabilities": ["facts", "ledger", "census", "plan", "restore", "topup", "scale", "outcomes", "store", "hazard_query", "heal"],
  "shed": 0,
  "presence": {"phase": "empty", "connected": 0, "deployed": 0, "us": 0, "ussr": 0, "fia": 0,
               "phase_s": 5400, "empty_s": 5400, "idle_s": 0, "near_hostile": 0},
  "facts": {"ready": true, "draw_unknown": false, "restored": false, "history_incomplete": false,
            "player_faction": "us", "post_faction": "ussr",
            "hq_us": "base_hqnorth", "hq_ussr": "base_hqsouth",
            "native": "off", "native_points": 37, "tod_h": 9.5, "night": false, "weather": "clear"},
  "bases": [
    {"site_id": "base_hqnorth", "owner": "us", "spawn": true},
    {"site_id": "base_hqsouth", "owner": "ussr", "spawn": false},
    {"site_id": "base_longhill", "owner": "fia", "spawn": false}
  ],
  "ledger": {"mode": "guard", "limit": 64, "limit_source": "engine", "active": 8, "evictions": 0, "dormancy": true,
             "fps": 30, "census_age_s": 4,
             "total": 8, "native": 0, "scenario": 0, "post": 8, "command": 0, "crew": 0, "placement": 0, "side_op": 0,
             "dormant": 0, "reserved": 0, "vehicles": 0,
             "line_post": 44, "line_other": 57, "reserve_native": 0, "reserve_scenario": 0,
             "denied_post": 0, "would_deny_command": 0, "would_deny_crew": 0, "would_deny_placement": 0},
  "limits": {"max_rows": 24, "max_soldiers": 60, "max_waypoints": 6, "max_alternates": 2, "max_probes": 512, "max_zones": 64},
  "forces": [
    {"force": "sentry_team", "heads": 2}, {"force": "mg_team", "heads": 2}, {"force": "light_fire_team", "heads": 4},
    {"force": "fire_team", "heads": 4}, {"force": "at_team", "heads": 4}, {"force": "rifle_squad", "heads": 6},
    {"force": "utility_light", "heads": 0}
  ]
}
"""

# contract 3
OPENING = """
{
  "version": 1,
  "session_id": "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4",
  "revision": 2,
  "ack": {"operation_id": "9d2179b148a8442da72688defad1f0c9", "revision": 2, "status": "applied", "reason": ""},
  "policy": {"policy_id": "41c0de7a9b3f4a6c8d2e0f1a2b3c4d5e", "keeper": "maintain", "ledger": "guard", "max_tier": 2,
             "empty_s": 150, "redress_s": 900, "tombstone_s": 3600, "tombstone_m": 300, "muster_s": 0, "scale_s": 0,
             "treat": 1, "hazard_query": 1, "clear_wire": 0, "zones": 4},
  "census": {"digest": 1830291776, "enumerated": 96, "verdicts": 61, "usable": 52, "pending": 0, "complete": true},
  "plan": {"plan_id": "7a6b5c4d3e2f4a1b9c8d7e6f5a4b3c2d", "source": "wire", "us_hq": "base_hqnorth",
           "objective_site": "base_longhill", "rows": 5, "tier_live": 0, "posts_live": 3, "posts_ready": 3},
  "episode": {"seq": 1, "state": "idle", "first_deploy_s": -1, "left_start_s": -1, "band_muster": -1, "band_peak": 0,
              "peak_deployed": 0, "window_s": 0, "deployed_s": 0, "populated_s": 0, "fps_min": -1,
              "player_downs": 0, "downs_near": 0, "foreign_near": 0, "closed": ""},
  "store": "ok",
  "posts_total": 5,
  "posts_offset": 0,
  "posts": [
    {"row": "r01", "site_id": "cand_1650_5723", "alt": 0, "tier": 0, "role": "roadblock", "force": "sentry_team",
     "state": "ready", "reason": "", "alive": 2, "staffed": 2, "planned": 2, "hp_min": 100, "hp_avg": 100, "hp_30s": 100,
     "blood_min": 100, "bleeding": 0, "incap": 0, "bleed_s": 0,
     "seed_s": 96, "unseen_losses": 0, "attrition": "none", "restores": 0, "budget_left": 3, "next_restore_s": -1,
     "topups": 0, "latch": "", "contact_s": -1, "clear_s": -1, "kills_player": 0, "losses_other": 0, "downs_near": 0,
     "spawn_off_m": 0, "heals": 0, "treated": 0, "prop_m": -1, "wp": "full"}
  ],
  "outcome_seq": 0,
  "outcomes_dropped": 0,
  "outcomes": [],
  "losses": [],
  "timeline": [],
  "tombstones": []
}
"""

# contract 3.3
OUTCOME = """
{"seq": 7, "episode": 1, "row": "r02", "site_id": "cand_1650_5723", "alt": 0, "tier": 0, "force": "sentry_team",
 "result": "lost_unseen", "cause": "self", "alive_s": 1140, "contact_s": -1, "clear_s": -1,
 "latch": "", "kills_player": 0, "losses_other": 2, "downs_near": 0, "restores": 1, "hp_30s": 84, "blood_min": 0,
 "heals": 1, "treated": 0, "attrition": "bleed_out"}
"""

# contract 3.4
EVIDENCE = """
{
"losses": [
  {"seq": 12, "row": "r02", "site_id": "cand_1650_5723", "t_s": 1650, "cause": "self", "faction": "",
   "player": "none", "observer": false, "phase": "empty", "dormant": false, "evictions": 0,
   "active": 8, "limit": 128, "foreign_m": -1, "drift_m": 3, "hp_before": 94, "blood_before": 14,
   "bleed_s": 1090, "incap_before": true, "player_hurt": false}
],
"timeline": [
  {"row": "r02", "t_s": 5, "alive": 2, "staffed": 2, "hp_min": 100, "blood_min": 100},
  {"row": "r02", "t_s": 600, "alive": 2, "staffed": 1, "hp_min": 94, "blood_min": 94},
  {"row": "r02", "t_s": 1290, "alive": 2, "staffed": 1, "hp_min": 94, "blood_min": 33},
  {"row": "r02", "t_s": 1650, "alive": 1, "staffed": 1, "hp_min": 100, "blood_min": 100}
]
}
"""

# contract 3.5
TOMBSTONE = """
{"site_id": "cand_1970_5527", "x": 1969.9, "z": 5527.0, "r": 300, "episode": 1, "closes_since": 0, "empty_since_close_s": 0}
"""

# contract 5.3
SITES_FRAME = """
{"version": 1,
 "instance": "2af4ea90-f0a5-4862-b761-19417c4a0bc4",
 "session_id": "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4",
 "terrain_id": "everon", "scenario_id": "ai_war_everon",
 "digest": 1830291776, "enumerated": 96, "offset": 48, "probe_seq": 0,
 "sites": [
   {"site_id": "base_hqnorth", "kind": "base", "src": "game", "x": 1293.5, "y": 37.8, "z": 6025.0, "r": 150,
    "flags": 4096, "reason": "", "use": "", "off": 0},
   {"site_id": "nsp_2094_5435", "kind": "native_spawn", "src": "game", "x": 2094.0, "y": 108.2, "z": 5435.0, "r": 0,
    "flags": 0, "reason": "", "use": "", "off": 0}
 ]}
"""

# contract 11, sites: an enumerated page and the verdict frame
SITES_PAGE_11 = """
{"version": 1, "instance": "2af4ea90-f0a5-4862-b761-19417c4a0bc4", "session_id": "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4",
 "terrain_id": "everon", "scenario_id": "ai_war_everon", "digest": 1830291776, "enumerated": 96, "offset": 0, "probe_seq": 0,
 "sites": [{"site_id": "anchor_1035_6024", "kind": "anchor", "src": "game", "x": 1034.7, "y": 2.7, "z": 6023.6, "r": 0,
            "flags": 0, "reason": "", "use": "", "off": 0}]}
"""

SITES_VERDICTS_11 = """
{"version": 1, "instance": "2af4ea90-f0a5-4862-b761-19417c4a0bc4", "session_id": "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4",
 "terrain_id": "everon", "scenario_id": "ai_war_everon", "digest": 1830291776, "enumerated": 96, "offset": 96, "probe_seq": 1,
 "sites": [
   {"site_id": "cand_1650_5723", "kind": "probe", "src": "probe", "x": 1650.1, "y": 72.1, "z": 5722.7, "r": 0,
    "flags": 47, "reason": "", "use": "post", "off": 0},
   {"site_id": "cand_2094_5435", "kind": "probe", "src": "probe", "x": 2093.8, "y": 108.4, "z": 5435.1, "r": 0,
    "flags": 303, "reason": "native_spawn", "use": "post", "off": 0}
 ]}
"""

# contract 4.2
SYNC_HEADER = """
{
  "version": 1,
  "session_id": "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4",
  "outcome_ack": 6,
  "want_facts": 0,
  "sites": 0,
  "revision": 0,
  "operation_id": "",
  "action": "none"
}
"""

# contract 4.3
POLICY_REPLY = """
{
"core_opening_sync": {
  "version": 1, "session_id": "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4", "outcome_ack": 0, "want_facts": 1, "sites": 1,
  "revision": 1, "operation_id": "41c0de7a9b3f4a6c8d2e0f1a2b3c4d5e", "action": "policy",
  "policy_id": "41c0de7a9b3f4a6c8d2e0f1a2b3c4d5e", "keeper": "maintain", "ledger": "guard", "max_tier": 2,
  "grace_s": 90, "empty_s": 150, "unattended_s": 300, "redress_s": 900,
  "tombstone_s": 3600, "tombstone_m": 300, "tombstone_episodes": 2,
  "witness_m": 800, "witness_s": 1200, "contact_m": 150, "start_m": 400, "popin_m": 600, "step_start_m": 900,
  "defend_m": 20, "hazard_m": 25, "relocate_m": 40, "native_m": 40, "hazard_query": 1, "clear_wire": 0, "clear_wire_m": 12,
  "settle_s": 60, "settle_heal": 1, "treat": 1, "treat_cap": 6, "blood_ok": 70, "bleed_s": 30,
  "restore_budget": 3, "restore_window_s": 21600, "topup_cap": 6, "muster_s": 0, "scale_s": 0,
  "native_reserve": 0, "scenario_reserve": 0, "assumed_limit": 64, "fps_floor": 22,
  "post_rows": 12, "max_body": 30000, "zones": 2
},
"core_opening_zones": [
  {"kind": "keep_clear", "pos": "1293.5,6025.0", "r": "150"},
  {"kind": "no_vehicle", "pos": "1765.0,1094.0", "r": "60"}
]
}
"""

# contract 4.4
PLAN_ROWS_4_4 = """
[
  {"row": "r01", "tier": "0", "beat": "tripwire", "role": "roadblock", "site_id": "cand_1650_5723",
   "force": "sentry_team", "order": "defend", "alt1": "cand_1721_5672", "alt2": "",
   "wp1": "", "wp2": "", "wp3": "", "wp4": "", "wp5": "", "wp6": ""},
  {"row": "r07", "tier": "2", "beat": "depth", "role": "patrol", "site_id": "cand_2309_5352",
   "force": "light_fire_team", "order": "patrol", "alt1": "", "alt2": "",
   "wp1": "cand_2309_5352", "wp2": "cand_2462_5338", "wp3": "cand_2542_5349", "wp4": "", "wp5": "", "wp6": ""}
]
"""

# contract 11
HELLO_ONLY_REPLY = """
{"commands": [], "narrative_broadcast": "", "weather_command": "", "time_override": -1, "core_runtime_v1": true}
"""

STEADY_REPLY = """
{"commands": [], "narrative_broadcast": "", "weather_command": "", "time_override": -1, "core_runtime_v1": true,
 "core_opening_sync": {"version": 1, "session_id": "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4", "outcome_ack": 7,
                       "want_facts": 0, "sites": 0, "revision": 0, "operation_id": "", "action": "none"}}
"""

PLAN_REPLY = """
{"commands": [], "narrative_broadcast": "", "weather_command": "", "time_override": -1, "core_runtime_v1": true, "placeables_v1": true,
 "core_opening_sync": {"version": 1, "session_id": "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4", "outcome_ack": 0,
   "want_facts": 0, "sites": 0, "revision": 2, "operation_id": "9d2179b148a8442da72688defad1f0c9", "action": "plan",
   "plan_id": "7a6b5c4d3e2f4a1b9c8d7e6f5a4b3c2d", "census_digest": 1830291776, "us_hq": "base_hqnorth",
   "objective_site": "base_longhill", "theme": "screening_line_longhill", "episode_kind": "opening", "rows": 5, "soldiers": 10},
 "core_opening_rows": [
   {"row": "r01", "tier": "0", "beat": "tripwire", "role": "roadblock", "site_id": "cand_1650_5723", "force": "sentry_team",
    "order": "defend", "alt1": "", "alt2": "", "wp1": "", "wp2": "", "wp3": "", "wp4": "", "wp5": "", "wp6": ""},
   {"row": "r02", "tier": "0", "beat": "objective", "role": "roadblock", "site_id": "cand_2362_6156", "force": "sentry_team",
    "order": "defend", "alt1": "", "alt2": "", "wp1": "", "wp2": "", "wp3": "", "wp4": "", "wp5": "", "wp6": ""},
   {"row": "r03", "tier": "0", "beat": "other_way", "role": "roadblock", "site_id": "cand_1970_5527", "force": "sentry_team",
    "order": "defend", "alt1": "", "alt2": "", "wp1": "", "wp2": "", "wp3": "", "wp4": "", "wp5": "", "wp6": ""},
   {"row": "r04", "tier": "1", "beat": "depth", "role": "roadblock", "site_id": "cand_2858_6274", "force": "sentry_team",
    "order": "defend", "alt1": "", "alt2": "", "wp1": "", "wp2": "", "wp3": "", "wp4": "", "wp5": "", "wp6": ""},
   {"row": "r05", "tier": "1", "beat": "depth", "role": "ambush", "site_id": "cand_2516_5810", "force": "sentry_team",
    "order": "defend", "alt1": "", "alt2": "", "wp1": "", "wp2": "", "wp3": "", "wp4": "", "wp5": "", "wp6": ""}
 ]}
"""

REJECTED_ACK = """
{"ack": {"operation_id": "9d2179b148a8442da72688defad1f0c9", "revision": 2, "status": "rejected", "reason": "players_connected"}}
"""

STAND_DOWN = """
{"core_opening_sync": {"version": 1, "session_id": "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4", "outcome_ack": 9,
  "want_facts": 0, "sites": 0, "revision": 5, "operation_id": "0a1b2c3d4e5f60718293a4b5c6d7e8f9", "action": "stand_down"}}
"""

SITES_REPLY_PAGE = """
{"next_offset": 96,
 "probe_seq": 0,
 "probes": []}
"""

SITES_REPLY_PROBES_5_4 = """
{"next_offset": -1,
 "probe_seq": 1,
 "probes": [
   {"site_id": "cand_1650_5723", "pos": "1650.1,5722.7", "use": "post", "r": "0"},
   {"site_id": "obj_e_1716_1271", "pos": "1715.8,1271.3", "use": "hold", "r": "30"}
 ]}
"""

SITES_REPLY_PROBES_11 = """
{"next_offset": -1, "probe_seq": 1,
 "probes": [{"site_id": "cand_1650_5723", "pos": "1650.1,5722.7", "use": "post", "r": "0"},
            {"site_id": "cand_2094_5435", "pos": "2093.8,5435.1", "use": "post", "r": "0"}]}
"""

SITES_REPLY_END = """
{"next_offset": -1, "probe_seq": 0, "probes": []}
"""

# Not a contract example: the first stage-full core_opening of a world, before any operation
# (keeper "none", no plan, census still enumerating). Every first report looks like this, so it
# must parse or no operation could ever attach.
BOOTSTRAP_OPENING = {
    "version": 1, "session_id": SESSION, "revision": 0,
    "ack": {"operation_id": "", "revision": 0, "status": "", "reason": ""},
    "policy": {"policy_id": "", "keeper": "none", "ledger": "observe", "max_tier": 0, "empty_s": 150, "redress_s": 900,
               "tombstone_s": 3600, "tombstone_m": 300, "muster_s": 0, "scale_s": 0, "treat": 1, "hazard_query": 1,
               "clear_wire": 0, "zones": 0},
    "census": {"digest": 0, "enumerated": 0, "verdicts": 0, "usable": 0, "pending": 0, "complete": False},
    "plan": {"plan_id": "", "source": "none", "us_hq": "", "objective_site": "", "rows": 0, "tier_live": 0,
             "posts_live": 0, "posts_ready": 0},
    "episode": {"seq": 0, "state": "idle", "first_deploy_s": -1, "left_start_s": -1, "band_muster": -1, "band_peak": -1,
                "peak_deployed": 0, "window_s": 0, "deployed_s": 0, "populated_s": 0, "fps_min": -1,
                "player_downs": 0, "downs_near": 0, "foreign_near": 0, "closed": ""},
    "store": "ok", "posts_total": 0, "posts_offset": 0, "posts": [],
    "outcome_seq": 0, "outcomes_dropped": 0, "outcomes": [], "losses": [], "timeline": [], "tombstones": [],
}

BOOTSTRAP_RUNTIME_FACTS = {
    "ready": False, "draw_unknown": False, "restored": False, "history_incomplete": False,
    "player_faction": "us", "post_faction": "ussr", "hq_us": "", "hq_ussr": "",
    "native": "off", "native_points": 0, "tod_h": 0, "night": True, "weather": "",
}

# A never-seeded row's outcome: every time and sample is -1 (not a contract example).
NEVER_SEEDED_OUTCOME = {
    "seq": 1, "episode": 0, "row": "r06", "site_id": "cand_2858_6274", "alt": 0, "tier": 1, "force": "sentry_team",
    "result": "never_seeded", "cause": "", "alive_s": -1, "contact_s": -1, "clear_s": -1, "latch": "",
    "kills_player": 0, "losses_other": 0, "downs_near": 0, "restores": 0, "hp_30s": -1, "blood_min": -1,
    "heals": 0, "treated": 0, "attrition": "none",
}


def load(text: str):
    return json.loads(text)


def full_opening() -> dict:
    """The section 3 example with the 3.3, 3.4 and 3.5 rows added."""
    opening = load(OPENING)
    opening["outcomes"] = [load(OUTCOME)]
    opening["outcome_seq"] = 7
    evidence = load(EVIDENCE)
    opening["losses"] = evidence["losses"]
    opening["timeline"] = evidence["timeline"]
    opening["tombstones"] = [load(TOMBSTONE)]
    return opening


def plan_rows_11() -> tuple[wire.WireRow, ...]:
    return (
        wire.WireRow("r01", 0, "tripwire", "roadblock", "cand_1650_5723", "sentry_team", "defend"),
        wire.WireRow("r02", 0, "objective", "roadblock", "cand_2362_6156", "sentry_team", "defend"),
        wire.WireRow("r03", 0, "other_way", "roadblock", "cand_1970_5527", "sentry_team", "defend"),
        wire.WireRow("r04", 1, "depth", "roadblock", "cand_2858_6274", "sentry_team", "defend"),
        wire.WireRow("r05", 1, "depth", "ambush", "cand_2516_5810", "sentry_team", "defend"),
    )


def plan_11() -> wire.WirePlan:
    return wire.WirePlan("7a6b5c4d3e2f4a1b9c8d7e6f5a4b3c2d", 1830291776, "base_hqnorth", "base_longhill",
                         "screening_line_longhill", "opening", plan_rows_11(), 10)


def ordered(value) -> str:
    """Byte-exact JSON with key order kept, for order-sensitive comparisons."""
    return json.dumps(value, separators=(",", ":"))


class _Sitrep(BaseModel):
    """The shape WP-M14 gives GameSitrep: a lax outer model with the envelopes in a wrap validator."""
    model_config = {"extra": "ignore", "str_max_length": 512, "allow_inf_nan": False}
    player_count: int = 0
    core_runtime: wire.CoreRuntime | None = None
    core_opening: wire.CoreOpening | None = None

    @field_validator("core_runtime", "core_opening", mode="wrap")
    @classmethod
    def optional_extension(cls, value, handler):
        try:
            return handler(value)
        except ValidationError:
            return None


def set_path(data, path, value):
    target = data
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return data


def delete_path(data, path):
    target = data
    for key in path[:-1]:
        target = target[key]
    del target[path[-1]]
    return data


# ── The fold (contract 8) ──

@pytest.mark.parametrize(("text", "expected", "hex_value"), [
    ("", 1, "1"),
    ("a", 6422626, "620062"),
    ("abc", 38600999, "24d0127"),
    ("base_hqnorth:base", 1038812884, "3deb06d4"),
    ("cand_1650_5723:probe", 1089209924, "40ec0644"),
    ("z" * 5000, 909201240, "36314f58"),
    ("base_hqnorth:base\nbase_hqsouth:base\nnsp_2094_5435:native_spawn\n", 1931089605, "731a16c5"),
])
def test_fold_golden_vectors(text, expected, hex_value):
    assert wire.fold(text) == expected
    assert format(wire.fold(text), "x") == hex_value


def _reference_fold(text: str) -> int:
    lane_a, lane_c = 1, 0
    for character in text:
        lane_a = (lane_a + ord(character)) % 65521
        lane_c = (lane_c + lane_a) % 65521
        assert 0 <= lane_a + 127 < 2**31 - 1 and 0 <= lane_c + lane_a < 2**31 - 1
    return (lane_c % 32768) * 65536 + lane_a


def test_fold_matches_reference_and_stays_inside_signed_32_bit():
    generator = random.Random(20261130)
    for _ in range(400):
        text = "".join(chr(generator.randrange(0, 128)) for _ in range(generator.randrange(0, 3000)))
        value = wire.fold(text)
        assert value == _reference_fold(text)
        assert 0 <= value <= 2_147_483_632


def test_fold_uses_integer_arithmetic_only():
    tree = ast.parse(inspect.getsource(wire.fold).lstrip())
    for node in ast.walk(tree):
        assert not isinstance(node, ast.Div), "true division in the fold"
        assert not (isinstance(node, ast.Constant) and isinstance(node.value, float)), "float literal in the fold"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"float", "round", "pow"}
    assert type(wire.fold("abc")) is int


def test_fold_refuses_text_outside_ascii():
    with pytest.raises(ValueError):
        wire.fold("café")


def test_census_digest_is_the_fold_of_sorted_rows():
    rows = [("nsp_2094_5435", "native_spawn"), ("base_hqsouth", "base"), ("base_hqnorth", "base")]
    assert wire.census_digest(rows) == 1931089605
    generator = random.Random(7)
    for _ in range(10):
        generator.shuffle(rows)
        assert wire.census_digest(rows) == 1931089605
    assert wire.census_digest([]) == wire.fold("")


def test_census_digest_order_is_ascii_code_point_order():
    # "_" (95) sorts after the digits (48 to 57) and before the letters.
    rows = [("site_a", "anchor"), ("site1", "anchor"), ("site_1", "anchor")]
    assert wire.census_digest(rows) == wire.fold("site1:anchor\nsite_1:anchor\nsite_a:anchor\n")


# Pinned long-id vectors: shared with WP-C3 (Core census ids), WP-M2 (atlas game_id) and WP-Q1.
# Rule: lower-case, every character outside a-z0-9_ becomes "_", then an id longer than 40
# characters keeps 34 characters plus "_" plus the fold of the whole sanitised id modulo 16^5,
# as five zero-padded lower-case hexadecimal digits.
LONG_ID_VECTORS = [
    ("base_hqnorth", "base_hqnorth"),
    ("cand.1650_5723", "cand_1650_5723"),
    ("obj.E.1716_1271", "obj_e_1716_1271"),
    ("a" * 40, "a" * 40),
    ("a" * 41, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa_50f8a"),
    ("sop_sawmill_resupply_pickup_far_northern_ridge_line", "sop_sawmill_resupply_pickup_far_no_11551"),
    ("post_Longhill-Road.Checkpoint.North_East_Approach_2", "post_longhill_road_checkpoint_nort_014df"),
    ("cand." + "1" * 45, "cand_11111111111111111111111111111_10a93"),
    ("base_Very Long Base Name With Spaces And-Dashes", "base_very_long_base_name_with_spac_d132c"),
]


@pytest.mark.parametrize(("raw", "expected"), LONG_ID_VECTORS)
def test_long_id_vectors(raw, expected):
    assert wire.long_id(raw) == expected
    assert len(expected) <= 40


def test_long_id_suffix_is_the_fold_of_the_whole_sanitised_id():
    assert wire.fold("a" * 41) == 1182076810 and format(1182076810 % 0x100000, "05x") == "50f8a"
    sanitised = "post_longhill_road_checkpoint_north_east_approach_2"
    assert wire.fold(sanitised) == 655365343 and format(655365343 % 0x100000, "05x") == "014df"
    # Raw and already-sanitised input give the same id, so Core, the atlas and the middleware agree.
    assert wire.long_id("post_Longhill-Road.Checkpoint.North_East_Approach_2") == wire.long_id(sanitised)
    assert wire.long_id(wire.long_id(sanitised)) == wire.long_id(sanitised)


_SITE_CHARACTERS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_")


def _sanitise(raw: str) -> str:
    return "".join(character if character in _SITE_CHARACTERS else "_" for character in raw.lower())


def test_long_id_results_are_site_ids():
    generator = random.Random(11)
    for _ in range(3000):
        raw = "".join(generator.choice("abcdefghijklmnopqrstuvwxyz0123456789_.-ABC ") for _ in range(generator.randrange(3, 90)))
        result = wire.long_id(raw)
        assert set(result) <= _SITE_CHARACTERS
        clean = _sanitise(raw)
        if len(clean) > 40:
            assert len(result) == 40 and result[:34] == clean[:34] and result[34] == "_"
            assert result[35:] == format(wire.fold(clean) % 0x100000, "05x")
        else:
            assert result == clean


# ── Inbound models: every contract example parses, and every contract field is modelled ──

def test_hello_advert_parses_and_round_trips():
    data = load(HELLO_ADVERT)
    runtime = wire.parse_core_runtime(data)
    assert runtime is not None and runtime.stage == "hello" and not runtime.is_full
    assert runtime.presence is None and runtime.bases is None and runtime.limits is None and runtime.forces is None
    assert runtime.has("heal") and not runtime.has("patrol")
    dumped = runtime.model_dump(exclude_none=True)
    dumped.pop("shed")
    assert dumped == data


def test_full_runtime_parses_and_every_field_is_modelled():
    data = load(FULL_RUNTIME)
    runtime = wire.parse_core_runtime(data)
    assert runtime is not None and runtime.is_full
    assert runtime.model_dump() == data          # no contract field is silently ignored
    assert runtime.presence.effective_phase == "empty"
    assert runtime.facts.hq_us == "base_hqnorth" and runtime.facts.tod_h == 9.5
    assert runtime.ledger.balanced
    assert [row.heads for row in runtime.forces] == [2, 2, 4, 4, 4, 6, 0]


def test_core_opening_example_parses_and_every_field_is_modelled():
    data = full_opening()
    opening = wire.parse_core_opening(data)
    assert opening is not None
    dumped = opening.model_dump()
    assert dumped.pop("carry") == []
    assert dumped == data
    post = opening.posts[0]
    assert post.is_staffed and post.effective_state == "ready" and post.effective_attrition == "none"
    assert opening.outcomes[0].learnable and opening.outcomes[0].attrition == "bleed_out"
    assert opening.losses[0].incap_before and opening.losses[0].blood_before == 14
    assert [point.blood_min for point in opening.timeline] == [100, 94, 33, 100]
    assert opening.tombstones[0].x == 1969.9 and opening.tombstones[0].r == 300
    assert opening.ack.effective_status == "applied" and opening.plan.effective_source == "wire"


def test_rejected_ack_example_parses():
    data = load(OPENING)
    data.update(load(REJECTED_ACK))
    opening = wire.parse_core_opening(data)
    assert opening.ack.status == "rejected" and opening.ack.reason == "players_connected"
    assert wire.shown("ack_reason", opening.ack.reason) == "players_connected"


def test_bootstrap_report_before_any_operation_parses():
    opening = wire.parse_core_opening(copy.deepcopy(BOOTSTRAP_OPENING))
    assert opening is not None
    assert opening.policy.policy_id == "" and opening.policy.keeper == "none"
    assert opening.plan.plan_id == "" and opening.plan.effective_source == "none" and opening.plan.us_hq == ""
    assert opening.ack.operation_id == "" and opening.ack.effective_status == ""
    assert opening.census.digest == 0 and not opening.census.complete
    runtime = load(FULL_RUNTIME)
    runtime["facts"] = dict(BOOTSTRAP_RUNTIME_FACTS)
    runtime["bases"] = []
    parsed = wire.parse_core_runtime(runtime)
    assert parsed is not None and not parsed.facts.ready and parsed.facts.hq_us == ""


def test_never_seeded_outcome_with_minus_one_samples_parses():
    data = load(OPENING)
    data["outcomes"] = [dict(NEVER_SEEDED_OUTCOME)]
    opening = wire.parse_core_opening(data)
    assert opening is not None and opening.outcomes[0].alive_s == -1 and opening.outcomes[0].hp_30s == -1


def test_unranged_outcome_and_timeline_counts_never_poison_the_envelope():
    # Outcome rows are re-sent until acknowledged; the contract gives these counts no range.
    data = full_opening()
    data["outcomes"][0].update(kills_player=20, losses_other=40, downs_near=300, restores=300, heals=400, treated=500)
    data["timeline"][0].update(alive=20, staffed=18)
    data["carry"] = [{**data["outcomes"][0], "session": SESSION}]
    opening = wire.parse_core_opening(data)
    assert opening is not None and opening.outcomes[0].treated == 500 and opening.carry[0].heals == 400
    assert opening.timeline[0].alive == 20


def test_carry_rows_parse_with_their_old_session():
    data = load(OPENING)
    data["carry"] = [{**load(OUTCOME), "session": "core_11111111-2222-3333-4444-555555555555"}]
    opening = wire.parse_core_opening(data)
    assert opening is not None and opening.carry[0].session.startswith("core_1111") and opening.carry[0].seq == 7


def test_shed_and_conditional_members_may_be_absent():
    runtime = load(FULL_RUNTIME)
    for key in ("bases", "limits", "forces", "ledger", "facts", "shed"):
        del runtime[key]
    parsed = wire.parse_core_runtime(runtime)
    assert parsed is not None
    assert parsed.bases is None and parsed.limits is None and parsed.forces is None   # absent is not empty
    assert parsed.ledger is None and parsed.facts is None and parsed.shed == 0
    empty_bases = load(FULL_RUNTIME)
    empty_bases["bases"] = []
    assert wire.parse_core_runtime(empty_bases).bases == []
    opening = load(OPENING)
    for key in ("outcomes", "losses", "timeline"):
        del opening[key]
    parsed_opening = wire.parse_core_opening(opening)
    assert parsed_opening is not None
    assert parsed_opening.outcomes == [] and parsed_opening.losses == [] and parsed_opening.timeline == []
    assert parsed_opening.carry == []


def test_shed_step_seven_runtime_parses_without_opening():
    runtime = load(FULL_RUNTIME)
    runtime["shed"] = 7
    report = _Sitrep.model_validate({"player_count": 0, "core_runtime": runtime})
    assert report.core_runtime.shed == 7 and report.core_opening is None


def test_full_stage_requires_presence():
    runtime = load(FULL_RUNTIME)
    del runtime["presence"]
    assert wire.parse_core_runtime(runtime) is None
    hello = load(HELLO_ADVERT)
    assert wire.parse_core_runtime(hello) is not None


def test_version_other_than_one_is_ignored():
    for envelope, parse in ((load(FULL_RUNTIME), wire.parse_core_runtime), (full_opening(), wire.parse_core_opening),
                            (load(SITES_FRAME), wire.parse_sites_frame)):
        for version in (0, 2, True, "1", 1.0):
            changed = dict(envelope, version=version)
            assert parse(changed) is None, version


def _insert_unknown_keys(value):
    if isinstance(value, dict):
        result = {key: _insert_unknown_keys(item) for key, item in value.items()}
        result["future_member"] = {"nested": [1, [2, 3]], "text": "x"}
        return result
    if isinstance(value, list):
        return [_insert_unknown_keys(item) for item in value]
    return value


def test_unknown_keys_are_ignored_at_every_level():
    for envelope, parse in ((load(FULL_RUNTIME), wire.parse_core_runtime), (full_opening(), wire.parse_core_opening),
                            (load(SITES_FRAME), wire.parse_sites_frame), (load(SITES_VERDICTS_11), wire.parse_sites_frame)):
        plain = parse(copy.deepcopy(envelope))
        extended = parse(_insert_unknown_keys(envelope))
        assert plain is not None and extended == plain


@pytest.mark.parametrize(("kind", "path", "value", "fallback"), [
    ("phase", ("presence", "phase"), "warming_up", "live"),
    ("stage", ("stage",), "partial", "hello"),
    ("keeper", None, "lenient", "observe"),
    ("ledger_mode", ("ledger", "mode"), "audit", "observe"),
    ("native", ("facts", "native"), "maybe", "unknown"),
    ("capability", None, "teleport", "unknown"),
])
def test_unknown_runtime_codes_are_kept_and_degrade(kind, path, value, fallback):
    data = load(FULL_RUNTIME)
    if path:
        set_path(data, path, value)
    data["capabilities"] = [*data["capabilities"], "teleport"]
    runtime = wire.parse_core_runtime(data)
    assert runtime is not None
    if path:
        target = runtime
        for key in path:
            target = getattr(target, key)
        assert target == value
    assert wire.shown(kind, value) == "unknown"
    assert wire.effective(kind, value) == fallback
    if kind == "phase":
        assert runtime.presence.effective_phase == "live"
    if kind == "stage":
        assert not runtime.is_full
    assert runtime.has("teleport")


@pytest.mark.parametrize(("path", "value", "kind", "fallback"), [
    (("posts", 0, "state"), "teleported", "post_state", "blocked"),
    (("posts", 0, "attrition"), "gremlins", "attrition", "steady"),
    (("posts", 0, "reason"), "new_reason", "post_reason", "unknown"),
    (("posts", 0, "wp"), "hover", "wp", "unknown"),
    (("ack", "status"), "deferred", "ack_status", "rejected"),
    (("ack", "reason"), "new_reason", "ack_reason", "unknown"),
    (("plan", "source"), "dream", "plan_source", "none"),
    (("policy", "keeper"), "lenient", "keeper", "observe"),
    (("episode", "state"), "paused", "episode_state", "open"),
    (("episode", "closed"), "meteor", "episode_closed", "unknown"),
    (("outcomes", 0, "result"), "vanished", "outcome_result", "unknown"),
    (("outcomes", 0, "cause"), "lightning", "loss_cause", "unknown"),
    (("losses", 0, "player"), "lt50", "player_bucket", "unknown"),
    (("store", ), "cloud", "store", "error"),
])
def test_unknown_opening_codes_are_kept_and_degrade(path, value, kind, fallback):
    data = set_path(full_opening(), path, value)
    opening = wire.parse_core_opening(data)
    assert opening is not None
    assert wire.shown(kind, value) == "unknown"
    assert wire.effective(kind, value) == fallback
    if path[:2] == ("posts", 0) and path[2] == "state":
        assert opening.posts[0].effective_state == "blocked"
    if path[:2] == ("posts", 0) and path[2] == "attrition":
        assert opening.posts[0].effective_attrition == "steady"
    if path == ("outcomes", 0, "result"):
        assert not opening.outcomes[0].learnable
    if path == ("ack", "status"):
        assert opening.ack.effective_status == "rejected"


def test_known_codes_are_shown_as_sent():
    for kind, (known, _) in wire.CODE_SETS.items():
        for value in known:
            assert wire.shown(kind, value) == value
            assert wire.effective(kind, value) == value


# Each case breaks one bound of the contract; the envelope drops to None and nothing else fails.
RUNTIME_BREAKS = [
    (("session_id",), "core_sh"),
    (("session_id",), "core with spaces"),
    (("build",), "1.0"),
    (("terrain_id",), ""),
    (("terrain_id",), "Everon"),
    (("host",), "Component"),
    (("armed",), 1),
    (("capabilities",), ["facts"] * 25),
    (("shed",), 8),
    (("presence", "connected"), 257),
    (("presence", "deployed"), -1),
    (("presence", "phase_s"), -2),
    (("presence", "idle_s"), 1.5),
    (("presence", "near_hostile"), 4097),
    (("facts", "ready"), "true"),
    (("facts", "hq_us"), "hq"),
    (("facts", "native_points"), 1025),
    (("facts", "tod_h"), 24.5),
    (("facts", "weather"), "Clear Sky"),
    (("bases",), [{"site_id": "base_x", "owner": "us", "spawn": True}] * 33),
    (("bases", 0, "spawn"), 0),
    (("ledger", "limit"), 4097),
    (("ledger", "fps"), 1001),
    (("ledger", "dormancy"), "yes"),
    (("limits", "max_rows"), "24"),
    (("forces",), [{"force": "sentry_team", "heads": 2}] * 17),
    (("forces", 0, "heads"), 2.0),
    (("presence", "connected"), True),
]

OPENING_BREAKS = [
    (("revision",), -1),
    (("ack", "operation_id"), "9D2179B148A8442DA72688DEFAD1F0C9"),
    (("ack", "operation_id"), "short"),
    (("policy", "policy_id"), "not-hex"),
    (("census", "digest"), -1),
    (("census", "digest"), 2_147_483_648),
    (("census", "enumerated"), 4097),
    (("census", "complete"), 1),
    (("plan", "rows"), 25),
    (("plan", "tier_live"), 4),
    (("episode", "seq"), -1),
    (("episode", "band_peak"), 4),
    (("episode", "peak_deployed"), 257),
    (("episode", "fps_min"), -2),
    (("episode", "foreign_near"), 256),
    (("posts",), [load(OPENING)["posts"][0]] * 17),
    (("posts", 0, "row"), "R01"),
    (("posts", 0, "row"), "r123456789"),
    (("posts", 0, "site_id"), "ab"),
    (("posts", 0, "alt"), 3),
    (("posts", 0, "tier"), 4),
    (("posts", 0, "alive"), 17),
    (("posts", 0, "staffed"), "2"),
    (("posts", 0, "hp_min"), 101),
    (("posts", 0, "blood_min"), -2),
    (("posts", 0, "bleed_s"), 1.0),
    (("posts", 0, "budget_left"), 6),
    (("posts", 0, "latch"), "X"),
    (("posts", 0, "latch"), "KHWCK"),
    (("posts", 0, "spawn_off_m"), 41),
    (("posts", 0, "prop_m"), 1000),
    (("posts", 0, "heals"), 256),
    (("posts", 0, "state"), "Ready"),
    (("outcomes",), [load(OUTCOME)] * 9),
    (("outcomes", 0, "hp_30s"), 101),
    (("losses",), load(EVIDENCE)["losses"] * 9),
    (("losses", 0, "foreign_m"), 1000),
    (("losses", 0, "observer"), 0),
    (("timeline",), load(EVIDENCE)["timeline"] * 7),
    (("tombstones",), [load(TOMBSTONE)] * 17),
    (("tombstones", 0, "x"), 100_000.5),
    (("tombstones", 0, "x"), float("nan")),
    (("tombstones", 0, "z"), float("inf")),
    (("tombstones", 0, "r"), -1),
    (("carry",), [{**load(OUTCOME), "session": SESSION}] * 17),
    (("carry",), [{**load(OUTCOME), "session": "bad"}]),
]


@pytest.mark.parametrize(("path", "value"), RUNTIME_BREAKS)
def test_out_of_bound_runtime_drops_only_that_envelope(path, value):
    runtime = set_path(load(FULL_RUNTIME), path, value)
    assert wire.parse_core_runtime(runtime) is None
    report = _Sitrep.model_validate({"player_count": 3, "core_runtime": runtime, "core_opening": full_opening()})
    assert report.player_count == 3 and report.core_runtime is None and report.core_opening is not None


@pytest.mark.parametrize(("path", "value"), OPENING_BREAKS)
def test_out_of_bound_opening_drops_only_that_envelope(path, value):
    opening = set_path(full_opening(), path, value)
    report = _Sitrep.model_validate({"player_count": 2, "core_runtime": load(FULL_RUNTIME), "core_opening": opening})
    assert report.player_count == 2 and report.core_runtime is not None
    assert wire.parse_core_opening(opening) is None
    assert report.core_opening is None


@pytest.mark.parametrize("path", [("ack",), ("policy",), ("census",), ("plan",), ("episode",), ("posts",),
                                  ("tombstones",), ("store",), ("session_id",), ("revision",)])
def test_opening_missing_a_required_member_is_dropped(path):
    assert wire.parse_core_opening(delete_path(full_opening(), path)) is None


def test_json_nan_and_infinity_are_rejected():
    text = FULL_RUNTIME.replace('"tod_h": 9.5', '"tod_h": NaN')
    assert wire.parse_core_runtime(json.loads(text)) is None
    opening = json.loads(json.dumps(full_opening()).replace('"x": 1969.9', '"x": Infinity'))
    assert wire.parse_core_opening(opening) is None


def test_nested_array_in_a_row_drops_the_envelope():
    opening = full_opening()
    opening["posts"][0]["alive"] = [2]
    assert wire.parse_core_opening(opening) is None
    opening = full_opening()
    opening["posts"] = [[opening["posts"][0]]]
    assert wire.parse_core_opening(opening) is None


def test_envelopes_that_are_not_objects_are_none():
    for value in (None, [], "core_runtime", 1, True, [load(FULL_RUNTIME)]):
        assert wire.parse_core_runtime(value) is None
        assert wire.parse_core_opening(value) is None
        assert wire.parse_sites_frame(value) is None
    parsed = wire.parse_core_runtime(load(FULL_RUNTIME))
    assert wire.parse_core_runtime(parsed) is parsed


def test_models_are_immutable():
    runtime = wire.parse_core_runtime(load(FULL_RUNTIME))
    with pytest.raises(ValidationError):
        runtime.armed = False


# ── Sites frames (contract 5.3) ──

def test_sites_frames_of_the_contract_parse_and_round_trip():
    for text in (SITES_FRAME, SITES_PAGE_11, SITES_VERDICTS_11):
        data = load(text)
        frame = wire.parse_sites_frame(data)
        assert frame is not None and frame.model_dump() == data


def test_sites_verdict_flag_arithmetic():
    frame = wire.parse_sites_frame(load(SITES_VERDICTS_11))
    usable, refused = frame.sites
    assert usable.flags == wire.FLAG_IN_BOUNDS | wire.FLAG_DRY | wire.FLAG_SLOPE_OK | wire.FLAG_NAV_OK | wire.FLAG_CLEAR
    assert refused.flags == usable.flags | wire.FLAG_NATIVE_NEAR and refused.has_flag(wire.FLAG_NATIVE_NEAR)
    assert refused.reason == "native_spawn" and refused.reason in wire.STATIC_REASONS


def test_one_site_may_be_answered_for_two_uses_but_not_twice_for_one():
    frame = load(SITES_VERDICTS_11)
    waypoint = dict(frame["sites"][0], use="waypoint")
    frame["sites"].append(waypoint)
    parsed = wire.parse_sites_frame(frame)
    assert parsed is not None and [(row.site_id, row.use) for row in parsed.sites][::2] == [
        ("cand_1650_5723", "post"), ("cand_1650_5723", "waypoint")]
    frame["sites"].append(dict(waypoint))
    assert wire.parse_sites_frame(frame) is None
    reply = wire.sites_reply(-1, 2, [wire.Probe("cand_2309_5352", 2309.0, 5352.0, "post", 0),
                                     wire.Probe("cand_2309_5352", 2309.0, 5352.0, "waypoint", 0)])
    assert [probe["use"] for probe in reply["probes"]] == ["post", "waypoint"]


def test_header_only_sites_frame_parses():
    data = load(SITES_FRAME)
    data.update(offset=-1, sites=[])
    assert wire.parse_sites_frame(data) is not None


@pytest.mark.parametrize("change", [
    lambda frame: frame["sites"].append(dict(frame["sites"][0])),               # duplicate site_id in one page
    lambda frame: frame.update(sites=[dict(frame["sites"][0], site_id=f"anchor_{index:04d}_0001")
                                      for index in range(49)]),                   # more than 48 rows
    lambda frame: frame.update(offset=-1),                                       # header-only frame with rows
    lambda frame: frame.update(offset=-2),
    lambda frame: frame.update(offset=1_048_577),
    lambda frame: frame.update(enumerated=1025),
    lambda frame: frame.update(instance="short"),
    lambda frame: frame.update(probe_seq=-1),
    lambda frame: frame.update(digest=-5),
    lambda frame: frame["sites"][0].update(flags=-1),
    lambda frame: frame["sites"][0].update(off=41),
    lambda frame: frame["sites"][0].update(r=5001),
    lambda frame: frame["sites"][0].update(y=float("nan")),
    lambda frame: frame["sites"][0].update(site_id="Base_HQNorth"),
    lambda frame: frame["sites"][0].update(kind="Base"),
    lambda frame: frame.update(sites=None),
])
def test_malformed_sites_frames_are_refused(change):
    frame = load(SITES_FRAME)
    change(frame)
    assert wire.parse_sites_frame(frame) is None


# ── Builders reproduce the contract examples ──

def test_sync_header_matches_section_4_2():
    expected = load(SYNC_HEADER)
    built = wire.sync_header(SESSION, 6, want_facts=False, sites=False)
    assert built == expected and ordered(built) == ordered(expected)


def test_steady_state_reply_matches_section_11():
    legacy = {"commands": [], "narrative_broadcast": "", "weather_command": "", "time_override": -1}
    assert {**legacy, wire.HELLO_KEY: True} == load(HELLO_ONLY_REPLY)
    reply = {**legacy, wire.HELLO_KEY: True, wire.SYNC_KEY: wire.sync_header(SESSION, 7, want_facts=False, sites=False)}
    assert ordered(reply) == ordered(load(STEADY_REPLY))
    wire.assert_game_readable(reply)


def test_policy_operation_matches_section_4_3_member_for_member():
    expected = load(POLICY_REPLY)
    header = wire.sync_header(SESSION, 0, want_facts=True, sites=True)
    zones = [wire.Zone("keep_clear", 1293.5, 6025.0, 150), wire.Zone("no_vehicle", 1765.0, 1094.0, 60)]
    sync, rows = wire.policy_operation(header, 1, "41c0de7a9b3f4a6c8d2e0f1a2b3c4d5e", wire.PolicySettings(max_tier=2), zones)
    assert ordered(sync) == ordered(expected["core_opening_sync"])
    assert ordered(rows) == ordered(expected["core_opening_zones"])
    assert header == wire.sync_header(SESSION, 0, want_facts=True, sites=True)   # the header is not changed


def test_policy_id_may_differ_from_the_operation_id():
    header = wire.sync_header(SESSION, 0, want_facts=False, sites=False)
    sync, rows = wire.policy_operation(header, 3, "0a1b2c3d4e5f60718293a4b5c6d7e8f9",
                                       wire.PolicySettings(policy_id="41c0de7a9b3f4a6c8d2e0f1a2b3c4d5e"), [])
    assert sync["policy_id"] == "41c0de7a9b3f4a6c8d2e0f1a2b3c4d5e" and sync["operation_id"] == "0a1b2c3d4e5f60718293a4b5c6d7e8f9"
    assert sync["zones"] == 0 and rows == []


def test_plan_rows_match_section_4_4():
    rows = (
        wire.WireRow("r01", 0, "tripwire", "roadblock", "cand_1650_5723", "sentry_team", "defend", alt1="cand_1721_5672"),
        wire.WireRow("r07", 2, "depth", "patrol", "cand_2309_5352", "light_fire_team", "patrol",
                     wps=("cand_2309_5352", "cand_2462_5338", "cand_2542_5349")),
    )
    assert ordered([row.wire() for row in rows]) == ordered(load(PLAN_ROWS_4_4))


def test_plan_reply_matches_section_11():
    expected = load(PLAN_REPLY)
    header = wire.sync_header(SESSION, 0, want_facts=False, sites=False)
    sync, rows = wire.plan_operation(header, 2, "9d2179b148a8442da72688defad1f0c9", plan_11())
    reply = {"commands": [], "narrative_broadcast": "", "weather_command": "", "time_override": -1,
             wire.HELLO_KEY: True, "placeables_v1": True, wire.SYNC_KEY: sync, wire.ROWS_KEY: rows}
    assert ordered(reply) == ordered(expected)
    wire.assert_game_readable(reply)


def test_stand_down_and_clear_match_section_11():
    expected = load(STAND_DOWN)[wire.SYNC_KEY]
    header = wire.sync_header(SESSION, 9, want_facts=False, sites=False)
    built = wire.simple_operation(header, 5, "0a1b2c3d4e5f60718293a4b5c6d7e8f9", "stand_down")
    assert ordered(built) == ordered(expected)
    clear = wire.simple_operation(header, 5, "0a1b2c3d4e5f60718293a4b5c6d7e8f9", "clear")
    assert clear == {**expected, "action": "clear"}
    with pytest.raises(ValueError):
        wire.simple_operation(header, 5, "0a1b2c3d4e5f60718293a4b5c6d7e8f9", "policy")


def test_sites_replies_match_sections_5_4_and_11():
    assert wire.sites_reply(96, 0, []) == load(SITES_REPLY_PAGE)
    probes = [wire.Probe("cand_1650_5723", 1650.1, 5722.7, "post", 0), wire.Probe("obj_e_1716_1271", 1715.8, 1271.3, "hold", 30)]
    assert ordered(wire.sites_reply(-1, 1, probes)) == ordered(load(SITES_REPLY_PROBES_5_4))
    probes = [wire.Probe("cand_1650_5723", 1650.1, 5722.7, "post", 0), wire.Probe("cand_2094_5435", 2093.8, 5435.1, "post", 0)]
    assert ordered(wire.sites_reply(-1, 1, probes)) == ordered(load(SITES_REPLY_PROBES_11))
    assert wire.sites_reply(-1, 0, []) == load(SITES_REPLY_END)


def test_contract_replies_pass_the_structural_guard():
    for text in (HELLO_ONLY_REPLY, STEADY_REPLY, POLICY_REPLY, PLAN_REPLY, STAND_DOWN, SITES_REPLY_PAGE,
                 SITES_REPLY_PROBES_5_4, SITES_REPLY_PROBES_11, SITES_REPLY_END):
        wire.assert_game_readable(load(text))


# ── Builders emit only the shapes of rules R1 to R6 ──

def _walk_readable(reply: dict) -> None:
    """An independent check of R1, R3 and R5 for the keys the builders produce."""
    for key, value in reply.items():
        assert key.isascii()
        if isinstance(value, list):
            for element in value:
                assert isinstance(element, dict)
                for member, item in element.items():
                    assert type(item) is str and item.isascii(), (key, member, item)
        elif isinstance(value, dict):
            for member, item in value.items():
                assert type(item) in (int, str), (key, member, item)
                if type(item) is int:
                    assert -2**31 <= item <= 2**31 - 1
                else:
                    assert item.isascii()
        else:
            assert type(value) in (int, str, bool)


def test_every_builder_output_is_game_readable():
    header = wire.sync_header(SESSION, 2_147_483_647, want_facts=True, sites=False)
    _walk_readable({wire.SYNC_KEY: header})
    zones = [wire.Zone("keep_clear", -12.25, 99999.94, 1), wire.Zone("no_vehicle", 0, -0.04, 5000)] * 32
    sync, rows = wire.policy_operation(header, 2_147_483_647, "0" * 32,
                                       wire.PolicySettings(keeper="full", max_tier=3, clear_wire=True, treat=False), zones)
    _walk_readable({wire.SYNC_KEY: sync, wire.ZONES_KEY: rows})
    assert sync["clear_wire"] == 1 and sync["treat"] == 0 and sync["zones"] == 64
    plan = wire.WirePlan("f" * 32, 0, "base_hqsouth", "", "minimal", "refill",
                         tuple(wire.WireRow(f"r{index:02d}", index % 4, "depth", "patrol", "cand_1_2", "fire_team", "patrol",
                                            wps=("cand_1_2", "cand_3_4", "cand_5_6", "cand_7_8", "cand_9_9", "cand_0_0"))
                               for index in range(1, 25)), 60)
    sync, rows = wire.plan_operation(header, 7, "a" * 32, plan)
    _walk_readable({wire.SYNC_KEY: sync, wire.ROWS_KEY: rows})
    assert len(rows) == 24 and sync["rows"] == 24 and all(len(row) == 15 for row in rows)
    for action in ("clear", "stand_down"):
        _walk_readable({wire.SYNC_KEY: wire.simple_operation(header, 8, "b" * 32, action)})
    probes = [wire.Probe(f"cand_{index}_0", index * 10.0, -index * 10.0, "waypoint", 0) for index in range(24)]
    _walk_readable(wire.sites_reply(1024, 5, probes))


def test_coordinates_travel_as_one_decimal_strings():
    assert wire.Zone("keep_clear", 1293.54, 6025.0, 150).wire()["pos"] == "1293.5,6025.0"
    assert wire.Zone("keep_clear", -0.04, -12.0, 150).wire()["pos"] == "0.0,-12.0"
    assert wire.Probe("cand_1650_5723", 1650, 5723, "post", 0).wire()["pos"] == "1650.0,5723.0"
    assert wire.Probe("obj_e_1716_1271", 100000, -100000, "hold", 30).wire() == {
        "site_id": "obj_e_1716_1271", "pos": "100000.0,-100000.0", "use": "hold", "r": "30"}
    for bad in (float("nan"), float("inf"), 100000.1, True, "12"):
        with pytest.raises(ValueError):
            wire.Zone("keep_clear", bad, 0.0, 10)
        with pytest.raises(ValueError):
            wire.Probe("cand_1_2", 0.0, bad, "post", 0)


@pytest.mark.parametrize("reply", [
    {wire.ROWS_KEY: [{"row": "r01", "tier": 0}]},                                          # number in a row
    {wire.ROWS_KEY: [{"row": "r01", "wps": ["a", "b"]}]},                                  # array in an array element
    {wire.ROWS_KEY: [["r01"]]},                                                            # array as an array element
    {wire.ZONES_KEY: [{"kind": "keep_clear", "pos": "1,2", "r": True}]},                   # boolean in a row
    {"probes": [{"site_id": "cand_1_2", "pos": "1,2", "use": "post", "r": 0}]},           # number in a probe row
    {"probes": [{"site_id": "café", "pos": "1,2", "use": "post", "r": "0"}]},        # not ASCII
    {wire.SYNC_KEY: {"version": 1, "want_facts": True}},                                   # boolean in the sync
    {wire.SYNC_KEY: {"version": 1, "x": 1.5}},                                             # float in the sync
    {wire.SYNC_KEY: {"version": 1, "nested": {"a": 1}}},                                   # object in the sync
    {wire.SYNC_KEY: {"version": 1, "rows": [1]}},                                          # array in the sync
    {wire.SYNC_KEY: {"version": 2**31}},                                                   # outside signed 32-bit
    {wire.SYNC_KEY: ["not", "an", "object"]},
    {wire.HELLO_KEY: 1},                                                                   # the hello is a boolean
    {"next_offset": True},
    {wire.SYNC_KEY: {"action": "none", "rows": 1}, wire.ROWS_KEY: [{"row": "r01"}]},       # rows without a plan
    {wire.SYNC_KEY: {"action": "plan", "rows": 2}, wire.ROWS_KEY: [{"row": "r01"}]},       # count mismatch
    {wire.SYNC_KEY: {"action": "plan", "zones": 0}, wire.ZONES_KEY: []},                   # zones without a policy
    {wire.SYNC_KEY: {"action": "policy", "zones": 1}, wire.ZONES_KEY: []},                 # count mismatch
    {wire.ROWS_KEY: [{"row": "r01"}]},                                                     # rows with no sync at all
    {wire.SYNC_KEY: {f"m{index}": 0 for index in range(65)}},                              # above the 64-scalar parse bound
    {wire.SYNC_KEY: {"action": "plan", "rows": 25}, wire.ROWS_KEY: [{"row": "r01"}] * 25},  # above 24 rows
    {wire.SYNC_KEY: {"action": "policy", "zones": 65},
     wire.ZONES_KEY: [{"kind": "keep_clear", "pos": "1.0,2.0", "r": "10"}] * 65},           # above 64 zones
    {"probes": [{"site_id": "cand_1_2", "pos": "1,2", "use": "post", "r": "0"}] * 25},     # above 24 probes
])
def test_structural_guard_rejects_unreadable_shapes(reply):
    with pytest.raises(AssertionError):
        wire.assert_game_readable(reply)


def test_structural_guard_leaves_foreign_reply_keys_to_their_readers():
    reply = load(PLAN_REPLY)
    reply["dynamic_world_sync"] = {"version": 1, "drafts": [{"points": [[1, 2], [3, 4]]}], "ratio": 0.5}
    reply["director_sync"] = {"x": 1.5, "flag": True}
    reply["side_operation_start"] = {"operation_id": "abc", "revision": 3}
    reply["commands"] = [{"command_type": "move", "count": 2}]
    wire.assert_game_readable(reply)


# ── Builder validation ──

def test_policy_settings_defaults_are_the_contract_defaults():
    defaults = wire.PolicySettings()
    expected = load(POLICY_REPLY)["core_opening_sync"]
    for name in ("keeper", "ledger", "grace_s", "empty_s", "unattended_s", "redress_s", "tombstone_s", "tombstone_m",
                 "tombstone_episodes", "witness_m", "witness_s", "contact_m", "start_m", "popin_m", "step_start_m",
                 "defend_m", "hazard_m", "relocate_m", "native_m", "hazard_query", "clear_wire", "clear_wire_m",
                 "settle_s", "settle_heal", "treat", "treat_cap", "blood_ok", "bleed_s", "restore_budget",
                 "restore_window_s", "topup_cap", "muster_s", "scale_s", "native_reserve", "scenario_reserve",
                 "assumed_limit", "fps_floor", "post_rows", "max_body"):
        assert getattr(defaults, name) == expected[name], name
    assert defaults.policy_id == "" and defaults.muster_s == 0 and defaults.witness_s == 1200 and defaults.clear_wire == 0


@pytest.mark.parametrize("changes", [
    {"keeper": "none"}, {"keeper": "aggressive"}, {"ledger": "strict"}, {"max_tier": 4}, {"grace_s": 29},
    {"grace_s": 181}, {"empty_s": 89}, {"empty_s": 1801}, {"unattended_s": 100}, {"redress_s": 300},
    {"redress_s": 86401}, {"tombstone_s": 600}, {"tombstone_m": 149}, {"tombstone_m": 1001},
    {"tombstone_episodes": 0}, {"tombstone_episodes": 9}, {"witness_m": 399}, {"witness_s": 1199},
    {"contact_m": 99}, {"contact_m": 301}, {"start_m": 349}, {"popin_m": 499}, {"step_start_m": 699},
    {"defend_m": 9}, {"defend_m": 51}, {"hazard_m": 24}, {"hazard_m": 61}, {"relocate_m": 41}, {"native_m": 29},
    {"hazard_query": 2}, {"clear_wire": -1}, {"clear_wire_m": 4}, {"clear_wire_m": 31}, {"settle_s": 121},
    {"treat_cap": 0}, {"treat_cap": 13}, {"blood_ok": 49}, {"blood_ok": 96}, {"bleed_s": 9}, {"bleed_s": 121},
    {"restore_budget": 0}, {"restore_budget": 6}, {"restore_window_s": 3599}, {"topup_cap": 0}, {"topup_cap": 13},
    {"muster_s": 29}, {"muster_s": 301}, {"scale_s": 299}, {"scale_s": 901}, {"native_reserve": -1},
    {"native_reserve": 257},
    {"assumed_limit": 15}, {"assumed_limit": 1025}, {"fps_floor": 14}, {"post_rows": 3}, {"post_rows": 17},
    {"max_body": 19999}, {"max_body": 60001}, {"policy_id": "ABC"}, {"empty_s": 150.0}, {"empty_s": "150"},
])
def test_policy_settings_refuse_values_core_would_clamp(changes):
    with pytest.raises(ValueError):
        wire.PolicySettings(**changes)


def test_policy_settings_accept_the_clamp_edges():
    wire.PolicySettings(keeper="halt", ledger="enforce", max_tier=0, grace_s=30, empty_s=90, unattended_s=90,
                        redress_s=0, tombstone_s=0, tombstone_m=150, tombstone_episodes=8, defend_m=50, hazard_m=55,
                        relocate_m=0, muster_s=300, scale_s=900, post_rows=16, max_body=60000, blood_ok=95)
    wire.PolicySettings(redress_s=600, tombstone_s=900, muster_s=30, scale_s=300, defend_m=10, hazard_m=15)
    wire.PolicySettings(native_reserve=256)


@pytest.mark.parametrize("name,ceiling", [
    ("unattended_s", 86_400), ("witness_s", 604_800),
    ("restore_window_s", 604_800), ("scenario_reserve", 1_024),
])
def test_e12_policy_ceiling_is_enforced_and_settings_are_clamped(name, ceiling):
    assert getattr(wire.PolicySettings(**{name: ceiling}), name) == ceiling
    with pytest.raises(ValueError):
        wire.PolicySettings(**{name: ceiling + 1})
    for scenario in ("ai_war_everon", "relay_rush", "conflict"):
        settings = wire.PolicySettings.for_scenario(scenario, **{name: ceiling + 1})
        assert getattr(settings, name) == ceiling
        header = wire.sync_header(SESSION, 0, want_facts=True, sites=True)
        sync, _ = wire.policy_operation(
            header, 1, "9d2179b148a8442da72688defad1f0c9", settings, []
        )
        assert sync[name] == ceiling


def test_policy_for_scenario_applies_the_contract_defaults():
    assert wire.PolicySettings.for_scenario("ai_war_everon").max_tier == 2
    assert wire.PolicySettings.for_scenario("conflict").max_tier == 1
    assert wire.PolicySettings.for_scenario("ai_war_everon", "full").max_tier == 3
    assert wire.PolicySettings.for_scenario("conflict", "observe").keeper == "observe"
    relay = wire.PolicySettings.for_scenario("relay_rush", scale_s=600, empty_s=90, scenario_reserve=0)
    assert relay.max_tier == 0 and relay.scale_s == 0 and relay.empty_s == 150 and relay.scenario_reserve == 24
    assert wire.PolicySettings.for_scenario("relay_rush", max_tier=2).max_tier == 2
    # Relay Rush only seeds a pre-round standby: never above tier 2, whatever the override.
    assert wire.PolicySettings.for_scenario("relay_rush", max_tier=3).max_tier == 2
    assert wire.PolicySettings.for_scenario("relay_rush", "full", max_tier=3).max_tier == 2
    assert wire.PolicySettings.for_scenario("ai_war_everon", max_tier=3).max_tier == 3
    relay = wire.PolicySettings.for_scenario("relay_rush", empty_s=600, unattended_s=200)
    assert relay.empty_s == 600 and relay.unattended_s == 600
    for bad in ({"max_tier": "2"}, {"empty_s": "150"}, {"scenario_reserve": 1.5}):
        with pytest.raises(ValueError):
            wire.PolicySettings.for_scenario("relay_rush", **bad)
    assert wire.PolicySettings.for_scenario("relay_rush", "full").max_tier == 0
    assert wire.PolicySettings.for_scenario("unknown_scenario").max_tier == 0
    assert wire.PolicySettings.for_scenario("conflict", clear_wire=True).clear_wire == 1


@pytest.mark.parametrize("build", [
    lambda: wire.WireRow("R01", 0, "tripwire", "roadblock", "cand_1_2", "sentry_team", "defend"),
    lambda: wire.WireRow("r01", 4, "tripwire", "roadblock", "cand_1_2", "sentry_team", "defend"),
    lambda: wire.WireRow("r01", "0", "tripwire", "roadblock", "cand_1_2", "sentry_team", "defend"),
    lambda: wire.WireRow("r01", True, "tripwire", "roadblock", "cand_1_2", "sentry_team", "defend"),
    lambda: wire.WireRow("r01", 0, "Tripwire", "roadblock", "cand_1_2", "sentry_team", "defend"),
    lambda: wire.WireRow("r01", 0, "tripwire", "roadblock", "cand_1_2", "sentry_team", "charge"),
    lambda: wire.WireRow("r01", 0, "tripwire", "roadblock", "ab", "sentry_team", "defend"),
    lambda: wire.WireRow("r01", 0, "tripwire", "roadblock", "cand_1_2", "sentry_team", "defend", alt1="x"),
    lambda: wire.WireRow("r01", 0, "tripwire", "roadblock", "cand_1_2", "sentry_team", "patrol", wps=("cand_1_2",) * 7),
    lambda: wire.WireRow("r01", 0, "tripwire", "roadblock", "cand_1_2", "sentry_team", "patrol", wps=("cand_1_2", "")),
    lambda: wire.WirePlan("7a6b5c4d3e2f4a1b9c8d7e6f5a4b3c2d", 1, "base_hqnorth", "", "t", "opening", (), 2),
    lambda: wire.WirePlan("7a6b5c4d3e2f4a1b9c8d7e6f5a4b3c2d", 1, "base_hqnorth", "", "t", "opening",
                          tuple(plan_rows_11()[0] for _ in range(2)), 4),
    lambda: wire.WirePlan("7a6b5c4d3e2f4a1b9c8d7e6f5a4b3c2d", 1, "base_hqnorth", "", "t", "opening",
                          tuple(wire.WireRow(f"r{index:02d}", 0, "depth", "reserve", "cand_1_2", "sentry_team", "defend")
                                for index in range(25)), 50),
    lambda: wire.WirePlan("7a6b5c4d3e2f4a1b9c8d7e6f5a4b3c2d", 1, "base_hqnorth", "", "t", "opening", plan_rows_11(), 61),
    lambda: wire.WirePlan("7a6b5c4d3e2f4a1b9c8d7e6f5a4b3c2d", 1, "base_hqnorth", "", "t", "opening", plan_rows_11(), 0),
    lambda: wire.WirePlan("7a6b5c4d3e2f4a1b9c8d7e6f5a4b3c2d", -1, "base_hqnorth", "", "t", "opening", plan_rows_11(), 10),
    lambda: wire.WirePlan("7a6b5c4d3e2f4a1b9c8d7e6f5a4b3c2d", 1, "", "", "t", "opening", plan_rows_11(), 10),
    lambda: wire.WirePlan("7a6b5c4d3e2f4a1b9c8d7e6f5a4b3c2d", 1, "base_hqnorth", "", "t", "surprise", plan_rows_11(), 10),
    lambda: wire.WirePlan("not_a_plan_id", 1, "base_hqnorth", "", "t", "opening", plan_rows_11(), 10),
    lambda: wire.Zone("minefield", 1.0, 2.0, 10),
    lambda: wire.Zone("keep_clear", 1.0, 2.0, 0),
    lambda: wire.Zone("keep_clear", 1.0, 2.0, 5001),
    lambda: wire.Probe("cand_1_2", 1.0, 2.0, "spawn", 0),
    lambda: wire.Probe("x", 1.0, 2.0, "post", 0),
    lambda: wire.Probe("cand_1_2", 1.0, 2.0, "hold", -1),
])
def test_builder_values_refuse_what_core_would_reject(build):
    with pytest.raises(ValueError):
        build()


def test_wire_values_accept_lists_and_keep_defaults():
    row = wire.WireRow("v1", 3, "vehicle", "utility_vehicle", "park_1650_5723", "utility_light", "park")
    assert row.alt1 == "" and row.alt2 == "" and row.wps == ()
    patrol = wire.WireRow("r09", 2, "depth", "patrol", "cand_1_2", "light_fire_team", "patrol", wps=["cand_1_2", "cand_3_4"])
    assert patrol.wps == ("cand_1_2", "cand_3_4") and hash(patrol)
    plan = wire.WirePlan("7a6b5c4d3e2f4a1b9c8d7e6f5a4b3c2d", 1, "base_hqnorth", "", "t", "operator", [row, patrol], 4)
    assert isinstance(plan.rows, tuple)


def test_operations_need_a_header_a_revision_and_an_operation_id():
    header = wire.sync_header(SESSION, 4, want_facts=False, sites=True)
    plan = plan_11()
    with pytest.raises(ValueError):
        wire.plan_operation(header, 0, "9d2179b148a8442da72688defad1f0c9", plan)
    with pytest.raises(ValueError):
        wire.plan_operation(header, 2, "", plan)
    with pytest.raises(ValueError):
        wire.plan_operation({"version": 1}, 2, "9d2179b148a8442da72688defad1f0c9", plan)
    with pytest.raises(ValueError):
        wire.plan_operation({**header, "version": True}, 2, "9d2179b148a8442da72688defad1f0c9", plan)
    with pytest.raises(ValueError):
        wire.plan_operation({**header, "sites": True}, 2, "9d2179b148a8442da72688defad1f0c9", plan)
    with pytest.raises(ValueError):
        wire.policy_operation(header, 2, "9d2179b148a8442da72688defad1f0c9", wire.PolicySettings(), [object()])
    with pytest.raises(ValueError):
        wire.policy_operation(header, 2, "9d2179b148a8442da72688defad1f0c9", wire.PolicySettings(),
                              [wire.Zone("keep_clear", 1.0, 1.0, 1)] * 65)
    # An operation is always built from the header fields only: a previous operation passed as the
    # header cannot leak its members into the next one.
    previous, _ = wire.plan_operation(header, 2, "9d2179b148a8442da72688defad1f0c9", plan)
    stand_down = wire.simple_operation(previous, 3, "0a1b2c3d4e5f60718293a4b5c6d7e8f9", "stand_down")
    assert set(stand_down) == set(header) and stand_down["action"] == "stand_down" and stand_down["sites"] == 1


@pytest.mark.parametrize("call", [
    lambda: wire.sync_header("short", 0, want_facts=False, sites=False),
    lambda: wire.sync_header(SESSION, -1, want_facts=False, sites=False),
    lambda: wire.sync_header(SESSION, 2**31, want_facts=False, sites=False),
    lambda: wire.sites_reply(-2, 0, []),
    lambda: wire.sites_reply(1025, 0, []),
    lambda: wire.sites_reply(-1, 1, []),
    lambda: wire.sites_reply(-1, 0, [wire.Probe("cand_1_2", 1.0, 2.0, "post", 0)]),
    lambda: wire.sites_reply(-1, 1, [wire.Probe("cand_1_2", 1.0, 2.0, "post", 0)] * 2),
    lambda: wire.sites_reply(-1, 1, [wire.Probe(f"cand_{index}_2", 1.0, 2.0, "post", 0) for index in range(25)]),
])
def test_header_and_sites_reply_refuse_values_outside_the_contract(call):
    with pytest.raises(ValueError):
        call()


def test_builders_are_pure_and_repeatable():
    header = wire.sync_header(SESSION, 3, want_facts=True, sites=True)
    first = wire.plan_operation(header, 4, "9d2179b148a8442da72688defad1f0c9", plan_11())
    second = wire.plan_operation(dict(header), 4, "9d2179b148a8442da72688defad1f0c9", plan_11())
    assert ordered(first) == ordered(second)


def test_query_flag_counts_only_as_exactly_one_value_of_1():
    assert wire.QUERY_FLAG == wire.HELLO_KEY == "core_runtime_v1"
    assert wire.is_flagged(["1"])
    for values in ([], ["0"], ["true"], ["1", "1"], ["1", "0"]):
        assert not wire.is_flagged(values)


# ── Schema guards ──

def _models():
    return [value for value in vars(wire).values()
            if isinstance(value, type) and issubclass(value, BaseModel) and value.__module__ == wire.__name__
            and not value.__name__.startswith("_")]


def _annotation_parts(annotation):
    yield annotation
    for argument in typing.get_args(annotation):
        yield from _annotation_parts(argument)


def test_codes_are_pattern_strings_never_closed_sets():
    for model in _models():
        for name, info in model.model_fields.items():
            for part in _annotation_parts(info.annotation):
                assert typing.get_origin(part) is not typing.Literal, f"{model.__name__}.{name} uses Literal"


def test_every_inbound_list_is_bounded():
    for model in _models():
        for name, info in model.model_fields.items():
            if any(typing.get_origin(part) is list for part in _annotation_parts(info.annotation)):
                assert any(getattr(item, "max_length", None) for item in info.metadata), f"{model.__name__}.{name}"


def test_every_inbound_model_is_strict_and_ignores_unknown_keys():
    for model in _models():
        assert model.model_config.get("strict") is True
        assert model.model_config.get("extra") == "ignore"
        assert model.model_config.get("allow_inf_nan") is False


def test_no_model_carries_a_player_identity():
    for model in _models():
        for name in model.model_fields:
            lowered = name.lower()
            assert not any(part in lowered for part in ("name", "player_id", "uid", "steam", "identity", "ip_", "address"))
            if lowered.startswith("player") or lowered.endswith("player"):
                assert name in {"player_faction", "player_downs", "player", "player_hurt", "kills_player"}, name
    # Positions only for sites, tombstones and probe verdicts, never for people.
    positioned = {model.__name__ for model in _models() if "x" in model.model_fields}
    assert positioned == {"Tombstone", "SiteRow"}


def test_module_has_no_model_network_or_clock_dependency():
    source = Path(wire.__file__).read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= {"__future__", "math", "re", "dataclasses", "typing", "pydantic"}, imported
    code = ("import sys, opening_wire; "
            "print(sorted(m for m in sys.modules if m.split('.')[0] in "
            "{'langchain_core','langchain_openai','langchain_anthropic','langchain_ollama','agents','server','httpx','socket'}))")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                            cwd=Path(wire.__file__).parent)
    assert result.stdout.strip() in ("[]", "['socket']"), result.stdout


# ── Builder output against Core's own static checks (an independent oracle) ──
# A Python port of the inbound checks of the staged Core 1.0.15 (GM_OpeningWireCheck in
# GM_OpeningSyncWire.c, GM_PolicyState.CheckZones and GM_CoreRuntime.ValidatePlan with its row
# rules IsValidOrder, AreValidWaypoints and AreValidAlternates). It is written from the game
# source, not from this module, so the builders are held to what the game actually accepts.
# World-dependent checks (verdicts, the forces Core lists, the policy keeper) are assumed to
# pass: keeper "full" and every site answered as usable.

def _core_is_word(value, low, high):
    return isinstance(value, str) and low <= len(value) <= high and all(
        "a" <= c <= "z" or "0" <= c <= "9" or c == "_" for c in value)


def _core_is_site_id(value):
    return _core_is_word(value, 3, 40)


def _core_is_code(value):
    return _core_is_word(value, 0, 40)


def _core_is_hex32(value):
    return isinstance(value, str) and len(value) == 32 and all("0" <= c <= "9" or "a" <= c <= "f" for c in value)


def _core_is_session_id(value):
    return isinstance(value, str) and 8 <= len(value) <= 64 and all(
        c.isascii() and (c.isalnum() or c in "_-") for c in value)


def _core_is_row_id(value):
    return (isinstance(value, str) and 2 <= len(value) <= 8 and "a" <= value[0] <= "z"
            and all("a" <= c <= "z" or "0" <= c <= "9" for c in value[1:]))


def _core_parse_tier(value):
    return ord(value) - 48 if isinstance(value, str) and len(value) == 1 and "0" <= value <= "3" else -1


def _core_parse_decimal1(value):
    if not 1 <= len(value) <= 9:
        return None
    index, negative = 0, False
    if value[0] == "-":
        negative, index = True, 1
    digits = whole = 0
    while index < len(value) and "0" <= value[index] <= "9":
        whole = whole * 10 + ord(value[index]) - 48
        digits += 1
        index += 1
        if digits > 6:
            return None
    if digits < 1:
        return None
    tenths = 0
    if index < len(value):
        if value[index] != "." or index + 2 != len(value) or not "0" <= value[index + 1] <= "9":
            return None
        tenths = ord(value[index + 1]) - 48
    result = whole + tenths / 10.0
    return -result if negative else result


def _core_parse_xz(value):
    if not isinstance(value, str) or not 3 <= len(value) <= 19:
        return None
    comma = value.find(",")
    if comma < 1 or comma >= len(value) - 1 or "," in value[comma + 1:]:
        return None
    x, z = _core_parse_decimal1(value[:comma]), _core_parse_decimal1(value[comma + 1:])
    if x is None or z is None or abs(x) > 100000 or abs(z) > 100000:
        return None
    return x, z


def _core_parse_radius(value, allow_zero):
    if not isinstance(value, str) or not 1 <= len(value) <= 4 or not all("0" <= c <= "9" for c in value):
        return -1
    result = int(value)
    if result > 5000 or (result == 0 and not allow_zero):
        return -1
    return result


def _core_valid_probe(probe):
    return (_core_is_site_id(probe["site_id"]) and _core_parse_xz(probe["pos"]) is not None
            and probe["use"] in ("post", "hold", "vehicle", "waypoint") and _core_parse_radius(probe["r"], True) >= 0)


def _core_valid_zone(zone):
    return (_core_is_code(zone["kind"]) and zone["kind"] != "" and _core_parse_xz(zone["pos"]) is not None
            and _core_parse_radius(zone["r"], False) > 0)


def _core_header_ok(sync):
    return (sync["version"] == 1 and _core_is_session_id(sync["session_id"]) and sync["outcome_ack"] >= 0
            and sync["want_facts"] in (0, 1) and sync["sites"] in (0, 1))


def _core_operation_ok(sync):
    return _core_header_ok(sync) and sync["revision"] >= 1 and _core_is_hex32(sync["operation_id"])


def _core_policy_reason(sync, zones):
    """'' when Core accepts the policy operation, else its reason (ApplyPolicyOp, CheckZones)."""
    if not _core_is_hex32(sync["policy_id"]):
        return "malformed"
    if len(zones) > 64 or sync["zones"] != len(zones) or not all(_core_valid_zone(zone) for zone in zones):
        return "bad_zones"
    return ""


def _core_row_order_ok(row):
    vehicle = row["force"] == "utility_light"
    if row["order"] in ("defend", "observe"):
        return not vehicle
    if row["order"] in ("patrol", "park"):
        return (row["order"] == "park") == vehicle
    return False


def _core_row_waypoints_ok(row):
    legs, ended = 0, False
    for index in range(1, 7):
        leg = row[f"wp{index}"]
        if leg == "":
            ended = True
            continue
        if ended or not _core_is_site_id(leg):
            return False
        legs += 1
    return 2 <= legs <= 6 if row["order"] == "patrol" else legs == 0


def _core_row_alternates_ok(row):
    if row["alt1"] == "" and row["alt2"] == "":
        return True
    if row["alt1"] == "" or row["alt1"] == row["site_id"] or not _core_is_site_id(row["alt1"]):
        return False
    if row["alt2"] == "":
        return True
    return row["alt2"] not in (row["site_id"], row["alt1"]) and _core_is_site_id(row["alt2"])


def _core_plan_reason(sync, rows):
    """'' when the static part of Core's ValidatePlan accepts the plan, else its first reason."""
    if (not _core_is_hex32(sync["plan_id"]) or sync["rows"] < 1 or sync["rows"] != len(rows)
            or sync["census_digest"] < 0 or sync["soldiers"] < 0):
        return "malformed"
    for name in ("us_hq", "objective_site"):
        if sync[name] != "" and not _core_is_site_id(sync[name]):
            return "malformed"
    if not _core_is_code(sync["theme"]) or not _core_is_code(sync["episode_kind"]):
        return "malformed"
    seen = set()
    for row in rows:
        if not _core_is_row_id(row["row"]) or row["row"] in seen:
            return "malformed"
        seen.add(row["row"])
        if not all(_core_is_code(row[name]) for name in ("beat", "role", "force", "order")):
            return "malformed"
    if sync["us_hq"] == "":
        return "draw_mismatch"
    for reason, check in (("too_many_rows", lambda: len(rows) <= 24),
                          ("unknown_site", lambda: all(_core_is_site_id(row["site_id"]) for row in rows)),
                          ("unknown_force", lambda: all(row["force"] in wire.FORCES for row in rows)),
                          ("bad_tier", lambda: all(_core_parse_tier(row["tier"]) >= 0 for row in rows)),
                          ("bad_order", lambda: all(_core_row_order_ok(row) for row in rows)),
                          ("bad_waypoints", lambda: all(_core_row_waypoints_ok(row) for row in rows)),
                          ("bad_alternate", lambda: all(_core_row_alternates_ok(row) for row in rows)),
                          ("too_many_soldiers", lambda: sync["soldiers"] <= 60)):
        if not check():
            return reason
    return ""


def test_core_oracle_accepts_the_contract_examples_and_refuses_known_bad_rows():
    policy = load(POLICY_REPLY)
    assert _core_operation_ok(policy["core_opening_sync"])
    assert _core_policy_reason(policy["core_opening_sync"], policy["core_opening_zones"]) == ""
    plan = load(PLAN_REPLY)
    assert _core_operation_ok(plan["core_opening_sync"])
    assert _core_plan_reason(plan["core_opening_sync"], plan["core_opening_rows"]) == ""
    rows = load(PLAN_ROWS_4_4)
    assert all(_core_row_order_ok(row) and _core_row_waypoints_ok(row) and _core_row_alternates_ok(row) for row in rows)
    assert all(_core_valid_probe(probe) for probe in load(SITES_REPLY_PROBES_5_4)["probes"])
    # The oracle is not vacuous: it refuses each shape the builders must never produce.
    assert not _core_row_waypoints_ok(dict(rows[1], wp2="", wp3=""))
    assert not _core_row_waypoints_ok(dict(rows[1], wp2=""))
    assert not _core_row_waypoints_ok(dict(rows[0], wp1="cand_1_2"))
    assert not _core_row_order_ok(dict(rows[0], order="park"))
    assert not _core_row_alternates_ok(dict(rows[0], alt1="", alt2="cand_1721_5672"))
    assert not _core_row_alternates_ok(dict(rows[0], alt1=rows[0]["site_id"]))
    assert _core_parse_xz("100000.0,-100000.0") == (100000.0, -100000.0)
    for bad in ("100000.1,0", "1,2,3", "1.25,2", "1e3,2", ",2", "1,", "-,1", "1234567,1"):
        assert _core_parse_xz(bad) is None, bad
    assert _core_parse_radius("0", False) == -1 and _core_parse_radius("5001", True) == -1


def _random_row(generator, index):
    sites = [f"cand_{generator.randrange(0, 13000)}_{index}_{slot}" for slot in range(9)]
    if generator.random() < 0.1:
        force, order, beat, role = "utility_light", "park", "vehicle", "utility_vehicle"
    else:
        force = generator.choice(sorted(wire.FORCES - {"utility_light"}))
        order = generator.choice(["defend", "patrol", "observe"])
        beat = generator.choice(sorted(wire.BEATS))
        role = generator.choice(sorted(wire.ROLES))
    wps = tuple(sites[3:3 + generator.randrange(2, 7)]) if order == "patrol" else ()
    alternates = generator.randrange(0, 3)
    return wire.WireRow(f"r{index:02d}", generator.randrange(0, 4), beat, role, sites[0], force, order,
                        alt1=sites[1] if alternates >= 1 else "", alt2=sites[2] if alternates == 2 else "", wps=wps)


def test_random_builder_output_passes_cores_own_checks():
    generator = random.Random(20261130)
    for trial in range(300):
        header = wire.sync_header(SESSION, generator.randrange(0, 2**31), want_facts=generator.random() < 0.5,
                                  sites=generator.random() < 0.5)
        assert _core_header_ok(header) and header["revision"] == 0 and header["operation_id"] == ""
        zones = [wire.Zone(generator.choice(["keep_clear", "no_vehicle"]), generator.uniform(-100000, 100000),
                           generator.uniform(-100000, 100000), generator.randrange(1, 5001))
                 for _ in range(generator.randrange(0, 65))]
        sync, rows = wire.policy_operation(header, trial + 1, f"{trial:032x}", wire.PolicySettings(), zones)
        assert _core_operation_ok(sync) and _core_policy_reason(sync, rows) == "", (trial, sync, rows)
        plan_rows = tuple(_random_row(generator, index) for index in range(1, generator.randrange(2, 26)))
        plan = wire.WirePlan(f"{trial + 7:032x}", generator.randrange(0, 2**31), "base_hqnorth",
                             generator.choice(["", "base_longhill"]), f"theme_{trial}",
                             generator.choice(sorted(wire.EPISODE_KINDS)), plan_rows, generator.randrange(1, 61))
        sync, rows = wire.plan_operation(header, trial + 1, f"{trial + 1:032x}", plan)
        assert _core_operation_ok(sync) and _core_plan_reason(sync, rows) == "", (trial, sync, rows)
        uses = sorted(wire.PROBE_USES)
        probes = []
        for index in range(generator.randrange(0, 25)):
            use = uses[index % 4]
            probes.append(wire.Probe(f"cand_{index}_{trial}", generator.uniform(-100000, 100000),
                                     generator.uniform(-100000, 100000), use,
                                     generator.randrange(0, 5001) if use == "hold" else 0))
        reply = wire.sites_reply(generator.randrange(-1, 1025), trial + 1 if probes else 0, probes)
        assert all(_core_valid_probe(probe) for probe in reply["probes"])
        for probe, built in zip(probes, reply["probes"]):
            x, z = _core_parse_xz(built["pos"])
            assert abs(x - probe.x) <= 0.05 + 1e-6 and abs(z - probe.z) <= 0.05 + 1e-6
            assert _core_parse_radius(built["r"], True) == probe.r


# ── Plan rows Core would reject statically are refused at build time ──

def _row(**changes):
    values = dict(row="r01", tier=0, beat="tripwire", role="roadblock", site_id="cand_1650_5723",
                  force="sentry_team", order="defend")
    values.update(changes)
    return wire.WireRow(**values)


@pytest.mark.parametrize(("changes", "core_reason"), [
    ({"order": "patrol"}, "bad_waypoints"),                                               # a patrol without legs
    ({"order": "patrol", "wps": ("cand_1_2",)}, "bad_waypoints"),                         # one leg
    ({"wps": ("cand_1_2", "cand_3_4")}, "bad_waypoints"),                                 # legs on a defend row
    ({"order": "observe", "wps": ("cand_1_2", "cand_3_4")}, "bad_waypoints"),
    ({"order": "park"}, "bad_order"),                                                     # park without the vehicle
    ({"force": "utility_light"}, "bad_order"),                                            # the vehicle defending
    ({"force": "utility_light", "order": "patrol", "wps": ("cand_1_2", "cand_3_4")}, "bad_order"),
    ({"alt2": "cand_1721_5672"}, "bad_alternate"),                                        # alt2 without alt1
    ({"alt1": "cand_1650_5723"}, "bad_alternate"),                                        # alt1 is the site
    ({"alt1": "cand_1721_5672", "alt2": "cand_1650_5723"}, "bad_alternate"),              # alt2 is the site
    ({"alt1": "cand_1721_5672", "alt2": "cand_1721_5672"}, "bad_alternate"),              # alt2 is alt1
    ({"force": ""}, "unknown_force"),
    ({"force": "tank_platoon"}, "unknown_force"),
    ({"beat": "flank"}, None),
    ({"role": "sniper_nest"}, None),
])
def test_rows_core_rejects_statically_are_refused(changes, core_reason):
    with pytest.raises(ValueError):
        _row(**changes)
    if core_reason:
        shape = {"row": "r01", "tier": "0", "beat": "tripwire", "role": "roadblock", "site_id": "cand_1650_5723",
                 "force": "sentry_team", "order": "defend", "alt1": "", "alt2": "",
                 **{f"wp{index}": "" for index in range(1, 7)}}
        for name, value in changes.items():
            if name == "wps":
                shape.update({f"wp{index}": leg for index, leg in enumerate(value, 1)})
            else:
                shape[name] = value
        sync = {"plan_id": "7a6b5c4d3e2f4a1b9c8d7e6f5a4b3c2d", "rows": 1, "census_digest": 1, "soldiers": 2,
                "us_hq": "base_hqnorth", "objective_site": "", "theme": "t", "episode_kind": "opening"}
        assert _core_plan_reason(sync, [shape]) == core_reason


def test_rows_core_accepts_are_built():
    assert _row(force="utility_light", order="park", beat="vehicle", role="utility_vehicle").wire()["order"] == "park"
    assert _row(order="patrol", wps=("cand_1_2", "cand_3_4")).wire()["wp2"] == "cand_3_4"
    six = _row(order="patrol", wps=tuple(f"cand_{index}_1" for index in range(6))).wire()
    assert six["wp6"] == "cand_5_1"
    assert _row(order="patrol", wps=("cand_1650_5723", "cand_3_4")).wps[0] == "cand_1650_5723"   # site as first leg (4.4 r07)
    alternates = _row(alt1="cand_1721_5672", alt2="cand_1800_5600").wire()
    assert (alternates["alt1"], alternates["alt2"]) == ("cand_1721_5672", "cand_1800_5600")
    assert _row(order="observe").wire()["order"] == "observe"
    assert _row(force="sniper_team").force == "sniper_team"


def test_probe_radius_is_zero_except_for_a_hold():
    assert wire.Probe("obj_e_1716_1271", 1715.8, 1271.3, "hold", 30).wire()["r"] == "30"
    assert wire.Probe("obj_e_1716_1271", 1715.8, 1271.3, "hold", 0).wire()["r"] == "0"
    for use in ("post", "vehicle", "waypoint"):
        assert wire.Probe("cand_1_2", 1.0, 2.0, use, 0).wire()["r"] == "0"
        with pytest.raises(ValueError):
            wire.Probe("cand_1_2", 1.0, 2.0, use, 30)


# ── Long ids as Core builds them from an Enforce Script string ──

def _core_sanitize_and_shorten(raw: str) -> str:
    """Port of GM_SiteCensus.SanitizeId and ShortenId: ToLower (ASCII letters only, string.c:310),
    then every byte outside a-z and 0-9 becomes "_"; above 40 characters the first 34, "_" and
    Hex5(GM_Fold.Fold(id))."""
    data = raw.encode("utf-8", "surrogatepass")
    lowered = bytes(code + 32 if 65 <= code <= 90 else code for code in data)
    text = "".join(chr(code) if 48 <= code <= 57 or 97 <= code <= 122 else "_" for code in lowered)
    if len(text) <= 40:
        return text
    value = wire.fold(text) % 1048576
    digits = ""
    for _ in range(5):
        digits = "0123456789abcdef"[value % 16] + digits
        value //= 16
    return text[:34] + "_" + digits


@pytest.mark.parametrize(("raw", "expected"), [
    ("base_Château", "base_ch__teau"),                     # one "_" per UTF-8 byte, as Core does
    ("post_Kill", "post____ill"),                           # the Kelvin sign is not the ASCII letter k
    ("base_İstanbul", "base___stanbul"),
    ("sop_" + "é" * 20, "sop________________________________7108a"),
])
def test_long_id_of_non_ascii_input_matches_core(raw, expected):
    assert wire.long_id(raw) == expected == _core_sanitize_and_shorten(raw)


def test_long_id_agrees_with_the_core_port_on_random_text():
    generator = random.Random(5)
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.- éÉKİß/"
    for _ in range(3000):
        raw = "".join(generator.choice(alphabet) for _ in range(generator.randrange(0, 90)))
        assert wire.long_id(raw) == _core_sanitize_and_shorten(raw), ascii(raw)
    for raw, expected in LONG_ID_VECTORS:
        assert _core_sanitize_and_shorten(raw) == expected


# ── Pinned edges that other packages build on ──

@pytest.mark.parametrize("offset", [0, 1024, 1025, 1_048_576])
def test_e5_sites_frame_accepts_the_full_verdict_cursor(offset):
    frame = load(SITES_VERDICTS_11)
    parsed = wire.parse_sites_frame(dict(frame, offset=offset))
    assert parsed is not None and parsed.offset == offset


def test_e5_keeps_the_enumerated_cap_and_header_sentinel_separate():
    frame = load(SITES_PAGE_11)
    assert wire.parse_sites_frame(dict(frame, offset=1_048_577)) is None
    assert wire.parse_sites_frame(dict(frame, enumerated=1025)) is None
    assert wire.parse_sites_frame(dict(frame, offset=-1, sites=[])) is not None
    assert wire.parse_sites_frame(dict(frame, offset=-1)) is None
    with pytest.raises(ValueError):
        wire.sites_reply(1025, 0, [])  # 5.4 only requests enumerated rows


def test_census_digest_matches_cores_ascii_order_with_prefixes():
    # GM_SiteCensus.CompareAscii: code by code, then the shorter id first.
    rows = [("base_hq", "base"), ("base_hq_2", "base"), ("base_hq2", "base"), ("base_h", "base")]
    expected = "".join(f"{site}:base\n" for site in ("base_h", "base_hq", "base_hq2", "base_hq_2"))
    assert wire.census_digest(rows) == wire.fold(expected)
