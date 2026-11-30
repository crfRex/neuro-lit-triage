"""Export corrected judgments and bibliographic metadata to RIS.

Author names are written as given after folding line breaks and trimming
surrounding whitespace. EndNote 2025's RIS import splits a multi-word name
without a comma (such as a collective author) at the last space, so the name
must be corrected by hand in EndNote. Zotero 10.0.9 keeps it as a single-field
name.
"""

from urllib.parse import quote


def _fold(value):
    # Fold embedded newlines so input text cannot create extra RIS tags.
    return " ".join(str(value).splitlines()).strip() if value is not None else ""


def _line(tag, value):
    return f"{tag}  - {_fold(value)}"


def render_ris(records, taxonomy):
    prefixes = taxonomy["tags"]
    lines = []
    for record in records:
        lines.extend(("TY  - JOUR", _line("ID", record["id"]), _line("TI", record["title"])))
        for author in record.get("authors") or ():
            name = _fold(author)
            if name:
                lines.append(f"AU  - {name}")
        for tag, field in (("PY", "year"), ("JF", "journal"), ("AB", "abstract")):
            value = record.get(field)
            if value is not None and value != "":
                lines.append(_line(tag, value))
        doi = _fold(record.get("doi"))
        if doi:
            lines.append(f"DO  - {doi}")
        pmid = _fold(record.get("pmid"))
        if pmid:
            url = f"https://pubmed.ncbi.nlm.nih.gov/{quote(pmid, safe='')}/"
            lines.extend((f"AN  - {pmid}", f"UR  - {url}"))

        labels = [
            f"{prefixes['R']}{record['R']}",
            *(prefixes["use"] + code for code in record["use"]),
            prefixes["group"] + record["topic"],
            prefixes["topic"] + record["topic"],
            prefixes["src"] + (record.get("src") or "fixed"),
        ]
        if record.get("conf"):
            labels.append(prefixes["conf"] + record["conf"])
        original = record.get("keywords", [])
        lines.extend(_line("KW", word) for word in original)
        lines.extend(_line("KW", label) for label in labels if label not in original)
        lines.extend(("ER  -", ""))
    return "\n".join(lines) + "\n" if lines else ""
