"""Sample fixed judgments and evaluate them against independent blind labels."""

import csv
import hashlib
import io
import json
import math
import random
import re
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from pathlib import Path
from statistics import NormalDist

from .config import load_rules, load_taxonomy
from .engine import correct
from .judgments import load_judgments, read_jsonl


DATA_DIR = Path(__file__).resolve().parents[2] / "data"
DISPLAY_FIELDS = ("title", "year", "journal", "keywords", "abstract")
MODEL_FIELDS = ("model_R", "model_topic", "model_alt", "model_badges")
LABEL_FIELDS = ("R_true", "topic_true", "badges_true")
SHEET_FIELDS = ("sample_no", "id", *DISPLAY_FIELDS, *LABEL_FIELDS, "unsure", "note")
KEY_FIELDS = ("sample_no", "id", "stratum", *MODEL_FIELDS, "model_conf",
              "stratum_population", "stratum_sampled")
SAMPLE_FILES = ("annotation_sheet.csv", "annotation_key.csv", "codebook.md", "sample_meta.json")
CONFIDENCE = ("high", "mid", "low", "unknown")
UNSURE_VALUES = {"y", "yes", "1", "true"}
Z_95 = NormalDist().inv_cdf(0.975)


def resolve_output_directory(path, force, *, option="--out-dir", override="--force"):
    try:
        directory = path.resolve()
    except RuntimeError as exc:
        raise ValueError(f"{option} could not be resolved: {exc}") from None
    if not force and not directory.is_relative_to(DATA_DIR):
        raise ValueError(f"{option} must resolve inside the repository's data/ directory. "
                         f"Use {override} to override.")
    return directory


def check_output_files(outputs, *, force=False, inputs=()):
    """Resolve and check all destinations before creating any output."""
    try:
        paths = [path.resolve() for path in outputs]
        sources = {path.resolve() for path in inputs}
    except RuntimeError as exc:
        raise ValueError(f"could not resolve a file path: {exc}") from None
    if len(set(paths)) != len(paths):
        raise ValueError("output files must be distinct")
    for original, path in zip(outputs, paths):
        if path in sources or (path.exists() and any(path.samefile(source) for source in sources
                                                     if source.exists())):
            raise ValueError(f"output file would overwrite an input: {original.name}")
        if original.is_symlink():
            raise ValueError(f"output file must not be a symbolic link: {original.name}")
        if path.exists() and (not force or not path.is_file()):
            raise ValueError(f"output already exists: {original.name}. Use --force to overwrite files.")
        parent = next((parent for parent in path.parents if parent.exists()), None)
        if parent is not None and not parent.is_dir():
            raise ValueError(f"output parent is not a directory: {parent.name}")
    if force:
        existing = [path for path in paths if path.exists()]
        for index, path in enumerate(existing):
            if any(path.samefile(other) for other in existing[:index]):
                raise ValueError("output files must be distinct")
    return paths


def write_outputs(outputs, *, force=False, inputs=()):
    paths = check_output_files(outputs, force=force, inputs=inputs)
    for path, content in zip(paths, outputs.values()):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb" if force else "xb") as destination:
            destination.write(content)


def _sha256(content):
    return hashlib.sha256(content).hexdigest()


def _file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def _json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _csv_bytes(fields, rows):
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=fields)
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8-sig")


def load_display_records(path, identifiers):
    """Read display records for the requested IDs only."""
    records = {}
    for number, record in read_jsonl(path):
        if not isinstance(record, dict):
            raise ValueError(f"{path.name}:{number}: expected a JSON object")
        identifier = record.get("id")
        if type(identifier) not in (str, int) or not str(identifier).strip():
            raise ValueError(f"{path.name}:{number}: id must be a nonempty string or integer")
        identifier = str(identifier)
        if identifier not in identifiers:
            continue
        if identifier in records:
            raise ValueError(f"{path.name}:{number}: duplicate id: {identifier}")
        for field in DISPLAY_FIELDS:
            value = record.get(field)
            if value is None or isinstance(value, str):
                continue
            if field == "year" and type(value) is int:
                continue
            if field == "keywords" and isinstance(value, list) and all(
                isinstance(word, str) for word in value
            ):
                continue
            raise ValueError(f"{path.name}:{number}: invalid display field: {field}")
        records[identifier] = record
    return records


def load_exclusions(paths):
    ids = set()
    for path in paths:
        with path.open(encoding="utf-8-sig") as source:
            ids.update(line for line in (line.strip() for line in source)
                       if line and not line.startswith("#"))
    return ids


def allocate_sample(populations, n, explicit=None):
    """Allocate an even sample, redistributing quotas that cannot be filled."""
    quotas = dict.fromkeys(sorted(populations), 0)
    if explicit is not None:
        used = set()
        for entry in explicit.split(","):
            match = re.fullmatch(r"\s*([+-]?\d+)\s*=\s*(\d+)\s*", entry)
            if match is None:
                raise ValueError("allocation must be a comma-separated list of level=count entries")
            level, count = map(int, match.groups())
            if level not in populations:
                raise ValueError(f"unknown allocation level: {level}")
            if level in used:
                raise ValueError(f"duplicate allocation level: {level}")
            if count > populations[level]:
                raise ValueError(f"allocation for level {level} exceeds its population")
            quotas[level] = count
            used.add(level)
        return quotas

    if n < 0:
        raise ValueError("--n must be nonnegative")
    remaining = min(n, sum(populations.values()))
    ordered = sorted(populations, key=lambda level: (-populations[level], level))
    while remaining:
        open_levels = [level for level in ordered if quotas[level] < populations[level]]
        share, extra = divmod(remaining, len(open_levels))
        for index, level in enumerate(open_levels):
            count = min(share + (index < extra), populations[level] - quotas[level])
            quotas[level] += count
            remaining -= count
    return quotas


def _rng(seed, purpose, level=None):
    return random.Random(f"{purpose}:{seed}:{level}")


def _select(strata, quotas, seed):
    selected = []
    for level, quota in quotas.items():
        if not quota:
            continue
        groups = defaultdict(list)
        for record in strata[level]:
            groups[record["topic"]].append(record)
        rng = _rng(seed, "selection", level)
        topics = sorted(groups, key=lambda topic: (-len(groups[topic]), topic))
        for topic in topics:
            rng.shuffle(groups[topic])
        active_topics = deque(deque(groups[topic]) for topic in topics)
        for _ in range(quota):
            candidates = active_topics.popleft()
            selected.append(candidates.popleft())
            if candidates:
                active_topics.append(candidates)
    _rng(seed, "presentation").shuffle(selected)
    return selected


def _md_cell(value):
    return str(value).replace("\\", "\\\\").replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _table(headers, rows):
    def line(cells):
        return "| " + " | ".join(map(_md_cell, cells)) + " |"

    return "\n".join((line(headers), line(["---"] * len(headers)), *(line(row) for row in rows)))


def render_codebook(taxonomy):
    sections = [
        "# 独立盲标代码表",
        "由使用者独立盲标。标注必须在未查看任何模型输出的情况下进行，"
        "标注者不得打开 `annotation_key.csv`。",
        "## 填写方式",
        "- `sample_no` 和 `id` 用于对应记录，保留原值。\n"
        "- `title`、`year`、`journal`、`keywords` 和 `abstract` 是阅读材料，保留原值。\n"
        "- `R_true` 填写下表中的一个整数级别。\n"
        "- `topic_true` 填写最合适的一个主主题代码。\n"
        "- `badges_true` 用分号分隔徽章代码。无徽章填写 `NONE`。空白表示尚未标注。\n"
        "- `unsure` 在拿不准时填 `Y`。仍需填写完整标签，可在 `note` 写下疑问。\n"
        "- `note` 可填写自由文本。尚未标注时，将三个标签字段全部留空，该行会被跳过。",
        "## 阅读优先级",
        _table(("级别", "说明"), sorted(taxonomy["scale"].items())),
        "## 主题",
        _table(("代码", "名称", "定义"),
               ((code, topic["name"], topic["definition"])
                for code, topic in sorted(taxonomy["topics"].items()))),
        "## 徽章",
        _table(("代码", "说明"), sorted(taxonomy["badges"].items())),
    ]
    return "\n\n".join(sections) + "\n"


def create_sample(config, judgments, out_dir, *, records=None, n=80, seed=1,
                  exclude_ids=(), allocation=None, no_correct=False, show_model=False, force=False):
    directory = resolve_output_directory(out_dir, force)
    taxonomy_path = config / "taxonomy.yaml"
    taxonomy_bytes = taxonomy_path.read_bytes()
    taxonomy = load_taxonomy(taxonomy_path, content=taxonomy_bytes)
    _label_codes(taxonomy)
    input_paths = [taxonomy_path, judgments, *exclude_ids]
    file_meta = {"taxonomy": {"name": taxonomy_path.name, "sha256": _sha256(taxonomy_bytes)},
                 "judgments": {"name": judgments.name, "sha256": _file_hash(judgments)}}
    fixed = sorted(load_judgments(judgments, taxonomy), key=lambda row: str(row["id"]))
    rules = None
    if not no_correct:
        rules_path = config / "rules.yaml"
        rules_bytes = rules_path.read_bytes()
        rules = load_rules(rules_path, taxonomy, content=rules_bytes)
        input_paths.append(rules_path)
        file_meta["rules"] = {"name": rules_path.name, "sha256": _sha256(rules_bytes)}
    if records is not None:
        input_paths.append(records)
        file_meta["records"] = {"name": records.name}
    if exclude_ids:
        file_meta["exclude_ids"] = [path.name for path in exclude_ids]

    exclusions = load_exclusions(exclude_ids)
    strata = {level: [] for level in sorted(taxonomy["scale"])}
    changed = excluded = 0
    changes_by_field = dict.fromkeys(("R", "topic", "use"), 0)
    for row in fixed:
        final = correct(row, rules) if rules is not None else row
        differences = [field for field in changes_by_field if row[field] != final[field]]
        changed += bool(differences)
        for field in differences:
            changes_by_field[field] += 1
        if row["id"] in exclusions:
            excluded += 1
        else:
            strata[final["R"]].append(final)
    populations = {level: len(rows) for level, rows in strata.items()}
    quotas = allocate_sample(populations, n, allocation)
    selected = _select(strata, quotas, seed)
    displays = load_display_records(records, {row["id"] for row in selected}) if records else {}

    sheet, key = [], []
    for number, row in enumerate(selected, 1):
        identifier = row["id"]
        display = displays.get(identifier, {})
        fields = {field: display[field] if display.get(field) is not None else row.get(field)
                  for field in DISPLAY_FIELDS}
        if isinstance(fields["keywords"], list):
            fields["keywords"] = "; ".join(fields["keywords"])
        identity = {"sample_no": number, "id": identifier}
        level = row["R"]
        model = dict(zip(MODEL_FIELDS, (level, row["topic"], row.get("alt"), ";".join(row["use"]))))
        key.append({**identity, **model, "stratum": level, "model_conf": row.get("conf"),
                    "stratum_population": populations[level], "stratum_sampled": quotas[level]})
        sheet.append({**identity, **fields, **(model if show_model else {})})

    key_content = _csv_bytes(KEY_FIELDS, key)
    meta = {
        "schema_version": 1,
        "seed": seed,
        "n_requested": n if allocation is None else sum(quotas.values()),
        "allocation": quotas,
        "stratum_populations": populations,
        "counts": {"judgments_read": len(fixed), "excluded": excluded, "correction_changed": changed,
                   "correction_changes_by_field": changes_by_field},
        "files": file_meta,
        "key_sha256": _sha256(key_content),
    }
    contents = (_csv_bytes(SHEET_FIELDS + (MODEL_FIELDS if show_model else ()), sheet),
                key_content, render_codebook(taxonomy).encode("utf-8"), _json_bytes(meta))
    write_outputs(dict(zip((directory / name for name in SAMPLE_FILES), contents)), force=force,
                  inputs=input_paths)
    return meta


@dataclass(frozen=True)
class KeyRow:
    number: int
    identifier: str
    level: int
    topic: str
    alt: str
    badges: frozenset
    confidence: str
    population: int
    sampled: int


@dataclass(frozen=True)
class Annotation:
    model: KeyRow
    level: int
    topic: str
    badges: frozenset


def _label_codes(taxonomy):
    tables = []
    for field in ("topics", "badges"):
        codes = {code.casefold(): code for code in taxonomy[field]}
        if len(codes) != len(taxonomy[field]):
            raise ValueError(f"{field} contain codes that differ only in case")
        tables.append(codes)
    if "none" in tables[1]:
        raise ValueError("the badge code NONE is reserved for an empty annotation")
    return tables


def _csv_rows(path, required):
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.reader(source, strict=True)
        line = 1
        try:
            header = next(reader, [])
            if len(header) != len(set(header)):
                raise ValueError(f"{path.name}:1: duplicate CSV column")
            missing = sorted(set(required) - set(header))
            if missing:
                raise ValueError(f"{path.name}:1: missing columns: {', '.join(missing)}")
            while True:
                line += 1
                cells = next(reader, None)
                if cells is None:
                    break
                if not cells:
                    continue
                if len(cells) != len(header):
                    raise ValueError(f"{path.name}:{line}: expected {len(header)} CSV cells")
                yield line, dict(zip(header, cells))
        except csv.Error as exc:
            raise ValueError(f"{path.name}:{line}: invalid CSV: {exc}") from exc


def _integer(text, field, *, decimal=False):
    pattern = r"[+-]?[0-9]+(?:\.0+)?" if decimal else r"[+-]?[0-9]+"
    if re.fullmatch(pattern, text.strip()) is None:
        raise ValueError(f"{field} must be an integer")
    return int(text.split(".")[0])


def _level(text, scale, field, *, decimal=False):
    value = _integer(text, field, decimal=decimal)
    if value not in scale:
        raise ValueError(f"{field} is outside the taxonomy scale: {value}")
    return value


def _code(text, codes, field):
    code = codes.get(text.casefold())
    if code is None:
        raise ValueError(f"unknown {field} code: {text}")
    return code


def _badges(text, codes, *, human):
    tokens = [token for token in re.split(r"[;,\s]+", text) if token]
    if human:
        folded = [token.casefold() for token in tokens]
        if folded == ["none"]:
            return frozenset()
        if "none" in folded:
            raise ValueError("NONE must be used alone in badges_true")
        if not tokens:
            raise ValueError("badges_true must contain a badge code or NONE")
    field = "badges_true" if human else "model_badges"
    return frozenset(_code(token, codes, field) for token in tokens)


def parse_label_fields(row, scale, topics, badges):
    """Read an annotation's judgment fields independently of any sampling key."""
    level, topic, badge_text = (row[field].strip() for field in LABEL_FIELDS)
    if not any((level, topic, badge_text)):
        return None
    if not all((level, topic, badge_text)):
        raise ValueError("R_true, topic_true, and badges_true must all be filled or all be blank")
    return (_level(level, scale, "R_true", decimal=True), _code(topic, topics, "topic_true"),
            _badges(badge_text, badges, human=True))


def load_key(path, taxonomy):
    topics, badges = _label_codes(taxonomy)
    scale = taxonomy["scale"]
    key, sizes = {}, {}
    identifiers = set()
    for line, row in _csv_rows(path, KEY_FIELDS):
        try:
            number = _integer(row["sample_no"], "sample_no")
            if number <= 0 or number in key:
                raise ValueError(f"invalid or duplicate sample_no: {number}")
            identifier = row["id"]
            if not identifier.strip() or identifier in identifiers:
                raise ValueError(f"empty or duplicate id: {identifier}")
            level = _level(row["model_R"], scale, "model_R")
            if level != _level(row["stratum"], scale, "stratum"):
                raise ValueError("stratum must match model_R")
            population = _integer(row["stratum_population"], "stratum_population")
            sampled = _integer(row["stratum_sampled"], "stratum_sampled")
            if not 0 < sampled <= population or sizes.get(level, (population, sampled)) != (population, sampled):
                raise ValueError(f"inconsistent population or sample size for stratum {level}")
            sizes[level] = (population, sampled)
            topic = _code(row["model_topic"].strip(), topics, "model_topic")
            alt = row["model_alt"].strip()
            if alt:
                alt = _code(alt, topics, "model_alt")
            confidence = row["model_conf"].strip().casefold()
            key[number] = KeyRow(number, identifier, level, topic, alt,
                                 _badges(row["model_badges"].strip(), badges, human=False),
                                 confidence if confidence in CONFIDENCE else "unknown",
                                 population, sampled)
            identifiers.add(identifier)
        except ValueError as exc:
            raise ValueError(f"{path.name}:{line}: {exc}") from exc

    counts = Counter(row.level for row in key.values())
    for level, (_, sampled) in sizes.items():
        if counts[level] != sampled:
            raise ValueError(f"{path.name}: key row count differs from stratum_sampled for level {level}")
    return key, sizes


def _include_unsampled_populations(path, sizes, scale):
    """Recover zero-allocation strata when the original metadata accompanies the key."""
    meta_path = path.with_name("sample_meta.json")
    if not meta_path.is_file():
        return False
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{meta_path.name}: invalid JSON: {exc}") from exc
    if not isinstance(meta, dict) or meta.get("key_sha256") != _file_hash(path):
        return False
    populations = meta.get("stratum_populations")
    allocation = meta.get("allocation")
    levels = {str(level) for level in scale}
    if (meta.get("schema_version") != 1 or not isinstance(populations, dict)
            or not isinstance(allocation, dict) or populations.keys() != levels
            or allocation.keys() != levels):
        raise ValueError(f"{meta_path.name}: invalid schema or strata for this key")
    for level in scale:
        population, sampled = populations[str(level)], allocation[str(level)]
        if (type(population) is not int or type(sampled) is not int
                or not 0 <= sampled <= population
                or sizes.get(level, (population, 0)) != (population, sampled)):
            raise ValueError(f"{meta_path.name}: inconsistent sizes for stratum {level}")
        sizes[level] = (population, sampled)
    return True


def load_labels(path, key, taxonomy, *, exclude_unsure=False):
    topics, badges = _label_codes(taxonomy)
    rows, seen = [], set()
    unsure = unannotated = 0
    for line, row in _csv_rows(path, ("sample_no", "id", *LABEL_FIELDS)):
        try:
            number = _integer(row["sample_no"], "sample_no", decimal=True)
            if number in seen:
                raise ValueError(f"duplicate sample_no: {number}")
            if number not in key:
                raise ValueError(f"unknown sample_no: {number}")
            model = key[number]
            if row["id"] != model.identifier:
                raise ValueError(f"id mismatch for sample_no {number}")
            seen.add(number)
            fields = parse_label_fields(row, taxonomy["scale"], topics, badges)
            if fields is None:
                unannotated += 1
                continue
            annotation = Annotation(model, *fields)
            flagged = row.get("unsure", "").strip().casefold() in UNSURE_VALUES
            unsure += flagged
            if not (flagged and exclude_unsure):
                rows.append(annotation)
        except ValueError as exc:
            raise ValueError(f"{path.name}:{line}: {exc}") from exc
    return sorted(rows, key=lambda row: row.model.number), unannotated + len(key) - len(seen), unsure


def _ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def wilson_interval(hits, n):
    """Return the two-sided Wilson score interval, or None for zero support."""
    if not 0 <= hits <= n:
        raise ValueError("Wilson counts must satisfy 0 <= hits <= n")
    if not n:
        return None
    proportion = hits / n
    z2 = Z_95 ** 2
    center = proportion + z2 / (2 * n)
    radius = Z_95 * math.sqrt((proportion * (1 - proportion) + z2 / (4 * n)) / n)
    return (max(0.0, (center - radius) / (1 + z2 / n)),
            min(1.0, (center + radius) / (1 + z2 / n)))


def _proportion(hits, n):
    return {"value": _ratio(hits, n), "ci": wilson_interval(hits, n), "hits": hits, "n": n}


def _percentile(values, fraction):
    index = (len(values) - 1) * fraction
    lower, upper = math.floor(index), math.ceil(index)
    return values[lower] + (values[upper] - values[lower]) * (index - lower)


def stratified_bootstrap(groups, estimate, repetitions, seed):
    """Resample rows within each nonempty stratum and return percentile intervals."""
    if repetitions < 0:
        raise ValueError("--bootstrap must be nonnegative")
    rng = random.Random(seed)
    strata = [group for _, group in sorted(groups.items()) if group]
    results = defaultdict(list)
    for _ in range(repetitions if strata else 0):
        drawn = [group[rng.randrange(len(group))] for group in strata for _ in group]
        for metric, value in estimate(drawn).items():
            if value is not None:
                results[metric].append(value)
    return {metric: (_percentile(ordered, 0.025), _percentile(ordered, 0.975))
            for metric, values in results.items() for ordered in (sorted(values),)}


def _margins(matrix):
    human, model = Counter(), Counter()
    for (actual, predicted), count in matrix.items():
        human[actual] += count
        model[predicted] += count
    return human, model


def _kappa(matrix, distance):
    human, model = _margins(matrix)
    n = sum(human.values())
    expected = sum(human_count * model_count * distance(actual, predicted)
                   for actual, human_count in human.items()
                   for predicted, model_count in model.items())
    if not expected:
        return None
    observed = sum(count * distance(actual, predicted)
                   for (actual, predicted), count in matrix.items())
    return 1 - n * observed / expected


def _badge_counts(rows, codes):
    return {code: Counter((code in row.badges, code in row.model.badges) for row in rows)
            for code in codes}


def _table_counts(rows, weights):
    raw_r, topics = Counter(), Counter()
    for row in rows:
        raw_r[row.level, row.model.level] += 1
        topics[row.topic, row.model.topic] += 1
    weighted_r = Counter({(actual, predicted): count * weights[predicted]
                          for (actual, predicted), count in raw_r.items()})
    return raw_r, weighted_r, topics


def _bootstrap_values(rows, weights, levels, codes):
    raw_r, weighted_r, topics = _table_counts(rows, weights)
    human, model = _margins(weighted_r)
    n = len(rows)
    support, topic_hits, badge_hits = Counter(), Counter(), Counter()
    jaccard = 0.0
    for row in rows:
        stratum = row.model.level
        support[stratum] += 1
        topic_hits[stratum] += row.topic == row.model.topic
        badge_hits[stratum] += row.badges == row.model.badges
        union = row.badges | row.model.badges
        jaccard += len(row.badges & row.model.badges) / len(union) if union else 1

    def weighted_total(counts):
        return math.fsum(count * weights[level] for level, count in counts.items())

    exact_r = Counter({level: raw_r[level, level] for level in support})
    near_r = Counter()
    for (actual, predicted), count in raw_r.items():
        if abs(predicted - actual) <= 1:
            near_r[predicted] += count
    weighted_n = weighted_total(support)
    values = {
        "r_exact": _ratio(weighted_total(exact_r), weighted_n),
        "r_near": _ratio(weighted_total(near_r), weighted_n),
        "r_kappa": _kappa(raw_r, lambda actual, predicted: (predicted - actual) ** 2),
        "r_difference": _ratio(sum((predicted - actual) * value
                                   for (actual, predicted), value in raw_r.items()), n),
        "topic_exact": _ratio(weighted_total(topic_hits), weighted_n),
        "topic_kappa": _kappa(topics, lambda actual, predicted: actual != predicted),
        "badge_exact": _ratio(weighted_total(badge_hits), weighted_n),
        "jaccard": _ratio(jaccard, n),
    }
    for level in levels:
        hits = weighted_r[level, level]
        values["r_recall", level] = _ratio(hits, human[level])
        values["r_f1", level] = _ratio(2 * hits, human[level] + model[level])
    for code, counts in _badge_counts(rows, codes).items():
        tp = counts[True, True]
        values["badge_f1", code] = _ratio(2 * tp, 2 * tp + counts[False, True] + counts[True, False])
    return values


def calculate_metrics(rows, sizes, taxonomy, *, bootstrap=2000, seed=1, titles=None):
    """Summarize labeled rows. Sizes map each known stratum to (population, sampled)."""
    levels = sorted(taxonomy["scale"])
    topic_codes = sorted(taxonomy["topics"])
    badge_codes = sorted(taxonomy["badges"])
    groups = defaultdict(list)
    for row in sorted(rows, key=lambda row: row.model.number):
        groups[row.model.level].append(row)
    weights = {level: sizes[level][0] / len(group) for level, group in groups.items()}
    rows = [row for level in sorted(groups) for row in groups[level]]
    n = len(rows)

    def estimate(drawn):
        return _bootstrap_values(drawn, weights, levels, badge_codes)

    values = estimate(rows)
    intervals = stratified_bootstrap(groups, estimate, bootstrap, seed)

    def metric(key):
        return {"value": values[key], "ci": intervals.get(key)}

    raw_r, weighted_r, topic_matrix = _table_counts(rows, weights)
    r_human, r_model = _margins(raw_r)
    topic_human, topic_model = _margins(topic_matrix)
    levels_report = {}
    for level in levels:
        hits = raw_r[level, level]
        levels_report[str(level)] = {
            "precision": _proportion(hits, r_model[level]),
            "recall_weighted": metric(("r_recall", level)),
            "recall_raw": _proportion(hits, r_human[level]),
            "f1_weighted": metric(("r_f1", level)),
        }

    disagreements = {"model_too_low": [], "model_too_high": []}
    for row in sorted(rows, key=lambda row: row.model.number):
        difference = row.model.level - row.level
        if abs(difference) >= 2:
            item = {"sample_no": row.model.number, "id": row.model.identifier,
                    "R_true": row.level, "model_R": row.model.level}
            if titles is not None:
                item["title"] = titles.get(row.model.identifier, "")
            direction = "model_too_low" if difference < 0 else "model_too_high"
            disagreements[direction].append(item)

    topic_matches = sum(topic_matrix[code, code] for code in topic_codes)
    topic_mismatches = [(actual, predicted, count) for (actual, predicted), count in topic_matrix.items()
                        if actual != predicted]
    topic_mismatches.sort(key=lambda pair: (-pair[2], pair[0], pair[1]))
    by_badge = {}
    for code, counts in _badge_counts(rows, badge_codes).items():
        tp, fp, fn, tn = (counts[True, True], counts[False, True], counts[True, False],
                          counts[False, False])
        by_badge[code] = {"tp": tp, "fp": fp, "fn": fn, "tn": tn,
                          "precision": _proportion(tp, tp + fp),
                          "recall": _proportion(tp, tp + fn), "f1": metric(("badge_f1", code))}

    stratum_report = []
    for level in levels:
        population, sampled = sizes.get(level, (None, 0))
        annotated = len(groups.get(level, ()))
        stratum_report.append({"level": level, "population": population, "sampled": sampled,
                               "annotated": annotated, "weight": weights.get(level)})

    small_classes = []
    class_counts = [
        ("R", levels, r_human, r_model),
        ("topic", topic_codes, topic_human, topic_model),
        ("badge", badge_codes,
         {code: values["recall"]["n"] for code, values in by_badge.items()},
         {code: values["precision"]["n"] for code, values in by_badge.items()}),
    ]
    for kind, codes, human_counts, model_counts in class_counts:
        for code in codes:
            for side, counts in (("human", human_counts), ("model", model_counts)):
                if counts[code] < 5:
                    small_classes.append({"kind": kind, "code": code, "side": side, "support": counts[code]})

    by_confidence = {}
    for confidence in CONFIDENCE:
        bucket = [row for row in rows if row.model.confidence == confidence]
        by_confidence[confidence] = {
            "n": len(bucket),
            "r_exact": _proportion(sum(row.level == row.model.level for row in bucket), len(bucket)),
            "topic_exact": _proportion(sum(row.topic == row.model.topic for row in bucket), len(bucket)),
        }

    return {
        "scope": {
            "annotated": n,
            "strata": stratum_report,
            "covered_population": sum(sizes[level][0] for level in weights),
            "zero_annotated_strata": [row["level"] for row in stratum_report
                                      if row["population"] and not row["annotated"]],
            "unknown_population_strata": [row["level"] for row in stratum_report
                                          if row["population"] is None],
            "small_strata": [row["level"] for row in stratum_report if row["annotated"] < 10],
            "small_classes": small_classes,
            "bootstrap_repetitions": bootstrap,
            "bootstrap_seed": seed,
        },
        "relevance": {
            "levels": levels,
            "confusion_raw": [[raw_r[actual, predicted] for predicted in levels] for actual in levels],
            "confusion_weighted_estimate": [[round(weighted_r[actual, predicted], 3)
                                             for predicted in levels] for actual in levels],
            "per_level": levels_report,
            "exact_raw": _proportion(sum(raw_r[level, level] for level in levels), n),
            "exact_weighted": metric("r_exact"),
            "within_one_weighted": metric("r_near"),
            "quadratic_kappa_raw": metric("r_kappa"),
            "mean_signed_difference_raw": metric("r_difference"),
            "large_disagreements": disagreements,
        },
        "topic": {
            "exact_raw": _proportion(topic_matches, n),
            "exact_weighted": metric("topic_exact"),
            "kappa_raw": metric("topic_kappa"),
            "alt_among_mismatches": _proportion(
                sum(row.topic == row.model.alt for row in rows if row.topic != row.model.topic),
                n - topic_matches),
            "per_model_topic_precision": {code: _proportion(topic_matrix[code, code], topic_model[code])
                                          for code in topic_codes},
            "top_confusions": [{"human": actual, "model": predicted, "count": count}
                               for actual, predicted, count in topic_mismatches[:10]],
        },
        "badges": {
            "per_badge": by_badge,
            "exact_raw": _proportion(sum(row.badges == row.model.badges for row in rows), n),
            "exact_weighted": metric("badge_exact"),
            "mean_jaccard_raw": metric("jaccard"),
            "model_more": _proportion(sum(len(row.model.badges) > len(row.badges) for row in rows), n),
            "model_fewer": _proportion(sum(len(row.model.badges) < len(row.badges) for row in rows), n),
        },
        "by_model_confidence": by_confidence,
    }


def _display_metric(metric):
    value = metric["value"]
    result = "n/a" if value is None else f"{value:.3f}"
    if metric["ci"] is not None:
        low, high = metric["ci"]
        result += f" [{low:.3f}, {high:.3f}]"
    if "n" in metric:
        result += f" ({metric['hits']}/{metric['n']})"
    return result


def _metric_table(rows):
    return _table(("指标", "估计值与区间"), ((name, _display_metric(value)) for name, value in rows))


def _list_levels(levels):
    return "、".join(map(str, levels)) or "无"


def render_report(metrics, *, show_titles=False):
    scope, relevance, topic, badges = (metrics[key] for key in ("scope", "relevance", "topic", "badges"))
    levels = relevance["levels"]
    sections = [
        "> 私有报告。数字仅描述本次样本及据此估计的覆盖范围。所有者审阅前，请勿将数字粘贴到 README 或简历。",
        "# 独立盲标评测报告",
        "## 评测范围",
        f"抽中 {scope['sampled']} 条，未标注 {scope['unannotated']} 条；完整标注中有 "
        f"{scope['unsure']} 条标为存疑，本次排除其中 {scope['excluded_unsure']} 条。"
        f"纳入计算 {scope['annotated']} 条。",
        _table(("模型 R 分层", "纳入标注", "抽中", "层总体", "每条权重"),
               ((row["level"], row["annotated"], row["sampled"],
                 row["population"] if row["population"] is not None else "未知",
                 f"{row['weight']:.3f}" if row["weight"] is not None else "n/a")
                for row in scope["strata"])),
        f"有总体且无纳入标注的层为 {_list_levels(scope['zero_annotated_strata'])}。"
        f"加权估计仅覆盖有纳入标注的层，这些层的总体合计 {scope['covered_population']} 条。",
        f"总体未知的层为 {_list_levels(scope['unknown_population_strata'])}。"
        "无对应抽样元数据时，抽样键只能提供有抽中记录的层总体。",
        "### 小样本提示",
        f"纳入标注少于 10 条的层为 {_list_levels(scope['small_strata'])}。"
        "小样本的区间可能很宽，仅纳入一条标注的层在重采样时不会变化。",
    ]
    small_classes = scope["small_classes"]
    if small_classes:
        kinds = {"R": "R", "topic": "主题", "badge": "徽章"}
        sides = {"human": "人工标签", "model": "模型标签"}
        sections.extend(("以下类别在所列标签来源中的支持数少于 5。",
                         _table(("类别", "代码", "标签来源", "支持数"),
                                ((kinds[item["kind"]], item["code"], sides[item["side"]], item["support"])
                                 for item in small_classes))))
    else:
        sections.append("各类别在人工和模型标签中的支持数均达到提示阈值。")

    sections.extend((
        "## 阅读优先级 R",
        "### 原始混淆矩阵（条数）",
        _table(("人工 R ↓ / 模型 R →", *levels),
               ((level, *values) for level, values in zip(levels, relevance["confusion_raw"]))),
        "### 加权混淆矩阵（总体估计，已四舍五入）",
        _table(("人工 R ↓ / 模型 R →", *levels),
               ((level, *(f"{value:.3f}" for value in values))
                for level, values in zip(levels, relevance["confusion_weighted_estimate"]))),
        _table(("R", "Precision", "加权 Recall", "原始 Recall", "加权 F1"),
               ((level, *(_display_metric(metrics)
                          for metrics in (row["precision"], row["recall_weighted"],
                                          row["recall_raw"], row["f1_weighted"])))
                for level in levels for row in (relevance["per_level"][str(level)],))),
        _metric_table((
            ("精确一致（加权）", relevance["exact_weighted"]),
            ("精确一致（原始）", relevance["exact_raw"]),
            ("相差不超过 1 级（加权）", relevance["within_one_weighted"]),
            ("二次加权 Cohen’s κ（原始）", relevance["quadratic_kappa_raw"]),
            ("平均有符号差，模型 − 人工（原始）", relevance["mean_signed_difference_raw"]),
        )),
        "### 大偏差（相差至少 2 级）",
    ))
    columns = ("sample_no", "id", "R_true", "model_R", *(("title",) if show_titles else ()))
    for direction, title in (("model_too_low", "模型偏低"), ("model_too_high", "模型偏高")):
        examples = relevance["large_disagreements"][direction]
        sections.extend((f"#### {title}", _table(columns, (
            (row[column] for column in columns) for row in examples
        )) if examples else "无。"))

    sections.extend((
        "## 主题",
        _metric_table((
            ("主主题一致（原始）", topic["exact_raw"]),
            ("主主题一致（加权）", topic["exact_weighted"]),
            ("Cohen’s κ（原始）", topic["kappa_raw"]),
            ("主主题不一致时模型备选主题命中（参考）", topic["alt_among_mismatches"]),
        )),
        _table(("模型主题", "Precision"),
               ((code, _display_metric(value)) for code, value in topic["per_model_topic_precision"].items())),
        "### 最常见的主题混淆（最多 10 对）",
        _table(("人工主题", "模型主题", "条数"),
               ((row["human"], row["model"], row["count"]) for row in topic["top_confusions"]))
        if topic["top_confusions"] else "无。",
        "## 徽章",
        _table(("代码", "TP", "FP", "FN", "TN", "Precision", "Recall", "F1"),
               ((code, row["tp"], row["fp"], row["fn"], row["tn"],
                 *(_display_metric(row[key]) for key in ("precision", "recall", "f1")))
                for code, row in badges["per_badge"].items())),
        _metric_table((
            ("集合精确一致（原始）", badges["exact_raw"]),
            ("集合精确一致（加权）", badges["exact_weighted"]),
            ("平均 Jaccard（原始）", badges["mean_jaccard_raw"]),
            ("模型徽章更多（原始）", badges["model_more"]),
            ("模型徽章更少（原始）", badges["model_fewer"]),
        )),
        "## 按模型置信度",
        _table(("model_conf", "纳入标注", "R 精确一致", "主主题一致"),
               ((key, row["n"], _display_metric(row["r_exact"]), _display_metric(row["topic_exact"]))
                for key, row in metrics["by_model_confidence"].items())),
        "## 如何解读",
        "- 分层权重 = 层总体条数 ÷ 本次纳入的层内标注条数。\n"
        "- 加权一致比例 = 一致记录的权重和 ÷ 纳入记录的权重和。\n"
        "- Precision = 同类命中数 ÷ 模型预测为该类的条数。\n"
        "- Recall = 同类命中数 ÷ 人工标为该类的条数。加权 Recall 使用加权矩阵。\n"
        "- F1 = 两倍命中数 ÷（人工支持数 + 模型支持数）。R 的 F1 使用加权矩阵。\n"
        "- Cohen’s κ = 1 − 观察分歧 ÷ 随机期望分歧。R 的二次加权使用等级差的平方。\n"
        "- Jaccard = 交集大小 ÷ 并集大小，两个空集记为完全一致。",
        f"方括号内为 95% 置信区间。原始比例使用 Wilson 区间；加权估计及其他统计量使用"
        f"分层 bootstrap 百分位区间（重采样 {scope['bootstrap_repetitions']} 次，"
        f"种子 {scope['bootstrap_seed']}）。区间仅使用统计量有定义的重采样结果。"
        "n/a 表示统计量无定义。未显示区间表示没有可用的区间。",
        "Precision 和 Recall 随样本而变。标签来自使用者的一位独立盲标者，"
        "本次结果只反映这次评测。可先为区间较宽或未覆盖的层补充盲标样本。",
    ))
    return "\n\n".join(sections) + "\n"


def create_report(config, key_path, labels, out, *, json_path=None, bootstrap=2000,
                  seed=1, exclude_unsure=False, show_titles=False, records=None, force=False):
    if show_titles and records is None:
        raise ValueError("--show-titles requires --records")
    taxonomy_path = config / "taxonomy.yaml"
    taxonomy = load_taxonomy(taxonomy_path)
    key, sizes = load_key(key_path, taxonomy)
    inputs = [taxonomy_path, key_path, labels]
    if _include_unsampled_populations(key_path, sizes, taxonomy["scale"]):
        inputs.append(key_path.with_name("sample_meta.json"))
    annotated, unannotated, unsure = load_labels(labels, key, taxonomy, exclude_unsure=exclude_unsure)
    titles = None
    if show_titles:
        inputs.append(records)
        displays = load_display_records(records, {row.model.identifier for row in annotated})
        titles = {identifier: display.get("title") or "" for identifier, display in displays.items()}
    metrics = calculate_metrics(annotated, sizes, taxonomy, bootstrap=bootstrap, seed=seed, titles=titles)
    metrics["scope"].update(sampled=len(key), unannotated=unannotated, unsure=unsure,
                            excluded_unsure=unsure if exclude_unsure else 0)
    outputs = {out: render_report(metrics, show_titles=show_titles).encode("utf-8")}
    if json_path is not None:
        if json_path == out:
            raise ValueError("output files must be distinct")
        outputs[json_path] = _json_bytes(metrics)
    write_outputs(outputs, force=force, inputs=inputs)
    return metrics
