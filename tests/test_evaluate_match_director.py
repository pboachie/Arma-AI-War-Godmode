import io
import json
import unittest
from unittest.mock import patch

from scripts.evaluate_match_director import (
    DEFAULT_DEADLINE_MS,
    Provider,
    load_frames,
    load_predictions,
    score,
    valid_choice,
)


def option(id, kind="hold", sector="ridge", label="Hold at the ridge"):
    return {"id": id, "kind": kind, "sector_id": sector, "label": label}


def frame(id, *offers, baseline="wait", terrain="everon"):
    return {"frame_id": id, "terrain_id": terrain, "player_count": 8,
            "offers": list(offers), "rule_choice": baseline}


def frames(*rows):
    return load_frames({"schema_version": 1, "frames": list(rows)})


class DirectorReplayTest(unittest.TestCase):
    def test_comparison_records_fallback_without_crediting_it_as_model_success(self):
        replay = frames(
            frame("a", option("a-hold"), baseline="a-hold"),
            frame("b", option("b-hold"), baseline="b-hold"),
            frame("c", option("c-clue", "hidden_discovery"), baseline="c-clue", terrain="arland"),
            frame("d"),
        )
        model = load_predictions({"schema_version": 1, "responses": [
            {"frame_id": "a", "response": {"choice": "a-hold", "briefing": "Hold the ridge."}, "latency_ms": 210},
            {"frame_id": "b", "response": '{"choice": "a-hold"}', "latency_ms": 95},
            {"frame_id": "c", "response": {"choice": "c-clue"}, "latency_ms": DEFAULT_DEADLINE_MS + 50},
            {"frame_id": "d", "response": {"choice": "wait"}, "latency_ms": 75},
        ]}, {entry.frame_id for entry in replay})
        result = score(replay, model)
        counts = result["metrics"]
        self.assertEqual((counts["valid"], counts["timely_valid"], counts["selected_beats"]), (3, 2, 1))
        self.assertEqual((counts["fallback"], counts["invalid"], counts["timed_out"]), (2, 1, 1))
        self.assertEqual((counts["effective_beats"], counts["repeated_beats"], counts["p95_latency_ms"]),
                         (3, 1, DEFAULT_DEADLINE_MS + 50))
        self.assertEqual(result["decisions"][1], {"frame_id": "b", "proposed": None, "effective": "b-hold", "outcome": "invalid"})
        self.assertEqual(score(replay)["metrics"]["timely_valid"], 4)
        self.assertEqual(score(replay, {})["metrics"]["unavailable"], 4)

    def test_recorded_frames_refuse_positions_private_recipients_and_duplicate_ids(self):
        for bad in (
            frame("r", {**option("hold"), "x": 10}),
            {**frame("r", option("hold")), "player_id": 123},
            frame("r", option("hold"), option("hold")),
            frame("r", option("wait")),
            frame("r", option("hold"), baseline="not-offered"),
        ):
            with self.subTest(frame=bad), self.assertRaises(ValueError):
                frames(bad)
        with self.assertRaises(ValueError):
            frames(frame("r"), frame("r"))
        with self.assertRaises(ValueError):
            load_predictions({"schema_version": 1, "responses": [
                {"frame_id": "r", "response": {"choice": "wait"}, "latency_ms": 10**1000},
            ]}, {"r"})

    def test_does_not_salvage_commands_truncated_json_or_clue_copy(self):
        replay = frames(frame("f", option("h", "hidden"), option("follow", "follow_up"), option("visible")))[0]
        for reply in ('{"choice": "visible"', {"choice": "visible", "commands": []},
                      '{"choice":"h","choice":"visible"}', {"choice": "follow", "briefing": "A public beat."},
                      {"choice": "visible", "briefing": "Head south."},
                      {"choice": "h", "briefing": "Unrevealed location"}, {"choice": "wait", "briefing": ""},
                      {"choice": "blocked"}, {"choice": ["visible"]}, {"choice": "visible", "briefing": "c" * 201}):
            self.assertIsNone(valid_choice(replay, reply))
        self.assertEqual(valid_choice(replay, json.dumps({"choice": "visible", "briefing": "A public beat."})), "visible")
        self.assertEqual(valid_choice(replay, {"choice": "h"}), "h")

    @patch.dict("os.environ", {"DIRECTOR_FIXTURE_KEY": "not-a-live-key"})
    def test_adapters_send_only_the_same_public_options_without_the_baseline(self):
        replay = frames(frame("private-frame-token", option("h", "hidden", label="Injected secret copy"),
                              option("visible"), baseline="visible"))[0]

        for adapter, body in (
            ("openai", {"choices": [{"message": {"content": '{"choice":"h"}'}}]}),
            ("anthropic", {"content": [{"type": "text", "text": '{"choice":"h"}'}]}),
        ):
            provider = Provider({"adapter": adapter, "endpoint": "http://127.0.0.1:18912/fixture",
                                 "model": "test", "key_env": "DIRECTOR_FIXTURE_KEY"})
            with patch.object(provider.opener, "open", return_value=io.BytesIO(json.dumps(body).encode())) as send:
                prediction = provider(replay, 2000)
                req = send.call_args.args[0]
            self.assertEqual(valid_choice(replay, prediction.response), "h")
            self.assertEqual(prediction.error, "")
            payload = json.loads(req.data)
            delivered = json.loads(payload["messages"][-1]["content"])
            self.assertEqual(delivered["offers"][0]["label"], "Hidden discovery (location withheld)")
            self.assertNotIn("rule_choice", delivered)
            self.assertNotIn("private-frame-token", str(payload))
            self.assertNotIn("Injected secret copy", str(payload))

    def test_remote_plaintext_model_endpoint_is_not_supported(self):
        with self.assertRaises(ValueError):
            Provider({"adapter": "openai", "endpoint": "http://example.com/v1/chat/completions", "model": "test"})


if __name__ == "__main__":
    unittest.main()
