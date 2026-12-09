"""Stage immutable source snapshots and cut over atomically to a reviewed edition."""
import json
import re
import unicodedata

from ..codec import encode, payload_hash
from ..errors import ServiceError


def key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}", value):
        raise ValueError("Expected an identifier with 1–48 identifier characters")
    return value


def integer(value, lower=0, upper=2**31-1):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"Expected an integer between {lower} and {upper}")
    return value


def text(value, maximum=280):
    if not isinstance(value, str) or len(value) > maximum:
        raise ValueError(f"Expected text up to {maximum} characters")
    clean = unicodedata.normalize("NFC", value).strip()
    if not clean or any(unicodedata.category(char) in {"Cc", "Cs"} for char in clean):
        raise ValueError("Text is empty or contains control characters")
    return clean


def fields(raw, required, optional=()):
    if not isinstance(raw, dict):
        raise ValueError("Expected an object")
    missing = set(required) - raw.keys()
    unknown = raw.keys() - set(required) - set(optional)
    if missing or unknown:
        raise ValueError(f"Missing fields {sorted(missing)}; unknown fields {sorted(unknown)}")
    return raw


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS live_shelf (
        id TEXT PRIMARY KEY, generation INTEGER NOT NULL, active TEXT, clock INTEGER NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS editions (
        shelf TEXT NOT NULL REFERENCES live_shelf(id), edition TEXT NOT NULL, base_generation INTEGER NOT NULL,
        base TEXT, request_digest TEXT NOT NULL, intake_result TEXT NOT NULL, activated INTEGER,
        PRIMARY KEY(shelf,edition)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS document_revisions (
        shelf TEXT NOT NULL REFERENCES live_shelf(id), document TEXT NOT NULL,
        digest TEXT NOT NULL, scope TEXT NOT NULL, starts INTEGER NOT NULL, until INTEGER NOT NULL,
        record TEXT NOT NULL, PRIMARY KEY(shelf,document,digest)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS edition_contents (
        shelf TEXT NOT NULL, edition TEXT NOT NULL, document TEXT NOT NULL, digest TEXT NOT NULL,
        PRIMARY KEY(shelf,edition,document),
        FOREIGN KEY(shelf,edition) REFERENCES editions(shelf,edition),
        FOREIGN KEY(shelf,document,digest) REFERENCES document_revisions(shelf,document,digest)
    )""")


def create(db, data):
    fields(data, ("shelf", "clock"))
    shelf, clock = key(data["shelf"]), integer(data["clock"])
    existing = db.execute("SELECT * FROM live_shelf WHERE id=?", (shelf,)).fetchone()
    if existing and existing["clock"] != clock:
        raise ServiceError(409, "shelf_exists", "Use advance-clock to move an existing shelf")
    db.execute("INSERT OR IGNORE INTO live_shelf VALUES(?,0,NULL,?)", (shelf, clock))
    return {"shelf": shelf, "clock": clock}


def head(db, shelf):
    row = db.execute("SELECT * FROM live_shelf WHERE id=?", (key(shelf),)).fetchone()
    if row is None:
        raise ServiceError(404, "shelf_unknown", "Evidence shelf is unavailable")
    return dict(row)


def advance(db, data):
    fields(data, ("shelf", "expected", "clock"))
    shelf = head(db, data["shelf"])
    current = integer(data["expected"])
    target = integer(data["clock"], current + 1)
    if shelf["clock"] == target:
        return {"clock": target, "changed": False}
    if shelf["clock"] != current:
        raise ServiceError(409, "clock_moved", "Refresh the evidence clock")
    db.execute("UPDATE live_shelf SET clock=? WHERE id=?", (target, shelf["id"]))
    return {"clock": target, "changed": True}


def _apply_row(db, shelf, edition, row, validate, index):
    fields(row, ("document", "operation"), ("scope", "starts", "until", "record"))
    doc = key(row["document"])
    if row["operation"] == "remove":
        fields(row, ("document", "operation"))
        removed = db.execute("DELETE FROM edition_contents WHERE shelf=? AND edition=? AND document=?",
                             (shelf, edition, doc)).rowcount
        if not removed:
            raise ValueError("Removal target is absent from this edition")
        return doc
    if row["operation"] != "upsert":
        raise ValueError("Operation must be upsert or remove")
    scope, starts = key(row["scope"]), integer(row["starts"])
    until, payload = integer(row["until"], starts + 1), validate(row["record"])
    digest = payload_hash({"scope": scope, "starts": starts, "until": until, "record": payload})
    created = db.execute("INSERT OR IGNORE INTO document_revisions VALUES(?,?,?,?,?,?,?)",
                         (shelf, doc, digest, scope, starts, until, encode(payload))).rowcount
    if created:
        index(db, shelf, doc, digest, payload)
    db.execute("""INSERT INTO edition_contents VALUES(?,?,?,?)
                  ON CONFLICT(shelf,edition,document) DO UPDATE SET digest=excluded.digest""",
               (shelf, edition, doc, digest))
    return doc


def stage(db, data, validate, index):
    fields(data, ("shelf", "edition", "expected_generation", "rows"))
    shelf = head(db, data["shelf"])
    edition, generation = key(data["edition"]), integer(data["expected_generation"])
    rows = data["rows"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 96:
        raise ValueError("Stage between one and 96 changes")
    signature = payload_hash(data)
    former = db.execute("SELECT * FROM editions WHERE shelf=? AND edition=?", (shelf["id"], edition)).fetchone()
    if former:
        if former["request_digest"] != signature:
            raise ServiceError(409, "edition_conflict", "Draft edition is immutable")
        return json.loads(former["intake_result"]) | {"replayed": True}
    if shelf["generation"] != generation:
        raise ServiceError(409, "generation_moved", "Stage against the current shelf generation")
    db.execute("INSERT INTO editions VALUES(?,?,?,?,?,'{}',NULL)",
               (shelf["id"], edition, generation, shelf["active"], signature))
    if shelf["active"]:
        db.execute("""INSERT INTO edition_contents SELECT shelf,?,document,digest FROM edition_contents
                      WHERE shelf=? AND edition=?""", (edition, shelf["id"], shelf["active"]))
    accepted, rejected, seen = [], [], set()
    for offset, row in enumerate(rows, 1):
        db.execute("SAVEPOINT intake_row")
        try:
            if not isinstance(row, dict):
                raise ValueError("Expected a row object")
            document = key(row.get("document"))
            if document in seen:
                raise ValueError("One edition cannot change a document twice")
            accepted.append(_apply_row(db, shelf["id"], edition, row, validate, index))
            seen.add(document)
        except (TypeError, ValueError, KeyError):
            db.execute("ROLLBACK TO intake_row")
            rejected.append({"row": offset, "reason": "invalid_change"})
        finally:
            db.execute("RELEASE intake_row")
    result = {"edition": edition, "accepted": len(accepted), "rejected": rejected, "documents": accepted}
    db.execute("UPDATE editions SET intake_result=? WHERE shelf=? AND edition=?", (encode(result), shelf["id"], edition))
    return result | {"replayed": False}


def publish(db, data):
    fields(data, ("shelf", "edition", "expected_generation"))
    shelf, edition = head(db, data["shelf"]), key(data["edition"])
    expected = integer(data["expected_generation"])
    row = db.execute("SELECT * FROM editions WHERE shelf=? AND edition=?", (shelf["id"], edition)).fetchone()
    if row is None:
        raise ServiceError(404, "draft_unknown", "Edition has not been staged")
    if shelf["active"] == edition and expected == row["base_generation"]:
        return {"edition": edition, "generation": shelf["generation"], "changed": False}
    if row["activated"] is not None or row["base_generation"] != expected or shelf["generation"] != expected:
        raise ServiceError(409, "draft_stale", "Restage against the current edition before publication")
    if not json.loads(row["intake_result"])["accepted"]:
        raise ServiceError(422, "draft_empty", "A draft with no accepted changes cannot publish")
    db.execute("UPDATE editions SET activated=? WHERE shelf=? AND edition=?", (expected + 1, shelf["id"], edition))
    db.execute("UPDATE live_shelf SET active=?,generation=? WHERE id=?", (edition, expected + 1, shelf["id"]))
    return {"edition": edition, "generation": expected + 1, "changed": True}


def edition_changes(db, data):
    """Summarize catalog changes without exposing restricted document identifiers."""
    fields(data, ("shelf", "edition"))
    shelf, edition = head(db, data["shelf"]), key(data["edition"])
    current = db.execute("SELECT * FROM editions WHERE shelf=? AND edition=?", (shelf["id"], edition)).fetchone()
    if current is None:
        raise ServiceError(404, "draft_unknown", "Edition has not been staged")

    def digests(name):
        return dict(db.execute("SELECT document,digest FROM edition_contents WHERE shelf=? AND edition=?",
                               (shelf["id"], name)))

    base, new = digests(current["base"]), digests(edition)
    return {"edition": edition, "base": current["base"], "generation": current["activated"],
            "addition_count": len(new.keys() - base.keys()), "removal_count": len(base.keys() - new.keys()),
            "replacement_count": sum(base[key] != new[key] for key in base.keys() & new.keys()),
            "unchanged_count": sum(base[key] == new[key] for key in base.keys() & new.keys())}
