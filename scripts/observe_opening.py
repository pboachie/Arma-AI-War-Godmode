"""Emit a private game's minimal readiness snapshot, optionally POST it over HTTPS.

Run once per sample with GODMODE_API_KEY set. Use --port for a local SSH
forward or isolated middleware. Set OBSERVER_URL and OBSERVER_TOKEN for
authenticated delivery. Configure a separate token and receiver path per game.
Schedule every 15 seconds if desired. Receivers should expire old samples
using sampled_at and report_age_s. PingPlayers delivery is measured separately.
"""
import argparse
import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def number(value):
    return type(value) in (int, float) and 0 <= value < float("inf")


def mode(value, allowed):
    return value if value in allowed else None


def summarize(data):
    age = data.get("report_age_s")
    runtime = data.get("runtime") or {}
    full = number(age) and age < 75 and runtime.get("stage") == "full"
    opening = (data.get("opening") or {}) if full else {}
    posts = opening.get("posts")
    staffed = None
    if isinstance(posts, list) and all(all(number(row.get(k)) for k in
            ("alive", "staffed", "planned")) for row in posts):
        staffed = sum(0 < row["planned"] == row["staffed"] <= row["alive"] for row in posts)
    ledger = runtime.get("ledger") or {}
    census_age = ledger.get("census_age_s", 0)
    budget = None
    if (full and "ledger" in runtime.get("capabilities", []) and number(census_age)
            and age + census_age < 75 and all(number(ledger.get(k))
            for k in ("active", "total", "reserved", "line_other"))):
        used = max(ledger["active"], ledger["total"]) + ledger["reserved"]
        budget = {"used": used, "placement_line": ledger["line_other"],
                  "remaining": max(0, ledger["line_other"] - used)}
    return {"version": 1, "sampled_at": int(time.time()),
            "report_age_s": age if number(age) else None,
            "requested": mode((data.get("mode") or {}).get("mode"), ("off", "observe", "maintain", "full")),
            "applied": mode((opening.get("policy") or {}).get("keeper"), ("none", "observe", "maintain", "full", "halt")),
            "staffed_posts": staffed, "placement_budget": budget}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    opener = build_opener(ProxyHandler({}), NoRedirect())
    read = Request(f"http://127.0.0.1:{args.port}/api/dashboard/opening",
                   headers={"X-API-Key": os.environ["GODMODE_API_KEY"]})
    with opener.open(read, timeout=8) as response:
        payload = json.dumps(summarize(json.load(response))).encode()
    url = os.environ.get("OBSERVER_URL")
    if not url:
        print(payload.decode())
        return
    dest = urlsplit(url)
    if dest.scheme != "https" or not dest.hostname or dest.username or dest.query or dest.fragment:
        raise SystemExit("Use an HTTPS receiver URL without credentials, query or fragment")
    send = Request(url, data=payload, headers={"Content-Type": "application/json",
                   "Authorization": "Bearer " + os.environ["OBSERVER_TOKEN"]})
    with opener.open(send, timeout=8) as response:
        print("Observer delivery HTTP", response.status)


if __name__ == "__main__":
    try:
        main()
    except HTTPError as error:
        raise SystemExit(f"HTTP {error.code} during observer sampling or delivery")
    except URLError:
        raise SystemExit("Observer connection failed")
