#!/usr/bin/env python3
"""Collect scoped, anonymous outcomes from an operator-run fictional match."""

import argparse
import json
import math
import os
from pathlib import Path
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


TERMINAL = {"completed", "expired", "cancelled", "failed"}
ROUTES = ("/api/dashboard/director", "/api/game-state", "/api/dashboard/content")


def number(value):
    return value if type(value) in (float, int) and abs(value) <= 1e12 and math.isfinite(value) else None


class Playtest:
    def __init__(self):
        self.scope = None
        self.first = self.last = None
        self.active_at = self.progress_at = None
        self.director_active_at = self.director_progress_at = None
        self.states = {}
        self.director_states = {}
        self.fps = []
        self.samples = 0
        self.peak = 0
        self.stop_reason = "observation_finished"

    def observe(self, director, game, content):
        live = director.get("live") or {}
        game_scope = game.get("map_scope") or {}
        content_scope = content.get("live") or {}
        sid, terrain = live.get("session_id"), live.get("terrain_id")
        mode = director.get("mode")
        if (not sid or terrain not in ("everon", "arland") or mode not in ("off", "observe", "assist", "auto")
                or game_scope.get("session_id") != sid or game_scope.get("terrain_id") != terrain
                or game_scope.get("calibrated") is not True
                or content_scope.get("session_id") != sid or content_scope.get("terrain_id") != terrain
                or content_scope.get("calibrated") is not True):
            return False
        scope = (sid, terrain, mode)
        if self.scope and scope != self.scope:
            self.stop_reason = "match_or_mode_changed"
            return False
        stamp = number(game.get("timestamp"))
        age = number(game.get("age_seconds"))
        roster = (game.get("state") or {}).get("player_count")
        if (stamp is None or age is None or not 0 <= age < 75
                or type(roster) is not int or not 0 <= roster <= 200
                or (self.last is not None and stamp <= self.last)):
            return False
        if self.first is None:
            if roster == 0:
                return False
            self.first = stamp
        self.scope = scope
        self.last = stamp
        self.samples += 1
        self.peak = max(self.peak, roster)
        actual_fps = number((live.get("budget") or {}).get("server_fps"))
        if actual_fps is not None and 0 < actual_fps <= 1000:
            self.fps.append(actual_fps)
        observations = []
        for node in content.get("drafts", []):
            if node.get("terrain_id") != terrain:
                continue
            runtime = node.get("runtime") or {}
            observations.append((False, node.get("node_id"), node.get("node", {}).get("kind"), runtime))
        observations.extend((True, row.get("id"), row.get("kind"), row) for row in director.get("objectives", []))
        for automatic, node_id, kind, runtime in observations:
            state = runtime.get("state")
            if (not isinstance(node_id, str) or kind not in ("hold_zone", "recovery")
                    or state not in TERMINAL | {"active"}):
                continue
            if state == "active":
                if self.active_at is None:
                    self.active_at = stamp
                progress = number(runtime.get("progress_pct"))
                progressed = progress is not None and 0 < progress <= 100
                if self.progress_at is None and progressed:
                    self.progress_at = stamp
                if automatic:
                    if self.director_active_at is None:
                        self.director_active_at = stamp
                    if self.director_progress_at is None and progressed:
                        self.director_progress_at = stamp
            self.states[automatic, node_id] = state
            if automatic:
                self.director_states[node_id] = state
        return True

    def view(self):
        def delta(end):
            return round(end - self.first, 1) if end is not None else None

        fps = sorted(self.fps)
        def state_counts(states):
            return {state: sum(value == state for value in states.values()) for state in sorted(TERMINAL | {"active"})}

        return {
            "schema_version": 1,
            "evidence_scope": "fresh populated match reports, not a controlled comparison",
            "terrain": self.scope[1] if self.scope else None,
            "mode": self.scope[2] if self.scope else None,
            "samples": self.samples,
            "peak_reported_players": self.peak,
            "observed_seconds": delta(self.last),
            "seconds_to_first_observed_active_objective": delta(self.active_at),
            "seconds_to_first_observed_progress": delta(self.progress_at),
            "objective_already_in_progress_on_first_sample": self.progress_at is not None and self.progress_at == self.first,
            "visible_objective_states": state_counts(self.states),
            "director_objective_states": state_counts(self.director_states),
            "seconds_to_first_observed_director_objective": delta(self.director_active_at),
            "seconds_to_first_observed_director_progress": delta(self.director_progress_at),
            "server_fps_samples": len(fps),
            "p10_reported_server_fps": fps[math.ceil(len(fps) * .10) - 1] if fps else None,
            "stop_reason": self.stop_reason,
        }


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", default="http://127.0.0.1:8080")
    parser.add_argument("--duration", required=True, type=int, help="Observer lifetime in seconds")
    parser.add_argument("--interval", type=int, default=5)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    url = urlsplit(args.origin)
    if (not url.hostname or url.username or url.password or url.query or url.fragment or url.path not in ("", "/")
            or (url.scheme != "https" and not (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1")))):
        parser.error("Use a trusted HTTPS origin or a local HTTP tunnel")
    if not 5 <= args.interval <= 60 or not 5 <= args.duration <= 7200:
        parser.error("Use a 5–60 second interval and 5–7200 second duration")
    key = os.getenv("GODMODE_API_KEY")
    if not key:
        parser.error("Set GODMODE_API_KEY in the process environment")
    opener = build_opener(NoRedirect())

    def get(route):
        request = Request(args.origin.rstrip("/") + route, headers={"X-API-Key": key, "Accept": "application/json"})
        with opener.open(request, timeout=5) as response:
            raw = response.read(2**20 + 1)
        if len(raw) > 2**20:
            raise ValueError("Report too large")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("Unexpected report shape")
        return value

    trial = Playtest()
    until = time.monotonic() + args.duration
    try:
        while time.monotonic() < until:
            try:
                trial.observe(*(get(route) for route in ROUTES))
            except (URLError, OSError, ValueError, TypeError, AttributeError):
                pass
            if trial.stop_reason == "match_or_mode_changed":
                break
            time.sleep(max(0, min(args.interval, until - time.monotonic())))
    except KeyboardInterrupt:
        trial.stop_reason = "stopped_by_operator"
    args.output.write_text(json.dumps(trial.view(), indent=2) + "\n", encoding="utf-8")
    if not trial.samples:
        parser.exit(1, "No populated, matching fresh report was observed. No playtest results claimed.\n")


if __name__ == "__main__":
    main()
