#!/usr/bin/env python3
"""Compare bounded game-director choices on the same sanitized replay frames."""

import argparse
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import socket
import sys
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "middleware"))
from director_choice import DIRECTOR_PROMPT, MODEL_DEADLINE_S, model_payload, parse_choice


SCHEMA = 1
WAIT = "wait"
MAX_FRAMES = 256
MAX_OFFERS = 32
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_REPLY_BYTES = 64 * 1024
DEFAULT_DEADLINE_MS = int(MODEL_DEADLINE_S * 1000)


@dataclass(frozen=True)
class Offer:
    id: str
    kind: str
    sector_id: str
    label: str


@dataclass(frozen=True)
class Frame:
    frame_id: str
    terrain_id: str
    player_count: int
    offers: tuple[Offer, ...]
    rule_choice: str

    def prompt_payload(self):
        # Do not send the baseline answer or the replay frame identifier.
        return model_payload(self.terrain_id, self.player_count, (vars(offer) for offer in self.offers))


@dataclass(frozen=True)
class Prediction:
    response: str | dict | None
    latency_ms: float
    error: str = ""


def plain(value, label, cap=128):
    if not isinstance(value, str) or not value or len(value) > cap or not value.isprintable():
        raise ValueError(f"Expected printable {label} of 1 to {cap} characters")
    if value.strip() != value:
        raise ValueError(f"Unexpected whitespace in {label}")
    return value


def require_keys(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() <= set(required) | set(optional):
        raise ValueError("Unexpected fields in director evaluation data")


def read_json(path):
    with path.open("rb") as source:
        data = source.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("Director evaluation input is too large")
    return json.loads(data)


def versioned(value, key):
    require_keys(value, ("schema_version", key))
    if type(value["schema_version"]) is not int or value["schema_version"] != SCHEMA:
        raise ValueError("Unsupported director evaluation schema")
    rows = value[key]
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_FRAMES:
        raise ValueError(f"Expected between 1 and {MAX_FRAMES} {key}")
    return rows


def load_frames(value):
    result = []
    used_ids = set()
    for row in versioned(value, "frames"):
        require_keys(row, ("frame_id", "terrain_id", "player_count", "offers", "rule_choice"))
        frame_id = plain(row["frame_id"], "frame id")
        terrain = plain(row["terrain_id"], "terrain id", 64)
        count = row["player_count"]
        if type(count) is not int or not 0 <= count <= 200 or frame_id in used_ids:
            raise ValueError("Invalid roster count or duplicate replay frame")
        used_ids.add(frame_id)
        if not isinstance(row["offers"], list) or len(row["offers"]) > MAX_OFFERS:
            raise ValueError("Replay frame has too many or invalid offers")
        offers = []
        option_ids = set()
        for option in row["offers"]:
            require_keys(option, ("id", "kind", "sector_id", "label"))
            offer = Offer(
                plain(option["id"], "offer id"),
                plain(option["kind"], "offer kind", 40),
                plain(option["sector_id"], "sector id", 64),
                plain(option["label"], "public offer label", 180),
            )
            if offer.id == WAIT or offer.id in option_ids:
                raise ValueError("Duplicate or reserved director offer id")
            option_ids.add(offer.id)
            offers.append(offer)
        baseline = plain(row["rule_choice"], "rules choice")
        if baseline != WAIT and baseline not in option_ids:
            raise ValueError("Recorded rules choice is not in the frame")
        result.append(Frame(frame_id, terrain, count, tuple(offers), baseline))
    return tuple(result)


def load_predictions(value, frame_ids):
    rows = {}
    for row in versioned(value, "responses"):
        require_keys(row, ("frame_id", "latency_ms"), ("response", "error"))
        frame_id = plain(row["frame_id"], "frame id")
        ms = row["latency_ms"]
        if frame_id in rows or frame_id not in frame_ids:
            raise ValueError("Duplicate or unrelated model response frame")
        if type(ms) not in (int, float) or not 0 <= ms <= 600_000 or not math.isfinite(ms):
            raise ValueError("Invalid model latency")
        if ("response" in row) == ("error" in row):
            raise ValueError("Expected exactly one model response or error")
        error = row.get("error", "")
        if error not in ("", "timeout", "provider_unavailable", "provider_protocol"):
            raise ValueError("Unknown model error category")
        if "error" in row and not error:
            raise ValueError("Expected a nonempty model error")
        rows[frame_id] = Prediction(row.get("response"), ms, error)
    return rows


def valid_choice(frame, reply):
    if isinstance(reply, dict):
        try:
            reply = json.dumps(reply, separators=(",", ":"))
        except (TypeError, ValueError, RecursionError):
            return None
    parsed = parse_choice(reply, {option.id: option.kind for option in frame.offers})
    return parsed[0] if parsed else None


def pctile(values, fraction):
    return round(sorted(values)[math.ceil(len(values) * fraction) - 1], 1) if values else None


def score(frames, predictions=None, *, deadline_ms=DEFAULT_DEADLINE_MS):
    """Separate model quality from what the player gets after rules fallback."""
    metrics = dict(frames=len(frames), valid=0, timely_valid=0, selected_beats=0,
                   waits=0, fallback=0, invalid=0, timed_out=0,
                   unavailable=0, effective_beats=0, repeated_beats=0)
    decisions = []
    elapsed = []
    last = {}
    rules = predictions is None
    for frame in frames:
        proposed = None
        observation = None if rules else predictions.get(frame.frame_id)
        if rules:
            outcome = "ok"
            proposed = frame.rule_choice
        elif observation is None:
            outcome = "unavailable"
        else:
            elapsed.append(observation.latency_ms)
            proposed = valid_choice(frame, observation.response)
            if observation.error == "timeout" or observation.latency_ms > deadline_ms:
                outcome = "timed_out"
            elif observation.error == "provider_unavailable":
                outcome = "unavailable"
            elif proposed is None or observation.error:
                outcome = "invalid"
            else:
                outcome = "ok"
        metrics["valid"] += proposed is not None
        if outcome == "ok":
            metrics["timely_valid"] += 1
            metrics["selected_beats"] += proposed != WAIT
            metrics["waits"] += proposed == WAIT
        else:
            metrics["fallback"] += 1
            metrics[outcome] += 1
        effective = proposed if outcome == "ok" else frame.rule_choice
        offer = next((item for item in frame.offers if item.id == effective), None)
        if offer:
            sector = (frame.terrain_id, offer.sector_id)
            metrics["effective_beats"] += 1
            metrics["repeated_beats"] += last.get(sector) == offer.kind
            last[sector] = offer.kind
        decisions.append({
            "frame_id": frame.frame_id,
            "proposed": proposed,
            "effective": effective,
            "outcome": outcome,
        })
    return {
        "metrics": {**metrics, "p50_latency_ms": pctile(elapsed, .50), "p95_latency_ms": pctile(elapsed, .95)},
        "decisions": decisions,
    }


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Provider:
    """Explicitly configured evaluation adapter, independent of the live server."""

    def __init__(self, profile):
        require_keys(profile, ("adapter", "endpoint", "model"), ("key_env", "json_mode", "token_field"))
        self.adapter = profile["adapter"]
        if self.adapter not in ("openai", "anthropic"):
            raise ValueError("Expected openai-compatible or anthropic adapter")
        self.model = plain(profile["model"], "model", 150)
        self.endpoint = plain(profile["endpoint"], "endpoint", 400)
        parsed = urlsplit(self.endpoint)
        local = parsed.hostname in ("127.0.0.1", "::1", "localhost")
        if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
                or (parsed.scheme != "https" and not (local and parsed.scheme == "http"))):
            raise ValueError("Use an HTTPS endpoint or local HTTP with no credentials in its URL")
        env = profile.get("key_env")
        if env and (not isinstance(env, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", env)):
            raise ValueError("Use a named environment variable for the model key")
        self.key = os.environ.get(env, "") if env else ""
        if env and not self.key:
            raise ValueError("Model profile key environment variable is not set")
        self.token_field = profile.get("token_field", "max_tokens")
        self.json_mode = profile.get("json_mode", False)
        if (self.token_field not in ("max_tokens", "max_completion_tokens")
                or type(self.json_mode) is not bool
                or (self.adapter == "anthropic" and (self.json_mode or self.token_field != "max_tokens"))):
            raise ValueError("Invalid provider output options")
        self.opener = build_opener(NoRedirect())

    def __call__(self, frame, deadline_ms):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        data = {"model": self.model, self.token_field: 256,
                "messages": [{"role": "user", "content": frame.prompt_payload()}]}
        if self.adapter == "anthropic":
            headers["anthropic-version"] = "2023-06-01"
            if self.key:
                headers["x-api-key"] = self.key
            data["system"] = DIRECTOR_PROMPT
        else:
            if self.key:
                headers["Authorization"] = "Bearer " + self.key
            data["messages"].insert(0, {"role": "system", "content": DIRECTOR_PROMPT})
            if self.json_mode:
                data["response_format"] = {"type": "json_object"}
        request = Request(self.endpoint, headers=headers, data=json.dumps(data).encode())
        start = time.perf_counter()
        output = None
        error = ""
        try:
            with self.opener.open(request, timeout=deadline_ms / 1000) as result:
                reply = result.read(MAX_REPLY_BYTES + 1)
            if len(reply) > MAX_REPLY_BYTES:
                raise ValueError("Oversized model reply")
            value = json.loads(reply)
            if self.adapter == "anthropic":
                output = "".join(part["text"] for part in value["content"] if part["type"] == "text")
            else:
                output = value["choices"][0]["message"]["content"]
            if not isinstance(output, str):
                raise ValueError("Model reply is not text")
        except TimeoutError:
            error = "timeout"
        except URLError as exc:
            error = "timeout" if isinstance(exc.reason, (TimeoutError, socket.timeout)) else "provider_unavailable"
        except (KeyError, IndexError, ValueError, TypeError, RecursionError):
            error = "provider_protocol"
        except OSError:
            error = "provider_unavailable"
        return Prediction(output, (time.perf_counter() - start) * 1000, error)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frames", required=True, type=Path, help="The admin replay export JSON")
    parser.add_argument("--output", type=Path, help="Write a JSON comparison instead of printing it")
    parser.add_argument("--deadline-ms", type=int, default=DEFAULT_DEADLINE_MS)
    profiles = ("current", "candidate")
    for lane in profiles:
        group = parser.add_mutually_exclusive_group()
        group.add_argument(f"--{lane}-results", type=Path, help="Recorded model responses without provider calls")
        group.add_argument(f"--{lane}-profile", type=Path, help="Send frames to an explicitly configured provider")
    args = parser.parse_args()
    if not 100 <= args.deadline_ms <= 90_000:
        parser.error("--deadline-ms must be between 100 and 90000")
    try:
        frames = load_frames(read_json(args.frames))
        ids = {frame.frame_id for frame in frames}
        lanes = {"rules": score(frames)}
        # Prevalidate both lanes before making any configured provider request.
        choices = {}
        for lane in profiles:
            result = getattr(args, f"{lane}_results")
            profile = getattr(args, f"{lane}_profile")
            if result:
                choices[lane] = load_predictions(read_json(result), ids)
            elif profile:
                choices[lane] = Provider(read_json(profile))
        for lane, source in choices.items():
            replies = ({frame.frame_id: source(frame, args.deadline_ms) for frame in frames}
                       if isinstance(source, Provider) else source)
            lanes[lane] = score(frames, replies, deadline_ms=args.deadline_ms)
        report = json.dumps({"schema_version": SCHEMA, "deadline_ms": args.deadline_ms,
                             "evidence_scope": "same replay frames, not player or runtime outcomes", "lanes": lanes}, indent=2) + "\n"
        if args.output:
            args.output.write_text(report, encoding="utf-8")
        else:
            print(report, end="")
    except (ValueError, OSError, RecursionError):
        # Inputs may contain secrets by mistake. Do not echo their contents or
        # provider responses in errors.
        parser.exit(2, "Invalid or unreadable director evaluation input/profile/output. Check the documented format and paths.\n")


if __name__ == "__main__":
    main()
