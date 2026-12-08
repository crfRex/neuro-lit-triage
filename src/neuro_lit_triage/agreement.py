"""Compare judgments from two or more sources on shared records."""

import argparse
import csv
import json
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path

from . import engine
from .config import load_rules, load_taxonomy
from .evaluation import (
    DISPLAY_FIELDS, LABEL_FIELDS, MODEL_FIELDS, UNSURE_VALUES, _badges, _code, _csv_rows,
    _display_metric, _json_bytes, _kappa, _label_codes, _level, _md_cell, _proportion,
    _table, load_exclusions, parse_label_fields, resolve_output_directory, stratified_bootstrap,
    write_outputs,
)


NOTICE = (
    "私有报告。数值仅描述所列来源在本样本上的一致性。各来源地位相同，均作为比较对象。"
    "经所有者审阅后方可将结果写入 README 或简历。"
)


@dataclass(frozen=True)
class Judgment:
    level: int
    topic: str
    alt: str
    badges: frozenset


@dataclass
class Source:
    rows: dict
    ids: set
    counts: dict


def _identity(value):
    if type(value) not in (str, int) or not str(value).strip():
        raise ValueError("id must be a nonempty string or integer")
    return str(value)


def _source_type(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        first = next((line for line in source if line.strip()), "")
        if not first or first.lstrip().startswith(("{", "[")):
            return "jsonl"
        header = next(csv.reader([first], strict=True))
    if "R_true" in header:
        return "labels"
    if "model_R" in header:
        return "key"
    raise ValueError(f"{path.name}: expected JSONL, model_R CSV or R_true CSV")


def _jsonl_rows(path):
    with path.open(encoding="utf-8-sig") as source:
        for line_no, line in enumerate(source, 1):
            if line.strip():
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    raise ValueError(f"{path.name}:{line_no}: invalid JSON") from None
                if not isinstance(row, dict):
                    raise ValueError(f"{path.name}:{line_no}: expected a JSON object")
                yield line_no, row


def _json_judgment(row, taxonomy, rules):
    level, topic, alt, use = (row.get(key) for key in ("R", "topic", "alt", "use"))
    if type(level) is not int or level not in taxonomy["scale"]:
        raise ValueError("R must be an integer in the taxonomy scale")
    if not isinstance(topic, str) or topic not in taxonomy["topics"]:
        raise ValueError("topic must be a known code")
    if alt not in (None, "") and (not isinstance(alt, str) or alt not in taxonomy["topics"]):
        raise ValueError("alt must be a known code, null or empty")
    if not isinstance(use, list) or not all(isinstance(code, str) and code in taxonomy["badges"] for code in use):
        raise ValueError("use must be a list of known badge codes")
    if rules is not None:
        raw = dict(row)
        for optional, kind in (("facts", dict), ("badge_primary_results", list)):
            if raw.get(optional) is None:
                raw[optional] = kind()
            if not isinstance(raw[optional], kind):
                raise ValueError(f"{optional} has an invalid type")
        final = engine.correct(raw, rules)
        level, topic, alt, use = (final.get(key) for key in ("R", "topic", "alt", "use"))
    return Judgment(level, topic, alt or None, frozenset(use))


def load_source(path, taxonomy, rules, *, exclude_unsure=False):
    kind = _source_type(path)
    counts = Counter(skipped_status=0, unannotated=0, unsure=0, excluded_unsure=0)
    rows, ids = {}, set()
    if kind == "jsonl":
        entries = _jsonl_rows(path)
    else:
        topics, badges = _label_codes(taxonomy)
        entries = _csv_rows(path, ("id", *(LABEL_FIELDS if kind == "labels" else MODEL_FIELDS)))
    for line, row in entries:
        try:
            identifier = _identity(row.get("id"))
            if kind != "jsonl" and identifier in ids:
                raise ValueError("duplicate id")
            ids.add(identifier)
            if kind == "jsonl":
                if "status" in row and row["status"] != "ok":
                    counts["skipped_status"] += 1
                    continue
                if identifier in rows:
                    raise ValueError("duplicate id with a judgment")
                judgment = _json_judgment(row, taxonomy, rules)
            elif kind == "labels":
                labels = parse_label_fields(row, taxonomy["scale"], topics, badges)
                if labels is None:
                    counts["unannotated"] += 1
                    continue
                level, topic, use = labels
                unsure = row.get("unsure", "").strip().casefold() in UNSURE_VALUES
                counts["unsure"] += unsure
                if unsure and exclude_unsure:
                    counts["excluded_unsure"] += 1
                    continue
                judgment = Judgment(level, topic, None, use)
            else:
                alt = row["model_alt"].strip()
                judgment = Judgment(
                    _level(row["model_R"], taxonomy["scale"], "model_R"),
                    _code(row["model_topic"].strip(), topics, "model_topic"),
                    _code(alt, topics, "model_alt") if alt else None,
                    _badges(row["model_badges"], badges, human=False),
                )
            rows[identifier] = judgment
        except ValueError as exc:
            raise ValueError(f"{path.name}:{line}: {exc}") from exc
    return Source(rows, ids, dict(counts))


def _different(first, second):
    return first != second


def _quadratic(first, second):
    return (first - second) ** 2


def _badge_matrix(rows, code):
    return Counter((code in first.badges, code in second.badges) for first, second in rows)


def _jaccard(first, second):
    union = first | second
    return len(first & second) / len(union) if union else 1.0


def _estimates(rows, codes, *, detailed):
    levels = Counter((first.level, second.level) for first, second in rows)
    estimates = {"quadratic_kappa": _kappa(levels, _quadratic)}
    if not detailed:
        return estimates
    topics = Counter((first.topic, second.topic) for first, second in rows)
    n = len(rows)
    estimates.update(
        unweighted_kappa=_kappa(levels, _different),
        mean_signed_difference=sum((right - left) * count for (left, right), count in levels.items()) / n if n else None,
        topic_kappa=_kappa(topics, _different),
        mean_jaccard=sum(_jaccard(first.badges, second.badges) for first, second in rows) / n if n else None,
    )
    for code in codes:
        matrix = _badge_matrix(rows, code)
        shared = 2 * matrix[True, True]
        support = shared + matrix[True, False] + matrix[False, True]
        estimates[code, "positive_agreement"] = shared / support if support else None
        estimates[code, "kappa"] = _kappa(matrix, _different)
    return estimates


def calculate_agreement(rows, levels, badges, *, bootstrap=2000, seed=1, detailed=True):
    n = len(rows)

    def estimate(sample):
        return _estimates(sample, badges, detailed=detailed)

    points = estimate(rows)
    intervals = stratified_bootstrap({0: rows}, estimate, bootstrap, seed)

    def measure(key):
        return {"value": points[key], "ci": intervals.get(key)}

    r = {"exact": _proportion(sum(first.level == second.level for first, second in rows), n),
         "quadratic_kappa": measure("quadratic_kappa")}
    topic = {"exact": _proportion(sum(first.topic == second.topic for first, second in rows), n)}
    badge = {"exact_set": _proportion(sum(first.badges == second.badges for first, second in rows), n)}
    if detailed:
        differences = Counter((first.level, second.level) for first, second in rows)
        disagreements = [(first, second) for first, second in rows if first.topic != second.topic]
        confusion = Counter((first.topic, second.topic) for first, second in disagreements)
        r.update(
            levels=list(levels),
            confusion=[[differences[first, second] for second in levels] for first in levels],
            within_one=_proportion(sum(count for (first, second), count in differences.items()
                                       if abs(first - second) <= 1), n),
            unweighted_kappa=measure("unweighted_kappa"),
            mean_signed_difference=measure("mean_signed_difference"),
        )
        topic.update(
            kappa=measure("topic_kappa"),
            alternate_overlap=_proportion(sum(first.topic == second.alt or second.topic == first.alt
                                              for first, second in disagreements), len(disagreements)),
            top_confusions=[{"first": first, "second": second, "count": count}
                            for (first, second), count in sorted(confusion.items(),
                                                                key=lambda item: (-item[1], item[0]))[:10]],
        )
        badge.update(mean_jaccard=measure("mean_jaccard"), per_badge={})
        for code in badges:
            matrix = _badge_matrix(rows, code)
            badge["per_badge"][code] = {
                "both": matrix[True, True], "only_first": matrix[True, False],
                "only_second": matrix[False, True], "neither": matrix[False, False],
                "positive_agreement": measure((code, "positive_agreement")),
                "kappa": measure((code, "kappa")),
            }
    return {"n": n, "R": r, "topic": topic, "badges": badge}


def _read_groups(path, column, key_column):
    groups, keys = {}, {}
    for line, row in _csv_rows(path, ("id", column, key_column)):
        identifier = _identity(row["id"])
        if identifier in groups:
            raise ValueError(f"{path.name}:{line}: duplicate group id")
        groups[identifier] = row[column].strip() or None
        if row[key_column].strip():
            keys[identifier] = row[key_column]
    return groups, keys


def _compare(first, second, taxonomy, *, ids, groups, keys, bootstrap, seed):
    universe = first.ids | second.ids if ids is None else ids
    common = sorted(universe & first.rows.keys() & second.rows.keys())

    def key(identifier):
        if keys is None:
            return identifier
        if identifier not in keys:
            raise ValueError("--show-key-column needs a value for every reported record")
        return keys[identifier]

    def metrics(identifiers, detailed):
        rows = [(first.rows[identifier], second.rows[identifier]) for identifier in identifiers]
        return calculate_agreement(rows, sorted(taxonomy["scale"]), sorted(taxonomy["badges"]),
                                   bootstrap=bootstrap, seed=seed, detailed=detailed)

    result = metrics(common, detailed=True)
    result["missing_first"] = [key(identifier) for identifier in sorted(universe - first.rows.keys())]
    result["missing_second"] = [key(identifier) for identifier in sorted(universe - second.rows.keys())]
    result["large_disagreements"] = [
        {"key": key(identifier), "first_R": first.rows[identifier].level, "second_R": second.rows[identifier].level}
        for identifier in common if abs(first.rows[identifier].level - second.rows[identifier].level) >= 2
    ]
    if groups is not None:
        members = defaultdict(list, {groups.get(identifier): [] for identifier in universe})
        for identifier in common:
            members[groups.get(identifier)].append(identifier)
        result["groups"] = [
            dict(metrics(group_ids, detailed=False), group=group, small_sample=len(group_ids) < 10)
            for group, group_ids in sorted(members.items(), key=lambda item: (item[0] is None, item[0] or ""))
        ]
    return result


def _metric_table(rows):
    return _table(("一致性指标", "估计值与区间（置信水平 0.95）"),
                  ((name, _display_metric(metric)) for name, metric in rows))


def render_report(report):
    parts = [NOTICE, "# 交叉一致性",
             _table(("来源", "跳过的状态行", "未标注", "存疑", "已排除存疑"),
                    ((name, counts["skipped_status"], counts["unannotated"],
                      counts["unsure"], counts["excluded_unsure"]) for name, counts in report["sources"].items()))]
    key_column = report["key_column"]
    for pair in report["pairs"]:
        first, second = pair["first"], pair["second"]
        r, topic, badge = pair["R"], pair["topic"], pair["badges"]
        parts.extend((
            f"## {_md_cell(first)} / {_md_cell(second)}",
            f"共同纳入条数 {pair['n']}",
            _table(("来源", f"缺失记录（{key_column}）"), (
                (first, "、".join(pair["missing_first"]) or "无"),
                (second, "、".join(pair["missing_second"]) or "无"),
            )),
            "### 阅读优先级一致性",
            "混淆矩阵。行对应第一来源，列对应第二来源。",
            _table(("R", *r["levels"]), ((level, *row) for level, row in zip(r["levels"], r["confusion"]))),
            _metric_table((("精确一致", r["exact"]), ("相差不超过一级", r["within_one"]),
                           ("二次加权 Cohen’s κ", r["quadratic_kappa"]),
                           ("未加权 Cohen’s κ", r["unweighted_kappa"]),
                           ("平均有向差（第二来源减第一来源）", r["mean_signed_difference"]))),
            "大分歧记录（级别差至少两级）。",
            _table((key_column, "第一来源 R", "第二来源 R"),
                   ((row["key"], row["first_R"], row["second_R"]) for row in pair["large_disagreements"]))
            if pair["large_disagreements"] else "无。",
            "### 主主题一致性",
            _metric_table((("精确一致", topic["exact"]), ("Cohen’s κ", topic["kappa"]),
                           ("主主题分歧中与对方备选主题重合", topic["alternate_overlap"]))),
            "最常见的主主题分歧。",
            _table(("第一来源主题", "第二来源主题", "条数"),
                   ((row["first"], row["second"], row["count"]) for row in topic["top_confusions"]))
            if topic["top_confusions"] else "无。",
            "### 徽章一致性",
            _metric_table((("集合精确一致", badge["exact_set"]), ("平均 Jaccard", badge["mean_jaccard"]))),
            _table(("徽章", "均有", "仅第一来源有", "仅第二来源有", "均无", "阳性一致性与区间", "Cohen’s κ 与区间"),
                   ((code, row["both"], row["only_first"], row["only_second"], row["neither"],
                     _display_metric(row["positive_agreement"]), _display_metric(row["kappa"]))
                    for code, row in badge["per_badge"].items())),
        ))
        if "groups" in pair:
            parts.extend(("### 分组一致性", _table(
                ("组", "条数", "样本提示", "R 精确一致", "R 二次加权 κ", "主主题一致", "徽章集合一致"),
                ((row["group"] if row["group"] is not None else "未分组", row["n"],
                  "样本较少" if row["small_sample"] else "",
                  _display_metric(row["R"]["exact"]), _display_metric(row["R"]["quadratic_kappa"]),
                  _display_metric(row["topic"]["exact"]), _display_metric(row["badges"]["exact_set"]))
                 for row in pair["groups"]),
            )))
    return "\n\n".join(parts) + "\n"


def _source_paths(specs):
    sources = {}
    for spec in specs:
        name, equals, path = spec.partition("=")
        if not equals or not name.strip() or any(char in name for char in ":,/\\\r\n") or not path:
            raise ValueError("--source must look like NAME=PATH")
        if name in sources:
            raise ValueError("source names must be unique")
        sources[name] = Path(path)
    if len(sources) < 2:
        raise ValueError("at least two --source arguments are required")
    return sources


def _pairs(value, names):
    if value is None:
        return list(combinations(names, 2))
    pairs, seen = [], set()
    for item in value.split(","):
        first, _, second = item.partition(":")
        if first not in names or second not in names or first == second:
            raise ValueError("--pairs must contain two distinct named sources per pair")
        key = frozenset((first, second))
        if key in seen:
            raise ValueError("--pairs cannot repeat a comparison")
        seen.add(key)
        pairs.append((first, second))
    return pairs


def create_report(args):
    paths = _source_paths(args.source)
    pairs = _pairs(args.pairs, paths)
    if set(args.no_correct) - paths.keys():
        raise ValueError("--no-correct must name a source")
    if (args.group_file is None) != (args.group_column is None):
        raise ValueError("--group-file and --group-column must be provided together")
    if args.show_key_column != "id" and args.group_file is None:
        raise ValueError("--show-key-column requires --group-file")
    if args.show_key_column in (*DISPLAY_FIELDS, "why", "why_use", "note"):
        raise ValueError("--show-key-column must name a record key")
    if args.bootstrap < 1:
        raise ValueError("--bootstrap must be positive")

    for flag, path in (("--out", args.out), ("--json", args.json)):
        if path is not None:
            resolve_output_directory(path.parent, args.force, option=flag)
    if args.out == args.json:
        raise ValueError("output files must be distinct")
    taxonomy_path, rules_path = (args.config / name for name in ("taxonomy.yaml", "rules.yaml"))
    taxonomy = load_taxonomy(taxonomy_path)
    rules = load_rules(rules_path, taxonomy)
    sources = {name: load_source(path, taxonomy, None if name in args.no_correct else rules,
                                 exclude_unsure=args.exclude_unsure) for name, path in paths.items()}
    ids = load_exclusions((args.ids,)) if args.ids is not None else None
    groups = keys = None
    if args.group_file is not None:
        groups, group_keys = _read_groups(args.group_file, args.group_column, args.show_key_column)
        if args.show_key_column != "id":
            keys = group_keys
    report = {"notice": NOTICE, "key_column": args.show_key_column, "group_column": args.group_column,
              "sources": {name: source.counts for name, source in sources.items()},
              "bootstrap": args.bootstrap, "seed": args.seed, "pairs": [
                  dict(_compare(sources[first], sources[second], taxonomy, ids=ids, groups=groups,
                                keys=keys, bootstrap=args.bootstrap, seed=args.seed),
                       first=first, second=second)
                  for first, second in pairs
              ]}
    outputs = {args.out: render_report(report).encode("utf-8")}
    if args.json is not None:
        outputs[args.json] = _json_bytes(report)
    inputs = (taxonomy_path, rules_path, *paths.values(), args.group_file, args.ids)
    write_outputs(outputs, force=args.force, inputs=(path for path in inputs if path is not None))
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--source", action="append", default=[])
    parser.add_argument("--pairs")
    parser.add_argument("--no-correct", action="append", default=[])
    parser.add_argument("--exclude-unsure", action="store_true")
    parser.add_argument("--group-file", type=Path)
    parser.add_argument("--group-column")
    parser.add_argument("--show-key-column", default="id")
    parser.add_argument("--ids", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--json", type=Path)
    parser.add_argument("--bootstrap", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--force", action="store_true")
    try:
        create_report(parser.parse_args(argv))
    except (OSError, ValueError, csv.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
