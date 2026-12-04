"""Fetch PubMed XML and write local records and a public projection."""

import errno
import json
import os
import re
import socket
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, quote_plus, urlencode
from urllib.request import HTTPRedirectHandler, build_opener

from . import __version__
from .config import load_pubmed_config, resolve_query
from .incremental import STATE_NAME, load_fetch_state, write_state
from .judgments import read_jsonl
from .querycheck import check_query, format_finding


FETCH_BATCH_SIZE = 100
REQUESTS_PER_SECOND = 3
MAX_RETRIES = 3
MAX_RETRY_WAIT = 30
# PubMed ESearch can return only the first 10,000 IDs for a query.
MAX_SEARCH_RESULTS = 10_000
RESERVED_EMAIL_SUFFIXES = (
    ".example.com", ".example.org", ".example.net", ".example", ".invalid", ".test", ".localhost",
)
CONTACT_EMAIL_ERROR = "Set NCBI_EMAIL to a real email address you own."
MANIFEST_NAME = "manifest.json"
CUMULATIVE_NAME = "records-all.jsonl"


def build_url(config, endpoint, email, key=None, **params):
    query = dict(db=config["database"], tool=config["tool"], email=email, **params)
    if key:
        query["api_key"] = key
    return f"{config['base_url'].rstrip('/')}/{endpoint}.fcgi?{urlencode(query)}"


def warn_large_job(request_count):
    if request_count > 100:
        print(f"Warning: this PubMed fetch plans {request_count} HTTP requests. "
              "Run large jobs on weekends or between 9 pm and 5 am Eastern Time on weekdays.",
              file=sys.stderr)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Each call makes one request, and credentials stay at the configured endpoint.
        return None


def _retry_after_seconds(value):
    if value is None:
        return 0
    value = value.strip()
    if re.fullmatch(r"[0-9]+", value):
        seconds = float(value)
    else:
        try:
            deadline = parsedate_to_datetime(value)
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            seconds = deadline.timestamp() - time.time()
        except (TypeError, ValueError, OverflowError, OSError):
            return 0
    return max(0, min(seconds, MAX_RETRY_WAIT))


def _is_transient_network_error(exc):
    reason = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(reason, socket.gaierror):
        return reason.errno == socket.EAI_AGAIN
    if isinstance(reason, (ConnectionError, TimeoutError, socket.timeout)):
        return True
    return isinstance(reason, OSError) and reason.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH)


def _request_xml(opener, url, endpoint, *, delay=0):
    for attempt in range(MAX_RETRIES + 1):
        if delay:
            time.sleep(delay)
        retry_after = None
        try:
            with opener.open(url, timeout=30) as response:
                return response.read()
        except HTTPError as exc:
            exc.close()
            message = f"PubMed {endpoint} failed (HTTP {exc.code})"
            if exc.code != 429 and not 500 <= exc.code < 600:
                break
            if exc.headers is not None:
                retry_after = exc.headers.get("Retry-After")
        except (OSError, HTTPException, ValueError) as exc:
            message = f"PubMed {endpoint} request failed"
            if not _is_transient_network_error(exc):
                break
        if attempt == MAX_RETRIES:
            break
        delay = max(1 / REQUESTS_PER_SECOND, 2 ** attempt, _retry_after_seconds(retry_after))

    # Request errors and response bodies may contain the credential-bearing URL.
    raise ValueError(message) from None


def _parse_response(xml, endpoint, root_tag):
    try:
        root = ET.fromstring(xml)
    except (ET.ParseError, LookupError, ValueError):
        raise ValueError(f"PubMed {endpoint} returned invalid XML") from None
    if root.tag != root_tag or root.find("ERROR") is not None:
        raise ValueError(f"PubMed {endpoint} returned an unexpected XML response")
    return root


def _text(element):
    if element is None:
        return ""
    return " ".join("".join(element.itertext()).split())


def _esearch_count(root):
    count = _text(root.find("Count"))
    if not re.fullmatch(r"[0-9]+", count):
        raise ValueError("PubMed esearch returned a missing or invalid Count")
    return int(count)


def parse_esearch(xml):
    root = _parse_response(xml, "esearch", "eSearchResult")
    ids = [pmid for pmid in map(_text, root.findall("IdList/Id")) if pmid]
    return _esearch_count(root), ids


def parse_esearch_query(xml):
    root = _parse_response(xml, "esearch", "eSearchResult")
    messages = [(group, item.tag, _text(item)) for group in ("ErrorList", "WarningList")
                for item in root.findall(f"{group}/*")]
    return _esearch_count(root), _text(root.find("QueryTranslation")), messages


def _author_name(author):
    collective = _text(author.find("CollectiveName"))
    if collective:
        return collective
    last = _text(author.find("LastName"))
    first = _text(author.find("ForeName")) or _text(author.find("Initials"))
    return ", ".join(filter(None, (last, first)))


def _abstract_section(element):
    content = _text(element)
    label = " ".join(element.get("Label", "").split()).rstrip(":")
    return f"{label}: {content}" if label and content else content


def _record(entry):
    if entry.tag == "PubmedArticle":
        citation = entry.find("MedlineCitation")
        article = entry.find("MedlineCitation/Article")
        title = _text(entry.find("MedlineCitation/Article/ArticleTitle"))
        journal = _text(entry.find("MedlineCitation/Article/Journal/Title"))
        pub_date = entry.find("MedlineCitation/Article/Journal/JournalIssue/PubDate")
        doi = _text(entry.find("PubmedData/ArticleIdList/ArticleId[@IdType='doi']"))
        if not doi and article is not None:
            doi = next((_text(item) for item in article.findall("ELocationID[@EIdType='doi']")
                        if item.get("ValidYN") != "N" and _text(item)), "")
    else:
        citation = article = entry.find("BookDocument")
        title = (_text(entry.find("BookDocument/ArticleTitle"))
                 or _text(entry.find("BookDocument/Book/BookTitle")))
        journal = ""
        pub_date = entry.find("BookDocument/Book/PubDate")
        doi = (_text(entry.find("PubmedBookData/ArticleIdList/ArticleId[@IdType='doi']"))
               or _text(entry.find("BookDocument/ArticleIdList/ArticleId[@IdType='doi']")))

    pmid = _text(citation.find("PMID")) if citation is not None else ""
    if not pmid:
        raise ValueError("PubMed efetch returned a record without a PMID")
    year = None
    if pub_date is not None:
        match = re.search(r"\b[0-9]{4}\b", _text(pub_date.find("Year"))
                          or _text(pub_date.find("MedlineDate")))
        if match:
            year = int(match.group())
    abstracts = article.findall("Abstract/AbstractText") if article is not None else []
    author_lists = article.findall("AuthorList") if article is not None else []
    authors = (author for group in author_lists if group.get("Type") != "editors"
               for author in group.findall("Author"))
    descriptors = citation.findall("MeshHeadingList/MeshHeading/DescriptorName")
    return {
        "id": pmid,
        "title": title,
        "abstract": "\n".join(filter(None, map(_abstract_section, abstracts))),
        "authors": list(filter(None, map(_author_name, authors))),
        "journal": journal,
        "year": year,
        "keywords": list(filter(None, map(_text, descriptors))),
        "pmid": pmid,
        "doi": doi or None,
        "source_db": "pubmed",
    }


def parse_efetch(xml):
    root = _parse_response(xml, "efetch", "PubmedArticleSet")
    return [_record(entry) for entry in root if entry.tag in ("PubmedArticle", "PubmedBookArticle")]


def public_record(record):
    return {"pmid": record["pmid"], "doi": record["doi"], "labels": {}}


def _write_jsonl(output, record):
    output.write(json.dumps(record, ensure_ascii=False) + "\n")


def _search_settings(config_dir, query, retmax):
    config = load_pubmed_config(config_dir / "fetch.yaml")
    query = resolve_query(config, query)
    findings = check_query(query)
    for finding in findings:
        print(format_finding(finding), file=sys.stderr)
    if any(finding[0] == "error" for finding in findings):
        raise ValueError("Query check failed. Fix the query errors before fetching.")
    if retmax is None:
        retmax = config["retmax"]
    if type(retmax) is not int or not 1 <= retmax <= MAX_SEARCH_RESULTS:
        raise ValueError(f"retmax must be an integer between 1 and {MAX_SEARCH_RESULTS}")
    return config, query, retmax


def _usable_contact_email(email):
    if not isinstance(email, str) or any(char.isspace() for char in email):
        return False
    local, _, domain = email.partition("@")
    domain = domain.lower().rstrip(".")
    return bool(local and domain and "@" not in domain
                and not f".{domain}".endswith(RESERVED_EMAIL_SUFFIXES))


def _pubmed_client(config):
    email = os.environ.get("NCBI_EMAIL", config.get("email"))
    if not _usable_contact_email(email):
        raise ValueError(f"Online fetch requires a usable contact email. {CONTACT_EMAIL_ERROR}")
    return build_opener(_NoRedirect()), email, os.environ.get("NCBI_API_KEY")


def _request_search(opener, config, email, key, query, retmax):
    url = build_url(config, "esearch", email, key, term=query, retmax=retmax, retmode="xml")
    return _request_xml(opener, url, "esearch")


def check_pubmed_query_online(config, query):
    opener, email, key = _pubmed_client(config)
    return parse_esearch_query(_request_search(opener, config, email, key, query, 0))


def plan_pubmed_fetch(config_dir, query, retmax):
    config, query, retmax = _search_settings(config_dir, query, retmax)
    configured_email = config.get("email")
    email = os.environ.get("NCBI_EMAIL", configured_email)
    if not _usable_contact_email(email):
        print(f"Warning: online fetch would refuse the current contact email. {CONTACT_EMAIL_ERROR}",
              file=sys.stderr)
    credentials = (configured_email, email, os.environ.get("NCBI_API_KEY"))
    variants = {variant for value in credentials if isinstance(value, str) and value
                for variant in (value, quote(value, safe=""), quote_plus(value))}
    pattern = "|".join(map(re.escape, sorted(variants, key=len, reverse=True)))
    safe_query = re.sub(pattern, "[redacted]", query) if pattern else query
    request_count = 1 + len(range(0, retmax, FETCH_BATCH_SIZE))
    print(f"Query: {safe_query}")
    print(f"retmax: {retmax}")
    print("Hit count: only available online")
    print(f"Estimated requests: at most {request_count} before retries (assuming retmax matches)")
    print(f"Throttle: at least 1/{REQUESTS_PER_SECOND} second between requests "
          f"(at most {REQUESTS_PER_SECOND} requests per second)")
    warn_large_job(request_count)


def _check_fetch_manifest(out_dir, provenance, force, *, allow_new_xml=False):
    if force:
        return
    path = out_dir / MANIFEST_NAME
    symlink = path.is_symlink()
    if not symlink and not path.exists():
        return
    try:
        previous = json.loads(path.read_text(encoding="utf-8")) if not symlink and path.is_file() else None
    except (OSError, ValueError, RecursionError):
        previous = None
    if isinstance(previous, dict) and previous.get("mode") == provenance["mode"]:
        source = previous.get("source")
        if source == provenance["source"]:
            return
        if allow_new_xml and isinstance(source, dict) and isinstance(source.get("xml_name"), str) \
                and isinstance(source.get("xml_sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", source["xml_sha256"]):
            return
    raise ValueError("Output directory contains a manifest with an unreadable or different mode or source. "
                     "Choose another --out-dir or use --force.")


@contextmanager
def _fetch_output_lock(out_dir):
    out_dir.mkdir(parents=True, exist_ok=True)
    lock = out_dir / ".fetch-in-progress"
    try:
        lock.mkdir()
    except FileExistsError:
        raise ValueError("Output directory is locked by a fetch. Choose another --out-dir or wait.") from None
    try:
        yield
    finally:
        lock.rmdir()


def _stage_cumulative(out_dir, staging, retrieved):
    path = out_dir / CUMULATIVE_NAME
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Fetch output must be a regular file: {path.name}")
    if not retrieved and path.is_file():
        return
    archived = set()
    last_line = ""
    with (staging / CUMULATIVE_NAME).open("w", encoding="utf-8", newline="") as output:
        if path.is_file():
            with path.open(encoding="utf-8", newline="") as previous:
                for last_line in previous:
                    if last_line.strip():
                        record = json.loads(last_line)
                        pmid = record.get("pmid") if isinstance(record, dict) else None
                        if not isinstance(pmid, str) or not pmid.strip():
                            raise ValueError(f"Cumulative records contain an invalid PMID: {path.name}")
                        archived.add(pmid)
                    output.write(last_line)
        needs_newline = bool(last_line) and not last_line.endswith(("\n", "\r"))
        # A retry after a partially published run must not duplicate archive entries.
        for _, record in read_jsonl(staging / "records.jsonl"):
            if record["pmid"] not in archived:
                if needs_newline:
                    output.write("\n")
                    needs_newline = False
                _write_jsonl(output, record)


def _write_fetch_outputs(out_dir, xml_batches, provenance, *, force, search_xml=None, matched=None,
                         state=None, listed_pmids=()):
    incremental = state is not None
    state_path = out_dir / STATE_NAME
    has_state = state_path.is_symlink() or state_path.exists()
    if not incremental and has_state:
        print("Note: state.json is not updated without --incremental.", file=sys.stderr)
    _check_fetch_manifest(out_dir, provenance, force, allow_new_xml=incremental and search_xml is None)
    if search_xml is None:
        _check_offline_xml(out_dir, force)

    seen = set(state["seen_pmids"]) if incremental else set()
    new_pmids = set()
    allowed = set(listed_pmids)
    listed = len(listed_pmids)
    already_seen = sum(pmid in seen for pmid in listed_pmids)
    retrieved = 0
    with tempfile.TemporaryDirectory(dir=out_dir) as temporary:
        staging = Path(temporary)
        if search_xml is not None:
            (staging / "esearch.xml").write_bytes(search_xml)
        batch_count = 0
        with (staging / "records.jsonl").open("w", encoding="utf-8") as records, \
             (staging / "public.jsonl").open("w", encoding="utf-8") as public:
            for batch_count, fetch_xml in enumerate(xml_batches, 1):
                for record in parse_efetch(fetch_xml):
                    if incremental:
                        pmid = record["pmid"]
                        if search_xml is None:
                            listed += 1
                            already_seen += pmid in seen
                        if pmid in seen or pmid in new_pmids or (search_xml is not None and pmid not in allowed):
                            continue
                        new_pmids.add(pmid)
                    _write_jsonl(records, record)
                    _write_jsonl(public, public_record(record))
                    retrieved += 1
                (staging / f"efetch-{batch_count:03}.xml").write_bytes(fetch_xml)

        manifest = dict(provenance, timestamp=datetime.now(timezone.utc).isoformat(),
                        tool_version=__version__, matched=matched, retrieved=retrieved)
        if incremental:
            manifest.update(incremental=True, new=retrieved, already_seen=already_seen)
            _stage_cumulative(out_dir, staging, retrieved)
        (staging / MANIFEST_NAME).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
        stale_batches = []
        if search_xml is not None and not (incremental or has_state):
            stale_batches = [path for path in out_dir.glob("efetch-[0-9][0-9][0-9].xml")
                             if int(path.stem[-3:]) > batch_count]

        # Check the targets before publishing and replace the manifest last.
        outputs = [out_dir / path.name for path in staging.iterdir() if path.name != MANIFEST_NAME]
        for path in [*outputs, *stale_batches, out_dir / MANIFEST_NAME]:
            if not path.is_symlink() and path.is_dir():
                raise ValueError(f"Fetch output path is a directory: {path.name}")
        for path in outputs:
            (staging / path.name).replace(path)
        for path in stale_batches:
            path.unlink()
        (staging / MANIFEST_NAME).replace(out_dir / MANIFEST_NAME)
    if incremental:
        state["last_run"] = dict(timestamp=manifest["timestamp"], matched=matched, listed=listed,
                                 new=retrieved, already_seen=already_seen)
        state["seen_pmids"] = sorted(seen | new_pmids)
        write_state(state_path, state)
    return retrieved, already_seen


def _check_offline_xml(out_dir, force):
    stale = sorted(path.name for path in out_dir.iterdir()
                   if path.name == "esearch.xml"
                   or (path.match("efetch-*.xml") and path.name != "efetch-001.xml"))
    if stale:
        names = ", ".join(stale)
        if not force:
            raise ValueError(f"Offline output directory contains stale XML: {names}. "
                             "Choose another --out-dir or use --force to keep those files.")
        print(f"Warning: offline fetch is keeping stale XML: {names}", file=sys.stderr)


def fetch_pubmed_offline(from_xml, out_dir, *, force=False, incremental=False):
    xml = from_xml.read_bytes()
    provenance = {"mode": "offline", "source": {"xml_name": from_xml.name, "xml_sha256": sha256(xml).hexdigest()}}
    with _fetch_output_lock(out_dir):
        state = load_fetch_state(out_dir / STATE_NAME, provenance, force) if incremental else None
        retrieved, already_seen = _write_fetch_outputs(out_dir, (xml,), provenance, force=force, state=state)
    if incremental:
        print(f"Listed {state['last_run']['listed']} records, {already_seen} already seen, fetched {retrieved} new.")


def fetch_pubmed(config_dir, query, retmax, out_dir, *, force=False, incremental=False):
    config, query, retmax = _search_settings(config_dir, query, retmax)
    endpoint = config["base_url"].rstrip("/")
    provenance = {"mode": "online", "source": {
        "query": query, "endpoint_sha256": sha256(endpoint.encode("utf-8")).hexdigest(),
    }}
    with (_fetch_output_lock(out_dir) if incremental else nullcontext()):
        state = load_fetch_state(out_dir / STATE_NAME, provenance, force) if incremental else None
        _check_fetch_manifest(out_dir, provenance, force)
        opener, email, key = _pubmed_client(config)
        search_xml = _request_search(opener, config, email, key, query, retmax)
        count, ids = parse_esearch(search_xml)
        listed_pmids = ids[:retmax]
        ids = listed_pmids
        if incremental:
            seen = set(state["seen_pmids"])
            ids = [pmid for pmid in dict.fromkeys(listed_pmids) if pmid not in seen]
        offsets = range(0, len(ids), FETCH_BATCH_SIZE)
        warn_large_job(1 + len(offsets))

        def fetch_batches():
            for offset in offsets:
                batch_ids = ids[offset:offset + FETCH_BATCH_SIZE]
                url = build_url(config, "efetch", email, key, id=",".join(batch_ids),
                                rettype="xml", retmode="xml")
                yield _request_xml(opener, url, "efetch", delay=1 / REQUESTS_PER_SECOND)

        with (nullcontext() if incremental else _fetch_output_lock(out_dir)):
            retrieved, already_seen = _write_fetch_outputs(
                out_dir, fetch_batches(), provenance, force=force, search_xml=search_xml, matched=count,
                state=state, listed_pmids=listed_pmids if incremental else (),
            )

    if incremental:
        print(f"Matched {count} records, {already_seen} already seen, fetched {retrieved} new.")
        if count > len(listed_pmids):
            _warn_truncation(retmax)
            print("Warning: incremental fetch cannot see new PMIDs beyond the current --retmax window. "
                  "Raise --retmax to check more results.", file=sys.stderr)
        if retrieved < len(ids):
            print("Warning: fewer new records were retrieved than requested. "
                  "Missing PMIDs will be eligible for a later run.", file=sys.stderr)
        return
    print(f"Matched {count} records, retrieved {retrieved}.")
    if retrieved < count:
        if len(ids) == retmax < count:
            _warn_truncation(retmax)
        else:
            print("Warning: fewer records were retrieved than matched. Try a narrower query.",
                  file=sys.stderr)


def _warn_truncation(retmax):
    print(f"Warning: results truncated by --retmax ({retmax}). "
          "Increase --retmax or narrow the query.", file=sys.stderr)
