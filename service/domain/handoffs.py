"""Turn one live recommendation into a reviewed handoff, booking its claim atomically."""
import json

from ..codec import encode
from ..errors import ServiceError
from . import feeds, planning


STATES = {"review": {"approve": "approved", "reject": "declined", "cancel": "cancelled"},
          "approved": {"complete": "completed", "cancel": "cancelled"},
          "declined": {}, "cancelled": {}, "completed": {}}


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS work_handoffs (
            id TEXT PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES business_plans(plan_id), option_id TEXT NOT NULL,
            opened_by TEXT NOT NULL, touched_at INTEGER NOT NULL, state TEXT NOT NULL, sequence INTEGER NOT NULL,
            UNIQUE(plan_id, option_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS work_transitions (
            handoff TEXT NOT NULL REFERENCES work_handoffs(id), sequence INTEGER NOT NULL, action TEXT NOT NULL,
            actor TEXT NOT NULL, at INTEGER NOT NULL, note TEXT NOT NULL, to_state TEXT NOT NULL,
            PRIMARY KEY(handoff, sequence)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS work_claims (
            handoff TEXT NOT NULL REFERENCES work_handoffs(id), subject TEXT NOT NULL, start_at INTEGER NOT NULL,
            end_at INTEGER NOT NULL, PRIMARY KEY(handoff, subject, start_at), CHECK(start_at < end_at)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS work_collections (
            handoff TEXT NOT NULL REFERENCES work_handoffs(id), sequence INTEGER NOT NULL,
            recorded_at INTEGER NOT NULL, collected_at INTEGER NOT NULL, freed INTEGER NOT NULL,
            actor TEXT NOT NULL, note TEXT NOT NULL, PRIMARY KEY(handoff, sequence)
        )
    """)


def _effective_claims(db, start, end, except_id=None, with_handoff=False):
    """Live claims, shortened by the latest recorded pickup when the piece freed the slot."""
    columns = "h.id AS handoff, c.subject, c.start_at, c.end_at, x.collected_at, x.freed" if with_handoff \
        else "c.subject, c.start_at, c.end_at, x.collected_at, x.freed"
    rows = db.execute(f"""
        SELECT {columns} FROM work_claims c JOIN work_handoffs h ON c.handoff=h.id
        LEFT JOIN (
            SELECT k.handoff, k.collected_at, k.freed FROM work_collections k
            JOIN (SELECT handoff, MAX(sequence) AS sequence FROM work_collections GROUP BY handoff) m
            ON k.handoff=m.handoff AND k.sequence=m.sequence
        ) x ON x.handoff=h.id
        WHERE h.state IN ('approved', 'completed') AND c.start_at<? AND c.end_at>?
          AND (? IS NULL OR h.id<>?)
        ORDER BY c.subject, c.start_at, c.end_at
    """, (end, start, except_id, except_id))
    claims = []
    for row in rows:
        item = dict(row)
        freed_at = item.pop("collected_at", None)
        freed = bool(item.pop("freed", 0))
        if freed and freed_at is not None:
            item["end_at"] = min(item["end_at"], max(item["start_at"], freed_at))
        if item["start_at"] < item["end_at"]:
            claims.append(item)
    return claims


def occupied(db, start, end, except_id=None):
    return _effective_claims(db, start, end, except_id)


def _claims_for(db, identity):
    return [dict(row) for row in db.execute("""
        SELECT subject, start_at, end_at FROM work_claims WHERE handoff=? ORDER BY subject, start_at
    """, (identity,))]


def _collection(db, identity, sequence):
    row = db.execute("SELECT * FROM work_collections WHERE handoff=? AND sequence=?", (identity, sequence)).fetchone()
    if not row:
        return None
    item = dict(row)
    item["freed"] = bool(item["freed"])
    return item


def _collections(db, identity):
    rows = db.execute("SELECT * FROM work_collections WHERE handoff=? ORDER BY sequence", (identity,))
    return [dict(row) | {"freed": bool(row["freed"])} for row in rows]


def _overlaps(left, right):
    return left["start_at"] < right["end_at"] and right["start_at"] < left["end_at"]


def get(db, identity):
    row = db.execute("SELECT * FROM work_handoffs WHERE id=?", (identity,)).fetchone()
    if not row:
        raise ServiceError(404, "handoff_unknown", "No handoff with this identifier")
    return row


def present(db, row):
    plan = planning.get(db, row["plan_id"])
    return dict(row) | {"version": plan["version"], "feed": plan["feed"],
                        "option": planning.selected(plan, row["option_id"]),
                        "collections": _collections(db, row["id"])}


def open_review(db, data):
    feeds.fields(data, ("handoff", "plan_id", "option_id", "actor", "at"))
    identity = feeds.token(data["handoff"], "handoff")
    actor = feeds.token(data["actor"], "actor")
    at = feeds.timestamp(data["at"], "at")
    plan = planning.get(db, feeds.token(data["plan_id"], "plan_id"))
    option = planning.selected(plan, data["option_id"])
    if not plan["known_at"] <= at <= plan["start_at"]:
        raise ValueError("Open review between planning and the start of the service window")
    before = db.execute("SELECT * FROM work_handoffs WHERE id=?", (identity,)).fetchone()
    if before:
        initial = db.execute("SELECT * FROM work_transitions WHERE handoff=? AND sequence=1", (identity,)).fetchone()
        if (before["plan_id"], before["option_id"], before["opened_by"], initial["at"]) != (
                plan["plan_id"], option["id"], actor, at):
            raise ServiceError(409, "handoff_conflict", "Handoff identifier already names a different review")
        return present(db, before)
    db.execute("INSERT INTO work_handoffs VALUES (?, ?, ?, ?, ?, 'review', 1)",
               (identity, plan["plan_id"], option["id"], actor, at))
    db.execute("INSERT INTO work_transitions VALUES (?, 1, 'open', ?, ?, '', 'review')", (identity, actor, at))
    return present(db, get(db, identity))


def transition(db, data, rules):
    feeds.fields(data, ("handoff", "expected_sequence", "action", "actor", "at", "note"),
                 ("collected_at", "freed"))
    identity = feeds.token(data["handoff"], "handoff")
    actor = feeds.token(data["actor"], "actor")
    action = feeds.token(data["action"], "action")
    sequence = feeds.number(data["expected_sequence"], "expected_sequence", 1, 2**62)
    at = feeds.timestamp(data["at"], "at")
    note = feeds.text(data["note"], "note", 200)
    pickup = _pickup_fields(data)
    current = get(db, identity)
    if current["sequence"] != sequence:
        prior = db.execute("SELECT * FROM work_transitions WHERE handoff=? AND sequence=?", (identity, sequence + 1)).fetchone()
        if prior and (prior["actor"], prior["action"], prior["at"], prior["note"]) == (actor, action, at, note):
            return present(db, current)
        raise ServiceError(409, "handoff_moved", "Review the most recent handoff transition")
    following = STATES[current["state"]].get(action)
    if not following:
        raise ServiceError(409, "transition_denied", "Action is unavailable from the current handoff state")
    if at < current["touched_at"]:
        raise ServiceError(409, "clock_conflict", "Handoff action predates the current handoff state")
    plan = planning.get(db, current["plan_id"])
    if action == "approve":
        if actor == current["opened_by"]:
            raise ServiceError(422, "second_review_required", "Approval must be performed by another operator")
        booked = occupied(db, plan["start_at"], plan["end_at"], identity)
        validity, confirmed = planning.recheck(db, plan, current["option_id"], at, rules, booked)
        if validity != "current":
            raise ServiceError(409, validity, "This recommendation needs to be refreshed before approval")
        db.executemany("INSERT INTO work_claims VALUES (?, ?, ?, ?)", [(identity, claim["subject"], claim["start_at"],
                      claim["end_at"]) for claim in confirmed["claims"]])
    if action == "complete":
        if at < plan["start_at"]:
            raise ServiceError(409, "completion_early", "Completion cannot predate the service window")
        if pickup:
            _validate_pickup_against_claims(identity, pickup, _claims_for(db, identity))
    db.execute("UPDATE work_handoffs SET state=?, sequence=?, touched_at=? WHERE id=?", (following, sequence + 1, at, identity))
    db.execute("INSERT INTO work_transitions VALUES (?, ?, ?, ?, ?, ?, ?)",
               (identity, sequence + 1, action, actor, at, note, following))
    if action == "complete" and pickup:
        _insert_collection(db, identity, 1, actor, at, pickup, note)
    return present(db, get(db, identity))


def _pickup_fields(data):
    if "collected_at" not in data and "freed" not in data:
        return None
    if "collected_at" not in data or "freed" not in data:
        raise ValueError("A pickup record requires both collected_at and freed")
    return {"collected_at": feeds.timestamp(data["collected_at"], "collected_at"),
            "freed": feeds.boolean(data["freed"], "freed")}


def _validate_pickup_against_claims(identity, pickup, claims):
    collected_at = pickup["collected_at"]
    if not any(claim["start_at"] <= collected_at < claim["end_at"] for claim in claims):
        raise ServiceError(422, "collection_outside_claim",
                           "Pickup time must fall inside one of the handoff resource claims")


def _insert_collection(db, identity, sequence, actor, recorded_at, pickup, note):
    db.execute("INSERT INTO work_collections VALUES (?, ?, ?, ?, ?, ?, ?)",
               (identity, sequence, recorded_at, pickup["collected_at"], int(pickup["freed"]), actor, note))


def record_collection(db, data):
    """Append a (possibly backfilled) pickup record and recompute the freed gap."""
    feeds.fields(data, ("handoff", "expected_sequence", "actor", "recorded_at", "collected_at", "freed", "note"))
    identity = feeds.token(data["handoff"], "handoff")
    actor = feeds.token(data["actor"], "actor")
    sequence = feeds.number(data["expected_sequence"], "expected_sequence", 1, 2**62)
    recorded_at = feeds.timestamp(data["recorded_at"], "recorded_at")
    pickup = {"collected_at": feeds.timestamp(data["collected_at"], "collected_at"),
              "freed": feeds.boolean(data["freed"], "freed")}
    note = feeds.text(data["note"], "note", 200)
    current = get(db, identity)
    if current["state"] != "completed":
        raise ServiceError(409, "transition_denied", "Pickup records can only be attached to a completed handoff")
    previous = _collection(db, identity, sequence)
    if previous:
        if (previous["actor"], previous["recorded_at"], previous["collected_at"],
                previous["freed"], previous["note"]) == (actor, recorded_at, pickup["collected_at"],
                                                         pickup["freed"], note):
            return _collection_outcome(db, identity)
        raise ServiceError(409, "handoff_moved", "Review the most recent pickup record for this handoff")
    latest = db.execute("SELECT COALESCE(MAX(sequence), 0) AS n FROM work_collections WHERE handoff=?",
                        (identity,)).fetchone()
    if sequence != latest["n"] + 1:
        raise ServiceError(409, "handoff_moved", "Append pickup records using the next sequence number")
    _validate_pickup_against_claims(identity, pickup, _claims_for(db, identity))
    db.execute("INSERT INTO work_collections VALUES (?, ?, ?, ?, ?, ?, ?)",
               (identity, sequence, recorded_at, pickup["collected_at"], int(pickup["freed"]), actor, note))
    return _collection_outcome(db, identity)


def _collection_outcome(db, identity):
    result = present(db, get(db, identity))
    latest = _collection(db, identity, db.execute(
        "SELECT MAX(sequence) AS n FROM work_collections WHERE handoff=?", (identity,)).fetchone()["n"])
    conflicts = []
    if latest and not latest["freed"]:
        plan = planning.get(db, get(db, identity)["plan_id"])
        own_claims = {item["subject"]: item for item in _claims_for(db, identity)}
        for taken in _effective_claims(db, plan["start_at"], plan["end_at"],
                                       except_id=identity, with_handoff=True):
            mine = own_claims.get(taken["subject"])
            if mine and _overlaps(mine, taken):
                conflicts.append(taken)
    grouped = {}
    for item in conflicts:
        grouped.setdefault(item["handoff"], set()).add(item["subject"])
    result["reschedule"] = [{"handoff": handoff, "subjects": sorted(subjects)}
                            for handoff, subjects in sorted(grouped.items())]
    return result


def detail(db, data):
    feeds.fields(data, ("handoff",))
    identity = feeds.token(data["handoff"], "handoff")
    current = get(db, identity)
    history = db.execute("SELECT sequence, action, actor, at, note, to_state FROM work_transitions WHERE handoff=? ORDER BY sequence",
                         (identity,))
    return present(db, current) | {"history": [dict(row) for row in history]}


def inbox(db, data):
    feeds.fields(data, (), ("state", "limit"))
    state = data.get("state", "review")
    if not isinstance(state, str) or state not in STATES:
        raise ValueError("Unknown handoff state")
    limit = feeds.number(data.get("limit", 20), "limit", 1, 100)
    items = db.execute("""
        SELECT h.id, h.plan_id, h.option_id, h.opened_by, h.sequence, p.start_at, p.end_at, p.version
        FROM work_handoffs h JOIN business_plans p USING(plan_id) WHERE h.state=?
        ORDER BY p.start_at, h.touched_at, h.id LIMIT ?
    """, (state, limit))
    return {"state": state, "handoffs": [dict(item) for item in items]}


def conflicts(db, data):
    feeds.fields(data, ("start_at", "end_at"), ("subject",))
    start, end = feeds.interval(data)
    claimed = occupied(db, start, end)
    if "subject" in data:
        target = feeds.token(data["subject"], "subject")
        claimed = [item for item in claimed if item["subject"] == target]
    return {"start_at": start, "end_at": end, "claims": claimed}
