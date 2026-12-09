"""Retrieve snapshot-local evidence and produce extractive, reader-bound proofs."""
from collections import Counter
import json
import math
import re
import unicodedata

from ..codec import payload_hash
from ..errors import ServiceError
from . import audiences, decisions, releases


TOKEN = re.compile(r"[\u3400-\u9fff]|[^\W\u3400-\u9fff_]+", re.UNICODE)


def words(raw):
    wide = unicodedata.normalize("NFKD", raw).casefold()
    simple = "".join(char for char in wide if not unicodedata.combining(char))
    return TOKEN.findall(simple)


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS document_terms (
        shelf TEXT NOT NULL, document TEXT NOT NULL, digest TEXT NOT NULL, term TEXT NOT NULL, weight INTEGER NOT NULL,
        PRIMARY KEY(shelf,document,digest,term),
        FOREIGN KEY(shelf,document,digest) REFERENCES document_revisions(shelf,document,digest)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS term_retrieval ON document_terms(shelf,term,document,digest)")


def vector(payload):
    totals = Counter()
    for content, weight in [(payload["heading"], 4), (payload["quotation"], 1), *decisions.search_fields(payload)]:
        for term, count in Counter(words(content)).items():
            totals[term] += min(count, 5) * weight
    return totals


def write(db, shelf, document, digest, payload):
    db.executemany("INSERT INTO document_terms VALUES(?,?,?,?,?)",
                   ((shelf, document, digest, term, value) for term, value in sorted(vector(payload).items())))


def _documents(db, shelf):
    return db.execute("""SELECT d.* FROM edition_contents c JOIN document_revisions d
                         ON d.shelf=c.shelf AND d.document=c.document AND d.digest=c.digest
                         WHERE c.shelf=? AND c.edition=? AND d.starts<=? AND d.until>?
                         ORDER BY c.document""", (shelf["id"], shelf["active"], shelf["clock"], shelf["clock"]))


def _lexical_scores(db, shelf, candidates, query_text):
    terms = sorted(set(words(query_text)))
    if not terms or not candidates:
        return {}
    params = (shelf["id"], shelf["active"], *terms)
    marks = ",".join("?" for _ in terms)
    results = db.execute(f"""SELECT t.document,t.term,t.weight FROM edition_contents c JOIN document_terms t
        ON t.shelf=c.shelf AND t.document=c.document AND t.digest=c.digest
        WHERE c.shelf=? AND c.edition=? AND t.term IN ({marks})""", params)
    visible = {record["document"] for _, record in candidates}
    matched = [row for row in results if row["document"] in visible]
    df = Counter(row["term"] for row in matched)
    result = Counter()
    for row in matched:
        result[row["document"]] += math.log1p(row["weight"]) * math.log1p(len(visible) / df[row["term"]])
    return {key: round(value, 8) for key, value in result.items()}


def candidates(db, shelf, reader, query):
    visible, redacted = [], False
    scored = []
    for row in _documents(db, shelf):
        record = dict(row) | {"payload": json.loads(row["record"])}
        weight = decisions.relevance(query, record["payload"], shelf["clock"])
        if weight is not None:
            scored.append((weight, record))
    for weight, record in decisions.narrow(scored):
        if not reader.permits(record["scope"]):
            redacted = True
            continue
        visible.append((weight, record))
    lexical = _lexical_scores(db, shelf, visible, query["words"])
    visible.sort(key=lambda item: (-item[0], -lexical.get(item[1]["document"], 0), item[1]["document"]))
    return visible, redacted, lexical


def citation(record, shelf, reader, channel):
    fields = {"document": record["document"], "edition": shelf["active"], "revision": record["digest"],
              "heading": record["payload"]["heading"], "quotation": record["payload"]["quotation"]}
    return fields | {"reference": payload_hash(fields | {"shelf": shelf["id"], "actor": reader.actor,
                                                          "epoch": reader.epoch, "channel": channel})}


def normalize(raw):
    releases.fields(raw, ("shelf", "actor", "channel", "query"))
    return {"shelf": releases.key(raw["shelf"]), "actor": releases.key(raw["actor"]),
            "channel": releases.key(raw["channel"]), "query": decisions.query(raw["query"])}


def answer(db, raw):
    request = normalize(raw)
    shelf = releases.head(db, request["shelf"])
    reader = audiences.require(db, shelf, request["actor"], request["channel"])
    visible, excluded, _ = candidates(db, shelf, reader, request["query"])
    decision, references = decisions.compile_answer(request["query"], visible, reader, request["channel"],
                                                    excluded, shelf["clock"])
    citations = [citation(record, shelf, reader, request["channel"]) for record in references]
    core = {"edition": shelf["active"], "generation": shelf["generation"], "profile_epoch": reader.epoch,
            "query": request["query"], "channel": request["channel"], "decision": decision, "citations": citations}
    return core | {"clock": shelf["clock"], "proof": payload_hash(core)}


def verify(db, data):
    releases.fields(data, ("shelf", "actor", "channel", "query", "reference"))
    reference = releases.text(data["reference"], 64)
    current = answer(db, {key: value for key, value in data.items() if key != "reference"})
    found = next((item for item in current["citations"] if item["reference"] == reference), None)
    return {"valid": found is not None, "edition": current["edition"], "profile_epoch": current["profile_epoch"]} | (
        {"citation": found} if found else {})


def compare(db, data):
    releases.fields(data, ("shelf", "actor", "channel", "query", "against"))
    first = answer(db, {key: value for key, value in data.items() if key != "against"})
    second = answer(db, {key: value for key, value in data.items() if key not in {"query", "against"}} | {"query": data["against"]})
    left, right = [{item["document"] for item in row["citations"]} for row in (first, second)]
    return {"edition": first["edition"], "first": first["decision"], "second": second["decision"],
            "new_evidence": sorted(right - left), "lost_evidence": sorted(left - right)}


def explain(db, data):
    request = normalize(data)
    current = answer(db, request)
    shelf = releases.head(db, request["shelf"])
    reader = audiences.require(db, shelf, request["actor"], request["channel"])
    _, _, scores = candidates(db, shelf, reader, request["query"])
    return {"edition": shelf["active"], "proof": current["proof"], "scores": [
        {"document": item["document"], "weighted_lexical": scores.get(item["document"], 0)}
        for item in current["citations"]]}


def compare_proof_set(db, data):
    """Recheck a set of proof digests under one current reader profile."""
    releases.fields(data, ("shelf", "actor", "channel", "questions"))
    items = data["questions"]
    if not isinstance(items, list) or not 1 <= len(items) <= 12:
        raise ValueError("Supply one to 12 question and proof pairs")
    shared = {name: data[name] for name in ("shelf", "actor", "channel")}
    report = []
    for offset, pair in enumerate(items, 1):
        releases.fields(pair, ("query", "proof"))
        current = answer(db, shared | {"query": pair["query"]})
        known = releases.text(pair["proof"], 64)
        if not re.fullmatch(r"[0-9a-f]{64}", known):
            raise ValueError("Proof digest must use 64 lower-case hexadecimal characters")
        report.append({"position": offset, "changed": current["proof"] != known,
                       "state": current["decision"]["state"], "issuable": current["decision"]["issuable"]})
    return {"edition": current["edition"], "profile_epoch": current["profile_epoch"], "report": report}


def reconcile(db, data):
    """Recalculate a current invariant against evidence available to this reader."""
    current = answer(db, data)
    decision = current["decision"]
    metrics = decision.get("diagnostic")
    return {"edition": current["edition"], "proof": current["proof"], "profile_epoch": current["profile_epoch"],
            "issuable": decision["issuable"], "state": decision["state"], "diagnostic": metrics}
