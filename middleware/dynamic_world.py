"""Drafts and an acknowledged, single-server Dynamic World outbox."""

import time
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator

from terrain_maps import TERRAINS


MAX_DRAFTS = 24  # Per terrain. The addon separately caps live tasks.
MAX_DIRECTOR_NODES = 2  # One durable branch cursor for each curated sector.
DIRECTOR_ACK_SECONDS = 150
MAX_REVISION = 2_147_483_647
LIVE_SECONDS = 75


def _printable(value: str) -> str:
    if value and not value.isprintable():
        raise ValueError("Text must be printable")
    return value


_Id = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
_Session = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_.-]+$")]
_Terrain = Literal["everon", "arland"]
_AuthoredKind = Literal["hold_zone", "hidden_discovery"]
_Kind = Literal["hold_zone", "hidden_discovery", "recovery"]
_Faction = Literal["US", "USSR"]
_Revision = Annotated[int, Field(ge=0, le=MAX_REVISION)]
_Coordinate = Annotated[float, Field(ge=-100000, le=100000, allow_inf_nan=False)]
_RuntimeState = Literal["active", "hidden", "completed", "cancelled", "expired", "failed"]
_LIVE_STATES = {"active", "hidden"}
_UNACKED = {"queued", "sent"}


class _Data(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class _Bounds(_Data):
    min_x: _Coordinate
    min_z: _Coordinate
    max_x: _Coordinate
    max_z: _Coordinate

    @model_validator(mode="after")
    def ordered(self):
        if self.min_x >= self.max_x or self.min_z >= self.max_z:
            raise ValueError("Invalid terrain bounds")
        return self


class _Ack(_Data):
    operation_id: _Id
    revision: _Revision
    status: Literal["applied", "rejected"]
    reason: str = Field(default="", max_length=80, pattern=r"^[A-Za-z0-9_:-]*$")


class _NodeReport(_Data):
    node_id: _Id
    state: _RuntimeState
    progress_pct: int = Field(ge=0, le=100)


class DynamicWorldReport(_Data):
    version: int = Field(ge=1, le=1)
    session_id: _Session
    terrain_id: _Terrain
    scenario_id: Literal["conflict"]
    bounds: _Bounds
    revision: _Revision
    ack: _Ack | None = None
    nodes: list[_NodeReport] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def consistent(self):
        if self.ack and (self.revision == 0 or self.ack.revision != self.revision):
            raise ValueError("Acknowledgement does not match report revision")
        if len({node.node_id for node in self.nodes}) != len(self.nodes):
            raise ValueError("Duplicate runtime nodes")
        return self

    @property
    def calibrated(self) -> bool:
        return all(abs(a - b) <= 0.5 for a, b in zip(
            TERRAINS[self.terrain_id].extent,
            (self.bounds.min_x, self.bounds.min_z, self.bounds.max_x, self.bounds.max_z),
        ))


class NodeFields(_Data):
    kind: _Kind
    title: Annotated[str, Field(min_length=1, max_length=100), AfterValidator(_printable)]
    briefing: Annotated[str, Field(max_length=300), AfterValidator(_printable)] = ""
    x: _Coordinate
    z: _Coordinate
    radius_m: Annotated[float, Field(ge=5, le=100, allow_inf_nan=False)]
    duration_s: Annotated[int, Field(ge=2, le=300)]
    timeout_s: Annotated[int, Field(ge=30, le=3600)]
    faction: _Faction
    delivery_x: _Coordinate | None = None
    delivery_z: _Coordinate | None = None

    @model_validator(mode="after")
    def valid_timing(self):
        if not self.title.strip() or self.duration_s > self.timeout_s:
            raise ValueError("A title and a duration no longer than the time limit are required")
        if (self.kind == "recovery" and (self.delivery_x is None or self.delivery_z is None)) or (
            self.kind != "recovery" and (self.delivery_x is not None or self.delivery_z is not None)
        ):
            raise ValueError("Only recovery nodes require a delivery position")
        return self


class DraftSave(_Data):
    terrain_id: _Terrain
    node_id: _Id | None = None
    draft_revision: _Revision = 0
    node: NodeFields

    @model_validator(mode="after")
    def authored_kind(self):
        if self.node.kind == "recovery":
            raise ValueError("Recovery is a negotiated Director objective")
        return self


class DraftAction(_Data):
    terrain_id: _Terrain
    node_id: _Id
    draft_revision: _Revision
    action: Literal["stage", "unstage", "activate", "cancel", "delete"]
    session_id: _Session | None = None


class DraftSuggestion(_Data):
    terrain_id: _Terrain
    kind: _AuthoredKind
    faction: _Faction
    x: _Coordinate
    z: _Coordinate


class _Stage(_Data):
    after_session: _Session | None


class _Delivery(_Data):
    operation_id: _Id
    session_id: _Session
    action: Literal["activate", "cancel"]
    state: Literal["queued", "sent", "applied", "rejected", "stale"] = "queued"
    revision: _Revision | None = None
    reason: str = ""


class _Draft(_Data):
    terrain_id: _Terrain
    draft_revision: _Revision
    node: NodeFields
    stage: _Stage | None = None
    delivery: _Delivery | None = None


class DirectorNode(_Data):
    sector_id: str = Field(pattern=r"^[a-z0-9_-]{1,24}$")
    node: NodeFields
    delivery: _Delivery
    outcome: Literal["completed", "cancelled", "expired", "failed"] | None = None
    review_after: float | None = Field(default=None, allow_inf_nan=False)
    requires_auto: bool = False


class _Saved(_Data):
    schema_version: Literal[1] = 1
    session_id: _Session | None = None
    terrain_id: _Terrain | None = None
    retired_sessions: list[_Session] = Field(default_factory=list, max_length=64)
    drafts: dict[_Id, _Draft] = Field(default_factory=dict, max_length=MAX_DRAFTS * len(TERRAINS))
    director_nodes: dict[_Id, DirectorNode] = Field(default_factory=dict, max_length=MAX_DIRECTOR_NODES)
    director_revision: _Revision = 0


def hold_slot_available(population: int, occupied: list[NodeFields], unknown_active: int = 0) -> bool:
    # Mirror the native dynamic-world hold limit, including on empty servers.
    limit = 4 if population >= 28 else 3 if population >= 12 else 2 if population >= 4 else 1
    return sum(node.kind == "hold_zone" for node in occupied) + unknown_active < limit


class ContentError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _validate_location(terrain_id: _Terrain, node: NodeFields):
    min_x, min_z, max_x, max_z = TERRAINS[terrain_id].extent
    r = node.radius_m
    if not (min_x + r <= node.x <= max_x - r and min_z + r <= node.z <= max_z - r):
        raise ContentError(422, "The whole zone must fit inside the selected terrain.")
    if node.kind == "recovery" and not (
        min_x + r <= node.delivery_x <= max_x - r and min_z + r <= node.delivery_z <= max_z - r
        and (node.x - node.delivery_x) ** 2 + (node.z - node.delivery_z) ** 2 >= (2 * r) ** 2
    ):
        raise ContentError(422, "Recovery needs a distinct delivery zone inside the terrain.")


def suggest_draft(data: DraftSuggestion) -> NodeFields:
    """Local template generator. Suggestions are never saved or queued implicitly."""
    landmark, _, _ = min(TERRAINS[data.terrain_id].places, key=lambda row:
                         (data.x - row[1]) ** 2 + (data.z - row[2]) ** 2)
    secret = data.kind == "hidden_discovery"
    node = NodeFields(kind=data.kind, faction=data.faction, x=data.x, z=data.z,
                      title=("Field note near " if secret else "Hold near ") + landmark,
                      briefing=("You found a missing radio operator's note. The beacon was still transmitting."
                                if secret else "Reach the marked zone and hold it on foot until the timer fills."),
                      radius_m=10 if secret else 25, duration_s=6 if secret else 30,
                      timeout_s=1800 if secret else 900)
    _validate_location(data.terrain_id, node)
    return node


class DynamicWorld:
    """Runs on the existing single asyncio worker. Methods never await mid-transaction."""

    def __init__(self, path: Path, read: Callable, write: Callable, clock=time.monotonic):
        self._path, self._read, self._write, self._clock = path, read, write, clock
        self._data: _Saved | None = None
        self._report: DynamicWorldReport | None = None
        self._seen_at = 0.0
        self._withdrawn: set[str] = set()  # fail closed for this report if a withdrawal cannot be persisted

    def _load(self) -> _Saved:
        if self._data is None:
            try:
                self._data = _Saved.model_validate(self._read(self._path))
            except FileNotFoundError:
                self._data = _Saved()
            except (ValueError, OSError, RecursionError):
                raise ContentError(503, "Dynamic World storage is unavailable. Drafts were left intact.") from None
        return self._data

    def _commit(self, data: _Saved):
        if data == self._data:
            return
        try:
            if not self._write(self._path, data.model_dump()):
                raise OSError()
        except OSError:
            raise ContentError(503, "Could not persist the Dynamic World change.") from None
        self._data = data

    def _recent(self) -> DynamicWorldReport | None:
        return self._report if self._clock() - self._seen_at < LIVE_SECONDS else None

    def disconnect(self):
        # Telemetry reset doesn't undo operations already sent to the game.
        self._report = None

    def targets_current_match(self, sync: dict) -> bool:
        report = self._recent()
        return bool(report and report.calibrated and report.session_id == sync["session_id"]
                    and report.terrain_id == sync["terrain_id"] and report.revision + 1 == sync["revision"])

    def is_current_report(self, report: DynamicWorldReport | None) -> bool:
        return report is not None and self._recent() is report

    def _node_state(self, node_id: str, terrain_id: _Terrain) -> _NodeReport | None:
        report = self._report
        if report and report.terrain_id == terrain_id:
            return next((node for node in report.nodes if node.node_id == node_id), None)
        return None

    def view(self, *, include_secrets=False) -> dict:
        data = self._load()
        report = self._recent()
        return {
            "live": None if report is None else {
                "session_id": report.session_id, "terrain_id": report.terrain_id,
                "scenario_id": report.scenario_id, "calibrated": report.calibrated,
            },
            "drafts": [
                {"node_id": node_id, **self._draft_fields(draft),
                 "runtime": runtime.model_dump() if (runtime := self._node_state(node_id, draft.terrain_id)) else None}
                for node_id, draft in data.drafts.items()
                if include_secrets or draft.node.kind != "hidden_discovery"
            ],
        }

    @staticmethod
    def _draft_fields(draft: _Draft) -> dict:
        return {**draft.model_dump(exclude={"node"}), "node": draft.node.model_dump(exclude_none=True)}

    def _draft(self, data: _Saved, node_id: str, terrain_id: _Terrain, revision: int) -> _Draft:
        draft = data.drafts.get(node_id)
        if not draft or draft.terrain_id != terrain_id:
            raise ContentError(404, "Draft not found on that terrain.")
        if draft.draft_revision != revision:
            raise ContentError(409, "The draft changed. Reload it before editing or sending it.")
        return draft

    @staticmethod
    def _unacked(draft: _Draft) -> bool:
        return bool(draft.delivery and draft.delivery.state in _UNACKED)

    def _running(self, node_id: str, draft: _Draft) -> bool:
        runtime = self._node_state(node_id, draft.terrain_id)
        if runtime:
            return runtime.state in _LIVE_STATES
        if self._recent() is not None:
            # A current report lists every live node. A node it omits has finished, and its terminal
            # row has left the game's 16-row ring; it must not hold a hold slot for the rest of the match.
            return False
        # Preserve the running definition if telemetry drops after an acceptance.
        delivery = draft.delivery
        return bool(delivery and delivery.session_id == self._load().session_id
                    and delivery.action == "activate" and delivery.state == "applied")

    def save(self, change: DraftSave) -> dict:
        data = self._load()
        _validate_location(change.terrain_id, change.node)
        node_id = change.node_id or uuid4().hex
        if change.node_id:
            current = self._draft(data, node_id, change.terrain_id, change.draft_revision)
            if current.stage or self._unacked(current) or self._running(node_id, current):
                raise ContentError(409, "Unstage the draft or cancel the running objective before editing.")
            if current.draft_revision >= MAX_REVISION:
                raise ContentError(409, "This draft cannot take another revision. Save a new copy.")
            draft = current.model_copy(update={"node": change.node, "draft_revision": current.draft_revision + 1})
        else:
            if change.draft_revision != 0:
                raise ContentError(409, "A new draft must start without a revision.")
            if sum(item.terrain_id == change.terrain_id for item in data.drafts.values()) >= MAX_DRAFTS:
                raise ContentError(409, "This terrain's draft list is full. Delete an unused draft first.")
            draft = _Draft(terrain_id=change.terrain_id, draft_revision=1, node=change.node)
        self._commit(data.model_copy(update={"drafts": {**data.drafts, node_id: draft}}))
        return {"node_id": node_id, **self._draft_fields(draft)}

    def act(self, change: DraftAction) -> dict:
        data = self._load()
        node_id = change.node_id
        draft = self._draft(data, node_id, change.terrain_id, change.draft_revision)
        drafts = dict(data.drafts)
        if self._unacked(draft):
            raise ContentError(409, "Wait for the game to acknowledge the queued change.")
        if change.action == "delete":
            if draft.stage or self._running(node_id, draft):
                raise ContentError(409, "Unstage or cancel the objective before deleting its draft.")
            del drafts[node_id]
        elif change.action == "stage":
            if self._running(node_id, draft):
                raise ContentError(409, "Cancel the live objective before staging it again.")
            drafts[node_id] = draft.model_copy(update={"stage": _Stage(after_session=data.session_id)})
        elif change.action == "unstage":
            drafts[node_id] = draft.model_copy(update={"stage": None})
        else:
            report = self._recent()
            if (not report or not report.calibrated or report.terrain_id != change.terrain_id
                    or report.session_id != change.session_id):
                raise ContentError(409, "No fresh, calibrated game session matches this request.")
            runtime = self._node_state(node_id, draft.terrain_id)
            if change.action == "activate":
                if draft.stage:
                    raise ContentError(409, "Unstage the draft before activating it in this match.")
                used = draft.delivery and draft.delivery.session_id == report.session_id and draft.delivery.state != "rejected"
                if runtime or used:
                    raise ContentError(409, "This objective ID was already used in this match. Save a new copy.")
            elif not runtime or runtime.state not in _LIVE_STATES:
                raise ContentError(409, "The game does not report this objective as running.")
            drafts[node_id] = draft.model_copy(update={"delivery": _Delivery(
                session_id=report.session_id, operation_id=uuid4().hex, action=change.action,
            )})
        self._commit(data.model_copy(update={"drafts": drafts}))
        return {"node_id": node_id, "status": {
            "activate": "queued", "cancel": "queued", "stage": "staged", "unstage": "draft", "delete": "deleted",
        }[change.action]}

    def observe(self, report: DynamicWorldReport | None, *, director_confirmed: bool = False) -> bool:
        if report is None:
            self.disconnect()
            return False
        data = self._load()
        if report.session_id in data.retired_sessions:
            return False
        if data.session_id == report.session_id and data.terrain_id != report.terrain_id:
            return False
        if director_confirmed and data.session_id == report.session_id and report.revision < data.director_revision:
            return False
        same_report_session = self._report and self._report.session_id == report.session_id
        if same_report_session and report.revision < self._report.revision:
            return False
        if (director_confirmed and same_report_session and report.revision == self._report.revision
                and report.ack and self._report.ack and report.ack != self._report.ack):
            return False
        drafts = dict(data.drafts)
        retired = data.retired_sessions
        if data.session_id and data.session_id != report.session_id:
            retired = (retired + [data.session_id])[-64:]
        director_nodes = dict(data.director_nodes) if data.session_id == report.session_id else {}
        next_data = data.model_copy(update={"session_id": report.session_id, "terrain_id": report.terrain_id,
                                            "retired_sessions": retired, "drafts": drafts,
                                            "director_nodes": director_nodes,
                                            "director_revision": report.revision if director_confirmed else
                                            data.director_revision if data.session_id == report.session_id else 0})
        for node_id, draft in drafts.items():
            delivery = draft.delivery
            if not delivery or delivery.state not in _UNACKED:
                continue
            if delivery.session_id != report.session_id:
                resolved = delivery.model_copy(update={"state": "stale", "reason": "match_changed"})
            elif delivery.state == "sent" and report.revision >= delivery.revision:
                resolved = self._resolve_delivery(delivery, report)
            else:
                continue
            drafts[node_id] = draft.model_copy(update={"delivery": resolved})
        if report.calibrated and director_confirmed:
            now = time.time()
            nodes = {node.node_id: node for node in report.nodes}
            for node_id, entry in director_nodes.items():
                delivery = entry.delivery
                review_after = entry.review_after
                if delivery.state == "sent" and report.revision >= delivery.revision:
                    # A delayed same-revision receipt can still arrive. Neither
                    # the presence of a node nor a revision alone proves apply.
                    if report.ack or report.revision > delivery.revision:
                        delivery = self._resolve_delivery(delivery, report)
                        if delivery.state == "applied":
                            review_after = now + entry.node.timeout_s + DIRECTOR_ACK_SECONDS
                runtime = nodes.get(node_id)
                outcome = entry.outcome
                if (outcome is None and delivery.state == "applied" and runtime
                        and runtime.state not in _LIVE_STATES and report.revision >= delivery.revision):
                    outcome = runtime.state
                if not outcome and review_after is not None and now >= review_after:
                    if delivery.state in _UNACKED or (delivery.state == "applied" and runtime is None):
                        delivery = delivery.model_copy(update={"state": "stale", "reason": "no_current_game_confirmation"})
                director_nodes[node_id] = entry.model_copy(update={"delivery": delivery, "outcome": outcome,
                                                                  "review_after": review_after})
        self._commit(next_data)
        self._report, self._seen_at = report, self._clock()
        self._withdrawn.clear()
        return True

    def withdraw_draft_delivery(self, report: DynamicWorldReport, node_id: str) -> None:
        """Stop sending this draft's unresolved operation without sending a game-side cancel.

        The caller owns the draft. An operation already delivered may still be visible in the game;
        the report's node rows remain authoritative. Neither another draft nor its receipt is changed.
        """
        if not self.is_current_report(report):
            return
        data = self._load()
        draft = data.drafts.get(node_id)
        if not (draft and draft.terrain_id == report.terrain_id and self._unacked(draft)
                and draft.delivery.session_id == report.session_id):
            return
        self._withdrawn.add(node_id)
        delivery = draft.delivery.model_copy(update={"state": "stale", "reason": "starter_phase_changed"})
        draft = draft.model_copy(update={"delivery": delivery})
        self._commit(data.model_copy(update={"drafts": {**data.drafts, node_id: draft}}))

    @staticmethod
    def _eligible_draft(report: DynamicWorldReport, draft: _Draft) -> bool:
        return draft.terrain_id == report.terrain_id and (
            (draft.delivery is not None and draft.delivery.state == "queued")
            or (draft.stage is not None and draft.stage.after_session != report.session_id)
        )

    def operation_pending(self, report: DynamicWorldReport) -> bool:
        """Whether an earlier operation may be relayed first, including private or staged drafts."""
        if not self.is_current_report(report) or report.revision >= MAX_REVISION:
            return True
        data = self._load()
        return any(node_id not in self._withdrawn and (self._unacked(draft) or self._eligible_draft(report, draft))
                   for node_id, draft in data.drafts.items()) or any(
                       entry.delivery.state in _UNACKED for entry in data.director_nodes.values())

    @staticmethod
    def _resolve_delivery(delivery: _Delivery, report: DynamicWorldReport) -> _Delivery:
        ack = report.ack
        if ack and ack.operation_id == delivery.operation_id and ack.revision == delivery.revision:
            return delivery.model_copy(update={"state": ack.status, "reason": ack.reason})
        return delivery.model_copy(update={"state": "stale", "reason": "ack_not_confirmed"})

    def director_nodes(self, report: DynamicWorldReport) -> dict[str, DirectorNode]:
        return dict(self._load().director_nodes) if self.is_current_report(report) else {}

    def operator_content(self, report: DynamicWorldReport) -> tuple[list[NodeFields], int, int]:
        """Private scheduling input: known reservations, unknown live nodes, and unknown active nodes."""
        if not self.is_current_report(report):
            return [], 0, 0
        data = self._load()
        occupied = [draft.node for node_id, draft in data.drafts.items() if draft.terrain_id == report.terrain_id and (
            self._running(node_id, draft) or self._unacked(draft)
            or (draft.stage and draft.stage.after_session != report.session_id)
        )]
        unknown = unknown_active = 0
        for node in report.nodes:
            if node.state not in _LIVE_STATES or node.node_id in data.drafts:
                continue
            entry = data.director_nodes.get(node.node_id)
            if entry is None:
                unknown += 1
                # Unresolved active nodes may be holds. Hidden nodes cannot be.
                unknown_active += node.state == "active"
            elif not entry.outcome and not self._director_running(entry):
                # A late game snapshot can occupy a zone without proving that
                # the missing receipt belonged to us or unlocking its branch.
                occupied.append(entry.node)
        return occupied, unknown, unknown_active

    def operator_hold_available(self, population: int) -> bool:
        """Check the same hold capacity as the automatic planner before opening a chat objective."""
        report = self._recent()
        if report is None or not report.calibrated:
            return False
        occupied, _, unknown_active = self.operator_content(report)
        occupied.extend(entry.node for entry in self.director_nodes(report).values()
                        if entry.delivery.session_id == report.session_id and self._director_running(entry))
        return hold_slot_available(population, occupied, unknown_active)

    def queue_director(self, report: DynamicWorldReport, sector_id: str, node: NodeFields, *,
                       expected_node: str | None, recovery: bool, requires_auto: bool) -> str:
        if (not self.is_current_report(report) or not report.calibrated or report.revision >= MAX_REVISION
                or (node.kind == "recovery" and not recovery)):
            raise ContentError(409, "The Director objective no longer has a matching runtime.")
        _validate_location(report.terrain_id, node)
        data = self._load()
        nodes = dict(data.director_nodes)
        current = next((key for key, entry in nodes.items() if entry.sector_id == sector_id), None)
        if current != expected_node or (current and self._director_running(nodes[current])):
            raise ContentError(409, "The sector changed before the objective could be queued.")
        if current:
            del nodes[current]
        if len(nodes) >= MAX_DIRECTOR_NODES:
            raise ContentError(409, "The Director objective budget is full.")
        node_id = uuid4().hex
        nodes[node_id] = DirectorNode(sector_id=sector_id, node=node, delivery=_Delivery(
            operation_id=uuid4().hex, session_id=report.session_id, action="activate",
        ), review_after=time.time() + DIRECTOR_ACK_SECONDS, requires_auto=requires_auto)
        self._commit(data.model_copy(update={"director_nodes": nodes}))
        return node_id

    @staticmethod
    def _director_running(entry: DirectorNode) -> bool:
        return entry.outcome is None and entry.delivery.state in {"queued", "sent", "applied"}

    def relay(self, report: DynamicWorldReport, *, director_nodes: set[str] | None = None) -> dict | None:
        if not self.is_current_report(report) or not report.calibrated or report.revision >= MAX_REVISION:
            return None
        data = self._load()
        drafts = dict(data.drafts)
        automatic = dict(data.director_nodes)
        director_nodes = director_nodes or set()

        sent_manual = next((i for i, d in drafts.items() if i not in self._withdrawn and d.delivery
                            and d.delivery.state == "sent"), None)
        sent_director = next((i for i, d in automatic.items() if d.delivery.state == "sent"), None)
        node_id = sent_manual or (sent_director if sent_director in director_nodes else None)
        node_id = node_id or next((i for i, draft in drafts.items() if i not in self._withdrawn
                                   and self._eligible_draft(report, draft)), None)
        if sent_director and node_id and node_id in drafts:
            # A paused or no-longer-supported retry must not wedge manual work.
            # The game revision still arbitrates any response already in flight.
            old = automatic[sent_director]
            automatic[sent_director] = old.model_copy(update={"delivery": old.delivery.model_copy(
                update={"state": "stale", "reason": "manual_precedence"},
            )})
        if not node_id and not sent_director:
            node_id = next((i for i, entry in automatic.items()
                            if i in director_nodes and entry.delivery.state == "queued"), None)
        if not node_id:
            return None
        draft = drafts.get(node_id) or automatic[node_id]
        delivery = draft.delivery
        if not delivery or delivery.state != "sent":
            if not delivery or delivery.state != "queued":
                delivery = _Delivery(session_id=report.session_id, operation_id=uuid4().hex, action="activate")
            delivery = delivery.model_copy(update={"state": "sent", "revision": report.revision + 1})
            if node_id in drafts:
                drafts[node_id] = draft.model_copy(update={"stage": None, "delivery": delivery})
            else:
                automatic[node_id] = draft.model_copy(update={"delivery": delivery,
                                                             "review_after": time.time() + DIRECTOR_ACK_SECONDS})
        # Outbox is durable before bytes leave the server.
        self._commit(data.model_copy(update={"drafts": drafts, "director_nodes": automatic}))
        if delivery.revision != report.revision + 1:
            return None
        result = {"version": 1, "session_id": report.session_id, "terrain_id": report.terrain_id,
                  "scenario_id": report.scenario_id, "revision": delivery.revision,
                  "operation_id": delivery.operation_id, "action": delivery.action, "node_id": node_id}
        if delivery.action == "activate":
            result["node"] = {"node_id": node_id, **draft.node.model_dump(exclude_none=True)}
        return result

    def exchange(self, report: DynamicWorldReport | None) -> dict | None:
        return self.relay(report) if self.observe(report) else None
