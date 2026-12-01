#!/usr/bin/env python3
"""Evaluate the opening policy offline: replay determinism, constraint audit, variety floors and logged outcomes.

Inputs are the learner's own files: a decision frames file (``frames-<terrain>-<scenario>.json`` from
``GODMODE_STATE_DIR/opening_state``) and, optionally, an admin export from the Readiness pane (aggregates only).
The loaders accept an allow-list of keys with integer numbers and pattern-checked strings, so a player position,
id or name has nowhere to hide; any other content is refused without echoing it.

1. **Replay**: every recorded draw is recomputed from the stored integer weights, remaining mass and hash parts
   and must give the recorded choice (the arm, then each slot's site).
2. **Constraint audit** (``--audit``, needs ``opening_planner``): ``check_plan`` over ``--seeds`` episode
   indexes per (scenario, draw) with the atlas seed data as the usable set; violations must be 0.
3. **Variety floors** (with ``--audit``): per (scenario, draw) over ``--variety-seeds`` seeds, distinct tier 0
   layouts (12 on Everon, 8 on Arland and Relay Rush), mean pairwise first-contact displacement of at least
   150 m, and at least min(2, open exits) axes.
4. **Logged outcomes** per arm with the sample count beside every estimate, labelled
   ``evidence_scope: logged_outcomes`` (logged play on small servers is not a controlled experiment).

No model client is constructed and nothing leaves the machine.
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import re
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "middleware"))
from opening_learner import (EXPORT_SCHEMA, FRAMES_SCHEMA, KIND_EXPORT, KIND_FRAMES, ONE, OpeningLearner,   # noqa: E402
                             FRAME_SLOTS_MAX, decode_frames, frame_plan_digest, wire_plan_signature,
                             exp2_fixed as _learner_exp2, u64 as _pinned_u64)
from opening_wire import POST_REASONS  # noqa: E402

SCHEMA = 1
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_FRAMES = 256
FLOORS = {"ai_war_everon": 12, "conflict": 8, "relay_rush": 8}
DISPLACEMENT_FLOOR_M = 150.0
SCENARIO_TERRAIN = {"ai_war_everon": "everon", "relay_rush": "everon", "conflict": "arland"}

_CODE = re.compile(r"^[a-z0-9_]{0,40}$")
_SITE = re.compile(r"^[a-z0-9_]{3,40}$")
_ROW = re.compile(r"^[a-z][a-z0-9]{1,7}$")
_DRAW = re.compile(r"^[A-Za-z0-9_]{1,24}$")
_HEX = re.compile(r"^[0-9a-f]{0,64}$")
_PART = re.compile(r"^[A-Za-z0-9_.:-]{0,64}$")
_ATLAS_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,96}$")
_BIN = re.compile(r"^[A-Za-z0-9]{1,40}:[0-9]{1,5}$")
_SESSION_KEY = re.compile(r"^(?:s[0-9a-f]{12})?$")
_SOURCES = ("rules", "model", "operator", "fallback")
_FORBIDDEN = re.compile(r"player|steam|uid|guid|identity|platform|name|position|coord", re.IGNORECASE)
_LONG_NUMBER = re.compile(r"[0-9]{15}")        # a Steam id has 17 digits; no site, arm or session id has 15 in a row


# ── Loaders (allow-list, integers only) ──

def _refuse(what: str):
    raise ValueError(f"Unexpected {what} in opening evaluation data")


def _keys(value, required, optional=()) -> dict:
    if not isinstance(value, dict) or not set(required) <= value.keys() <= set(required) | set(optional):
        _refuse("fields")
    return value


def _int(value, low=-(1 << 53) + 1, high=(1 << 53) - 1) -> int:
    if type(value) is not int or not low <= value <= high:
        _refuse("number")
    return value


def _text(value, pattern: re.Pattern) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value) or _FORBIDDEN.search(value):
        _refuse("text")
    if pattern is not _HEX and _LONG_NUMBER.search(value):
        _refuse("text")
    return value


def _key(value, pattern: re.Pattern) -> str:
    return _text(value, pattern)


def _ints(value, length=None, low=-(1 << 53) + 1, high=(1 << 53) - 1) -> list:
    if not isinstance(value, list) or (length is not None and len(value) != length):
        _refuse("list")
    return [_int(v, low, high) for v in value]


def _parts(value, depth=0):
    if depth > 4:
        _refuse("hash parts")
    if isinstance(value, list):
        if len(value) > 8:
            _refuse("hash parts")
        return [_parts(v, depth + 1) for v in value]
    if type(value) is int:
        return _int(value)
    return _text(value, _PART)


def _frame(item: dict) -> dict:
    _keys(item, ("v", "s", "seq", "draw", "plan_id", "kind", "source", "ub", "seed", "attempt", "sig", "arm", "slots",
                 "truncated", "rows"), ("out", "daypart", "plan_digest", "objective_site", "wire_rows"))
    if item.get("daypart", "") not in ("", "day", "night", "twilight"):
        _refuse("daypart")
    _int(item["v"], 1, 1)
    _text(item["s"], _SESSION_KEY)
    _int(item["seq"], -1, 1 << 31)
    _text(item["draw"], _DRAW)
    _text(item["plan_id"], _HEX)
    _text(item["kind"], _CODE)
    if item["source"] not in _SOURCES:
        _refuse("source")
    _int(item["ub"], -1, 3)
    _parts(item["seed"])
    _int(item["attempt"], 0, 64)
    _text(item["sig"], re.compile(r"^[A-Za-z0-9_:-]{0,128}$"))
    if "plan_digest" in item:
        # Like a typed plan id, a digest may have a long run of decimal digits.
        if len(_text(item["plan_digest"], _HEX)) != 32:
            _refuse("text")
    _int(item["truncated"], 0, 64)
    arm = _keys(item["arm"], ("chosen", "eligible"), ("factors", "m0", "parts"))
    _text(arm["chosen"], _CODE)
    if "factors" in arm:
        if not isinstance(arm["factors"], list) or len(arm["factors"]) != 3:
            _refuse("factors")
        for value in arm["factors"]:
            _text(value, _CODE)
    if "m0" in arm:
        _int(arm["m0"], 0, ONE)
    if "parts" in arm:
        _parts(arm["parts"])
    if not isinstance(arm["eligible"], list) or len(arm["eligible"]) > 16:
        _refuse("arms")
    for row in arm["eligible"]:
        if not isinstance(row, list) or len(row) != 3:
            _refuse("arm row")
        _text(row[0], _CODE)
        _int(row[1], -(1 << 20), 1 << 20)
        _int(row[2], 0, ONE)
    if not isinstance(item["slots"], list) or len(item["slots"]) > FRAME_SLOTS_MAX:
        _refuse("slots")
    for slot in item["slots"]:
        _keys(slot, ("row", "beat", "tier", "role", "parts", "c", "rest", "chosen"))
        _text(slot["row"], re.compile(r"^(?:[a-z][a-z0-9]{1,7})?$"))
        _text(slot["beat"], _CODE)
        _int(slot["tier"], 0, 3)
        _text(slot["role"], _CODE)
        _parts(slot["parts"])
        if not isinstance(slot["c"], list) or len(slot["c"]) > 16:
            _refuse("candidates")
        for cand in slot["c"]:
            if not isinstance(cand, list) or len(cand) not in (3, 4):
                _refuse("candidate")
            _int(cand[0], 0, 1 << 20)
            _int(cand[1], -(1 << 24), 1 << 24)
            _int(cand[2], 0)
            if len(cand) == 4:
                _int(cand[3], 0)
        _int(slot["rest"], 0)
        _int(slot["chosen"], -1, 1 << 20)
    if not isinstance(item["rows"], list) or len(item["rows"]) > 24:
        _refuse("rows")
    for row in item["rows"]:
        if not isinstance(row, list) or len(row) != 6:
            _refuse("row")
        _text(row[0], _ROW)
        _int(row[1], 0, 3)
        _text(row[2], _CODE)
        _text(row[3], _CODE)
        _int(row[4], 0, 1 << 20)
        _text(row[5], _CODE)
    if "out" in item:
        out = _keys(item["out"], ("obs", "reward", "source"))
        if out["obs"] not in ("episode", "bounce", "none") or out["source"] not in _SOURCES:
            _refuse("outcome")
        _int(out["reward"], -1, ONE)
    return item


def load_frames(value) -> tuple[str, str, list[dict]]:
    """A learner frames file: (terrain, scenario, decoded frames)."""
    doc = _keys(value, ("schema_version", "kind", "terrain", "scenario", "ids", "frames"))
    if doc["kind"] != KIND_FRAMES or type(doc["schema_version"]) is not int or doc["schema_version"] != FRAMES_SCHEMA:
        _refuse("schema")
    terrain, scenario = _text(doc["terrain"], _SITE), _text(doc["scenario"], _SITE)
    if SCENARIO_TERRAIN.get(scenario) != terrain:
        _refuse("context")
    if not isinstance(doc["ids"], list) or len(doc["ids"]) > 1 << 16:
        _refuse("id table")
    for site in doc["ids"]:
        _text(site, _SITE)
    if not isinstance(doc["frames"], list) or len(doc["frames"]) > MAX_FRAMES:
        _refuse("frames")
    for item in doc["frames"]:
        _frame(item)
        for slot in item["slots"]:
            if any(c[0] >= len(doc["ids"]) for c in slot["c"]) or slot["chosen"] >= len(doc["ids"]):
                _refuse("id reference")
        if any(r[4] >= len(doc["ids"]) for r in item["rows"]):
            _refuse("id reference")
    return terrain, scenario, decode_frames(doc, terrain, scenario)


def _role_records(value) -> None:
    if not isinstance(value, dict):
        _refuse("roles")
    for role, rec in value.items():
        _key(role, _SITE if len(role) >= 3 else _CODE)
        _ints(rec, 14, 0, 65535)


def load_export(value) -> dict:
    """An admin export of the Readiness pane: aggregates only (no per-episode history)."""
    doc = _keys(value, ("schema_version", "kind", "terrain", "scenario", "reward_version", "generation", "atlas_digest",
                        "census_digest", "draws", "reliability", "population", "routes", "frames"))
    if doc["kind"] != KIND_EXPORT or type(doc["schema_version"]) is not int or doc["schema_version"] != EXPORT_SCHEMA:
        _refuse("schema")
    _text(doc["terrain"], _SITE)
    _text(doc["scenario"], _SITE)
    _int(doc["reward_version"], 1, 1 << 16)
    _int(doc["generation"], 0, 1 << 31)
    _text(doc["atlas_digest"], _HEX)
    _int(doc["census_digest"], 0, (1 << 31) - 1)
    if not isinstance(doc["draws"], dict):
        _refuse("draws")
    for draw, rec in doc["draws"].items():
        _key(draw, _DRAW)
        _keys(rec, ("factors", "arms", "sites", "bins", "governor"))
        _keys(rec["factors"], (), ("flavour", "axis", "objective"))
        for cells in rec["factors"].values():
            if not isinstance(cells, dict):
                _refuse("factor cells")
            for name, cell in cells.items():
                _key(name, _CODE)
                if not isinstance(cell, list) or len(cell) != 5:
                    _refuse("factor cell")
                _int(cell[0], 0)
                _int(cell[1])
                _ints(cell[2], 4)
                _ints(cell[3], 4)
                _int(cell[4], 0)
        if not isinstance(rec["arms"], dict):
            _refuse("arms")
        for arm, arm_rec in rec["arms"].items():
            _key(arm, _CODE)
            if not isinstance(arm_rec, list) or len(arm_rec) != 7:
                _refuse("arm record")
            _ints(arm_rec[:3])
            for text in arm_rec[3:6]:
                _text(text, _CODE)
            _int(arm_rec[6], 0, ONE)
        for table, pattern in (("sites", _SITE), ("bins", _BIN)):
            if not isinstance(rec[table], dict):
                _refuse(table)
            for name, entry in rec[table].items():
                _key(name, pattern)
                allowed = ("u", "roles", "p", "r") if table == "sites" else ("u", "roles")
                _keys(entry, ("u", "roles"), allowed)
                _int(entry["u"], -1)
                _role_records(entry["roles"])
                if "p" in entry:
                    _int(entry["p"], 0, 65535)
                if "r" in entry:
                    if not isinstance(entry["r"], dict):
                        _refuse("verdict counts")
                    for reason, count in entry["r"].items():
                        if not reason or reason not in POST_REASONS:
                            _refuse("reason")
                        _int(count, 0, 65535)
        if not isinstance(rec["governor"], dict):
            _refuse("governor")
        for band, gov in rec["governor"].items():
            _key(band, re.compile(r"^[0-3]$"))
            if not isinstance(gov, list) or len(gov) != 3:
                _refuse("governor record")
            _int(gov[0], 0, 2)
            _ints(gov[1])
            _int(gov[2], 0)
    if not isinstance(doc["reliability"], dict):
        _refuse("reliability")
    for atlas_id, rel in doc["reliability"].items():
        _key(atlas_id, _ATLAS_ID)
        if not isinstance(rel, list) or len(rel) != 9:
            _refuse("reliability record")
        _ints(rel[:8])
        _text(rel[8], _HEX)
    if not isinstance(doc["population"], dict):
        _refuse("population")
    for bucket, counts in doc["population"].items():
        _key(bucket, re.compile(r"^[0-3]$"))
        _ints(counts, 4, 0, 65535)
    if not isinstance(doc["routes"], dict):
        _refuse("routes")
    for route, rec in doc["routes"].items():
        _key(route, _SITE if len(route) >= 3 else _CODE)
        _ints(rec, 5)
    terrain, scenario, _ = load_frames(doc["frames"])
    if (terrain, scenario) != (doc["terrain"], doc["scenario"]):
        _refuse("export frame context")
    return doc


def read_json(path: Path):
    with path.open("rb") as source:
        data = source.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("Opening evaluation input is too large")
    def unique_object(items):
        obj = dict(items)
        if len(obj) != len(items):
            _refuse("duplicate field")
        return obj

    return json.loads(data, parse_float=lambda _text: _refuse("number"),
                      parse_constant=lambda _text: _refuse("number"), object_pairs_hook=unique_object)


# ── Replay ──

def _planner():
    try:
        import opening_planner
    except ImportError:
        return None
    return opening_planner


def _u64():
    planner = _planner()
    fn = getattr(planner, "u64", None) if planner is not None else None
    return fn if callable(fn) else _pinned_u64


def _slot_weight():
    """The site weight of a utility, exp2(utility / 128) (DESIGN.md 3.3): the planner's own function when it
    exposes one (``slot_weight`` or ``exp2_fixed``), so a replay checks the planner against itself."""
    planner = _planner()
    fn = getattr(planner, "slot_weight", None) if planner is not None else None
    if callable(fn):
        return fn
    exp2 = getattr(planner, "exp2_fixed", None) if planner is not None else None
    exp2 = exp2 if callable(exp2) else _learner_exp2
    return lambda utility: exp2(utility * ONE // 128)


def _tuple(value):
    """JSON lists back into the tuples the sampler hashed (``repr`` of a tuple and a list differ)."""
    return tuple(_tuple(v) for v in value) if isinstance(value, list) else value


def replay_frame(frame: dict, u64=None, weigh=None) -> list[str]:
    """Recompute every stored draw of one frame from its stored utilities and hash parts; returns the mismatches
    (empty when the frame replays). Each candidate's weight is recomputed from its utility and must equal the
    weight the sampler logged; the draw then walks the logged weights and the remaining mass."""
    u64 = u64 or _u64()
    weigh = weigh or _slot_weight()
    problems = []
    arm = frame.get("arm", {})
    eligible = arm.get("eligible") or []
    parts = arm.get("parts")
    if frame.get("truncated"):
        problems.append("frame:truncated")
    if frame.get("sig"):
        if frame.get("plan_digest") != frame_plan_digest(frame):
            problems.append("plan:signature_projection")
        if "wire_rows" in frame and wire_plan_signature(frame) != frame["sig"]:
            problems.append("plan:native_signature")
    elif frame.get("rows"):
        problems.append("plan:missing_signature")
    if eligible and parts:
        total = sum(row[2] for row in eligible)
        if total != ONE or len({r[0] for r in eligible}) != len(eligible):
            problems.append("arm:invalid_mass")
        else:
            r = u64(*_tuple(parts)) % total
            picked = None
            for name, _score, pi in sorted(eligible, key=lambda row: row[0]):
                if r < pi:
                    picked = name
                    break
                r -= pi
            if picked != arm.get("chosen"):
                problems.append("arm:choice")
    elif eligible or arm.get("chosen"):
        problems.append("arm:missing_draw")
    rows = {row[0]: row[4] for row in frame.get("rows", ())}
    if len(rows) != len(frame.get("rows", ())):
        problems.append("plan:duplicate_row")
    drawn_rows, draw_keys = set(), set()
    for index, slot in enumerate(frame.get("slots", ())):
        cands = slot.get("c") or []
        row = slot.get("row")
        if row:
            if row in drawn_rows:
                problems.append(f"slot{index}:duplicate_row")
            drawn_rows.add(row)
        if not slot.get("parts") or not cands:
            problems.append(f"slot{index}:missing_draw")
            continue
        if len(slot["parts"]) == 5:
            draw_key = tuple(slot["parts"][2:4])
            if draw_key in draw_keys:
                problems.append(f"slot{index}:duplicate_draw")
            draw_keys.add(draw_key)
        total = sum(c[2] for c in cands) + int(slot.get("rest", 0))
        if total <= 0 or len({c[0] for c in cands}) != len(cands) or any(c[2] <= 0 for c in cands):
            problems.append(f"slot{index}:invalid_mass")
            continue
        if any(weigh(c[1]) != c[2] for c in cands):
            problems.append(f"slot{index}:weight")
        r = u64(*_tuple(slot["parts"])) % total
        picked = None
        if all(len(c) == 4 for c in cands):
            end = 0
            for cid, _utility, weight, lo in sorted(cands):
                if lo < end or lo + weight > total:
                    problems.append(f"slot{index}:invalid_intervals")
                    break
                end = lo + weight
                if lo <= r < lo + weight:
                    picked = cid
        elif all(len(c) == 3 for c in cands) and slot.get("rest", 0) == 0:
            for cid, _utility, weight, *_ in sorted(cands, key=lambda c: c[0]):
                if r < weight:
                    picked = cid
                    break
                r -= weight
        else:
            problems.append(f"slot{index}:missing_intervals")
            continue
        chosen = slot.get("chosen", "")
        if picked is None:
            problems.append(f"slot{index}:unverified_rest")
        elif picked != chosen:
            problems.append(f"slot{index}:choice")
        if row and rows.get(row) != chosen:
            problems.append(f"slot{index}:row")
    if not eligible and not frame.get("slots"):
        problems.append("frame:no_draws")
    return problems


def replay(frames: list[dict], u64=None, weigh=None) -> dict:
    results = []
    for frame in frames:
        problems = replay_frame(frame, u64, weigh)
        results.append({"seq": frame.get("seq", -1), "draw": frame.get("draw", ""), "problems": problems})
    failed = [r for r in results if r["problems"]]
    return {"frames": len(frames), "replayed": len(frames) - len(failed), "mismatches": len(failed),
            "native_signatures_verified": sum("wire_rows" in f and not r["problems"] for f, r in zip(frames, results)),
            "failures": failed[:32], "regression": "not_available: frames carry no planner inputs"}


# ── Logged outcomes ──

def logged_outcomes(frames: list[dict], export: dict | None = None) -> dict:
    """Per (draw, arm): episodes observed under the rules policy and their mean reward, with sample counts and
    the minimum detectable difference beside each estimate."""
    groups: dict[tuple[str, str], list[int]] = {}
    for frame in frames:
        out = frame.get("out")
        if not out or out.get("source") != "rules" or out.get("obs") not in ("episode", "bounce"):
            continue
        groups.setdefault((frame.get("draw", ""), frame.get("arm", {}).get("chosen", "")), []).append(out["reward"])
    arms = []
    for (draw, arm), rewards in sorted(groups.items()):
        n = len(rewards)
        arms.append({"draw": draw, "arm": arm, "n": n, "mean_reward": round(sum(rewards) / n / ONE, 4),
                     "mdd": round(0.5 / math.sqrt(n), 4)})
    factors = []
    if export is not None:
        for draw, rec in sorted(export["draws"].items()):
            for kind, cells in sorted(rec["factors"].items()):
                for value, cell in sorted(cells.items()):
                    plays = cell[0] // 16
                    effect = (cell[1] * 16) // (64 + cell[0]) if cell[0] >= 0 else 0
                    factors.append({"draw": draw, "factor": kind, "value": value, "n": plays,
                                    "effect": round(effect / ONE, 4), "mdd": round(0.5 / math.sqrt(plays), 4) if plays else None})
    return {"evidence_scope": "logged_outcomes", "arms": arms, "factors": factors}


# ── Constraint audit and variety floors ──

@dataclass(frozen=True)
class AuditVerdict:
    """A stand-in for ``opening_census.Verdict`` when that module is not importable (same fields)."""

    site_id: str
    kind: str
    src: str
    x: float
    y: float
    z: float
    r: int
    flags: int
    reason: str
    use: str
    off: int

    def has(self, bit: int) -> bool:
        return bool(self.flags & bit)


def seed_inputs(atlas, scenario: str, draw: str, planner) -> tuple:
    """The planner's inputs with the atlas seed data as the usable set (frozen field names of WP-M4 and WP-M3)."""
    try:
        from opening_census import Verdict
    except ImportError:
        Verdict = AuditVerdict
    usable = {}

    def add(site, use, radius=0):
        if site is not None:
            usable[site.wire_id, use] = Verdict(site.wire_id, "probe", "probe", site.x, site.y, site.z, radius,
                                               1 + 2 + 4 + 8 + 32, "", use, 0)

    for site in (*atlas.candidates(draw), *atlas.corridors(draw)):
        add(site, "post")
    for objective in atlas.objectives(draw):
        if objective.kind == "hold_zone":
            add(atlas.by_wire_id(objective.wire_id), "hold", objective.r)
    for site in atlas.all_sites():
        add(site, "waypoint")
    for site in atlas.parking(draw):
        add(site, "vehicle")
    d = atlas.draw(draw)
    us = atlas.base(d.us_hq)
    enemy = atlas.base(d.enemy_hq)
    faction = "fia" if scenario == "conflict" else "ussr"
    forces = {name: int(heads.get(faction) or 0) for name, heads in atlas.forces().items() if heads.get(faction) is not None}
    facts = planner.Facts(terrain=atlas.terrain_id, scenario=scenario, draw=draw, us_hq=us.game_id, enemy_hq=enemy.game_id,
                          player_spawns=((us.x, us.z),), base_owners={}, native_on=scenario == "conflict", forces=forces)
    budgets = {"ai_war_everon": (8, 12, 24, 40), "conflict": (6, 14, 28, 44), "relay_rush": (4, 4, 8, 12)}[scenario]
    limits = (14, 32, 70, 120)
    max_tier = {"ai_war_everon": 2, "conflict": 1, "relay_rush": 0}[scenario]
    policy = planner.PlannerPolicy(mode="maintain", max_tier=max_tier, tier_budgets=budgets, hostile_limits=limits,
                                   ledger_line=44, tombstones=(), bans=(), pins=())
    return usable, facts, policy


def audit(contexts, *, sample, check, inputs, atlas_loader, learner_view, seeds: int = 200,
          variety_seeds: int = 50) -> dict:
    """``check_plan`` over ``seeds`` episode indexes and the absolute variety floors over ``variety_seeds`` per
    (scenario, draw). ``sample(atlas, usable, facts, policy, view, seed)`` returns a plan with ``rows`` (each with
    ``tier``, ``beat`` and ``site_id``) or a refusal (no ``rows``); ``check(plan, ...)`` returns violations."""
    report = []
    for scenario, draw in contexts:
        terrain = SCENARIO_TERRAIN[scenario]
        atlas = atlas_loader(terrain)
        if atlas is None:
            report.append({"scenario": scenario, "draw": draw, "status": "atlas_missing"})
            continue
        usable, facts, policy = inputs(atlas, scenario, draw)
        view = learner_view(terrain, scenario, draw)
        violations, refusals, checked, layouts, trips, axes = 0, 0, 0, set(), [], set()
        previously_used, previous, repeats, distances = set(), None, 0, []
        exits = atlas.open_exits(draw, 1500)
        examples = []
        for seed in range(max(seeds, variety_seeds)):
            plan = sample(atlas, usable, facts, policy, view, ("audit", seed))
            rows = getattr(plan, "rows", None)
            if rows is None:
                refusals += 1
                continue
            if seed < seeds:
                checked += 1
                found = list(check(plan, atlas, usable, facts, policy) or ())
                violations += len(found)
                if found and len(examples) < 8:
                    examples.append({"seed": seed, "constraints": sorted(set(map(str, found)))[:8]})
            if seed >= variety_seeds:
                continue
            tier0 = sorted(row.site_id for row in rows if row.tier == 0)
            if tier0:
                layouts.add(tuple(tier0))
                repeats += int(previous == tier0)
            previous = tier0 or None
            trip = next((row for row in rows if row.beat == "tripwire"), None)
            if trip is None:
                main = atlas.draw(draw).main_axis
                approaches = []
                for row in rows:
                    if row.tier != 0:
                        continue
                    site = atlas.by_wire_id(row.site_id)
                    info = site.info(draw) if site is not None else None
                    if info is not None and info.road_m is not None and (scenario == "relay_rush" or info.axis == main):
                        approaches.append((info.road_m, row.site_id, row))
                if approaches:
                    trip = min(approaches, key=lambda entry: entry[:2])[2]
            site = atlas.by_wire_id(trip.site_id) if trip is not None else None
            if site is not None:
                trips.append((site.x, site.z))
                previously_used.add(site.wire_id)
                info = site.info(draw)
                if info is not None and info.road_m is not None:
                    distances.append(round(info.road_m))
            for row in rows:
                if row.tier != 0:
                    continue
                s = atlas.by_wire_id(row.site_id)
                info = s.info(draw) if s is not None else None
                axis = getattr(s, "axis", None) or (info.axis if info is not None else None)
                if axis in exits:
                    axes.add(axis)
        pair_count = len(trips) * (len(trips) - 1) // 2
        raw_displacement = (sum(math.hypot(a[0] - b[0], a[1] - b[1]) for a, b in itertools.combinations(trips, 2))
                            / pair_count if pair_count else 0.0)
        displacement = round(raw_displacement, 1)
        floor = FLOORS.get(scenario, 8)
        need_axes = min(2, len(exits))
        floors = {"distinct_tier0_layouts": len(layouts), "layouts_floor": floor,
                  "tripwire_displacement_m": displacement, "displacement_floor_m": DISPLACEMENT_FLOOR_M,
                  "axes_used": len(axes), "axes_floor": need_axes}
        binding = []
        if len(layouts) < floor:
            binding.append("distinct_tier0_layouts")
        if raw_displacement < DISPLACEMENT_FLOOR_M:
            binding.append("tripwire_displacement_m")
        if len(axes) < need_axes:
            binding.append("axes_used")
        status = "failed" if violations else "no_plans_checked" if not checked else "variety_warning" if binding else "ok"
        report.append({"scenario": scenario, "draw": draw, "status": status,
                       "seeds": seeds, "plans_checked": checked, "violations": violations, "refusals": refusals,
                       "examples": examples, "consecutive_layout_repeats": repeats,
                       "tripwire_sites": sorted(previously_used), "first_contact_road_m": sorted(distances),
                       "floors": floors, "below_floor": binding})
    return {"contexts": report, "violations": sum(r.get("violations", 0) for r in report),
            "below_floor": [f"{r['scenario']}:{r['draw']}" for r in report if r.get("below_floor")],
            "missing_context": [f"{r['scenario']}:{r['draw']}" for r in report
                                if r["status"] in ("atlas_missing", "no_plans_checked")]}


def planner_audit(seeds: int, variety_seeds: int) -> dict:
    planner = _planner()
    if planner is None:
        return {"status": "planner_unavailable"}
    from terrain_atlas import load_atlas
    learner = OpeningLearner(Path("."), _no_read, _no_write, mode="off")
    contexts = []
    missing = []
    for scenario, terrain in SCENARIO_TERRAIN.items():
        atlas = load_atlas(terrain)
        draws = atlas.draws() if atlas else ()
        if not draws:
            missing.append(scenario)
        contexts.extend((scenario, draw.id) for draw in draws)
    result = audit(contexts,
                 sample=lambda atlas, usable, facts, policy, view, seed: planner.sample_opening(
                     atlas, usable, facts, policy, view, seed),
                 check=planner.check_plan,
                 inputs=lambda atlas, scenario, draw: seed_inputs(atlas, scenario, draw, planner),
                   atlas_loader=load_atlas, learner_view=learner.view, seeds=seeds, variety_seeds=variety_seeds)
    result["missing_context"].extend(missing)
    result["evidence_scope"] = "synthetic_verdicts_on_public_atlas"
    return result


def _no_read(path):
    raise FileNotFoundError(path)


def _no_write(path, data):
    return False


# ── Command line ──

def evaluate(frames_doc, export_doc=None, *, run_audit=False, seeds=200, variety_seeds=50) -> dict:
    terrain, scenario, frames = load_frames(frames_doc)
    export = load_export(export_doc) if export_doc is not None else None
    if export is not None and (export["terrain"], export["scenario"]) != (terrain, scenario):
        _refuse("context mismatch")
    report = {"schema_version": SCHEMA, "terrain": terrain, "scenario": scenario,
              "evidence_scope": "logged_outcomes", "replay": replay(frames),
              "logged": logged_outcomes(frames, export)}
    if run_audit:
        report["audit"] = planner_audit(seeds, variety_seeds)
    return report


def verdict(report: dict) -> int:
    """0 for verified replay and available, constraint-clean audit. D7 makes variety floors warnings."""
    if report["replay"]["mismatches"] or report["replay"].get("frames", 1) == 0:
        return 1
    audit_report = report.get("audit")
    if audit_report:
        if audit_report.get("status") == "planner_unavailable" or audit_report.get("violations") or audit_report.get("missing_context"):
            return 1
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--frames", required=True, type=Path, help="frames-<terrain>-<scenario>.json")
    parser.add_argument("--export", type=Path, help="An admin export of the Readiness pane (aggregates)")
    parser.add_argument("--audit", action="store_true", help="Run the constraint audit and variety floors")
    parser.add_argument("--seeds", type=int, default=200)
    parser.add_argument("--variety-seeds", type=int, default=50)
    parser.add_argument("--output", type=Path, help="Write the JSON report instead of printing it")
    args = parser.parse_args()
    if not 200 <= args.seeds <= 5000 or not 50 <= args.variety_seeds <= 1000:
        parser.error("--seeds must be 200 to 5000 and --variety-seeds 50 to 1000")
    try:
        frames_doc = read_json(args.frames)
        export_doc = read_json(args.export) if args.export else None
        report = evaluate(frames_doc, export_doc, run_audit=args.audit, seeds=args.seeds,
                          variety_seeds=args.variety_seeds)
        text = json.dumps(report, indent=2, sort_keys=True) + "\n"
        if args.output:
            args.output.write_text(text, encoding="utf-8")
        else:
            print(text, end="")
    except (ValueError, OSError, RecursionError, TypeError, KeyError, IndexError):
        # Inputs may hold something they should not; never echo their contents in errors.
        parser.exit(2, "Invalid or unreadable opening evaluation input or output. Check the documented format and paths.\n")
    sys.exit(verdict(report))


if __name__ == "__main__":
    main()
