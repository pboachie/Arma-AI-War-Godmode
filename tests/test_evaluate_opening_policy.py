"""Tests for scripts/evaluate_opening_policy.py: the loaders refuse identifiers and coordinates; replay and
reports are deterministic; the audit counts violations and floors (DESIGN.md 6.9)."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT / "middleware", ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from scripts import evaluate_opening_policy as E   # noqa: E402
import sim_opening_env as sim                      # noqa: E402
from opening_learner import OpeningLearner         # noqa: E402

FRAMES = str(Path("state") / "opening_state" / "frames-everon-ai_war_everon.json")


def simulated(episodes=10, seed=5):
    files, read, write = sim.memory_store()
    learner = OpeningLearner(Path("state"), read, write, mode="on")
    sim.run(learner, sim.World(seed=seed, exit_bias=(("LongHill", 4),)), episodes)
    learner.flush()
    export = learner.action({"action": "export", "terrain_id": "everon", "scenario_id": "ai_war_everon"})["export"]
    return json.loads(files[FRAMES]), json.loads(json.dumps(export))


class LoaderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.frames, cls.export = simulated()

    def copy(self, value):
        return json.loads(json.dumps(value))

    def test_the_learners_own_files_load(self):
        terrain, scenario, frames = E.load_frames(self.copy(self.frames))
        self.assertEqual((terrain, scenario, len(frames)), ("everon", "ai_war_everon", 10))
        self.assertEqual(E.load_export(self.copy(self.export))["scenario"], "ai_war_everon")

    def test_refuses_coordinates_identifiers_names_and_unknown_fields(self):
        def frame_case(mutate):
            doc = self.copy(self.frames)
            mutate(doc)
            return doc

        cases = [
            frame_case(lambda d: d["frames"][0].update({"x": 1532.4})),                     # a position field
            frame_case(lambda d: d["frames"][0].update({"player_id": 7})),                  # an id field
            frame_case(lambda d: d["frames"][0]["arm"].update({"pos": [1, 2]})),
            frame_case(lambda d: d["ids"].__setitem__(0, "player_bob")),                    # a name where a site goes
            frame_case(lambda d: d["ids"].__setitem__(0, "76561198012345678")),             # a Steam id shape
            frame_case(lambda d: d["frames"][0]["slots"][0]["c"][0].__setitem__(1, 1532.4)),   # a float
            frame_case(lambda d: d["frames"][0]["rows"][0].__setitem__(5, "Alice Smith")),
            frame_case(lambda d: d["frames"][0].update({"out": {"obs": "episode", "reward": 5, "source": "rules",
                                                                "players": 3}})),
            frame_case(lambda d: d.update({"kind": "something_else"})),
        ]
        for doc in cases:
            with self.subTest(doc=str(doc)[:80]), self.assertRaises(ValueError):
                E.load_frames(doc)
        export = self.copy(self.export)
        export["history"] = []
        with self.assertRaises(ValueError):
            E.load_export(export)                                                          # per-episode rows
        export = self.copy(self.export)
        export["draws"]["us_north"]["sites"]["player_name_x"] = {"u": 0, "roles": {}}
        with self.assertRaises(ValueError):
            E.load_export(export)

    def test_the_file_reader_refuses_any_float(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "frames.json"
            path.write_text('{"schema_version": 1, "x": 1532.4}', encoding="utf-8")
            with self.assertRaises(ValueError):
                E.read_json(path)

    def test_the_command_line_never_echoes_bad_input(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "frames.json"
            doc = self.copy(self.frames)
            doc["frames"][0]["secret_player_alice"] = 1
            path.write_text(json.dumps(doc), encoding="utf-8")
            result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts" / "evaluate_opening_policy.py"),
                                     "--frames", str(path)], capture_output=True, text=True, timeout=120,
                                    env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("alice", (result.stdout + result.stderr).lower())


class ReplayTest(unittest.TestCase):
    def test_replay_matches_and_detects_a_changed_choice(self):
        frames_doc, _ = simulated(episodes=8, seed=13)
        _, _, frames = E.load_frames(frames_doc)
        report = E.replay(frames)
        self.assertEqual((report["frames"], report["mismatches"]), (8, 0))
        changed = json.loads(json.dumps(frames))
        eligible = [row[0] for row in changed[2]["arm"]["eligible"] if row[0] != changed[2]["arm"]["chosen"]]
        changed[2]["arm"]["chosen"] = eligible[0]
        self.assertIn("arm:choice", E.replay_frame(changed[2]))
        self.assertIn("plan:signature_projection", E.replay_frame(changed[2]))
        changed = json.loads(json.dumps(frames))
        changed[4]["slots"][1]["c"][0][1] += 128                          # a utility that does not give its weight
        self.assertEqual(E.replay_frame(changed[4]), ["slot1:weight"])

    def test_without_offsets_the_complete_walk_is_by_id_but_rest_is_unverifiable(self):
        parts = ["core_test_0001", 3]
        frame = {"arm": {"eligible": [], "chosen": ""}, "rows": [],
                 "slots": [{"row": "r01", "parts": parts, "c": [["aaa", 10, 5], ["bbb", 20, 7]], "rest": 4, "chosen": ""}]}
        r = E._u64()(*E._tuple(parts)) % 16
        chosen = "aaa" if r < 5 else "bbb" if r < 12 else "zzz_outside"
        frame["slots"][0]["chosen"] = chosen
        weigh = lambda utility: utility // 2 if utility == 10 else 7
        self.assertIn("slot0:missing_intervals", E.replay_frame(frame, weigh=weigh))
        frame["slots"][0].update(row="", rest=0, chosen="aaa" if E._u64()(*E._tuple(parts)) % 12 < 5 else "bbb")
        self.assertEqual(E.replay_frame(frame, weigh=weigh), [])

    def test_plan_signature_and_missing_draws_are_not_a_pass(self):
        frames_doc, _ = simulated(episodes=5, seed=13)
        _, _, frames = E.load_frames(frames_doc)
        frame = frames[0]
        self.assertIn("plan:signature_projection", E.replay_frame({**frame, "sig": "1234"}))
        self.assertIn("frame:truncated", E.replay_frame({**frame, "truncated": 1}))
        self.assertIn("arm:missing_draw", E.replay_frame({**frame, "arm": {"chosen": frame["arm"]["chosen"]}}))
        self.assertEqual(E.verdict({"replay": E.replay([])}), 1)

    def test_a_draw_falling_into_unlogged_mass_is_not_verified(self):
        frame = {"slots": [{"parts": ["seed"], "c": [["aaa", 10, 5, 0]], "rest": 5, "chosen": "bbb"}]}
        self.assertIn("slot0:unverified_rest", E.replay_frame(frame, u64=lambda *_: 7, weigh=lambda _: 5))

    def test_native_wire_signature_covers_objective_alternates_and_waypoints(self):
        import hashlib
        from dataclasses import asdict
        from opening_learner import _encode_frames, _normalise_frame
        from opening_wire import WireRow

        session = "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4"
        context = ["everon", "ai_war_everon", "us_north"]
        theme, objective = "screening_line_lemoule", "base_lemoule"
        row = WireRow("r01", 1, "depth", "patrol", "site_primary", "sentry_team", "patrol",
                      "site_alternate", "", ("site_primary", "site_waypoint"))
        wire = json.dumps([theme, objective, [row.wire()]], separators=(",", ":"), sort_keys=True)
        signature = hashlib.blake2s(wire.encode("ascii"), digest_size=16).hexdigest()
        frame = _normalise_frame({"terrain": context[0], "scenario": context[1], "draw": context[2],
                                 "session_id": session, "seq": 1, "match_seed": [session, 1], "signature": signature,
                                 "objective_site": objective, "rows": [asdict(row)],
                                 "arm": {"chosen": theme, "eligible": [[theme, 0, 1024]],
                                         "parts": [[session, 1], context, "arm", 0, 0]}})
        doc = _encode_frames([frame], *context[:2])
        _, _, decoded = E.load_frames(doc)
        self.assertEqual(E.replay(decoded)["native_signatures_verified"], 1)
        tampered = json.loads(json.dumps(doc))
        tampered["frames"][0]["wire_rows"][0][9][1] = "site_altered"
        _, _, decoded = E.load_frames(tampered)
        self.assertIn("plan:native_signature", E.replay_frame(decoded[0]))


class AuditTest(unittest.TestCase):
    def test_seed_inputs_keep_post_hold_and_waypoint_verdicts_separate(self):
        from terrain_atlas import load_atlas

        class Stub:
            Facts = staticmethod(dict)
            PlannerPolicy = staticmethod(dict)

        atlas = load_atlas("arland")
        draw = next(d.id for d in atlas.draws() if any(o.kind == "hold_zone" for o in atlas.objectives(d.id)))
        usable, facts, _ = E.seed_inputs(atlas, "conflict", draw, Stub)
        objective = next(o for o in atlas.objectives(draw) if o.kind == "hold_zone")
        self.assertEqual(usable[objective.wire_id, "hold"].r, objective.r)
        self.assertEqual(usable[objective.wire_id, "waypoint"].use, "waypoint")
        self.assertEqual(facts["draw"], draw)

    def test_the_audit_counts_violations_and_floors_with_an_injected_sampler(self):
        from terrain_atlas import load_atlas

        planners = {}

        class Plan:
            def __init__(self, rows):
                self.rows = rows

        class PlanRow:
            def __init__(self, tier, beat, site_id):
                self.tier, self.beat, self.site_id = tier, beat, site_id

        def sample(atlas, usable, facts, policy, view, seed):
            planner = planners.setdefault(facts, sim.StandInPlanner("everon", "ai_war_everon", facts))
            plan = planner.plan(view, seed, 0)
            return Plan([PlanRow(r.tier, r.beat, r.site) for r in plan.rows])

        def check(plan, atlas, usable, facts, policy):
            return ["H5"] if any(r.site_id == "cand_2482_6091" for r in plan.rows) else []

        learner = OpeningLearner(Path("."), E._no_read, E._no_write, mode="off")
        report = E.audit([("ai_war_everon", "us_north")], sample=sample, check=check,
                         inputs=lambda atlas, scenario, draw: ({}, draw, None), atlas_loader=load_atlas,
                         learner_view=learner.view, seeds=40, variety_seeds=30)
        context = report["contexts"][0]
        self.assertEqual(context["seeds"], 40)
        floors = context["floors"]
        self.assertEqual((floors["layouts_floor"], floors["axes_floor"], floors["displacement_floor_m"]), (12, 2, 150.0))
        self.assertGreaterEqual(floors["distinct_tier0_layouts"], 12)
        self.assertEqual(floors["axes_used"], 2)
        self.assertEqual(report["violations"], context["violations"])
        self.assertEqual(context["status"], "failed" if context["violations"] else
                         "variety_warning" if context["below_floor"] else "ok")

    def test_the_planner_audit_reports_when_the_planner_is_missing(self):
        if E._planner() is not None:
            self.skipTest("opening_planner is present; the real audit runs in test_real_planner_audit")
        self.assertEqual(E.planner_audit(5, 5), {"status": "planner_unavailable"})

    def test_real_planner_audit(self):
        if E._planner() is None:
            self.skipTest("opening_planner (WP-M4) is not in this tree yet")
        report = E.planner_audit(seeds=200, variety_seeds=50)
        self.assertEqual(report["violations"], 0, report)


class ReportTest(unittest.TestCase):
    def test_reports_are_byte_identical_under_two_hash_seeds(self):
        frames_doc, export = simulated(episodes=12, seed=17)
        with tempfile.TemporaryDirectory() as folder:
            frames = Path(folder) / "frames.json"
            exported = Path(folder) / "export.json"
            frames.write_text(json.dumps(frames_doc), encoding="utf-8")
            exported.write_text(json.dumps(export), encoding="utf-8")
            outputs = []
            for seed in ("1", "987"):
                result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts" / "evaluate_opening_policy.py"),
                                         "--frames", str(frames), "--export", str(exported)], capture_output=True,
                                        timeout=120, env={**os.environ, "PYTHONHASHSEED": seed,
                                                          "PYTHONDONTWRITEBYTECODE": "1"})
                self.assertEqual(result.returncode, 0, result.stderr)
                outputs.append(result.stdout)
        self.assertEqual(outputs[0], outputs[1])
        report = json.loads(outputs[0])
        self.assertEqual(report["evidence_scope"], "logged_outcomes")
        self.assertEqual(report["replay"]["mismatches"], 0)
        self.assertTrue(all("n" in row and "mdd" in row for row in report["logged"]["arms"]))
        self.assertTrue(report["logged"]["factors"])

    def test_verdict_fails_on_a_mismatch_or_an_audit_finding(self):
        clean = {"replay": {"mismatches": 0}}
        self.assertEqual(E.verdict(clean), 0)
        self.assertEqual(E.verdict({"replay": {"mismatches": 1}}), 1)
        self.assertEqual(E.verdict({**clean, "audit": {"status": "planner_unavailable"}}), 1)
        self.assertEqual(E.verdict({**clean, "audit": {"violations": 0, "below_floor": ["conflict:E"]}}), 0)
        self.assertEqual(E.verdict({**clean, "audit": {"violations": 0, "missing_context": ["conflict:E"]}}), 1)

    def test_no_model_client_is_imported(self):
        code = ("import sys; sys.path.insert(0, 'scripts'); import evaluate_opening_policy;"
                "bad = [m for m in sys.modules if m.split('.')[0] in ('openai', 'anthropic', 'httpx', 'requests',"
                "'director_choice', 'urllib3')]; print(bad)")
        result = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, capture_output=True, text=True,
                                timeout=120, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(result.stdout.strip(), "[]", result.stderr)


if __name__ == "__main__":
    unittest.main()
