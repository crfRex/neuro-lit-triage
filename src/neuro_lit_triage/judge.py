"""Run one external judgment command per record."""

import argparse
import io
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path, PureWindowsPath

from .config import load_rules, load_taxonomy
from .evaluation import _json_bytes, _sha256, check_output_files, resolve_output_directory


REPO_ROOT = Path(__file__).resolve().parents[2]
DISPLAY_FIELDS = ("title", "abstract", "journal", "year", "keywords")
GUARDED_FIELDS = {"topic", "r", "use", "alt", "model_r", "model_topic"}
PRIVATE_FIELDS = GUARDED_FIELDS | {"conf", "why", "why_use", "src", "facts", "badge_primary_results",
                                   "r_true", "topic_true", "badges_true", "unsure", "note"}
PLACEHOLDERS = re.compile(r"\{(model|prompt_file|python)\}")
INSTRUCTION = (
    "Output exactly one JSON object on one line (no code fence) with keys "
    "id, topic, alt, R, use, conf, why, why_use. Use only the listed codes. "
    "Return the record id as given. Use null for a missing alternate topic, confidence, "
    "or badge reason, and [] when no badges apply."
)


def _nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def load_runner(path):
    runner = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(runner, dict) or not all(_nonempty(runner.get(key))
                                               for key in ("name", "model", "cwd")):
        raise ValueError("runner needs a name, model and working directory")
    command = runner.get("command")
    if not isinstance(command, list) or not command or not all(isinstance(arg, str) for arg in command) \
            or not _nonempty(command[0]):
        raise ValueError("runner command must be a nonempty list of strings")
    prompt_via = runner.get("prompt_via")
    if prompt_via not in ("stdin", "file"):
        raise ValueError("runner prompt_via must be stdin or file")
    has_prompt_file = any("{prompt_file}" in arg for arg in command)
    if has_prompt_file != (prompt_via == "file"):
        raise ValueError("runner command must use {prompt_file} exactly in file mode")
    cwd = Path(runner["cwd"]).resolve()
    if cwd.is_relative_to(REPO_ROOT):
        raise ValueError("runner cwd must be outside the repository")
    if not cwd.is_dir():
        raise ValueError("runner cwd must be an existing directory")
    timeout = runner.get("timeout_seconds", 600)
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("runner timeout_seconds must be positive and finite")
    env = runner.get("env", {})
    if not isinstance(env, dict) or not all(
        key and "=" not in key and "\0" not in key and isinstance(value, str) and "\0" not in value
        for key, value in env.items()
    ):
        raise ValueError("runner env must map environment names to strings")
    patterns = runner.get("quota_patterns", [])
    if not isinstance(patterns, list) or not all(_nonempty(pattern) for pattern in patterns):
        raise ValueError("runner quota_patterns must be a list of nonempty strings")
    return dict(runner, cwd=cwd, timeout_seconds=timeout, env=env, quota_patterns=patterns)


def _record_id(value):
    return type(value) in (str, int) and bool(str(value).strip())


def _display_value(field, value):
    if value is None or isinstance(value, str):
        return True
    if field == "year":
        return type(value) is int
    return field == "keywords" and isinstance(value, list) and all(isinstance(word, str) for word in value)


def _json_rows(content, name):
    for number, line in enumerate(io.StringIO(content.decode("utf-8-sig")), 1):
        if line.strip():
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                raise ValueError(f"{name}:{number}: invalid JSON") from None
            if not isinstance(row, dict) or not _record_id(row.get("id")):
                raise ValueError(f"{name}:{number}: expected an object with a nonempty id")
            yield number, row


def _project_records(content, name, fields, id_field, allow_extra_fields):
    seen = set()
    for number, row in _json_rows(content, name):
        where = f"{name}:{number}"
        if not allow_extra_fields and any(key.casefold() in GUARDED_FIELDS for key in row):
            raise ValueError(f"{where}: judgment fields present. Use --allow-extra-fields to ignore them.")
        identifier = row["id"]
        if str(identifier) in seen:
            raise ValueError(f"{where}: duplicate id")
        seen.add(str(identifier))
        if not _record_id(row.get(id_field)):
            raise ValueError(f"{where}: missing or invalid --prompt-id-field value")
        if any(not _display_value(field, row.get(field)) for field in fields):
            raise ValueError(f"{where}: invalid display field value")
        yield identifier, {"id": row[id_field], **{field: row[field] for field in fields if field in row}}


def render_prompt(template, taxonomy, record):
    definitions = {
        "<TOPIC_DEFINITIONS>": "\n".join(
            f"- {code} {item['name']} — {item['definition']}" for code, item in taxonomy["topics"].items()
        ),
        "<BADGE_DEFINITIONS>": "\n".join(f"- {code} — {text}" for code, text in taxonomy["badges"].items())
        or "(No badge codes configured.)",
        "<R_DEFINITIONS>": "\n".join(f"- {code} — {text}" for code, text in sorted(taxonomy["scale"].items())),
        "<SPECIES_CODES>": "\n".join(
            f"- {code} — {name}" for code, name in taxonomy.get("species", {}).items()
        ) or "(No species codes configured.)",
    }
    missing = [definitions[token] for token in definitions if token not in template]
    record_text = json.dumps(record, ensure_ascii=False)
    replacements = {**definitions, "<RECORD>": record_text}
    tokens = re.compile("|".join(map(re.escape, replacements)))
    sections = [tokens.sub(lambda match: replacements[match[0]], template).rstrip()]
    if missing:
        sections.append("## 分类定义\n\n" + "\n\n".join(missing))
    if "<RECORD>" not in template:
        sections.append("## 待判记录\n\n" + record_text)
    sections.append(INSTRUCTION)
    return "\n\n".join(filter(None, sections)) + "\n"


def _last_object(output):
    decoder = json.JSONDecoder()
    last, position = None, 0
    while True:
        position = output.find("{", position)
        if position == -1:
            break
        try:
            last, position = decoder.raw_decode(output, position)
        except (ValueError, RecursionError):
            position += 1
    if last is None:
        raise ValueError("no JSON object found")
    return last


def parse_judgment(output, prompt_id, taxonomy):
    result = _last_object(output)
    identifier = result.get("id")
    if not _record_id(identifier) or str(identifier) != str(prompt_id):
        raise ValueError("id must match the prompt record id")
    topic, alt, level, use, conf = (result.get(key) for key in ("topic", "alt", "R", "use", "conf"))
    if not isinstance(topic, str) or topic not in taxonomy["topics"]:
        raise ValueError("topic must be a listed topic code")
    if alt not in (None, "") and (not isinstance(alt, str) or alt not in taxonomy["topics"]):
        raise ValueError("alt must be a listed topic code, an empty string or null")
    if isinstance(level, str) and re.fullmatch(r"[+-]?[0-9]+", level.strip()):
        try:
            level = int(level)
        except ValueError:
            raise ValueError("R must be an integer in the listed scale") from None
    if type(level) is not int or level not in taxonomy["scale"]:
        raise ValueError("R must be an integer in the listed scale")
    if not isinstance(use, list) or not all(isinstance(code, str) and code in taxonomy["badges"] for code in use):
        raise ValueError("use must be a list of badge codes")
    if conf not in ("high", "mid", "low", None):
        raise ValueError("conf must be high, mid, low or null")
    reasons = {key: result.get(key) for key in ("why", "why_use")}
    if any(value is not None and not isinstance(value, str) for value in reasons.values()):
        raise ValueError("why and why_use must be strings or null")
    return dict(topic=topic, alt=alt or None, R=level, use=list(dict.fromkeys(use)), conf=conf, **reasons)


def _run_command(runner, prompt):
    substitutions = {"model": runner["model"], "python": sys.executable}
    options = dict(cwd=runner["cwd"], env={**os.environ, **runner["env"]},
                   timeout=runner["timeout_seconds"], shell=False, capture_output=True,
                   encoding="utf-8", errors="replace")

    def call(**stdin):
        command = [PLACEHOLDERS.sub(lambda match: substitutions[match[1]], arg)
                   for arg in runner["command"]]
        return subprocess.run(command, **options, **stdin)

    try:
        if runner["prompt_via"] == "stdin":
            completed = call(input=prompt)
        else:
            with tempfile.TemporaryDirectory() as temporary:
                prompt_file = Path(temporary) / "prompt.md"
                prompt_file.write_bytes(prompt.encode("utf-8"))
                substitutions["prompt_file"] = str(prompt_file)
                completed = call(stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        return exc.stdout or b"", exc.stderr or b"", "command timed out"
    except (OSError, ValueError):
        return "", "", "could not run the command"
    error = f"command exited with code {completed.returncode}" if completed.returncode else None
    return completed.stdout, completed.stderr, error


def _as_text(value):
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value


def _save_raw(directory, number, response):
    while True:
        path = directory / f"{number}.txt"
        try:
            with path.open("x", encoding="utf-8", newline="") as destination:
                destination.write(response)
        except FileExistsError:
            number += 1
        else:
            return number + 1


def _portable_argument(arg):
    prefix, equals, value = arg.partition("=") if arg.startswith("-") and "=" in arg else ("", "", arg)
    windows_path = PureWindowsPath(value)
    if Path(value).is_absolute():
        value = Path(value).name
    elif windows_path.is_absolute():
        value = windows_path.name
    return prefix + equals + value if equals else value


def _quota_hit(runner, stdout, stderr):
    return any(pattern.casefold() in stream.casefold() for pattern in runner["quota_patterns"]
               for stream in (stdout, stderr))


def _judge_records(args, runner, taxonomy, template, records, out, raw_dir, template_hash, counts,
                   needs_newline):
    calls = 0
    raw_number = 1
    if raw_dir is not None:
        existing = (path.stem for path in raw_dir.glob("*.txt"))
        raw_number = 1 + max((int(stem) for stem in existing if re.fullmatch(r"[0-9]+", stem)), default=0)
    with out.open("a" if args.resume else ("w" if args.force else "x"), encoding="utf-8") as destination:
        for identifier, record in records:
            if args.max_calls is not None and calls >= args.max_calls:
                break
            base_prompt = prompt = render_prompt(template, taxonomy, record)
            for attempts in range(1, args.retries + 2):
                if calls and args.sleep:
                    time.sleep(args.sleep)
                stdout, stderr, error = _run_command(runner, prompt)
                calls += 1
                stdout, stderr = _as_text(stdout), _as_text(stderr)
                if raw_dir is not None:
                    raw_number = _save_raw(raw_dir, raw_number, stdout)
                if error is not None:
                    if _quota_hit(runner, stdout, stderr):
                        print("Quota or rate limit reached. Resume with --resume.", file=sys.stderr)
                        return 3
                    result = {"status": "call_error", "error": error}
                    break
                try:
                    judgment = parse_judgment(stdout, record["id"], taxonomy)
                except ValueError as exc:
                    # Quota patterns are only checked on failed output, so a valid judgment
                    # that happens to contain a pattern (for example inside an id) is kept.
                    if _quota_hit(runner, stdout, stderr):
                        print("Quota or rate limit reached. Resume with --resume.", file=sys.stderr)
                        return 3
                    result = {"status": "parse_error", "error": str(exc)}
                    if args.max_calls is not None and calls >= args.max_calls:
                        break
                    prompt = base_prompt + f"Previous output was invalid. {exc}. Try again.\n"
                else:
                    result = dict(judgment, status="ok", judge=runner["name"], model=runner["model"],
                                  prompt_sha256=_sha256(prompt.encode("utf-8")), template_sha256=template_hash)
                    break
            row = dict(result, id=identifier, prompt_id=record["id"], attempts=attempts)
            if needs_newline:
                destination.write("\n")
                needs_newline = False
            destination.write(json.dumps(row, ensure_ascii=False) + "\n")
            destination.flush()
            counts[result["status"]] += 1
    return 0


def run(args):
    if any(value is not None and value < 0 for value in (args.limit, args.retries, args.max_calls)) \
            or not math.isfinite(args.sleep) or args.sleep < 0:
        raise ValueError("limits, retries and sleep must be nonnegative and finite")
    fields = list(dict.fromkeys(field.strip() for field in args.fields.split(","))) if args.fields else []
    if any(field not in DISPLAY_FIELDS for field in fields):
        raise ValueError("--fields must contain only supported display fields")
    id_field = args.prompt_id_field
    if not id_field.strip() or id_field.casefold() in PRIVATE_FIELDS or id_field.casefold().startswith("model_"):
        raise ValueError("--prompt-id-field must name an identity field")
    paths = {"template": args.prompt, "taxonomy": args.config / "taxonomy.yaml",
             "rules": args.config / "rules.yaml", "records": args.records}
    contents = {name: path.read_bytes() for name, path in paths.items()}
    taxonomy = load_taxonomy(paths["taxonomy"], content=contents["taxonomy"])
    load_rules(paths["rules"], taxonomy, content=contents["rules"])
    runner = load_runner(args.runner)
    template = contents["template"].decode("utf-8-sig")
    records = list(_project_records(contents["records"], args.records.name, fields, id_field,
                                    args.allow_extra_fields))

    if args.dry_run:
        if records and args.limit != 0:
            print(render_prompt(template, taxonomy, records[0][1]), end="")
        return 0

    resolve_output_directory(args.out.parent, args.force_path, option="--out", override="--force-path")
    meta = args.out.with_name(args.out.name + ".meta.json")
    inputs = (*paths.values(), args.runner)
    out, meta = check_output_files((args.out, meta), force=True, inputs=inputs)
    if not (args.force or args.resume):
        check_output_files((out, meta), inputs=inputs)
    raw_dir = (resolve_output_directory(args.raw_dir, args.force_path, option="--raw-dir", override="--force-path")
               if args.raw_dir else None)
    lock = out.with_name(out.name + ".lock")
    if raw_dir is not None:
        if any(raw_dir.is_relative_to(path) for path in (out, meta, lock)):
            raise ValueError("--raw-dir conflicts with the judgment output")
        if any(path.parent == raw_dir and re.fullmatch(r"[0-9]+\.txt", path.name) for path in (out, meta)):
            raise ValueError("output file conflicts with the raw response filenames")

    counts = Counter(ok=0, parse_error=0, call_error=0)
    hashes = {name + "_sha256": _sha256(content) for name, content in contents.items()}
    out.parent.mkdir(parents=True, exist_ok=True)
    if raw_dir is not None:
        raw_dir.mkdir(parents=True, exist_ok=True)
    done, needs_newline = set(), False
    try:
        lock.mkdir()
    except FileExistsError:
        raise ValueError("judgment output is locked by another run") from None
    try:
        if not (args.resume or args.force):
            check_output_files((out, meta), inputs=inputs)
        if args.resume and out.exists():
            previous = out.read_bytes()
            done = {str(row["id"]) for _, row in _json_rows(previous, out.name) if row.get("status") == "ok"}
            needs_newline = bool(previous) and not previous.endswith(b"\n")
        selected = [(identifier, record) for identifier, record in records if str(identifier) not in done]
        status = _judge_records(args, runner, taxonomy, template, selected[:args.limit], out, raw_dir,
                                hashes["template_sha256"], counts, needs_newline)
        metadata = {"judge": runner["name"], "model": runner["model"],
                    "command": [_portable_argument(arg) for arg in runner["command"]],
                    "fields": fields, "prompt_id_field": id_field, "counts": dict(counts), **hashes}
        with tempfile.TemporaryDirectory(dir=meta.parent) as temporary:
            staged = Path(temporary) / meta.name
            staged.write_bytes(_json_bytes(metadata))
            staged.replace(meta)
    finally:
        lock.rmdir()
    print(", ".join(f"{status}: {count}" for status, count in counts.items()))
    return status


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("config", "prompt", "records", "runner", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--raw-dir", type=Path)
    parser.add_argument("--prompt-id-field", default="id")
    parser.add_argument("--fields", default=",".join(DISPLAY_FIELDS))
    parser.add_argument("--limit", type=int)
    parser.add_argument("--retries", type=int, default=1)
    parser.add_argument("--sleep", type=float, default=2)
    parser.add_argument("--max-calls", type=int)
    for flag in ("allow-extra-fields", "resume", "dry-run", "force", "force-path"):
        parser.add_argument("--" + flag, action="store_true")
    try:
        return run(parser.parse_args(argv))
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
