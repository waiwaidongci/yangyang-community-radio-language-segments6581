"""Use structured domain evidence and preserve exact quoted provenance."""
from . import releases


def common_record(raw, required):
    releases.fields(raw, ("heading", "quotation", *required))
    return {"heading": releases.text(raw["heading"], 150), "quotation": releases.text(raw["quotation"], 1800)}


def common_query(raw, required):
    releases.fields(raw, ("words", *required))
    value = raw["words"]
    if not isinstance(value, str) or len(value) > 160:
        raise ValueError("words must be a string up to 160 characters")
    return {"words": releases.text(value, 160) if value.strip() else ""}


def choice(raw, choices):
    if raw not in choices:
        raise ValueError("Unknown value. Expected one of " + ", ".join(choices))
    return raw


def keys(raw, parser=releases.key, minimum=1, maximum=20):
    if not isinstance(raw, list) or not minimum <= len(raw) <= maximum:
        raise ValueError(f"Use between {minimum} and {maximum} list entries")
    normalized = [parser(item) for item in raw]
    if len(set(normalized)) != len(normalized):
        raise ValueError("Duplicate list entry")
    return sorted(normalized)


def interval(raw, low=0, high=3600):
    if not isinstance(raw, list) or len(raw) != 2:
        raise ValueError("Use a two-endpoint interval")
    left = releases.integer(raw[0], low, high - 1)
    return [left, releases.integer(raw[1], left + 1, high)]


def result(status, issuable, **details):
    return {"state": status, "issuable": issuable} | details


def unverified():
    return result("evidence_unavailable", False), []


def compile_answer(query, ranked, reader, channel, hidden, clock):
    decision, citations = decide(query, ranked, reader, channel, hidden, clock)
    eligible = {row["document"]: row for _, row in ranked}
    distinct = {row["document"]: row for row in citations}
    if any(eligible.get(name) != row for name, row in distinct.items()):
        raise RuntimeError("Citation must come from the visible evidence set")
    if len(distinct) > 64:
        return result("refinement_required", False), []
    if decision["issuable"] and not distinct:
        raise RuntimeError("An issuable decision requires at least one citation")
    return decision, list(distinct.values())


def union_spans(spans):
    """Coalesce ordered, half-open intervals for observed coverage and gap checks."""
    merged = []
    for left, right in sorted(spans):
        if merged and left <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], right)
        else:
            merged.append([left, right])
    return merged


def span_length(spans):
    return sum(right - left for left, right in spans)


def intersection(first, second):
    left, right = max(first[0], second[0]), min(first[1], second[1])
    return [left, right] if left < right else None


def diagnosis(metric, expected, observed, checks):
    return {"metric": metric, "expected": expected, "observed": observed,
            "failed": [name for name, valid in checks if not valid]}

KINDS = ("broadcast-plan", "parallel-segment", "permission")
CHANNELS = ("community-rebroadcast", "editing-desk")
LANGUAGES = ("zh", "en", "es", "vi", "yue")


def validate(raw):
    base = common_record(raw, ("station", "program", "recording", "replacement", "kind", "details"))
    kind = choice(raw["kind"], KINDS)
    detail = raw["details"]
    if kind == "broadcast-plan":
        releases.fields(detail, ("range", "languages"))
        cleaned = {"range": interval(detail["range"], 0, 86400),
                   "languages": keys(detail["languages"], lambda item: choice(item, LANGUAGES), 2)}
    elif kind == "parallel-segment":
        releases.fields(detail, ("language", "range", "paired_range", "anchor"))
        cleaned = {"language": choice(detail["language"], LANGUAGES), "range": interval(detail["range"], 0, 86400),
                   "paired_range": interval(detail["paired_range"], 0, 86400), "anchor": releases.key(detail["anchor"])}
    else:
        releases.fields(detail, ("range", "channels", "languages"))
        cleaned = {"range": interval(detail["range"], 0, 86400), "channels": keys(detail["channels"], lambda item: choice(item, CHANNELS)),
                   "languages": keys(detail["languages"], lambda item: choice(item, LANGUAGES), 2)}
    return base | {name: releases.key(raw[name]) for name in ("station", "program", "recording", "replacement")} | {
        "kind": kind, "details": cleaned}


def query(raw):
    base = common_query(raw, ("station", "program", "recording", "replacement", "range", "source_language", "target_language"))
    languages = {name: choice(raw[name], LANGUAGES) for name in ("source_language", "target_language")}
    if languages["source_language"] == languages["target_language"]:
        raise ValueError("Request two distinct languages")
    return base | {name: releases.key(raw[name]) for name in ("station", "program", "recording", "replacement")} | languages | {
        "range": interval(raw["range"], 0, 86400)}


def search_fields(record):
    detail = record["details"]
    context = detail["language"] if "language" in detail else " ".join(detail["languages"])
    return [(record["station"], 4), (record["program"], 6), (record["recording"], 7), (context, 5), (record["replacement"], 4)]


def relevance(question, row, clock):
    if any(question[key] != row[key] for key in ("station", "program", "recording", "replacement")):
        return None
    detail = row["details"]
    if row["kind"] != "parallel-segment":
        return 10
    if detail["language"] not in (question["source_language"], question["target_language"]):
        return None
    overlap = intersection(question["range"], detail["range"])
    return overlap[1] - overlap[0] if overlap else None


def narrow(scored):
    return scored


def _alignment(question, rows):
    languages = [question["source_language"], question["target_language"]]
    result_set = {}
    anchors = {}
    for language in languages:
        details = [row["payload"]["details"] for row in rows if row["payload"]["details"]["language"] == language]
        clipped = [intersection(question["range"], row["range"]) for row in details]
        runs = [item for item in clipped if item is not None]
        covered = span_length(union_spans(runs))
        result_set[language] = {"covered_seconds": covered, "overlap_seconds": span_length(runs) - covered}
        anchors[language] = {row["anchor"]: row for row in details}
        result_set[language]["repeated_anchors"] = len(details) - len(anchors[language])
    left, right = (anchors[language] for language in languages)
    mismatches = sorted(set(left) ^ set(right) | {key for key in set(left) & set(right)
        if left[key]["range"] != right[key]["paired_range"] or right[key]["range"] != left[key]["paired_range"]})
    required = span_length([question["range"]])
    metrics = diagnosis("bilingual-anchor-duration", {"seconds_per_language": required, "overlap_seconds": 0},
        {"languages": result_set, "mismatched_anchors": mismatches}, [
            ("coverage", all(row["covered_seconds"] == required for row in result_set.values())),
            ("overlap", all(row["overlap_seconds"] == 0 for row in result_set.values())),
            ("anchor_pairs", not mismatches and all(row["repeated_anchors"] == 0 for row in result_set.values())),
        ])
    return metrics, sorted(left)


def decide(question, ranked, reader, channel, hidden, clock):
    if channel not in CHANNELS or hidden or not ranked:
        return unverified()
    groups = {name: [] for name in KINDS}
    for _, row in ranked:
        groups[row["payload"]["kind"]].append(row)
    plan, permissions = groups["broadcast-plan"], groups["permission"]
    required_languages = {question["source_language"], question["target_language"]}
    want = question["range"]
    fits = lambda detail: intersection(detail["range"], want) == want and required_languages.issubset(detail["languages"])
    if len(plan) != 1 or not fits(plan[0]["payload"]["details"]):
        return result("recording_plan_mismatch", False), plan
    grants = [row for row in permissions if fits(row["payload"]["details"]) and channel in row["payload"]["details"]["channels"]]
    if not grants:
        return result("excerpt_permission_missing", False), []
    segments = groups["parallel-segment"]
    metrics, anchors = _alignment(question, segments)
    if metrics["failed"]:
        return result("parallel_timing_hold", False, diagnostic=metrics), plan + grants + segments
    return result("rebroadcast_excerpt_ready", True, anchors=anchors, seconds=span_length([want]),
                  source_language=question["source_language"], target_language=question["target_language"],
                  range=want, diagnostic=metrics), plan + grants + segments
