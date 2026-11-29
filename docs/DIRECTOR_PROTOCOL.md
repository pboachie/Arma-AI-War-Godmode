# AI War Match Director

This is the development contract for the next Dynamic World candidate. Neither the
existing Workshop package nor installed Core is replaced by this work. The first
target is the supported stock Conflict sessions on Everon and Arland. Older
clients keep their existing SITREP and command behavior.

## Decisions and authority

Core owns terrain and faction validation, native game tasks and AI assignments,
recovery item identity, population limits, lifetimes and cleanup. It reports
outcomes. The middleware is the single coordinator for automatic content,
personally scoped offers and AI squad roles. An optional model can rank the
director's currently offered choices and write short public dressing. It never
issues arbitrary gameplay commands or coordinates.

The same deterministic, event-driven planner runs with no model. New decisions
use the current report, active tasks and available budget. Never hold up a game
request to wait on a model. Discard late or invalid model answers.
Set `GODMODE_DIRECTOR_MODEL_DEADLINE_S` for a slower provider (1–15 seconds,
default 2). Model work remains asynchronous. The default
mode is **Off** unless the compatible game middleware is configured with
`GODMODE_DIRECTOR_START_MODE`. **Observe** runs the planner without applying decisions.
**Assist** lets an operator apply a reviewed suggestion. **Auto** applies
eligible choices within the mode rules. Only Assist and Auto take over the old
automatic writer for a negotiated match. Existing in-flight tasks, standard
Conflict and manual commands continue. Pausing does not erase active content.

Use bounded regional activity, downtime, admission caps and cooldowns to select
beats. A solo match should get one clear route. Higher-population matches can
use two concurrent sectors in this candidate, still under game-side limits.
Fresh local contacts and in-game engagement hold back new activity in their
sector. Existing difficulty and pacing signals can defer enemy investigations
without increasing individual player difficulty. Launch the
**hold → hidden discovery** branch only on a confirmed hold completion.
A failure or expiry returns to recovery pacing without unlocking the clue.
When supported, a confirmed hidden discovery may lead to a short recover-and-deliver
contract. Map anchor selection is data-driven and avoids current objectives and
protected or unsuitable placement. Faction and progress are game authoritative.

Keep personal offers separate from shared game balance. A late joiner can get a
rally pointer, a solo explorer an optional clue and a coordinated group a
contract pointer. Choose those with rules, no one-model-call-per-player. Native
private guidance uses the intended match-local recipient, a short TTL and a
cooldown. Unrevealed secrets are excluded from ordinary state, model contexts
and dashboard decision traces. No player display names enter director prompts.

## Game wire contract

Keep `dynamic_world`, `dynamic_world_sync`, legacy commands and Side Operations
compatible. Add an optional `director_runtime` on authenticated
`POST /api/game-master` reports. Add `director_sync` only on matching opted-in
replies. Do not expose either extension through ordinary telemetry or replay.

Every report and directive has integer `version: 1`, `session_id` matching
Dynamic World on the same report, `terrain_id` (`everon` or `arland`),
`scenario_id: "conflict"` and a nonnegative integer `revision`. A new directive
has exactly last processed revision plus one. The game retains the last receipt
for retries. A repeat never executes twice. Ignore different matches and
out-of-order requests. A recognized but rejected directive consumes its
revision and gets a receipt. IDs for directives and objectives are 32 lowercase
hex characters. Reasons are short stable codes without locations or private text.

`director_runtime` has these additional fields:

- `capabilities` — array of supported capabilities from
  `guard`, `investigate`, `escort`, `return_to_reserve`, `reserve_group`,
  `player_guidance`, `recovery`. Advertise only implemented capabilities.
- `budget` — `group_limit`, `groups_in_use`, `assignment_limit`,
  `assignments_in_use` (nonnegative integers) and optional finite
  `server_fps` (omit when unavailable).
- `ack` — omit initially, otherwise `{operation_id, revision, status, reason}`,
  status `applied` or `rejected`, reason may be empty.
- `assignments` — bounded list of
  `{operation_id, group_id, role, state, seconds_remaining, reason}`. Roles are
  the four squad behaviors above or `manual` for a manual reservation. States
  are `started`, `completed`, `failed`, `expired`, `released`. Reserve at
  most one director or operator assignment per group. Report bounded recent
  terminal outcomes. No routes, positions, narratives or player IDs here.

`director_sync` is the common envelope plus `operation_id` and `action`, with
only the documented action fields:

| Action | Additional fields |
| --- | --- |
| `assign` | `group_id`, `role`, finite world `x`, `z`, `ttl_s` (15–600). For `escort` include `node_id` of the live recovery objective. The game binds the role to that actual objective. |
| `reserve` | `group_id`, `ttl_s` (15–600). Manual reservation pauses or releases the director's own waypoint for this group. |
| `release` | `group_id`. Retire only director-owned behavior/reservation, not an unrelated waypoint or entity. |
| `guide` | positive `player_id`, `guide_kind` (`rally`, `solo_clue`, `squad_contract`), finite world `x`, `z`, `ttl_s` (15–120). Verify a live eligible recipient and provide a private temporary task or equivalent. A clue hint points to a public landmark, never directly exposes an undiscovered secret. |

Existing Dynamic World operations are the single content delivery path. Add the
optional `recovery` node kind with `delivery_x` and `delivery_z` in addition to
the normal node fields. No new fields are sent to old runtime clients. Enable
the recovery template only when `director_runtime.capabilities` advertises it.
The game verifies two dry placements, tracks the exact spawned recoverable
item and only completes delivery for an eligible player. Clean up owned
items safely and preserve player assets. Native tasks and outcome states use
the same Dynamic World lifecycle. No stock victory changes.

## Dashboard API

In a fleet, select a game on the Field Intelligence page and open **Director**.
The hub forwards reads and actions only to that selected game. Dynamic World
1.1.0 requires Core 1.0.11. Custom scenarios that do not negotiate the runtime
keep their legacy automation.

An occupied authored hold counts toward the engine's roster-dependent hold limit.
The Director waits without replacing the authored objective and retries admission
when the slot frees. This is separate from the total Director activity budget.

Dynamic World 1.1.1 can add `native_ai_tracks` to an authenticated game report.
The selected game's Field Intel response exposes this array only for a fresh,
calibrated match. Each row contains `track_id`, `side`, `faction`, and
`position` as east, altitude, north. These are nearby native AI observations
relative to the nearest sampled player faction, not commandable squads. They
are excluded from ordinary state, prompts, and Director replays. There is no
complete-world census. The addon caps each report to eight nearby samples and
64 tracks, and rotates through separated player locations over successive reports.

Core 1.0.12 adds the same read-only contacts to the custom AI War Everon and
Relay Rush scenarios. It sends a `core_map_intel` envelope on their existing
authenticated SITREPs. The envelope contains `version`, `session_id`,
`terrain_id`, `scenario_id`, the calibrated Everon `bounds`, and `tracks`.
Each track uses the stock format above. An empty array means the scope is
verified but there are no nearby qualifying contacts.

For these custom games, the admin snapshot exposes `native_map_scope`, and
Field Intel exposes a matching `native_live` plus `native_ai_tracks`. Neither
opens the map-order, authoring, or Director control scope. The game must be
current and calibrated before markers render. Stock Conflict continues to
use its Dynamic World report and never advertises both native feeds.

The existing admin key protects these routes. The game key cannot author
settings or see the dashboard. Use `GET /api/dashboard/director` for the view:

```json
{
  "mode": "off",
  "live": null,
  "sectors": [],
  "proposals": [],
  "groups": [],
  "log": [],
  "objectives": []
}
```

- `live` is null or
  `{session_id, terrain_id, scenario_id, capabilities, budget}`.
- Sector rows are `{id, label, x, z, phase, players, cooldown_s}`; coordinates
  are public sector centers, not private discovery or personalized pins.
- Proposal rows are `{id, kind, sector_id, label, reason, source, state}`.
  Source is `rules` or `model`. State is `available`, `queued`, `applied`,
  `rejected` or `stale`.
- Group rows are `{group_id, label, role, state, seconds_remaining}`.
- Log rows are `{at, label, reason, source, state, sector_id}`.
- Objective rows are `{id, sector_id, kind, state, progress_pct}` for active
  and recent terminal public holds and recoveries with game receipts. The map
  shows their active progress at public sector centers. Never include hidden
  discovery IDs, geometry, personalized recipients or briefing text here.

`POST /api/dashboard/director/action` accepts exactly one of:

- `{action: "set_mode", mode: "off" | "observe" | "assist" | "auto"}`
- `{action: "approve", session_id, proposal_id}` for a current Assist proposal
- `{action: "reserve", session_id, group_id, ttl_s}` with 15–600 seconds
- `{action: "release", session_id, group_id}`

The request may queue a change. Only an authoritative game receipt warrants an
applied status. Reject stale sessions or groups, and retain manual access.

## Comparison and evidence

The optional admin-only replay export is a bounded, versioned object
`{schema_version: 1, frames: [...]}`. A frame is
`{frame_id, terrain_id, player_count, offers, rule_choice}`, with offer rows
`{id, kind, sector_id, label}`. Reserve the literal `wait` for abstention.
The typed model response is `{choice, briefing?}`. Briefings have a maximum
of 200 printable characters and are omitted for hidden beats and abstention.
No private positions or player identifiers are part of a replay frame.

Evaluate identical recorded decision frames against the deterministic picker,
the current model and an explicitly configured candidate. A frame contains the
same finite offered choices for each picker. Record valid, timely and repeated
choices, no-op/timeout rates and suggestions requiring fallback. Replay scores
are not proof that real players found a match more fun. Separately measure time
to useful objectives, ignored and completed beats, game frame time, join-in-progress
and representative multiplayer. Do not switch the deployed model or call a paid
provider from test fixtures. Verify both stock terrains with model disabled,
expiry, duplicate and out-of-order delivery, role retirement, wrong-map
rejection and secret isolation. Keep package, fixture and live-client evidence
separate.
