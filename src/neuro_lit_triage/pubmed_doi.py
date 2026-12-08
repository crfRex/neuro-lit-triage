"""Look up DOI rows in PubMed and stage the results before publishing them."""

import csv
import re
import sys
import tempfile
from collections import Counter
from pathlib import Path

from . import pubmed
from .config import load_pubmed_config
from .eval_sample import EvaluationParser
from .evaluation import _csv_rows, _json_bytes, check_output_files, resolve_output_directory


STATUSES = ("no_doi", "not_found", "ambiguous", "doi_mismatch", "no_abstract", "fetch_missing", "matched")
RECORDS, MATCHES, SUMMARY = "pubmed_records.jsonl", "pubmed_matches.csv", "pubmed_summary.json"


# Resolver prefixes (https or http, optional "dx." host) and the "doi:" scheme.
DOI_PREFIX = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:)")


def normalize_doi(value):
    doi = value.strip().lower()
    return DOI_PREFIX.sub("", doi, count=1).strip()


def _lookup(config, dois, batch_size, raw):
    outcomes, candidates, records = {}, {}, {}
    if not dois:
        return outcomes, records
    opener, email, key = pubmed._pubmed_client(config)
    delay = 1 / pubmed.REQUESTS_PER_SECOND
    pubmed.warn_large_job(len(dois) + len(range(0, len(dois), batch_size)))

    def request(endpoint, name, **params):
        url = pubmed.build_url(config, endpoint, email, key, retmode="xml", **params)
        response = pubmed._request_xml(opener, url, endpoint, delay=delay)
        (raw / name).write_bytes(response)
        return response

    for number, doi in enumerate(dois, 1):
        xml = request("esearch", f"esearch-{number:03}.xml", term=f'"{doi}"[doi]', retmax=5)
        count, pmids = pubmed.parse_esearch(xml)
        if count == 0:
            outcomes[doi] = ("not_found", "", "")
        elif count > 1:
            outcomes[doi] = ("ambiguous", "", "Candidate PMIDs: " + ";".join(pmids) if pmids else "")
        elif len(pmids) == 1:
            candidates[doi] = pmids[0]
        else:
            raise ValueError("PubMed esearch returned one hit without a single PMID")

    pmids = list(dict.fromkeys(candidates.values()))
    fetched = {}
    for number, offset in enumerate(range(0, len(pmids), batch_size), 1):
        batch = pmids[offset:offset + batch_size]
        xml = request("efetch", f"efetch-{number:03}.xml", id=",".join(batch), rettype="xml")
        fetched.update((record["pmid"], record) for record in pubmed.parse_efetch(xml))

    for doi, pmid in candidates.items():
        record = fetched.get(pmid)
        note = ""
        if record is None:
            status = "fetch_missing"
        elif (record["doi"] or "").casefold() != doi.casefold():
            status = "doi_mismatch"
            note = "Fetched DOI: " + (record["doi"] or "(missing)")
        elif not record["abstract"].strip():
            status = "no_abstract"
        else:
            status = "matched"
            records[doi] = record
        outcomes[doi] = (status, pmid, note)
    return outcomes, records


def lookup_dois(config_dir, input_path, out_dir, *, batch_size=pubmed.FETCH_BATCH_SIZE, force=False):
    if batch_size < 1:
        raise ValueError("--batch-size must be positive")
    out_dir = resolve_output_directory(out_dir, force)
    config_path = config_dir / "fetch.yaml"
    config = load_pubmed_config(config_path)
    inputs = (input_path, config_path)
    rows = []
    for line, row in _csv_rows(input_path, ("id", "doi")):
        if not row["id"].strip():
            raise ValueError(f"{input_path.name}:{line}: id must be nonempty")
        rows.append((row["id"], normalize_doi(row["doi"])))
    dois = dict.fromkeys(doi for _, doi in rows if doi)

    targets = [out_dir / name for name in (RECORDS, MATCHES, SUMMARY)]
    raw_dir = out_dir / "raw"
    with pubmed._fetch_output_lock(out_dir):
        if raw_dir.is_symlink() or (raw_dir.exists() and not raw_dir.is_dir()):
            raise ValueError("raw output must be a regular directory")
        check_output_files(targets, force=force, inputs=inputs)
        if not force and any(raw_dir.glob("*.xml")):
            raise ValueError("raw output already contains XML files. Use --force to overwrite files.")

        with tempfile.TemporaryDirectory(dir=out_dir) as temporary:
            staging = Path(temporary)
            raw = staging / "raw"
            raw.mkdir()
            outcomes, records = _lookup(config, dois, batch_size, raw)
            counts = Counter(dict.fromkeys(STATUSES, 0))
            with (staging / RECORDS).open("w", encoding="utf-8") as output, \
                 (staging / MATCHES).open("w", encoding="utf-8", newline="") as matches:
                writer = csv.writer(matches)
                writer.writerow(("id", "doi", "status", "pmid", "note"))
                for identifier, doi in rows:
                    status, pmid, note = outcomes[doi] if doi else ("no_doi", "", "")
                    counts[status] += 1
                    writer.writerow((identifier, doi, status, pmid, note))
                    if status == "matched":
                        record = dict(records[doi], id=identifier, doi=doi)
                        pubmed._write_jsonl(output, record)
            raw_names = sorted(path.name for path in raw.iterdir())
            summary = {"counts": dict(counts), "total": len(rows), "tool": config["tool"],
                       "raw_files": raw_names}
            (staging / SUMMARY).write_bytes(_json_bytes(summary))

            check_output_files([*targets, *(raw_dir / name for name in raw_names)],
                               force=force, inputs=inputs)
            raw_dir.mkdir(exist_ok=True)
            for name in raw_names:
                (raw / name).replace(raw_dir / name)
            for target in targets:
                (staging / target.name).replace(target)
    return summary


def main(argv=None):
    parser = EvaluationParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("configs/pubmed"))
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--batch-size", type=int, default=pubmed.FETCH_BATCH_SIZE)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    try:
        summary = lookup_dois(args.config, args.input, args.out_dir,
                              batch_size=args.batch_size, force=args.force)
    except (OSError, ValueError, csv.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print("Total: " + str(summary["total"]) + ", "
          + ", ".join(f"{status}: {count}" for status, count in summary["counts"].items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
