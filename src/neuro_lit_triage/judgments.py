"""Read fixed JSONL judgments and check their fields against a taxonomy."""

import json

from .config import TAG_CHARACTERS, is_tag_component


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _codes(values, known):
    return isinstance(values, list) and all(isinstance(code, str) and code in known for code in values)


def validate_judgment(record, taxonomy):
    topics, badges = taxonomy["topics"], taxonomy["badges"]
    if not isinstance(record, dict):
        raise ValueError("expected a JSON object")
    for field in ("id", "title", "topic"):
        if not _text(record.get(field)):
            raise ValueError(f"{field} must be a nonempty string")
    if record["topic"] not in topics:
        raise ValueError(f"unknown topic: {record['topic']}")
    alt = record.get("alt")
    if alt is not None and (not isinstance(alt, str) or (alt and alt not in topics)):
        raise ValueError("alt must be a known topic, an empty string, or null")
    level = record.get("R")
    if type(level) is not int or level not in taxonomy["scale"]:
        raise ValueError("R must be an integer level in the taxonomy")
    for field, value in (("use", record.get("use")),
                         ("badge_primary_results", record.get("badge_primary_results", []))):
        if not _codes(value, badges):
            raise ValueError(f"{field} must be a list of known badge codes")
    if "species" in record:
        values = record["species"]
        species = taxonomy.get("species")
        if species is None:
            if not isinstance(values, list) or not all(map(is_tag_component, values)):
                raise ValueError(f"species must be a list of nonempty codes containing only {TAG_CHARACTERS}")
        elif not _codes(values, species):
            allowed = ", ".join(sorted(species)) or "(none configured)"
            raise ValueError(f"species must be a list of configured codes: {allowed}")
    if "why" in record and not _text(record["why"]):
        raise ValueError("why must be a nonempty string")
    if "why_use" in record:
        if record["use"] and not _text(record["why_use"]):
            raise ValueError("why_use must be a nonempty string when use contains badges")
        if not record["use"] and record["why_use"] is not None:
            raise ValueError("why_use must be null when use is empty")
    keywords = record.get("keywords", [])
    if not isinstance(keywords, list) or not all(map(_text, keywords)):
        raise ValueError("keywords must be a list of nonempty strings")
    if not isinstance(record.get("facts", {}), dict):
        raise ValueError("facts must be an object")
    if record.get("conf") not in (None, "high", "mid", "low"):
        raise ValueError("conf must be high, mid, low, or null")
    src = record.get("src")
    if src not in (None, "") and not is_tag_component(src):
        raise ValueError(f"src must contain only {TAG_CHARACTERS}")
    for field in ("abstract", "journal"):
        value = record.get(field)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{field} must be a string or null")
    year = record.get("year")
    if year is not None and type(year) not in (str, int):
        raise ValueError("year must be a string, integer or null")


def read_jsonl(path):
    with path.open(encoding="utf-8") as source:
        for number, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError as exc:
                raise ValueError(f"{path}:{number}: invalid JSON: {exc}") from exc
            yield number, record


def load_judgments(path, taxonomy):
    records = []
    seen_ids = set()
    for number, record in read_jsonl(path):
        try:
            validate_judgment(record, taxonomy)
            identifier = record["id"]
            if identifier in seen_ids:
                raise ValueError(f"duplicate id: {identifier}")
            seen_ids.add(identifier)
            records.append(record)
        except ValueError as exc:
            raise ValueError(f"{path}:{number}: {exc}") from exc
    return records
