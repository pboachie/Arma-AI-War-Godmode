# AI War opening readiness

Opening readiness is an additive protocol for Core 1.0.15 and the paired
middleware release. It prepares the opening of a fictional Arma Reforger match
without an LLM. It does not change the wire formats for Dynamic World, the
Match Director, native map intel, side operations, or Assets.

## Decisions and authority

- The middleware proposes a plan for the reported terrain, scenario, and
  headquarters draw. The atlas suggests candidates. The game census tells it
  what exists. A wire-plan site needs a usable Core verdict for the
  requested use, and Core checks the live world again before placing anything.
  A plan cannot send an arbitrary prefab, faction, or placement coordinate.
  Probes carry candidate positions. Policy circles can only exclude areas.
- Core owns the AI budget and decides when to seed, staff, treat, or restore
  a post. It counts native AI, scenario forces, keeper posts, command groups,
  crews, placements, and side-operation AI. The engine limit still applies.
  The Director-leased count is a subset, not another population to add.
  With the default `guard` ledger, the keeper can be refused while other
  writers keep their existing limits. `observe` reports without enforcing
  ledger reservations. `enforce` also checks eligible Core spawns and never
  refuses a Relay Rush wave. Read `evictions` as the last sample, not a total.
- Connected and deployed are different. Core reports `starting`, `empty`,
  `staging`, `unattended`, `live`, `cooldown`, or `ended`. It treats an
  unknown phase as live. On supported scenarios, a long deploy-menu idle can
  permit maintenance without allowing removal of a living group. Nearby
  deployed players and observers, including preloading players, still matter.
  Relay Rush has no unattended maintenance, connect-time top-up, or late scaling.
- An unseen loss can be restored under the keeper's back-off, budget, hazard,
  and player-proximity checks. A player-attributed clear makes a no-spawn
  tombstone. The default radius is 300 m and shrinks to 150 m after the next
  episode closes. It lifts at its own idle-time limit or after the second
  episode closes, whichever comes first. A witnessed or contacted loss is not
  proof of player credit and is not automatically restored. Core distinguishes
  a parked group from a wipe. Treatment counts as injury evidence. It does
  not fix a bad site.
- Everon uses its authored posts as a fallback. Relay Rush only accepts
  ambient pickets while nobody is connected and its keep-clear data is
  available. On stock Arland, the middleware's starter keeper uses Dynamic
  World for the hold and Core for separate FIA posts. Loading a saved world
  gates the starter and keeper. The Director, when live, still owns its own
  work. A saved Director setting is not evidence of a live Director.
- Opening planning and learning do not call a model. Neither the planner
  nor a separate model-driven lane can override Core's placement or keeper
  admission checks. When middleware is down, an armed Core can maintain its
  existing plan. The game profile provides an independent kill switch. [Modes, fallbacks and rollback](OPERATIONS.md#configure-opening-readiness)

## Game wire contract

Use the game key in `X-API-Key`. On authenticated full reports to
`POST /api/game-master`, Core advertises `core_runtime_v1=1` once in the
query when its runtime exists, its scenario identity is verified, and the
kill file is absent. The middleware accepts exactly one value of `1` for
this flag. When enabled, it includes `core_runtime_v1: true` on HTTP 200
flagged full replies, even when no opening sync is due. It does not add
readiness fields to an unflagged reply or to short command pickup.

| Stage | Wire |
| --- | --- |
| Inert or unsupported | No flag or readiness envelopes. |
| `hello` | Flag and a small `core_runtime` advertisement with `version`, `build`, `session_id`, `terrain_id`, `scenario_id`, and `stage`. No `core_opening`. |
| `full` | After a successful hello, `core_runtime` adds capabilities, armed state, presence, draw and base facts, and the ledger when available. `limits` and `forces` are sent at bootstrap or on request. `core_opening` reports the keeper state. |

The opening `session_id` identifies a Core world. It is not the pickup,
native map intel, or Dynamic World session. Optional envelopes are checked
independently of the host report. A missing or invalid envelope is not an
empty match. Core bounds outgoing values before packing and the middleware
rejects malformed or out-of-range readiness data. Version 1 uses bounded ASCII
tokens, not free text. Game-bound objects contain scalar integers and strings.
Numbers within array rows are decimal strings, flags within the sync object
are `0` or `1`, and rows have no nested arrays.

The version 1 `core_opening` header reports `revision`, `ack`,
`policy`, `census`, `plan`, `episode`, and `store`. Before the first
policy or plan, the respective ID can be empty. The policy is the
game's echo of what is in force, not the middleware setting. The echo can
be `none` before a policy applies. Plan sources
are `wire`, `stored`, `authored`, or `none`. The post rows report
staffing, injury, waypoint mode, block reasons, and other game evidence.
Terminal results, loss events, timeline samples, and tombstones are
separate arrays. The wire reserves optional `carry` for previous-world
outcomes. This candidate does not advertise `carryover` or reload those
outcomes into a new world. Unknown episode state is treated as open and
produces no new plan.

| Full reply field | Meaning |
| --- | --- |
| `core_opening_sync` | Version and world-scoped scalar header. `outcome_ack` acknowledges durably recorded outcomes. `want_facts` asks for limits and forces. `sites` opens or continues the census loop. An empty `operation_id` means no operation. |
| `core_opening_zones` | Present with a `policy` operation. Up to 64 string-only rows describe exclusion circles. They forbid placement and are not spawn orders. |
| `core_opening_rows` | Present with a `plan` operation. Up to 24 string-only rows name the tier, beat, role, allowed force and order, and vetted site. Optional alternates and patrol legs are site references, not positions. |

`policy` sets rules and bounds. Core arms after applying a `maintain`
or `full` policy and disarms on `observe` without deleting living groups.
The wire also allows `halt`, which keeps Core armed but pauses keeper work
in the current world. It is not a dashboard mode. Both ends bound
`unattended_s` to 86,400, `witness_s` and `restore_window_s` to 604,800,
and `scenario_reserve` to 1,024. A `plan` must match the world, draw, census digest, and game
limits. A bad row rejects the entire plan. An applied plan can still have
blocked or rejected posts at seed time. `clear` withdraws the plan and
removes its stored slots for that draw, without removing living groups.
`stand_down` withdraws keeper records, stops keeper actions, and removes the
opt-in marker. It does not remove living groups either.

Core consumes only the next operation revision for the current world.
Duplicates and skipped revisions do not replace its last receipt. A
consumed operation reports `applied` or `rejected` with its revision
and reason. The middleware keeps one durable in-flight operation in
`opening_state/outbox.json`, retries the same operation when eligible
and reconciles it against the game receipt after restart. An advanced game
revision with a different receipt makes the old operation stale. An unknown
current plan is observed rather than replaced just because middleware
restarted. **Queued**, **Sent**, **Applied**, and a game-reported
`ready` post describe different events. A sync always carries the hello.
If the complete compact reply with the opening keys would exceed 131,072
UTF-8 bytes, the middleware omits the sync, rows and zones for that cycle,
retains the hello if eligible, and leaves the operation pending.

Core retains up to 32 unacknowledged outcomes and ships up to eight per
full report. Receipt is at least once. The middleware deduplicates by world
and outcome sequence before advancing the durable acknowledgement. Read the
sequence high-water mark and drop count when evidence is incomplete. The
nominal total report budget is 30,000 characters. Core sheds optional detail
before dropping `core_opening` on a large report. It keeps the host report
intact and does not send a partial tombstone list. See `core_runtime.shed`.
Do not infer no losses, no posts, or no risks from a shed report.

### Site census and probes

`POST /api/game-master/sites` uses the game key and its own eight-per-second
bucket. The body cap is 64 KiB. A fresh negotiated full report must pair
the same world, bridge instance, terrain, and scenario and advertise `census`
before the route accepts pages. Core starts on `sites: 1` and sends one
frame at a time. The loop pauses on errors and can resume after another full
reply asks for it.
This is not the Assets route and does not consume command pickup.

A frame carries version, world and bridge identity, `offset`, `probe_seq`,
enumeration status and digest, and up to 48 `sites` rows. The cursor
advances through enumerated rows and verdicts and is bounded to 1,048,576.
The 1,024-row ceiling applies only to enumerated rows. A header-only
resume uses `offset: -1`. The reply carries `next_offset`,
`probe_seq`, and up to 24 string-only `probes`. `next_offset: -1`
with no probes ends the loop. At most 512 new probes are issued per session.
Use `post`, `hold`, `vehicle`, or `waypoint`. Answers and their
cache entries are keyed by `(site_id, use)`. Repeating that pair in a
page is invalid. Asking about the same site for another use is valid.

Treat site tokens as opaque. Named bases use `base_` plus the sanitized
entity name. Unnamed bases encode metres rounded half away from zero, so
even the token can disclose a position. Base IDs are cut to 40 characters
before adding any collision suffix within that cap. The long-site-ID fold
uses the full sanitized ID before truncation. The enumeration digest uses
ASCII order. Never publish raw tokens, positions, frames or private geometry.
Probes ask a question and never spawn anything. A `408` means the upload
timed out, `409` calls for a fresh paired report, `413` means the body is
too large, `422` means the frame is invalid and `429` means the census
bucket is full.

### Mixed versions and restarts

| Pairing | Expected behavior to qualify |
| --- | --- |
| Core 1.0.14 and new middleware | No hello or sync for an unflagged report. The readiness keeper does not arm. Middleware-only status fixes, supply rules and the optional gated Arland legacy starter still apply. |
| Unarmed Core 1.0.15 and middleware v3.0.13 | The old middleware ignores the advertisement. Legacy seeding remains available, without the marker-gated keeper or ledger admission. |
| Armed Core 1.0.15 and reachable old or startup-off middleware | The first successful hello-less reply suspends a stored-plan start. Three consecutive successful hello-less replies over at least 90 seconds stand the game down. Failures are not successful hello-less replies. A hello resets the count. |
| Armed Core and unreachable middleware | The keeper maintains its existing plan. On a new world with a valid opt-in marker and no successful full reply, it can use a stored plan for that draw after the grace period, or its scenario fallback if eligible. It does not treat an outage as rollback. |

Core keeps paired A/B profile files for the opt-in marker and plan slots.
It checks the sequence and fold before loading. A marker normally expires
seven days after the last hello. Core can also write a snapshot of
unacknowledged outcomes, but this candidate does not replay it across worlds.
A failed profile self-test means `store_volatile`, with no disk-backed
fallback. The kill file works without middleware. Neither rolling back nor
standing down permits a second legacy seed in a world already seeded by the
keeper. [Game profile files](ADDON_SETUP.md#keep-the-readiness-profile-private)

## Dashboard API

Use the admin key. Read and change only the intended middleware or
registered game. A fleet hub forwards allowlisted requests for one game
using that peer's admin access. It does not forward game-key traffic for
Core. An old peer may lack the Readiness routes. Missing data is not zero.

| Task | Direct route | Fleet route |
| --- | --- | --- |
| Read Readiness | `GET /api/dashboard/opening` | `GET /api/dashboard/games/{game_id}/field/opening` |
| Request an action | `POST /api/dashboard/opening/action` | `POST /api/dashboard/games/{game_id}/field/opening_action` |

An abridged not-yet-negotiated view omits map, census, and evidence fields
in this example.

```json
{
  "mode": {"mode": "maintain", "source": "env", "revision": 0},
  "runtime": null,
  "opening": null,
  "operation": null,
  "decision": null,
  "learning": null,
  "report_age_s": null
}
```

`profile` describes checks and their evidence grades. `runtime` and
`opening` contain the latest game echoes or are absent. `last_runtime` is
historical. Without a full runtime, the server clears prior-world opening,
map, decision and operation data from the view. A fresh legacy report may
still supply inferred checks and its own starter status. `operation`
reports delivery and receipt state. `decision` is what the planner chose,
not what spawned. `sites`, `zones`, and
`frontier` support the private map overlay. `starter`, `census`,
`learning`, `log`, and `store` show the corresponding evidence,
summary or fault. Treat stale data as historical. Authenticated
`GET /api/health` exposes small `director`, `opening`, and
`starter` summaries for fleet polling, not the full evidence dossier.

Send an object with `action` and only the fields for that action.

| Action | Fields and scope |
| --- | --- |
| `set_mode` | `mode` is `off`, `observe`, `maintain`, or `full`. Use `revision` from the current mode view, not the game operation revision. This can save a setting without a negotiated world. |
| `replan`, `clear`, `stand_down` | Current `session_id` and mode `revision`. All require an accepted full report for the current world less than 75 seconds old. Re-plan and clear also require an idle phase with nobody connected or deployed, Maintain or Full, and no operation in flight. Stand down can be requested during a match. |
| `ban`, `unban`, `pin`, `unpin` | `site_id` in the current learning context. Changes preferences for future plans. A pin never bypasses a game check. |
| `force_theme`, `freeze`, `unfreeze` | `theme` for `force_theme` (empty clears the preference). Freeze and unfreeze take no other fields and do not stop the keeper. |
| `export`, `reset` | `terrain_id` and `scenario_id` for the current learning context. Reset also requires `confirm` equal to that terrain. |

Learning actions require the same fresh full report, a supported context and
learning not set to `off`. The dashboard cannot unfreeze learning set to
`frozen` at startup. Reload after a stale revision or a changed match
(`409`). A successful action response may only record intent. Check the
next matching game echo for effect. There is no restore action for a cleared post. The server rejects
`restore`.

## Comparison and evidence

Compare openings by scenario, draw and population band. The learner uses a
bounded versioned reward from opening-window pace, engagement, cost,
reliability and objective evidence. It learns theme and site preferences,
road sections, population priors, route results, reliability and quarantine.
Missing or contaminated evidence does not become a clean reward. Freeze
stops statistical updates but still allows safety evidence to remove risk.
With learning off, plan from priors and do not read or write learning state.

The learner stores bounded summaries and sanitized decision frames, not
player IDs, names, positions, or raw SITREPs. The pane hides solo episode
rows older than seven days or with no reported age. The current learner
does not send episode ages, so its solo rows are
only shown as aggregates once at least five are available. Export provides
aggregates and sanitized frames, not per-episode history. Treat exports,
census, private input files, dashboard maps and game profiles as private.
Site tokens can reveal positions even in a sanitized export.

With the model disabled, compare fixed seeds and fixed inputs. Use the
offline evaluator for deterministic comparisons and inspect the actual game
receipt separately. In the pinned offline Arland E audit, mean first-contact
displacement was 135.67 m across the 50-seed cohort against a 150 m target.
That is an open warning, not a lower target or proof that no valid
distribution can reach it. Warm Everon Maintain wall p95 was 13.33 to
14.32 ms against a 50 ms reference threshold, but individual calls took
longer than 50 ms. The north-draw Full wall p95 was 69.98 ms even though
thread-CPU p95 was 31.25 ms. These are offline measurements on one host,
not a deployment-host bound. Historical decision-frame replay does not
establish exact reconstruction of the last 16 live planner calls.

Keep offline tests, package checks, browser behavior, Mode S engine
qualification, and real-client confirmation separate. None establishes
publication, deployment, or how real players experienced the opening.
[Development checks and local qualification](DEVELOPMENT.md#qualify-opening-readiness-locally)

### Independent observers

Run `python3 scripts/observe_opening.py --port 8080` on the operator host with
its admin key in GODMODE_API_KEY. The helper prints one allowlisted sample.
For outbound delivery, set OBSERVER_URL to the listener's private HTTPS
receiver and OBSERVER_TOKEN to a separate, per-game bearer credential.
Schedule the command once every 15 seconds. Use one local port and receiver
credential per game. The receiver should discard out-of-order samples and
expire evidence when report age plus elapsed time reaches 75 seconds.
Compare the requested mode, echoed policy, fully staffed post count, and
placement budget. Missing evidence is null. Record the first PingPlayers
POST status separately during the hosted session.

[Four synthetic listener samples](examples/readiness-observer.json) show
waiting, Observe, Full pending, and Full applied in sequence.
