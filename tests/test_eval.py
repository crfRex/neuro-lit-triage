import codecs
import csv
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from neuro_lit_triage.config import load_taxonomy
from neuro_lit_triage.evaluation import (
    KEY_FIELDS, MODEL_FIELDS, SAMPLE_FILES, SHEET_FIELDS, allocate_sample,
    create_report, create_sample, load_key, load_labels, stratified_bootstrap, wilson_interval,
)


ROOT = Path(__file__).resolve().parents[1]
TOY = ROOT / "configs" / "toy"
DEMO = ROOT / "fixtures" / "demo_neuro"
ANNOTATION_FIELDS = ("sample_no", "id", "R_true", "topic_true", "badges_true", "unsure")


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        return tuple(reader.fieldnames), list(reader)


def write_csv(path, fields, rows):
    with path.open("w", encoding="utf-8", newline="") as destination:
        writer = csv.writer(destination)
        writer.writerow(fields)
        writer.writerows(rows)


def write_jsonl(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def run_cli(module, *args):
    return subprocess.run(
        [sys.executable, "-m", f"neuro_lit_triage.{module}", *map(str, args)],
        cwd=ROOT, env={**os.environ, "PYTHONPATH": "src"}, capture_output=True, text=True,
    )


class IntervalAndAllocationTests(unittest.TestCase):
    def test_wilson_interval(self):
        for hits, n, expected in (
            (5, 10, (0.236593, 0.763407)),
            (0, 5, (0, 0.434482)),
            (5, 5, (0.565518, 1)),
        ):
            with self.subTest(hits=hits):
                for bound, target in zip(wilson_interval(hits, n), expected):
                    self.assertAlmostEqual(bound, target, places=6)
        self.assertIsNone(wilson_interval(0, 0))
        with self.assertRaises(ValueError):
            wilson_interval(6, 5)

    def test_stratified_bootstrap(self):
        groups = {3: [0, 1], 1: [5], 2: []}

        def estimate(rows):
            self.assertEqual(rows[0], 5)
            self.assertEqual(len(rows), 3)
            return {"mean": sum(rows) / len(rows), "undefined": None}

        intervals = stratified_bootstrap(groups, estimate, 200, 1)
        self.assertEqual(intervals, {"mean": (5 / 3, 7 / 3)})
        self.assertEqual(intervals, stratified_bootstrap(dict(reversed(list(groups.items()))), estimate, 200, 1))
        self.assertEqual(stratified_bootstrap(groups, estimate, 0, 1), {})

    def test_allocations(self):
        self.assertEqual(allocate_sample({4: 0, 2: 8, 3: 10, 1: 8}, 8),
                         {1: 3, 2: 2, 3: 3, 4: 0})
        self.assertEqual(allocate_sample({1: 1, 2: 4, 3: 9}, 10), {1: 1, 2: 4, 3: 5})
        self.assertEqual(allocate_sample({1: 1, 2: 4, 3: 9}, 30), {1: 1, 2: 4, 3: 9})
        self.assertEqual(allocate_sample({1: 2, 2: 4, 3: 9}, 80, "3=1,1=2"), {1: 2, 2: 0, 3: 1})
        self.assertEqual(allocate_sample({1: 0, 2: 0}, 10), {1: 0, 2: 0})
        for explicit, message in (("1=3", "exceeds"), ("4=0", "unknown"), ("1=1,1=0", "duplicate"),
                                  ("2=-1", "level=count"), ("1=", "level=count")):
            with self.subTest(explicit=explicit), self.assertRaisesRegex(ValueError, message):
                allocate_sample({1: 2, 2: 4, 3: 9}, 80, explicit)
        with self.assertRaisesRegex(ValueError, "nonnegative"):
            allocate_sample({1: 3}, -1)


class EvaluationFileTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.taxonomy = load_taxonomy(TOY / "taxonomy.yaml")

    def sample(self, judgments, name="sample", **options):
        directory = self.folder / name
        create_sample(TOY, judgments, directory, force=True, **options)
        return directory

    def test_sampling_determinism_topic_rotation_and_presentation(self):
        rows = [
            {"id": f"{level}{index:02d}", "title": "Fictional bread record",
             "R": level, "topic": "BK" if index < 9 else "ST", "use": []}
            for level in (1, 2, 3) for index in range(12)
        ]
        judgments = write_jsonl(self.folder / "judgments.jsonl", rows)
        first = self.sample(judgments, n=12, seed=3, no_correct=True)
        second = self.sample(judgments, "repeat", n=12, seed=3, no_correct=True)
        other = self.sample(judgments, "different", n=12, seed=13, no_correct=True)
        for name in SAMPLE_FILES:
            self.assertEqual((first / name).read_bytes(), (second / name).read_bytes(), name)
        header, key = read_csv(first / "annotation_key.csv")
        _, other_key = read_csv(other / "annotation_key.csv")
        self.assertEqual(header, KEY_FIELDS)
        self.assertNotEqual({row["id"] for row in key}, {row["id"] for row in other_key})
        self.assertEqual([int(row["sample_no"]) for row in key], list(range(1, 13)))
        self.assertEqual(len({row["id"] for row in key}), 12)
        strata = [row["stratum"] for row in key]
        runs = 1 + sum(left != right for left, right in zip(strata, strata[1:]))
        self.assertGreater(runs, len(set(strata)))
        for level in ("1", "2", "3"):
            self.assertCountEqual([row["model_topic"] for row in key if row["stratum"] == level],
                                  ["BK", "BK", "ST", "ST"])
        write_jsonl(judgments, reversed(rows))
        reordered = self.sample(judgments, "reordered", n=12, seed=3, no_correct=True)
        self.assertEqual((reordered / "annotation_key.csv").read_bytes(),
                         (first / "annotation_key.csv").read_bytes())

    def test_blind_sheet_bom_display_exclusions_correction_and_meta(self):
        judgments = write_jsonl(self.folder / "judgments.jsonl", [
            {"id": "001", "title": "Fictional judgment title", "journal": "Bread Journal",
             "R": 3, "topic": "ST", "use": ["CR"], "keywords": ["fallback"]},
            {"id": "002", "title": "Fictional excluded", "R": 3, "topic": "X", "use": []},
            {"id": "003", "title": "Fictional retained", "R": 3, "topic": "BK", "use": []},
        ])
        display = write_jsonl(self.folder / "records.jsonl", [
            {"id": "001", "title": '面包, "样本"', "year": 2025, "keywords": ["a", "b"],
             "abstract": "First line\r\nSecond line"},
            {"id": "003", "keywords": "single text", "title": None},
            {"id": "unmatched", "title": 123},
        ])
        excluded = self.folder / "exclude.txt"
        excluded.write_text("\n# old development set\n002\nmissing\n", encoding="utf-8")
        twice = self.folder / "exclude-again.txt"
        twice.write_text("002\n", encoding="utf-8-sig")
        directory = self.sample(judgments, records=display, exclude_ids=(excluded, twice))
        sheet = directory / "annotation_sheet.csv"
        self.assertTrue(sheet.read_bytes().startswith(codecs.BOM_UTF8))
        self.assertIn(b"\r\n", sheet.read_bytes())
        header, rows = read_csv(sheet)
        self.assertEqual(header, SHEET_FIELDS)
        self.assertTrue(set(MODEL_FIELDS).isdisjoint(header))
        by_id = {row["id"]: row for row in rows}
        self.assertEqual(set(by_id), {"001", "003"})
        self.assertEqual(by_id["001"], {
            "sample_no": by_id["001"]["sample_no"], "id": "001", "title": '面包, "样本"',
            "year": "2025", "journal": "Bread Journal", "keywords": "a; b",
            "abstract": "First line\r\nSecond line", "R_true": "", "topic_true": "",
            "badges_true": "", "unsure": "", "note": "",
        })
        self.assertEqual(by_id["003"]["title"], "Fictional retained")
        self.assertEqual(by_id["003"]["keywords"], "single text")
        _, key = read_csv(directory / "annotation_key.csv")
        self.assertEqual({row["id"]: row["model_R"] for row in key}, {"001": "2", "003": "3"})
        meta_path = directory / "sample_meta.json"
        meta_text = meta_path.read_text(encoding="utf-8")
        meta = json.loads(meta_text)
        self.assertNotIn("timestamp", meta_text.lower())
        self.assertNotIn(str(self.folder), meta_text)
        self.assertEqual(meta["schema_version"], 1)
        self.assertEqual(meta["counts"]["judgments_read"], 3)
        self.assertEqual(meta["counts"]["excluded"], 1)
        self.assertEqual(meta["counts"]["correction_changed"], 2)
        self.assertEqual(meta["files"]["judgments"],
                         {"name": judgments.name, "sha256": hashlib.sha256(judgments.read_bytes()).hexdigest()})
        for name in ("taxonomy", "rules"):
            self.assertEqual(meta["files"][name]["sha256"],
                             hashlib.sha256((TOY / f"{name}.yaml").read_bytes()).hexdigest())
        codebook = (directory / "codebook.md").read_text(encoding="utf-8")
        for fragment in ("使用者独立盲标", "不得打开", "面包储存", "CR", "NONE"):
            self.assertIn(fragment, codebook)

    def test_cli_sample_safety_allocation_and_show_model(self):
        judgments = ROOT / "fixtures" / "toy" / "judgments.jsonl"
        directory = self.folder / "sample"
        args = ("--config", TOY, "--judgments", judgments, "--out-dir", directory, "--no-correct",
                "--n", "99", "--allocation", "2=1", "--show-model")
        result = run_cli("eval_sample", *args)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("error: --out-dir must resolve inside", result.stderr)
        self.assertFalse(directory.exists())
        result = run_cli("eval_sample", *args, "--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--n is ignored", result.stdout)
        self.assertIn("anchors annotators", result.stderr)
        fields, rows = read_csv(directory / "annotation_sheet.csv")
        self.assertEqual(fields, SHEET_FIELDS + MODEL_FIELDS)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["model_R"], "2")
        meta = json.loads((directory / "sample_meta.json").read_text(encoding="utf-8"))
        self.assertNotIn("rules", meta["files"])
        with patch("neuro_lit_triage.evaluation.DATA_DIR", self.folder):
            with self.assertRaisesRegex(ValueError, "output already exists"):
                create_sample(TOY, judgments, directory, no_correct=True)

    def make_key(self):
        path = self.folder / "key.csv"
        write_csv(path, KEY_FIELDS, [
            (1, "001", 1, 1, "BK", "ST", "CR", "high", 12, 2),
            (2, "002", 3, 3, "ST", "BK", "CR", "mid", 6, 3),
            (3, "003", 1, 1, "X", "BK", "", "low", 12, 2),
            (4, "004", 3, 3, "BK", "X", "", "", 6, 3),
            (5, "005", 3, 3, "BK", "ST", "CR", "high", 6, 3),
            (6, "006", 2, 2, "ST", "", "", "mid", 7, 2),
            (7, "007", 2, 2, "ST", "", "", "high", 7, 2),
        ])
        return path

    def make_labels(self):
        path = self.folder / "labels.csv"
        write_csv(path, ANNOTATION_FIELDS, [
            (1, "001", "3.0", "st", "none", ""),
            (2, "002", 3, "sT", "cr, CR; cr\tCR", ""),
            (3, "003", 1, "X", "cR", ""),
            (4, "004", 1, "x", "NONE", "Yes"),
            (5, "005", 3, "BK", "CR", ""),
            (6, "006", "", "", "", ""),
        ])
        return path

    def test_metrics_with_unequal_weights_unsure_and_prefix(self):
        key_path, labels = self.make_key(), self.make_labels()
        report, js = self.folder / "report.md", self.folder / "report.json"
        create_report(TOY, key_path, labels, report, json_path=js, bootstrap=200, seed=5)
        data = json.loads(js.read_text(encoding="utf-8"))
        scope = data["scope"]
        self.assertEqual((scope["sampled"], scope["annotated"], scope["unannotated"], scope["unsure"]),
                         (7, 5, 2, 1))
        self.assertEqual(scope["zero_annotated_strata"], [2])
        self.assertEqual(scope["covered_population"], 18)
        self.assertEqual([row["weight"] for row in scope["strata"]], [6, None, 2])
        relevance = data["relevance"]
        self.assertEqual(relevance["confusion_raw"], [[1, 0, 1], [0, 0, 0], [1, 0, 2]])
        self.assertEqual(relevance["confusion_weighted_estimate"], [[6, 0, 2], [0, 0, 0], [6, 0, 4]])
        r3 = relevance["per_level"]["3"]
        self.assertEqual(r3["precision"]["hits"], 2)
        self.assertAlmostEqual(r3["precision"]["value"], 2 / 3)
        self.assertAlmostEqual(r3["recall_raw"]["value"], 2 / 3)
        self.assertAlmostEqual(r3["recall_weighted"]["value"], 2 / 5)
        self.assertAlmostEqual(r3["f1_weighted"]["value"], 1 / 2)
        self.assertAlmostEqual(relevance["exact_weighted"]["value"], 5 / 9)
        self.assertAlmostEqual(relevance["within_one_weighted"]["value"], 5 / 9)
        self.assertAlmostEqual(relevance["exact_raw"]["value"], 3 / 5)
        self.assertAlmostEqual(relevance["quadratic_kappa_raw"]["value"], 1 / 6)
        self.assertEqual(relevance["mean_signed_difference_raw"]["value"], 0)
        self.assertEqual(relevance["large_disagreements"]["model_too_low"][0]["id"], "001")
        self.assertEqual(relevance["large_disagreements"]["model_too_high"][0]["id"], "004")
        topic = data["topic"]
        self.assertAlmostEqual(topic["kappa_raw"]["value"], 4 / 9)
        self.assertEqual(topic["alt_among_mismatches"]["hits"], 2)
        self.assertEqual(topic["top_confusions"], [
            {"human": "ST", "model": "BK", "count": 1}, {"human": "X", "model": "BK", "count": 1},
        ])
        self.assertAlmostEqual(topic["exact_weighted"]["value"], 5 / 9)
        badges = data["badges"]
        crumb = badges["per_badge"]["CR"]
        self.assertEqual([crumb[key] for key in ("tp", "fp", "fn", "tn")], [2, 1, 1, 1])
        for metric in ("precision", "recall", "f1"):
            self.assertAlmostEqual(crumb[metric]["value"], 2 / 3)
            self.assertIsNotNone(crumb[metric]["ci"])
        self.assertAlmostEqual(badges["exact_weighted"]["value"], 1 / 3)
        self.assertAlmostEqual(badges["mean_jaccard_raw"]["value"], 3 / 5)
        self.assertEqual((badges["model_more"]["hits"], badges["model_fewer"]["hits"]), (1, 1))
        self.assertEqual(data["by_model_confidence"]["unknown"]["n"], 1)
        self.assertEqual(data["by_model_confidence"]["high"]["r_exact"]["hits"], 1)

        markdown = report.read_text(encoding="utf-8")
        self.assertTrue(markdown.startswith("> 私有报告"))
        self.assertIn("0.667 [0.208, 0.939] (2/3)", markdown)
        previous = (report.read_bytes(), js.read_bytes())
        create_report(TOY, key_path, labels, report, json_path=js, bootstrap=200, seed=5, force=True)
        self.assertEqual((report.read_bytes(), js.read_bytes()), previous)
        with self.assertRaisesRegex(ValueError, "output already exists"):
            create_report(TOY, key_path, labels, self.folder / "unwritten.md", json_path=js, bootstrap=0)
        self.assertFalse((self.folder / "unwritten.md").exists())

        excluded = create_report(TOY, key_path, labels, self.folder / "excluded.md",
                                 exclude_unsure=True, bootstrap=10)
        self.assertEqual(excluded["scope"]["unsure"], 1)
        self.assertEqual(excluded["scope"]["excluded_unsure"], 1)
        self.assertEqual(excluded["scope"]["annotated"], 4)
        self.assertEqual(excluded["scope"]["strata"][2]["weight"], 3)
        self.assertEqual(excluded["relevance"]["large_disagreements"]["model_too_high"], [])

    def test_label_validation(self):
        key, _ = load_key(self.make_key(), self.taxonomy)
        labels = self.folder / "labels.csv"
        good = ("1", "001", "3", "ST", "NONE", "")
        for override, message in (
            ({3: ""}, "must all be filled"),
            ({2: "2.5"}, "R_true must be an integer"),
            ({2: "9"}, "outside the taxonomy"),
            ({3: "unknown"}, "unknown topic_true"),
            ({4: "unknown"}, "unknown badges_true"),
            ({4: "NONE;CR"}, "NONE must be used alone"),
            ({1: "1"}, "id mismatch"),
            ({0: "8"}, "unknown sample_no"),
        ):
            with self.subTest(message=message):
                bad = tuple(override.get(index, value) for index, value in enumerate(good))
                write_csv(labels, ANNOTATION_FIELDS, [bad])
                with self.assertRaisesRegex(ValueError, f"labels.csv:2: .*{message}"):
                    load_labels(labels, key, self.taxonomy)
        write_csv(labels, ANNOTATION_FIELDS, [good, good])
        with self.assertRaisesRegex(ValueError, "labels.csv:3: duplicate sample_no"):
            load_labels(labels, key, self.taxonomy)
        write_csv(labels, ANNOTATION_FIELDS, [("1.0", *good[1:])])
        rows, unannotated, unsure = load_labels(labels, key, self.taxonomy)
        self.assertEqual((len(rows), unannotated, unsure), (1, 6, 0))

    def test_empty_sample_recovers_populations_from_meta(self):
        judgments = ROOT / "fixtures" / "toy" / "judgments.jsonl"
        directory = self.sample(judgments, n=0, no_correct=True)
        metrics = create_report(TOY, directory / "annotation_key.csv", directory / "annotation_sheet.csv",
                                directory / "report.md", bootstrap=10)
        scope = metrics["scope"]
        self.assertEqual(scope["annotated"], 0)
        self.assertEqual(scope["zero_annotated_strata"], [2, 3])
        self.assertEqual(scope["unknown_population_strata"], [])
        self.assertIsNone(metrics["relevance"]["exact_weighted"]["value"])

    def test_report_cli_title_gating_and_overwrite(self):
        key, labels = self.make_key(), self.make_labels()
        display = write_jsonl(self.folder / "records.jsonl", [
            {"id": "001", "title": "Fictional | bread title"},
            {"id": "004", "title": "Fictional storage title"},
        ])
        report = self.folder / "report.md"
        js = self.folder / "report.json"
        args = ("--config", TOY, "--key", key, "--labels", labels, "--out", report,
                "--json", js, "--bootstrap", "15")
        result = run_cli("eval_report", *args, "--records", display)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("title", report.read_text(encoding="utf-8"))
        self.assertNotIn('"title"', js.read_text(encoding="utf-8"))
        result = run_cli("eval_report", *args, "--show-titles")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("error: --show-titles requires --records", result.stderr)
        result = run_cli("eval_report", *args, "--show-titles", "--records", display)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("output already exists", result.stderr)
        result = run_cli("eval_report", *args, "--show-titles", "--records", display, "--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(r"Fictional \| bread title", report.read_text(encoding="utf-8"))
        self.assertIn('"title": "Fictional | bread title"', js.read_text(encoding="utf-8"))

    def test_demo_end_to_end(self):
        directory = self.folder / "demo"
        config = ROOT / "configs" / "demo_neuro"
        records = write_jsonl(self.folder / "records.jsonl", [
            {field: row[field] for field in ("id", "title", "keywords", "abstract")}
            for row in map(json.loads, (DEMO / "abstracts.jsonl").read_text(encoding="utf-8").splitlines())
        ])
        result = run_cli("eval_sample", "--config", config, "--judgments", DEMO / "judgments.jsonl",
                         "--records", records, "--out-dir", directory, "--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        _, sheet = read_csv(directory / "annotation_sheet.csv")
        self.assertTrue(all(row["abstract"].startswith("[FICTIONAL ABSTRACT]") for row in sheet))
        _, key = read_csv(directory / "annotation_key.csv")
        self.assertEqual({row["id"]: row["model_R"] for row in key}["demo-01"], "2")
        labels = directory / "labels.csv"
        write_csv(labels, ANNOTATION_FIELDS, [
            (row["sample_no"], row["id"], 3, "N01", "NONE", "") for row in sheet[:3]
        ])
        report, js = directory / "report.md", directory / "report.json"
        result = run_cli("eval_report", "--config", config, "--key", directory / "annotation_key.csv",
                         "--labels", labels, "--out", report, "--json", js, "--bootstrap", 25, "--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report.read_text(encoding="utf-8").startswith("> 私有报告"))
        scope = json.loads(js.read_text(encoding="utf-8"))["scope"]
        self.assertEqual(scope["annotated"], 3)
        self.assertEqual(scope["unannotated"], 3)

    def test_docs_have_no_quality_figures_or_banned_phrases(self):
        docs = (ROOT / "docs" / "eval.md").read_text(encoding="utf-8")
        self.assertNotRegex(docs, r"\d\s*[%％]")
        for term in ("准确" + "率", "96" + "%", "Wo" + "S", "Web of " + "Science", "Clari" + "vate"):
            self.assertNotIn(term, docs)
