"""Read and atomically replace incremental fetch state under the output lock."""

import json
import re
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path


STATE_NAME = "state.json"
_STATE_FIELDS = {"schema_version", "mode", "last_run", "seen_pmids", "judged_pmids"}
_RUN_FIELDS = {"timestamp", "matched", "listed", "new", "already_seen"}


def _valid_ids(ids):
    return (isinstance(ids, list) and all(isinstance(pmid, str) and pmid.strip() for pmid in ids)
            and ids == sorted(set(ids)))


def _valid_run(run, mode):
    if not isinstance(run, dict) or run.keys() != _RUN_FIELDS:
        return False
    timestamp = run["timestamp"]
    if not isinstance(timestamp, str):
        return False
    if timestamp.endswith("Z"):
        timestamp = timestamp[:-1] + "+00:00"
    try:
        utc = datetime.fromisoformat(timestamp).utcoffset() == timedelta(0)
    except ValueError:
        return False
    matched = run["matched"]
    valid_matched = matched is None if mode == "offline" else type(matched) is int and matched >= 0
    if not valid_matched:
        return False
    return (utc and all(type(run[key]) is int and run[key] >= 0
                        for key in ("listed", "new", "already_seen"))
            and run["new"] + run["already_seen"] <= run["listed"])


def _valid_state(state):
    if not isinstance(state, dict) or type(state.get("schema_version")) is not int \
            or state["schema_version"] != 1:
        return False
    mode = state.get("mode")
    if mode == "online":
        source = state.get("source")
        if (state.keys() != _STATE_FIELDS | {"source"} or not isinstance(source, dict)
                or source.keys() != {"query", "endpoint_sha256"}
                or not isinstance(source["query"], str) or not source["query"].strip()
                or not isinstance(source["endpoint_sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", source["endpoint_sha256"])):
            return False
    elif mode != "offline" or state.keys() != _STATE_FIELDS:
        return False
    return (_valid_run(state["last_run"], mode) and _valid_ids(state["seen_pmids"])
            and _valid_ids(state["judged_pmids"]))


def read_state(path):
    try:
        if path.is_file() and not path.is_symlink():
            state = json.loads(path.read_text(encoding="utf-8"))
            if _valid_state(state):
                return state
    except (OSError, ValueError, RecursionError):
        pass
    raise ValueError(f"Incremental state is missing, unreadable, or invalid: {path.name}")


def load_fetch_state(path, provenance, force):
    identity = {"mode": provenance["mode"]}
    if identity["mode"] == "online":
        identity["source"] = provenance["source"]
    if path.is_symlink() or path.exists():
        if not path.is_symlink() and path.is_dir():
            raise ValueError(f"Incremental state path is a directory: {path.name}")
        try:
            state = read_state(path)
            if any(state.get(key) != value for key, value in identity.items()):
                raise ValueError("Incremental state has a different mode or source")
            return state
        except ValueError as exc:
            if not force:
                raise ValueError(f"{exc}. Choose another --out-dir or use --force.") from None
            print("Warning: starting fresh incremental state because the existing state "
                  "is unreadable, invalid, or from a different mode or source.", file=sys.stderr)
    return dict(identity, schema_version=1, seen_pmids=[], judged_pmids=[])


def write_state(path, state):
    with tempfile.TemporaryDirectory(dir=path.parent) as temporary:
        staged = Path(temporary) / path.name
        staged.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        staged.replace(path)
