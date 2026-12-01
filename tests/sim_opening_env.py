"""Simulated environment for the opening learner (DESIGN.md 6.9). A test asset: it makes no claim about real players.

Synthetic players pick an exit in proportion to its path share (times an optional bias), set out after gearing up,
walk the road at 3.5 m/s and contact a post when their route passes it (a post on the exit they took, within the
150 m contact distance of the road). They clear a contacted post with a probability that falls with the post's
strength relative to the group, and go down with a probability that rises with it. The environment then reports
what Core 1.0.15 would: ``core_opening`` post rows (``opening_wire.PostRow``), terminal outcomes
(``opening_wire.Outcome``) and the episode window statistics, as an ``EpisodeSummary`` for the learner.

Planted cases: an **unstable site** whose group is always lost unseen (Core restores it once, loses it again,
reports ``site_hazard`` and retires the row); a **wire site** that produces an injury seed every time but never
loses a group; a **lethal arm** whose contacts down several players each; a **bouncing arm** whose players quit
within 300 s.

Plans come from ``StandInPlanner``, a reduced sampler that reads ``LearnerView`` the way the planner's slot
filling does (pi for the arm, then site value, freshness and reliability through ``exp2(utility / 128)``
Plackett-Luce weights over the atlas corridor and seed candidates, with quarantines, bans and the tripwire repeat
rule applied). The real planner (``opening_planner.sample_opening``) is used by the tests when it is importable.
Every random choice is a hashed uniform (``u64``); nothing reads the clock or ``random``.
"""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

_MIDDLEWARE = Path(__file__).resolve().parents[1] / "middleware"
if str(_MIDDLEWARE) not in sys.path:
    sys.path.insert(0, str(_MIDDLEWARE))

from opening_learner import (ONE, EpisodeSummary, OpeningLearner, arm_id, exp2_fixed, u64)   # noqa: E402
from opening_wire import Outcome, PostRow                                                     # noqa: E402
from terrain_atlas import load_atlas                                                          # noqa: E402

WALK_MPS = 3.5
CONTACT_M = 150
HEADS = {"sentry_team": 2, "mg_team": 2, "light_fire_team": 4, "fire_team": 4}
FLAVOURS_BY_SCENARIO = {
    "ai_war_everon": ("screening_line", "defended_objective", "roaming_patrols", "ambush_country"),
    "conflict": ("screening_line", "defended_objective", "roaming_patrols", "ambush_country"),
    "relay_rush": ("road_sentries", "watchers", "far_site_outskirts"),
}
SECOND_POST = {   # flavour -> (beat, role, chainage window on the arm's axis)
    "screening_line": ("depth", "roadblock", (1100, 1700)),
    "defended_objective": ("objective", "guard_post", (1000, 1600)),
    "roaming_patrols": ("depth", "observation_post", (800, 1500)),
    "ambush_country": ("depth", "ambush", (600, 1300)),
    "road_sentries": ("depth", "roadblock", (900, 1500)),
    "watchers": ("depth", "observation_post", (700, 1400)),
    "far_site_outskirts": ("depth", "roadblock", (1200, 1900)),
}


def _bin(parts: tuple, total: int) -> int:
    return u64(*parts) % total if total > 0 else 0


@dataclass(frozen=True)
class World:
    terrain: str = "everon"
    scenario: str = "ai_war_everon"
    draw: str = "us_north"
    seed: int = 1
    players: tuple[int, ...] = (1, 1, 2, 1, 3)          # peak deployed, cycled per episode
    exit_bias: tuple[tuple[str, int], ...] = ()          # (axis id, multiplier) on the path share
    unstable_site: str = ""                              # wire id
    wire_site: str = ""                                  # wire id
    lethal_arm: str = ""
    lethal_downs: int = 3                                # player downs per contact of the lethal arm
    bounce_arm: str = ""
    session_every: int = 0                               # a new Core session every n episodes (0: one session)


@dataclass
class Row:
    row: str
    tier: int
    beat: str
    role: str
    site: str           # wire id
    force: str
    x: float
    z: float
    axis: str
    chainage: int


@dataclass
class SimPlan:
    arm: str
    factors: tuple[str, str, str]
    rows: list[Row]
    frame: dict


class StandInPlanner:
    """A reduced, deterministic sampler over the atlas that consumes ``LearnerView`` as the planner does."""

    def __init__(self, terrain: str, scenario: str, draw: str, *, static: bool = False) -> None:
        self.atlas = load_atlas(terrain)
        if self.atlas is None:
            raise RuntimeError("The atlas for the simulated terrain is missing")
        self.terrain, self.scenario, self.draw = terrain, scenario, draw
        self.static = static
        d = self.atlas.draw(draw)
        self.axes = {a.id: a for a in d.axes}
        self.exits = self.atlas.open_exits(draw, 1500) or [d.main_axis]
        self.arms = {}
        for flavour in FLAVOURS_BY_SCENARIO[scenario]:
            for axis in self.exits:
                self.arms[arm_id(flavour, axis)] = (flavour, axis.lower(), "")
        self._candidates = {}
        for axis in self.exits:
            rows = []
            for site in self.atlas.corridors(draw, axis):
                rows.append((site, int(site.chainage_m)))
            for site in self.atlas.candidates(draw):
                info = site.info(draw)
                if info is not None and info.axis == axis and info.road_m is not None and site.roles:
                    rows.append((site, int(info.road_m)))
            ok = []
            bases = self.atlas.spawn_capable_bases()
            for site, chainage in rows:
                # The static rules a tier 0 post must pass (H1, H1b, H2, H3, H21), from the atlas's own per-site
                # distances (``Atlas.prescreen`` computes the same from scratch and is much slower).
                info = site.info(draw)
                if info is None or info.straight_m is None or info.straight_m < 400 or info.ring in ("us_hq", "enemy_hq"):
                    continue
                if site.wire_m < 25 or site.native_m < 40:
                    continue
                if any((site.x - b.x) ** 2 + (site.z - b.z) ** 2 < 300.0 ** 2 for b in bases):
                    continue
                ok.append((site, chainage))
            self._candidates[axis] = sorted(ok, key=lambda item: item[0].wire_id)

    def axis_of(self, factors) -> str:
        return next(a for a in self.exits if a.lower() == factors[1])

    def plan(self, view, match_seed: tuple, utc_bucket: int, attempt: int = 0) -> SimPlan:
        context = (self.terrain, self.scenario, self.draw)
        arms = sorted(self.arms)
        table = view.arm_table(arms, utc_bucket, factors=self.arms)
        if self.static:
            best = max(table, key=lambda r: (r["m0"], r["arm"]))
            chosen = best["arm"]
            arm_parts = ()
        else:
            total = sum(r["pi"] for r in table)
            arm_parts = (match_seed, context, "arm", 0, attempt)
            r = _bin(arm_parts, total)
            chosen = table[-1]["arm"]
            for row in sorted(table, key=lambda t: t["arm"]):
                if r < row["pi"]:
                    chosen = row["arm"]
                    break
                r -= row["pi"]
        factors = self.arms[chosen]
        flavour = factors[0]
        axis = self.axis_of(factors)
        other = next((a for a in self.exits if a != axis), axis)
        bans = set(view.bans()) if hasattr(view, "bans") else set()
        trip_last = view.last_tripwires()
        repeat = trip_last[0] if len(trip_last) == 2 and trip_last[0] == trip_last[1] else ""
        contact_only = set(view.last_contact_only())
        beat2, role2, window2 = SECOND_POST[flavour]
        slots = [("r01", "tripwire", "roadblock", axis, (400, 1100)),
                 ("r02", "other_way", "roadblock", other, (400, 1500)),
                 ("r03", beat2, role2, axis, window2)]
        rows: list[Row] = []
        frame_slots = []
        for index, (rid, beat, role, slot_axis, (low, high)) in enumerate(slots):
            pool = []
            for site, chainage in self._candidates[slot_axis]:
                if not low <= chainage <= high or site.wire_id in bans:
                    continue
                if view.quarantined(site.wire_id) or (beat == "tripwire" and site.wire_id == repeat):
                    continue
                if any(((site.x - r.x) ** 2 + (site.z - r.z) ** 2) < 300.0 ** 2 for r in rows):
                    continue
                use_role = role if role in site.roles else "roadblock"
                pool.append((site, chainage, use_role))
            if not pool:
                continue
            weighted = []
            for site, chainage, use_role in pool:
                if site.corridor and not self.static:
                    value = view.bin_value(site.axis, site.chainage_bin(self.draw), use_role)
                    since = min(view.last_used(site.wire_id), view.bin_last_used(site.axis, site.chainage_bin(self.draw)))
                else:
                    value = view.site_value(site.wire_id, use_role)
                    since = view.last_used(site.wire_id)
                fresh = 0 if site.wire_id in contact_only else min(ONE, since * ONE // 4)
                reliability = view.reliability(site.id)
                utility = (300 * 512 + 400 * value + 100 * fresh - 200 * (ONE - reliability)) // ONE
                weighted.append((site.wire_id, utility, exp2_fixed(utility * ONE // 128), site, chainage, use_role))
            weighted.sort(key=lambda w: w[0])
            total = sum(w[2] for w in weighted)
            parts = (match_seed, context, "slot", index, attempt)
            r = _bin(parts, total)
            pick, lo, offsets = None, 0, {}
            for w in weighted:                      # walk every candidate sorted by id
                offsets[w[0]] = lo
                if pick is None and r < lo + w[2]:
                    pick = w
                lo += w[2]
            pick = pick or weighted[-1]
            top = sorted(weighted, key=lambda w: (-w[2], w[0]))[:16]
            if pick not in top:
                top[-1] = pick                 # an audit must verify the selected interval, not only the rest mass
            stored = sum(w[2] for w in top)
            frame_slots.append({"row": rid, "beat": beat, "tier": 0, "role": pick[5], "parts": list(_listify(parts)),
                                "candidates": [[w[0], w[1], w[2], offsets[w[0]]] for w in sorted(top, key=lambda w: w[0])],
                                "rest": total - stored, "chosen": pick[0]})
            site = pick[3]
            rows.append(Row(rid, 0, beat, pick[5], site.wire_id, "sentry_team", site.x, site.z, slot_axis, pick[4]))
        signature = hashlib.blake2s(repr([(r.row, r.site, r.role) for r in rows]).encode(), digest_size=8).hexdigest()
        frame = {"terrain": self.terrain, "scenario": self.scenario, "draw": self.draw, "session_id": match_seed[0],
                 "seq": match_seed[1], "plan_id": hashlib.blake2s(repr(match_seed).encode(), digest_size=16).hexdigest(),
                 "episode_kind": "opening", "source": "rules", "utc_bucket": utc_bucket,
                 "match_seed": list(match_seed), "attempt": attempt, "signature": signature,
                 "arm": {"chosen": chosen, "factors": list(factors),
                         "m0": next(r["m0"] for r in table if r["arm"] == chosen),
                         "eligible": [[r["arm"], r["score"], r["pi"]] for r in table],
                         "parts": list(_listify(arm_parts))},
                 "slots": frame_slots,
                 "rows": [{"row": r.row, "tier": r.tier, "beat": r.beat, "role": r.role, "site_id": r.site,
                           "force": r.force} for r in rows]}
        return SimPlan(chosen, factors, rows, frame)


def _listify(value):
    if isinstance(value, tuple):
        return [_listify(v) for v in value]
    return value


@dataclass
class Episode:
    summary: EpisodeSummary
    outcomes: list
    posts: list
    reward: dict | None = None


class SimCore:
    """What Core would report for one episode of a plan. Deterministic in (world.seed, episode index)."""

    def __init__(self, world: World, planner: StandInPlanner) -> None:
        self.world = world
        self.planner = planner
        self.outcome_seq: dict[str, int] = {}

    def session(self, index: int) -> tuple[str, int]:
        every = self.world.session_every
        number = index // every if every else 0
        seq = index % every if every else index
        return f"core_sim{self.world.seed:04d}_{number:04d}", seq

    def episode(self, plan: SimPlan, index: int) -> Episode:
        w = self.world
        session_id, seq = self.session(index)
        players = w.players[index % len(w.players)]
        band = 0 if players <= 1 else 1 if players <= 5 else 2 if players <= 15 else 3
        bias = dict(w.exit_bias)
        weights = {a: max(1, self.planner.axes[a].routes) * bias.get(a, 1) for a in self.planner.exits}
        r = _bin((w.seed, "exit", index), sum(weights.values()))
        exit_axis = sorted(weights)[-1]
        for axis in sorted(weights):
            if r < weights[axis]:
                exit_axis = axis
                break
            r -= weights[axis]
        bounce = plan.arm == w.bounce_arm and bool(w.bounce_arm)
        left_start = 40 + _bin((w.seed, "gear", index), 60)
        posts, outcomes = [], []
        downs = 0
        for row in plan.rows:
            heads = HEADS.get(row.force, 2)
            contact_s, clear_s, latch, state, reason = -1, -1, "", "ready", ""
            alive, staffed, blood, heals, kills = heads, heads, 100, 0, 0
            unstable = row.site == w.unstable_site
            wired = row.site == w.wire_site
            if unstable:
                state, reason, alive, staffed = "retired", "site_hazard", 0, 0
            elif row.axis == exit_axis and not bounce:
                t = left_start + int(row.chainage / WALK_MPS)
                if t <= 900:
                    contact_s = t
                    latch = "C"
                    strength = heads * ONE // (heads + 3 * players)
                    if _bin((w.seed, "clear", index, row.row), ONE) >= strength:
                        latch, state, clear_s, alive, staffed = "KH", "cleared", 60 + _bin((w.seed, "cs", index, row.row), 120), 0, 0
                    else:
                        latch, state = "H", "engaged"
                    p_down = heads * ONE // (heads + 4 * players)
                    for player in range(players):
                        if _bin((w.seed, "down", index, row.row, player), ONE) < p_down:
                            downs += 1
                            kills += 1
                    if plan.arm == w.lethal_arm and w.lethal_arm:
                        downs += w.lethal_downs * players
            if wired:
                heals, blood = 1, 62
                state = "degraded" if state == "ready" else state
            posts.append(PostRow.model_validate({
                "row": row.row, "site_id": row.site, "alt": 0, "tier": row.tier, "role": row.role, "force": row.force,
                "state": state, "reason": reason, "alive": alive, "staffed": staffed, "planned": heads,
                "hp_min": 100 if alive else -1, "hp_avg": 100 if alive else -1, "hp_30s": 100, "blood_min": blood,
                "bleeding": 0, "incap": 0, "bleed_s": 0, "seed_s": 5, "unseen_losses": 4 if unstable else 0,
                "attrition": "steady" if unstable else ("spawn_injury" if wired else "none"), "restores": 1 if unstable else 0,
                "budget_left": 2 if unstable else 3, "next_restore_s": -1, "topups": 0, "latch": latch,
                "contact_s": contact_s, "clear_s": clear_s, "kills_player": 0, "losses_other": 0, "downs_near": 0,
                "spawn_off_m": 0, "heals": heals, "treated": 0, "prop_m": 6 if wired else -1, "wp": "full"}))
            results = []
            if unstable:
                results = [("lost_unseen", "self", 700), ("lost_unseen", "self", 650), ("retired", "self", -1)]
            elif state == "cleared":
                results = [("cleared", "player", contact_s + clear_s)]
            else:
                results = [("held", "", 900)]
            for result, cause, alive_s in results:
                self.outcome_seq[session_id] = self.outcome_seq.get(session_id, 0) + 1
                outcomes.append(Outcome.model_validate({
                    "seq": self.outcome_seq[session_id], "episode": seq, "row": row.row, "site_id": row.site, "alt": 0,
                    "tier": row.tier, "force": row.force, "result": result, "cause": cause, "alive_s": alive_s,
                    "contact_s": contact_s, "clear_s": clear_s, "latch": latch if result != "retired" else "",
                    "kills_player": kills, "losses_other": 2 if result == "lost_unseen" else 0, "downs_near": 0,
                    "restores": 1 if unstable else 0, "hp_30s": 100, "blood_min": blood,
                    "heals": heals, "treated": 0,
                    "attrition": "steady" if unstable else ("spawn_injury" if wired else "none")}))
        populated = 200 if bounce else 1300
        window = 200 if bounce else 900
        deployed = 150 if bounce else 760 + _bin((w.seed, "dep", index), 140)
        objective = "none"
        if any(p.state == "cleared" for p in posts):
            objective = "progressed"
        if w.scenario == "relay_rush":
            objective = "omitted"
        summary = EpisodeSummary(
            session_id=session_id, seq=seq, terrain=w.terrain, scenario=w.scenario, draw=w.draw, theme=plan.arm,
            propensity=next((e[2] for e in plan.frame["arm"]["eligible"] if e[0] == plan.arm), -1), source="rules",
            first_deploy_s=120, left_start_s=left_start, band_peak=band, peak_deployed=players, window_s=window,
            deployed_s=deployed, populated_s=populated, player_downs=downs, downs_near=downs, posts=tuple(posts),
            objective_state=objective, fps_min=40, budget_refusals=0, contaminated=False, incomplete=False,
            bounce=bounce, utc_bucket=index % 4)
        return Episode(summary, outcomes, posts)


@dataclass
class RunResult:
    rewards: list = field(default_factory=list)
    arms: list = field(default_factory=list)
    plans: list = field(default_factory=list)
    quarantined: list = field(default_factory=list)        # per episode: was each planted site quarantined after it
    budget: list = field(default_factory=list)              # per episode: governor factors by band after it
    pi: list = field(default_factory=list)                  # per episode: pi table before the decision
    episodes: list = field(default_factory=list)


def run(learner: OpeningLearner, world: World, episodes: int, *, static: bool = False,
        planner: StandInPlanner | None = None, keep_episodes: bool = False) -> RunResult:
    """Plan, play and learn ``episodes`` episodes in order; every learner call is the one the exchange makes."""
    planner = planner or StandInPlanner(world.terrain, world.scenario, world.draw, static=static)
    core = SimCore(world, planner)
    out = RunResult()
    for index in range(episodes):
        session_id, seq = core.session(index)
        learner.bind_session(session_id, world.terrain, world.scenario, world.draw)
        view = learner.view(world.terrain, world.scenario, world.draw)
        bucket = index % 4
        out.pi.append(view.arm_weights(sorted(planner.arms), bucket, factors=planner.arms))
        plan = planner.plan(view, (session_id, seq), bucket)
        learner.log_decision(plan.frame)
        episode = core.episode(plan, index)
        learner.record_outcomes(session_id, episode.outcomes, terrain=world.terrain, scenario=world.scenario,
                                draw=world.draw)
        result = learner.close_episode(episode.summary)
        episode.reward = result
        out.rewards.append(result["reward_1024"] if result else None)
        out.arms.append(plan.arm)
        out.plans.append(tuple((r.row, r.site, r.role) for r in plan.rows))
        out.quarantined.append({site: view.quarantined(site) for site in (world.unstable_site, world.wire_site) if site})
        out.budget.append(tuple(view.budget_factor(b) for b in range(4)))
        if keep_episodes:
            out.episodes.append(episode)
    return out


def memory_store():
    """An in-memory stand-in for the server's ``_read_state_json`` / ``_write_state_json`` pair."""
    files: dict[str, str] = {}

    def read(path):
        key = str(path)
        if key not in files:
            raise FileNotFoundError(key)
        return json.loads(files[key])

    def write(path, data):
        files[str(path)] = json.dumps(data, default=str)
        return True

    return files, read, write


def digest_run(episodes: int = 24, seed: int = 7) -> str:
    """A digest of plans, rewards and the learner's files after a fixed run (the PYTHONHASHSEED check)."""
    files, read, write = memory_store()
    learner = OpeningLearner(Path("sim_state"), read, write, mode="on")
    world = World(seed=seed, players=(1, 2, 1, 3), exit_bias=(("LongHill", 4),))
    result = run(learner, world, episodes)
    body = json.dumps({"plans": result.plans, "rewards": result.rewards, "arms": result.arms,
                       "files": {Path(k).name: v for k, v in sorted(files.items())}}, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


if __name__ == "__main__":
    print(digest_run())
