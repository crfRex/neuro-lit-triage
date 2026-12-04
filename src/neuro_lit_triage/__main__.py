"""Fetch PubMed records, merge and correct judgments, export RIS, and compare rules."""

import argparse
import json
import sys
from pathlib import Path

from .config import MissingQueryError, load_pubmed_config, load_rules, load_taxonomy, resolve_query
from .engine import correct, rule_diff
from .judgments import load_judgments
from .merge import merge_judgments
from .pubmed import check_pubmed_query_online, fetch_pubmed, fetch_pubmed_offline, plan_pubmed_fetch
from .querycheck import check_query, format_finding
from .ris import render_ris


DATA_DIR = Path(__file__).resolve().parents[2] / "data"
PUBMED_CONFIG = Path("configs/pubmed")


def _resolve_output(path, option, force, *, is_file=False):
    try:
        output = path.resolve()
    except RuntimeError as exc:
        raise ValueError(f"{option} could not be resolved: {exc}") from None
    directory = output.parent if is_file else output
    if not force and not directory.is_relative_to(DATA_DIR):
        raise ValueError(f"{option} must resolve inside the repository's data/ directory. "
                         "Use --force to override.")
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="correct judgments and write RIS")
    diff = commands.add_parser("diff", help="compare two rule files on the same judgments")
    fetch = commands.add_parser("fetch", help="fetch, preview, or read saved PubMed records")
    query_check = commands.add_parser("check-query", help="check PubMed query syntax and optionally get a hit count")
    merge = commands.add_parser("merge", help="join fetched records and human judgments by ID")
    for command in (run, diff):
        command.add_argument("--config", type=Path, required=True, help="taxonomy and rules directory")
        command.add_argument("--judgments", type=Path, required=True, help="fixed judgments JSONL")
    run.add_argument("--out-ris", type=Path, required=True, help="output RIS file under data/")
    run.add_argument("--force", action="store_true", help="allow output outside data/")
    diff.add_argument("--rules-old", type=Path, required=True, help="baseline rule YAML")
    diff.add_argument("--rules-new", type=Path, required=True, help="candidate rule YAML")
    fetch.add_argument("--config", type=Path, default=PUBMED_CONFIG,
                       help="directory with fetch.yaml (default: configs/pubmed)")
    modes = fetch.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true", help="show the request plan without network access")
    modes.add_argument("--offline", action="store_true", help="read saved efetch XML without network access")
    fetch.add_argument("--from-xml", type=Path, help="saved efetch XML (requires --offline)")
    fetch.add_argument("--query", help="PubMed search term, overriding fetch.yaml")
    fetch.add_argument("--incremental", action="store_true", help="fetch only PMIDs missing from state.json")
    fetch.add_argument("--retmax", type=int, help="maximum results, overriding fetch.yaml")
    fetch.add_argument("--out-dir", type=Path, help="output directory under data/ (optional for --dry-run)")
    fetch.add_argument("--force", action="store_true",
                       help="allow output outside data/, overwrite a conflicting manifest or state, "
                            "or allow offline writes alongside stale XML")
    query_check.add_argument("--config", type=Path, help="directory with fetch.yaml (default: configs/pubmed)")
    query_check.add_argument("--query", help="PubMed search term, overriding fetch.yaml")
    query_check.add_argument("--online", action="store_true", help="also request a hit count and query translation")
    merge.add_argument("--config", type=Path, required=True, help="taxonomy and rules directory")
    merge.add_argument("--records", type=Path, required=True, help="fetched records JSONL")
    merge.add_argument("--judgments", type=Path, required=True, help="human judgments JSONL or CSV")
    merge.add_argument("--out-judgments", type=Path, required=True, help="merged JSONL file under data/")
    merge.add_argument("--state", type=Path, help="incremental state file under data/ for skipping judged records")
    merge.add_argument("--judge", default="human", help="judgment provenance label (default: human)")
    merge.add_argument("--duplicates", choices=("error", "first", "last"), default="error",
                       help="how to handle repeated IDs in either input (default: error)")
    merge.add_argument("--force", action="store_true", help="allow output outside data/")

    args = parser.parse_args(argv)
    try:
        if args.command == "check-query":
            config = {}
            if args.config is not None or args.query is None or args.online:
                config = load_pubmed_config((args.config or PUBMED_CONFIG) / "fetch.yaml")
            query = resolve_query(config, args.query)
            findings = check_query(query)
            for finding in findings:
                print(format_finding(finding))
            errors = sum(finding[0] == "error" for finding in findings)
            warnings = len(findings) - errors
            print(f"Query check: {errors} error(s), {warnings} warning(s).")
            if errors:
                query_check.exit(1)
            if args.online:
                count, translation, messages = check_pubmed_query_online(config, query)
                print(f"Hit count: {count}")
                print(f"Query translation: {translation}")
                for group, item, message in messages:
                    print(f"{group}/{item}: {message}")
            return
        if args.command == "fetch":
            if args.dry_run and args.incremental:
                fetch.error("--incremental cannot be used with --dry-run")
            if args.offline:
                if args.from_xml is None:
                    fetch.error("--offline requires --from-xml")
                if args.retmax is not None:
                    fetch.error("--retmax applies only to a live fetch or --dry-run")
            elif args.from_xml is not None:
                fetch.error("--from-xml requires --offline")
            if not args.dry_run and args.out_dir is None:
                fetch.error("--out-dir is required for a live or offline fetch")

            if args.dry_run:
                plan_pubmed_fetch(args.config, args.query, args.retmax)
            else:
                out_dir = _resolve_output(args.out_dir, "--out-dir", args.force)
                if args.offline:
                    fetch_pubmed_offline(args.from_xml, out_dir, force=args.force, incremental=args.incremental)
                else:
                    fetch_pubmed(args.config, args.query, args.retmax, out_dir,
                                 force=args.force, incremental=args.incremental)
            return
        if args.command == "merge":
            output = _resolve_output(args.out_judgments, "--out-judgments", args.force, is_file=True)
            state_path = None
            if args.state is not None:
                state_path = _resolve_output(args.state, "--state", args.force, is_file=True)
            records_only, judgments_only = merge_judgments(
                args.records, args.judgments, args.config, output,
                judge=args.judge, duplicates=args.duplicates, state_path=state_path,
            )
            print(f"Unmatched record ids: {json.dumps(records_only, ensure_ascii=False)}", file=sys.stderr)
            print(f"Unmatched judgment ids: {json.dumps(judgments_only, ensure_ascii=False)}", file=sys.stderr)
            return
        if args.command == "run":
            out_ris = _resolve_output(args.out_ris, "--out-ris", args.force, is_file=True)
        taxonomy = load_taxonomy(args.config / "taxonomy.yaml")
        records = load_judgments(args.judgments, taxonomy)
        if args.command == "run":
            rules = load_rules(args.config / "rules.yaml", taxonomy)
            corrected = (correct(record, rules) for record in records)
            out_ris.write_text(render_ris(corrected, taxonomy), encoding="utf-8")
        else:
            old_rules = load_rules(args.rules_old, taxonomy)
            new_rules = load_rules(args.rules_new, taxonomy)
            print(json.dumps(rule_diff(records, old_rules, new_rules), ensure_ascii=False, indent=2))
    except MissingQueryError as exc:
        command = fetch if args.command == "fetch" else query_check
        command.error(str(exc))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"error: {exc}\n")


if __name__ == "__main__":
    main()
