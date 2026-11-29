import json
import unittest

from scripts.observe_match_director import Playtest


def sample(ts, *, progress=0, status="active", sid="match-a", mode="auto",
           game_sid=None, roster=5, age=0, fps=None, kind="hold_zone"):
    scope = {"session_id": sid, "terrain_id": "everon", "calibrated": True}
    director = {"live": {**scope, "budget": {"server_fps": fps}}, "mode": mode}
    game = {"map_scope": {**scope, "session_id": game_sid or sid}, "timestamp": ts, "age_seconds": age,
            "state": {"player_count": roster, "players": [{"name": "Do not retain"}], "server_fps": 99}}
    content = {"live": scope, "drafts": [{"node_id": "fixture", "terrain_id": "everon",
               "node": {"kind": kind, "title": "Discarded", "x": 900}, "runtime": {"state": status, "progress_pct": progress}}]}
    return director, game, content


class DirectorObservationTest(unittest.TestCase):
    def test_zero_old_duplicate_and_wrong_match_observations_are_not_counted(self):
        trial = Playtest()
        self.assertFalse(trial.observe(*sample(99, roster=0)))
        self.assertFalse(trial.observe(*sample(100, game_sid="other")))
        self.assertTrue(trial.observe(*sample(101, fps=22)))
        self.assertFalse(trial.observe(*sample(101, progress=25)))
        self.assertFalse(trial.observe(*sample(110, progress=99, age=76)))
        self.assertTrue(trial.observe(*sample(121, progress=40, fps=27)))
        self.assertTrue(trial.observe(*sample(131, status="completed")))
        result = trial.view()
        self.assertEqual(result["samples"], 3)
        self.assertEqual(result["seconds_to_first_observed_progress"], 20)
        self.assertEqual(result["p10_reported_server_fps"], 22)
        self.assertEqual(result["visible_objective_states"]["completed"], 1)
        for private in ("fixture", "Do not retain", "match-a", "Discarded"):
            self.assertNotIn(private, json.dumps(result))

    def test_mode_change_stops_comparison_and_secrets_dont_create_progress(self):
        trial = Playtest()
        trial.observe(*sample(120, kind="hidden_discovery", progress=10))
        trial.observe(*sample(123, mode="assist", progress=40))
        self.assertEqual(trial.view()["samples"], 1)
        self.assertIsNone(trial.view()["seconds_to_first_observed_progress"])
        self.assertEqual(trial.view()["stop_reason"], "match_or_mode_changed")

    def test_automatic_activity_is_counted_separately_without_retaining_identifiers(self):
        trial = Playtest()
        trial.observe(*sample(100, progress=25))
        for at, state, pct in [(107, "active", 30), (116, "completed", 100)]:
            director, game, content = sample(at, progress=25)
            director["objectives"] = [
                {"id": "automatic-token", "kind": "hold_zone", "state": state, "progress_pct": pct},
                {"id": "private-token", "kind": "hidden_discovery", "state": "active", "progress_pct": 50},
            ]
            self.assertTrue(trial.observe(director, game, content))
        result = trial.view()
        self.assertEqual(result["seconds_to_first_observed_progress"], 0)
        self.assertEqual(result["seconds_to_first_observed_director_progress"], 7)
        self.assertEqual(result["director_objective_states"]["completed"], 1)
        self.assertEqual(result["director_objective_states"]["active"], 0)
        self.assertNotIn("-token", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
