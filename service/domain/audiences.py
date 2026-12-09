"""Maintain current audience profiles with sponsor and channel constraints."""
from dataclasses import dataclass
import json

from ..codec import encode
from ..errors import ServiceError
from . import releases


@dataclass(frozen=True)
class Reader:
    shelf: str
    actor: str
    epoch: int
    role: str
    scopes: frozenset[str]
    channels: frozenset[str]
    sponsor: str
    expires: int

    def permits(self, scope):
        return scope in self.scopes or scope == f"sponsor-{self.sponsor}" and self.sponsor != "none"


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS reader_profiles (
        shelf TEXT NOT NULL REFERENCES live_shelf(id), actor TEXT NOT NULL, epoch INTEGER NOT NULL,
        role TEXT NOT NULL, scopes TEXT NOT NULL, channels TEXT NOT NULL, sponsor TEXT NOT NULL,
        effective INTEGER NOT NULL, expires INTEGER NOT NULL, revoked INTEGER NOT NULL,
        previous INTEGER NOT NULL, PRIMARY KEY(shelf,actor,epoch)
    )""")


def _values(raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= 16:
        raise ValueError("Provide one to 16 audience values")
    values = sorted({releases.key(item) for item in raw})
    if len(values) != len(raw):
        raise ValueError("Duplicate audience values")
    return values


def _latest(db, shelf, actor):
    return db.execute("""SELECT * FROM reader_profiles WHERE shelf=? AND actor=?
                         ORDER BY epoch DESC LIMIT 1""", (shelf, actor)).fetchone()


def _save(db, shelf, actor, epoch, role, scopes, channels, sponsor, expires, revoked):
    previous = _latest(db, shelf["id"], actor)
    identity = (role, encode(scopes), encode(channels), sponsor, expires, int(revoked))
    if previous and previous["epoch"] == epoch + 1:
        stored = tuple(previous[name] for name in ("role", "scopes", "channels", "sponsor", "expires", "revoked"))
        if identity == stored:
            return {"actor": actor, "epoch": epoch + 1, "changed": False}
        raise ServiceError(409, "profile_conflict", "Epoch already belongs to a different profile")
    if (previous["epoch"] if previous else 0) != epoch:
        raise ServiceError(409, "profile_moved", "Refresh the audience profile")
    db.execute("INSERT INTO reader_profiles VALUES(?,?,?,?,?,?,?,?,?,?,?)",
               (shelf["id"], actor, epoch + 1, *identity[:4], shelf["clock"], expires, int(revoked), epoch))
    return {"actor": actor, "epoch": epoch + 1, "changed": True}


def grant(db, data):
    releases.fields(data, ("shelf", "actor", "expected_epoch", "role", "scopes", "channels", "expires"), ("sponsor",))
    shelf = releases.head(db, data["shelf"])
    scopes = _values(data["scopes"])
    if any(scope.startswith("sponsor-") for scope in scopes):
        raise ValueError("Bind a sponsor through the sponsor field")
    role = releases.key(data["role"])
    if role not in {"visitor", "editor", "coordinator"}:
        raise ValueError("Unknown audience role")
    return _save(db, shelf, releases.key(data["actor"]), releases.integer(data["expected_epoch"]),
                 role, scopes, _values(data["channels"]), releases.key(data.get("sponsor", "none")),
                 releases.integer(data["expires"], shelf["clock"] + 1), False)


def revoke(db, data):
    releases.fields(data, ("shelf", "actor", "expected_epoch"))
    shelf = releases.head(db, data["shelf"])
    return _save(db, shelf, releases.key(data["actor"]), releases.integer(data["expected_epoch"], 1),
                 "visitor", [], [], "none", 0, True)


def require(db, shelf, actor, channel=None):
    actor = releases.key(actor)
    latest = _latest(db, shelf["id"], actor)
    if not latest or latest["revoked"] or latest["expires"] <= shelf["clock"]:
        raise ServiceError(403, "profile_unavailable", "The reader has no current audience profile")
    channels = frozenset(json.loads(latest["channels"]))
    if channel is not None and releases.key(channel) not in channels:
        raise ServiceError(403, "channel_denied", "Current audience profile cannot use that channel")
    return Reader(shelf["id"], actor, latest["epoch"], latest["role"], frozenset(json.loads(latest["scopes"])),
                  channels, latest["sponsor"], latest["expires"])


def inspect(db, data):
    releases.fields(data, ("shelf", "actor"))
    shelf = releases.head(db, data["shelf"])
    reader = require(db, shelf, data["actor"])
    return {"epoch": reader.epoch, "role": reader.role, "sponsor": reader.sponsor, "expires": reader.expires,
            "channels": sorted(reader.channels), "scopes": sorted(reader.scopes)}


def check_export(db, data):
    releases.fields(data, ("shelf", "actor", "channel", "required_scopes"))
    shelf = releases.head(db, data["shelf"])
    reader = require(db, shelf, data["actor"], data["channel"])
    needed = _values(data["required_scopes"])
    missing = [scope for scope in needed if not reader.permits(scope)]
    return {"ready": not missing, "missing": missing, "epoch": reader.epoch, "clock": shelf["clock"]}


def profile_change(db, data):
    """Compare reader's own current export profile with a prior applied epoch."""
    releases.fields(data, ("shelf", "actor", "from_epoch"))
    shelf = releases.head(db, data["shelf"])
    current = require(db, shelf, data["actor"])
    before = db.execute("SELECT * FROM reader_profiles WHERE shelf=? AND actor=? AND epoch=?",
                        (current.shelf, current.actor, releases.integer(data["from_epoch"], 1))).fetchone()
    if before is None:
        raise ServiceError(404, "profile_epoch_unknown", "Requested profile epoch is unavailable")
    old_scopes, old_channels = frozenset(json.loads(before["scopes"])), frozenset(json.loads(before["channels"]))
    return {"old_epoch": before["epoch"], "epoch": current.epoch,
            "removed_scopes": sorted(old_scopes - current.scopes), "added_scopes": sorted(current.scopes - old_scopes),
            "removed_channels": sorted(old_channels - current.channels), "added_channels": sorted(current.channels - old_channels),
            "sponsor_changed": current.sponsor != before["sponsor"], "expires": current.expires}


def review_transfer(db, data):
    """Check whether a named colleague can receive the same material on a given channel."""
    releases.fields(data, ("shelf", "actor", "receiver", "channel", "required_scopes"))
    shelf = releases.head(db, data["shelf"])
    current = require(db, shelf, data["actor"], data["channel"])
    receiver = releases.key(data["receiver"])
    needed = _values(data["required_scopes"])
    if not all(current.permits(scope) for scope in needed):
        raise ServiceError(403, "transfer_escalates_scope", "A transfer cannot exceed its sender's scope")
    try:
        target = require(db, shelf, receiver, data["channel"])
    except ServiceError as exc:
        if exc.status != 403:
            raise
        return {"ready": False, "sender_epoch": current.epoch, "reason": "receiver_unavailable"}
    missing = [scope for scope in needed if not target.permits(scope)]
    return {"ready": not missing, "missing": missing, "sender_epoch": current.epoch, "receiver_epoch": target.epoch,
            "common_until": min(current.expires, target.expires)}


def replay_summary(db, data):
    """Return scope-free epoch history for the authenticated reader."""
    releases.fields(data, ("shelf", "actor"), ("limit",))
    shelf = releases.head(db, data["shelf"])
    current = require(db, shelf, data["actor"])
    limit = releases.integer(data.get("limit", 12), 1, 100)
    rows = db.execute("""SELECT epoch, previous, effective, expires, revoked FROM reader_profiles
                         WHERE shelf=? AND actor=? ORDER BY epoch DESC LIMIT ?""", (shelf["id"], current.actor, limit))
    return {"epoch": current.epoch, "versions": [dict(row) for row in rows]}
