"""Assign a night shift's retrieval dossiers to on-coming editors and issue one receipt.

A dossier is never split: it is offered to an editor as a whole or it is refused.
Two concrete staffing schedules are priced on every handoff so the librarian keeps
both trade-offs on record. Each schedule commits to one preferred editor and leaves
work that editor cannot take as an explicit refusal rather than rerouting it:

* ``knowledge_first`` prefers the editor who leaves soonest (the specialist who
  understands the old-harbor material but departs after two hours). Its price is
  lost capacity: dossiers beyond the specialist's two slots have no receiver.
* ``coverage_first`` prefers the editor who stays longest (the generalist who can
  cover the full shift but only knows the local edition). Its price is permission
  refusals: citations outside that editor's current scopes are not delivered.

Only one schedule is selected as the binding arrangement (fewest refusals, then
most delivered). Every assignment is re-checked against the live reader profile and
the cited document revisions: a permission change or a new evidence edition
invalidates the arrangement rather than silently redirecting the dossier. Retrying
the same shift returns the stored receipt and never changes where a dossier went.
"""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import audiences, index, releases

CAPACITY = 2
PLANS = ("knowledge_first", "coverage_first")


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS handoff_shifts (
        id TEXT PRIMARY KEY, shelf TEXT NOT NULL REFERENCES live_shelf(id),
        librarian TEXT NOT NULL, channel TEXT NOT NULL, clock INTEGER NOT NULL,
        generation INTEGER NOT NULL, plan TEXT NOT NULL, receipt TEXT NOT NULL,
        response TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS handoff_assignments (
        shift TEXT NOT NULL REFERENCES handoff_shifts(id), dossier TEXT NOT NULL,
        turn INTEGER NOT NULL, plan TEXT NOT NULL,
        editor TEXT, status TEXT NOT NULL CHECK(status IN ('assigned','refused')),
        reason TEXT, scope TEXT NOT NULL, channel TEXT NOT NULL, proof TEXT NOT NULL,
        edition TEXT, epoch INTEGER, document TEXT, revision TEXT, citation TEXT,
        request TEXT NOT NULL, PRIMARY KEY(shift,dossier,plan)
    )""")


def _name_list(raw, minimum, maximum):
    if not isinstance(raw, list) or not minimum <= len(raw) <= maximum:
        raise ValueError(f"Use between {minimum} and {maximum} list entries")
    values = [releases.key(item) for item in raw]
    if len(set(values)) != len(values):
        raise ValueError("Duplicate list entry")
    return values


def _load_dossier(db, shelf, name, librarian, channel):
    file_id = releases.key(name)
    file_row = db.execute("SELECT * FROM question_files WHERE id=? AND shelf=?",
                          (file_id, shelf["id"])).fetchone()
    if file_row is None:
        raise ServiceError(404, "dossier_unknown", "Retrieval dossier is unavailable")
    turn_row = db.execute("SELECT * FROM saved_questions WHERE file=? ORDER BY turn DESC LIMIT 1",
                          (file_id,)).fetchone()
    if turn_row is None:
        raise ServiceError(409, "dossier_empty", "Open a retrieval question before handoff")
    saved_query = json.loads(turn_row["request"])
    # Recompute under the librarian's own live profile to learn the evidence scope
    # that currently answers this dossier.
    librarian_answer = index.answer(db, {"shelf": shelf["id"], "actor": librarian,
                                         "channel": channel, "query": saved_query})
    scope = _single_scope(db, shelf, librarian_answer["citations"])
    return {"id": file_id, "turn": turn_row["turn"], "proof": turn_row["proof"],
            "edition": turn_row["edition"], "epoch": turn_row["epoch"],
            "request": saved_query, "scope": scope}


def _citation_scopes(db, shelf, citations):
    if not citations:
        return frozenset()
    marks = ",".join("?" for _ in citations)
    rows = db.execute(
        f"SELECT DISTINCT scope FROM document_revisions WHERE shelf=? AND digest IN ({marks})",
        (shelf["id"], *(item["revision"] for item in citations)))
    return frozenset(row["scope"] for row in rows)


def _single_scope(db, shelf, citations):
    scopes = _citation_scopes(db, shelf, citations)
    if len(scopes) == 1:
        return next(iter(scopes))
    # No citation or mixed scopes: keep the broad published scope. Per-editor
    # answers still enforce real visibility, so a narrow editor is refused on the
    # deliverability check rather than on this coarse label.
    return "published"


def _editors(db, shelf, names, channel):
    editors = []
    for actor in names:
        reader = audiences.require(db, shelf, actor, channel)
        editors.append({"actor": actor, "reader": reader, "expires": reader.expires})
    return editors


def _try_editor(db, shelf, query, editor, channel, scope):
    # A citation outside the editor's current permissions is refused before any
    # deliverability check, so a redacted answer never masquerades as "no evidence".
    if not editor["reader"].permits(scope):
        return "refused", "outside_current_scope", None
    try:
        answer = index.answer(db, {"shelf": shelf["id"], "actor": editor["actor"],
                                   "channel": channel, "query": query})
    except ServiceError as exc:
        if exc.status != 403:
            raise
        return "refused", "editor_unavailable", None
    if not answer["decision"]["issuable"] or not answer["citations"]:
        return "refused", "citation_not_deliverable", None
    # The candidate must hold every scope backing the citations they would deliver.
    if any(not editor["reader"].permits(item_scope)
           for item_scope in _citation_scopes(db, shelf, answer["citations"])):
        return "refused", "outside_current_scope", None
    return "assigned", None, answer


def _preferred(editors, plan):
    # Each plan is a distinct staffing choice with its own price: knowledge_first
    # leans on the specialist who leaves soonest; coverage_first leans on the
    # generalist who stays longest. Dossiers the preferred editor cannot take are
    # left as explicit refusals rather than silently moved to the other editor.
    if plan == "knowledge_first":
        return min(editors, key=lambda item: (item["expires"], item["actor"]))
    return max(editors, key=lambda item: (item["expires"], item["actor"]))


def _schedule(db, shelf, plan, dossiers, editors, channel):
    primary = _preferred(editors, plan)
    loads = {editor["actor"]: 0 for editor in editors}
    lines = []
    for dossier in dossiers:
        if loads[primary["actor"]] >= CAPACITY:
            status, reason, answer, chosen = "refused", "no_editor_capacity", None, None
        else:
            status, reason, answer = _try_editor(db, shelf, dossier["request"], primary,
                                                 channel, dossier["scope"])
            chosen = primary if status == "assigned" else None
        if chosen is not None:
            loads[chosen["actor"]] += 1
        lines.append({"dossier": dossier, "editor": chosen["actor"] if chosen else None,
                      "status": status, "reason": reason, "answer": answer})
    assigned = [line for line in lines if line["status"] == "assigned"]
    refused = [line for line in lines if line["status"] == "refused"]
    cost = {"plan": plan, "preferred_editor": primary["actor"],
            "delivered": len(assigned), "refused": len(refused),
            "over_capacity": max(0, len(assigned) - CAPACITY),
            "slots_left": {editor["actor"]: CAPACITY - loads[editor["actor"]] for editor in editors}}
    return {"plan": plan, "lines": lines, "cost": cost}


def _citation(line):
    if line["status"] != "assigned":
        return None
    citation = line["answer"]["citations"][0]
    return {"dossier": line["dossier"]["id"], "editor": line["editor"],
            "document": citation["document"], "edition": citation["edition"],
            "revision": citation["revision"], "reference": citation["reference"]}


def open_handoff(db, data):
    releases.fields(data, ("shift", "shelf", "librarian", "channel", "dossiers", "editors"))
    shift = releases.key(data["shift"])
    shelf_name, librarian, channel = (releases.key(data[key])
                                      for key in ("shelf", "librarian", "channel"))
    names = _name_list(data["editors"], 1, 8)
    dossier_names = _name_list(data["dossiers"], 1, 24)

    existing = db.execute("SELECT * FROM handoff_shifts WHERE id=?", (shift,)).fetchone()
    if existing:
        if (existing["shelf"], existing["librarian"], existing["channel"]) != (
                shelf_name, librarian, channel):
            raise ServiceError(409, "shift_conflict", "The shift already describes a different handoff")
        return json.loads(existing["response"])

    shelf = releases.head(db, shelf_name)
    audiences.require(db, shelf, librarian, channel)
    editors = _editors(db, shelf, names, channel)
    dossiers = [_load_dossier(db, shelf, name, librarian, channel) for name in dossier_names]

    schedules = [_schedule(db, shelf, plan, dossiers, editors, channel) for plan in PLANS]
    selected = sorted(schedules,
                      key=lambda result: (result["cost"]["refused"], -result["cost"]["delivered"]))[0]["plan"]

    plans_payload, rows = [], []
    for schedule in schedules:
        plan = schedule["plan"]
        lines_payload = []
        for line in schedule["lines"]:
            dossier, answer = line["dossier"], line["answer"]
            citation = _citation(line)
            lines_payload.append({
                "dossier": dossier["id"], "turn": dossier["turn"], "editor": line["editor"],
                "status": line["status"], "reason": line["reason"], "scope": dossier["scope"],
                "proof": dossier["proof"],
                "edition": answer["edition"] if answer else dossier["edition"],
                "epoch": answer["profile_epoch"] if answer else None, "citation": citation,
            })
            revisions = sorted(item["revision"] for item in answer["citations"]) if answer else []
            rows.append((shift, dossier["id"], dossier["turn"], plan, line["editor"], line["status"],
                         line["reason"], dossier["scope"], channel, dossier["proof"],
                         answer["edition"] if answer else dossier["edition"],
                         answer["profile_epoch"] if answer else None,
                         citation["document"] if citation else None,
                         encode(revisions),
                         citation["reference"] if citation else None, encode(dossier["request"])))
        plans_payload.append({"plan": plan, "selected": plan == selected,
                              "cost": schedule["cost"], "dossiers": lines_payload})

    receipt = payload_hash({"shift": shift, "shelf": shelf["id"], "channel": channel,
                            "dossiers": dossier_names, "editors": names, "clock": shelf["clock"],
                            "generation": shelf["generation"]})
    result = {"shift": shift, "shelf": shelf["id"], "librarian": librarian, "channel": channel,
              "clock": shelf["clock"], "generation": shelf["generation"],
              "capacity_per_editor": CAPACITY, "selected_plan": selected,
              "plans": plans_payload, "receipt": receipt}
    db.execute("INSERT INTO handoff_shifts VALUES(?,?,?,?,?,?,?,?,?)",
               (shift, shelf["id"], librarian, channel, shelf["clock"], shelf["generation"],
                selected, receipt, encode(result)))
    db.executemany(
        "INSERT INTO handoff_assignments VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    return result


def _recheck(db, shelf, row):
    base = {"dossier": row["dossier"], "editor": row["editor"], "status": row["status"]}
    if row["status"] != "assigned":
        return base | {"valid": False, "reason": row["reason"]}
    try:
        reader = audiences.require(db, shelf, row["editor"], row["channel"])
    except ServiceError as exc:
        if exc.status != 403:
            raise
        return base | {"valid": False, "reason": "profile_unavailable"}
    # Narrowed permissions are a permission failure even before re-reading evidence.
    if not reader.permits(row["scope"]):
        return base | {"valid": False, "reason": "outside_current_scope"}
    query = json.loads(row["request"])
    try:
        current = index.answer(db, {"shelf": shelf["id"], "actor": row["editor"],
                                    "channel": row["channel"], "query": query})
    except ServiceError as exc:
        if exc.status != 403:
            raise
        return base | {"valid": False, "reason": "profile_unavailable"}
    if not current["decision"]["issuable"] or not current["citations"]:
        return base | {"valid": False, "reason": "evidence_changed"}
    # The editor must still hold every scope behind the live citations.
    live_scopes = _citation_scopes(db, shelf, current["citations"])
    if any(not reader.permits(scope) for scope in live_scopes):
        return base | {"valid": False, "reason": "outside_current_scope"}
    # Compare the cited revisions, not the reader-bound proof: a new edition changes
    # the document digest even when the same editor asks the same question.
    live_revisions = sorted(item["revision"] for item in current["citations"])
    if live_revisions != json.loads(row["revision"]):
        return base | {"valid": False, "reason": "evidence_changed"}
    if row["citation"] and not any(item["reference"] == row["citation"]
                                   for item in current["citations"]):
        return base | {"valid": False, "reason": "citation_changed"}
    return base | {"valid": True, "reason": None, "epoch": reader.epoch,
                   "edition": current["edition"]}


def inspect_handoff(db, data):
    releases.fields(data, ("shift", "shelf"))
    shift = releases.key(data["shift"])
    shift_row = db.execute("SELECT * FROM handoff_shifts WHERE id=?", (shift,)).fetchone()
    if shift_row is None:
        raise ServiceError(404, "shift_unknown", "Handoff shift is unavailable")
    shelf = releases.head(db, data["shelf"])
    if shelf["id"] != shift_row["shelf"]:
        raise ServiceError(409, "shift_shelf_conflict", "Shift belongs to another evidence shelf")
    rows = db.execute("SELECT * FROM handoff_assignments WHERE shift=? AND plan=? ORDER BY dossier",
                      (shift, shift_row["plan"])).fetchall()
    dossiers = [_recheck(db, shelf, row) for row in rows]
    # A refused dossier was never handed over, so it cannot go stale; only an
    # assignment that later lost permission or evidence invalidates the shift.
    invalid = [{"dossier": item["dossier"], "reason": item["reason"]}
               for item in dossiers if item["status"] == "assigned" and not item["valid"]]
    return {"shift": shift, "shelf": shelf["id"], "receipt": shift_row["receipt"],
            "selected_plan": shift_row["plan"], "clock": shelf["clock"],
            "generation": shelf["generation"], "valid": not invalid,
            "invalid_dossiers": invalid, "dossiers": dossiers}
