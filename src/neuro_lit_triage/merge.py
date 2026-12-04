"""Join local fetch metadata with human judgments by ID."""

import csv
import hashlib
import json
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path

from .config import TAG_CHARACTERS, is_tag_component, load_rules, load_taxonomy
from .incremental import read_state, write_state
from .judgments import read_jsonl, validate_judgment
from .pubmed import _fetch_output_lock


RECORD_FIELDS = {"id", "title", "abstract", "authors", "journal", "year", "keywords",
                 "pmid", "doi", "source_db"}
CSV_REQUIRED = {"id", "topic", "R"}
CSV_LISTS = {"use", "species", "badge_primary_results"}
CSV_FIELDS = CSV_REQUIRED | CSV_LISTS | {"alt", "conf", "why", "why_use", "facts", "src"}


def _read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.reader(source, strict=True)
        try:
            header = [name.strip() for name in next(reader, [])]
            if (len(header) != len(set(header))
                    or not CSV_REQUIRED <= set(header) <= CSV_FIELDS):
                raise ValueError("CSV header must include id, topic, and R with unique, supported columns")
            for row in reader:
                if not row:
                    continue
                if len(row) != len(header):
                    raise ValueError("CSV row length does not match the header")
                yield reader.line_num, {field: value.strip() for field, value in zip(header, row)
                                        if value.strip()}
        except (csv.Error, ValueError) as exc:
            raise ValueError(f"{path}:{max(1, reader.line_num)}: {exc}") from exc


def _parse_csv_fields(row):
    try:
        judgment = dict(row, R=int(row.get("R", "")))
    except ValueError:
        raise ValueError("R must be an integer") from None
    for field in CSV_LISTS & row.keys():
        judgment[field] = [code.strip() for code in row[field].split(";")]
    judgment.setdefault("use", [])
    if "facts" in row:
        judgment["facts"] = json.loads(row["facts"])
    return judgment


def _index_rows(rows, path, duplicates, *, skip_ids=(), skipped=None):
    indexed = {}
    for number, row in rows:
        identifier = row.get("id") if isinstance(row, dict) else None
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError(f"{path}:{number}: expected an object with a nonempty string id")
        if identifier in skip_ids:
            if skipped is not None:
                skipped.add(identifier)
            continue
        if identifier in indexed:
            if duplicates == "error":
                raise ValueError(f"{path}:{number}: duplicate id: {identifier!r}")
            if duplicates == "first":
                continue
        indexed[identifier] = (number, row)
    return indexed


def merge_judgments(records_path, judgments_path, config_dir, output, *, judge, duplicates, state_path=None):
    if state_path == output:
        raise ValueError("--state and --out-judgments must be different files")
    with (_fetch_output_lock(state_path.parent) if state_path is not None else nullcontext()):
        state = read_state(state_path) if state_path is not None else None
        judged = set(state["judged_pmids"]) if state is not None else set()
        skipped = set()
        records_only, judgments_only, merged = _merge_judgments(
            records_path, judgments_path, config_dir, output, judge=judge, duplicates=duplicates,
            judged=judged, skipped=skipped,
        )
        if state is not None:
            if merged:
                state["judged_pmids"] = sorted(judged | merged)
                write_state(state_path, state)
            print(f"Skipped {len(skipped)} already judged records.", file=sys.stderr)
    return records_only, judgments_only


def _merge_judgments(records_path, judgments_path, config_dir, output, *, judge, duplicates, judged, skipped):
    if not is_tag_component(judge):
        raise ValueError(f"--judge must be nonempty and contain only {TAG_CHARACTERS}")

    taxonomy_path = config_dir / "taxonomy.yaml"
    rules_path = config_dir / "rules.yaml"
    taxonomy_bytes, rules_bytes = taxonomy_path.read_bytes(), rules_path.read_bytes()
    taxonomy = load_taxonomy(taxonomy_path, content=taxonomy_bytes)
    load_rules(rules_path, taxonomy, content=rules_bytes)
    config_sha = hashlib.sha256(taxonomy_bytes + rules_bytes).hexdigest()

    records = _index_rows(read_jsonl(records_path), records_path, duplicates, skip_ids=judged, skipped=skipped)
    csv_input = judgments_path.suffix.lower() == ".csv"
    read_judgments = _read_csv if csv_input else read_jsonl
    judgments = _index_rows(read_judgments(judgments_path), judgments_path, duplicates, skip_ids=judged)

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temporary:
        staged = Path(temporary) / output.name
        with staged.open("w", encoding="utf-8") as destination:
            for identifier, (_, record) in records.items():
                if identifier not in judgments:
                    continue
                number, judgment = judgments[identifier]
                try:
                    if csv_input:
                        judgment = _parse_csv_fields(judgment)
                    merged = {field: value for field, value in judgment.items()
                              if field not in RECORD_FIELDS}
                    merged.update((field, value) for field, value in record.items()
                                  if field in RECORD_FIELDS)
                    if "source_db" not in merged and "src" in record:
                        merged["source_db"] = record["src"]
                    merged.update(schema_version=1, prompt_sha=None, config_sha=config_sha, judge=judge)
                    if merged.get("src") in (None, ""):
                        merged["src"] = judge
                    validate_judgment(merged, taxonomy)
                except ValueError as exc:
                    raise ValueError(f"{judgments_path}:{number}: id {identifier!r}: {exc}") from exc
                destination.write(json.dumps(merged, ensure_ascii=False) + "\n")
        staged.replace(output)

    return ([identifier for identifier in records if identifier not in judgments],
            [identifier for identifier in judgments if identifier not in records],
            records.keys() & judgments.keys())
