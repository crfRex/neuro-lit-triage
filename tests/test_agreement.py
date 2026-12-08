import io
import json
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from neuro_lit_triage import agreement
from neuro_lit_triage.evaluation import wilson_interval


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "configs" / "toy"


class AgreementMetricsTests(unittest.TestCase):
    def test_hand_computed_agreement_and_deterministic_intervals(self):
        def judgment(level, topic="BK", alt=None, badge=False):
            return agreement.Judgment(level, topic, alt, frozenset(["CR"] if badge else []))

        rows = [
            (judgment(1, badge=True), judgment(1, badge=True)),
            (judgment(1, alt="ST", badge=True), judgment(3, "ST")),
            (judgment(2), judgment(2, badge=True)),
            (judgment(3), judgment(3)),
        ]
        with patch("neuro_lit_triage.evaluation.wilson_interval", wraps=wilson_interval) as wilson:
            metrics = agreement.calculate_agreement(rows, [1, 2, 3], ["CR"], bootstrap=100, seed=5)
            wilson.assert_any_call(3, 4)
        r = metrics["R"]
        self.assertEqual(r["confusion"], [[1, 0, 1], [0, 1, 0], [0, 0, 1]])
        self.assertAlmostEqual(r["unweighted_kappa"]["value"], 7 / 11)
        self.assertAlmostEqual(r["quadratic_kappa"]["value"], 5 / 13)
        self.assertEqual(r["exact"]["ci"], wilson_interval(3, 4))
        self.assertEqual(r["within_one"]["value"], 0.75)
        self.assertEqual(r["mean_signed_difference"]["value"], 0.5)
        self.assertEqual(metrics["topic"]["alternate_overlap"]["value"], 1)
        self.assertEqual(metrics["topic"]["top_confusions"], [{"first": "BK", "second": "ST", "count": 1}])
        badge = metrics["badges"]["per_badge"]["CR"]
        self.assertEqual([badge[key] for key in ("both", "only_first", "only_second", "neither")], [1, 1, 1, 1])
        self.assertEqual(badge["positive_agreement"]["value"], 0.5)
        self.assertEqual(badge["kappa"]["value"], 0)
        self.assertEqual(metrics["badges"]["mean_jaccard"]["value"], 0.5)
        for metric in (r["quadratic_kappa"], r["unweighted_kappa"], r["mean_signed_difference"],
                       metrics["topic"]["kappa"], metrics["badges"]["mean_jaccard"],
                       badge["positive_agreement"], badge["kappa"]):
            self.assertEqual(len(metric["ci"]), 2)
        self.assertEqual(metrics, agreement.calculate_agreement(rows, [1, 2, 3], ["CR"], bootstrap=100, seed=5))

    def test_undefined_intervals_and_two_empty_badge_sets(self):
        judgement = agreement.Judgment(1, "BK", None, frozenset())
        result = agreement.calculate_agreement([(judgement, judgement)], [1], ["CR"], bootstrap=10)
        self.assertEqual(result["R"]["quadratic_kappa"], {"value": None, "ci": None})
        self.assertEqual(result["topic"]["alternate_overlap"]["ci"], None)
        self.assertEqual(result["badges"]["mean_jaccard"], {"value": 1, "ci": (1, 1)})
        self.assertEqual(result["badges"]["per_badge"]["CR"]["positive_agreement"]["value"], None)
        empty = agreement.calculate_agreement([], [1], ["CR"], bootstrap=10)
        self.assertEqual(empty["R"]["exact"]["value"], None)
        self.assertEqual(empty["R"]["confusion"], [[0]])


class AgreementCliTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(dir=ROOT)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / "data"
        self.out = self.data / "report.md"
        self.json = self.data / "report.json"
        self.stderr = io.StringIO()
        data_path = patch("neuro_lit_triage.evaluation.DATA_DIR", self.data)
        data_path.start()
        self.addCleanup(data_path.stop)

    def write(self, name, contents):
        path = self.root / name
        path.write_text(contents, encoding="utf-8-sig")
        return path

    def judgments(self, name, *rows):
        return self.write(name, "".join(json.dumps(row) + "\n" for row in rows))

    def report(self, sources, *flags, out=None):
        options = ["--config", str(CONFIG), "--out", str(out or self.out), "--json", str(self.json),
                   "--bootstrap", "100"]
        for name, path in sources.items():
            options.extend(["--source", f"{name}={path}"])
        with redirect_stderr(self.stderr):
            return agreement.main([*options, *flags])

    def read_report(self):
        return json.loads(self.json.read_text(encoding="utf-8"))

    def test_groups_missing_retries_and_private_wording(self):
        left = self.judgments(
            "left.records", {"id": "row-private-a", "status": "parse_error"},
            {"id": "row-private-a", "R": 1, "topic": "X", "use": [], "title": "Private text", "status": "ok"},
            {"id": "row-private-b", "R": 3, "topic": "BK", "use": []},
            {"id": "row-private-c", "status": "call_error"},
        )
        right = self.judgments(
            "right.records", {"id": "row-private-a", "R": 3, "topic": "BK", "use": ["CR"], "status": "ok"},
            {"id": "row-private-c", "R": 2, "topic": "ST", "use": [], "status": "ok"},
        )
        group_file = self.write("groups.list", "id,group,sample_no\nrow-private-a,sample-a,Q1\n"
                                "row-private-b,sample-a,Q2\nrow-private-c,sample-b,Q3\n")
        sources = {"left": left, "right": right}
        self.assertEqual(self.report(sources), 0)
        pair, = self.read_report()["pairs"]
        self.assertEqual(pair["missing_first"], ["row-private-c"])
        self.assertEqual(pair["missing_second"], ["row-private-b"])
        options = ["--force", "--group-file", str(group_file), "--group-column", "group",
                   "--show-key-column", "sample_no"]
        self.assertEqual(self.report(sources, *options), 0)
        report = self.read_report()
        pair, = report["pairs"]
        self.assertEqual(report["sources"]["left"]["skipped_status"], 2)
        self.assertEqual(pair["n"], 1)
        self.assertEqual(pair["missing_first"], ["Q3"])
        self.assertEqual(pair["missing_second"], ["Q2"])
        self.assertEqual(pair["large_disagreements"], [{"key": "Q1", "first_R": 1, "second_R": 3}])
        self.assertEqual([(row["group"], row["n"], row["small_sample"]) for row in pair["groups"]],
                         [("sample-a", 1, True), ("sample-b", 0, True)])
        self.assertEqual(pair["groups"][0]["topic"]["exact"]["value"], 0)
        contents = self.out.read_text(encoding="utf-8")
        json_contents = self.json.read_text(encoding="utf-8")
        self.assertTrue(contents.startswith("私有报告"))
        self.assertIn("| Q1 | 1 | 3 |", contents)
        for forbidden in ("Private text", "row-private", "accuracy", "\u51c6\u786e\u7387", "正确率", "ground truth",
                          str(self.root)):
            self.assertNotIn(forbidden, contents + json_contents)
        self.assertEqual(self.report(sources, *options), 0)
        self.assertEqual(contents, self.out.read_text(encoding="utf-8"))
        self.assertEqual(json_contents, self.json.read_text(encoding="utf-8"))

    def test_mixed_sources_rule_toggle_and_partial_annotations(self):
        raw = self.judgments(
            "raw.csv", {"id": "a", "R": 3, "topic": "ST", "alt": "BK", "use": []},
            {"id": "b", "R": 2, "topic": "BK", "use": []},
            {"id": "c", "R": 1, "topic": "X", "use": []},
        )
        key = self.write("key.jsonl", "id,model_R,model_topic,model_alt,model_badges\na,2,ST,BK,\n"
                         "b,2,BK,,\nc,1,X,,\nd,3,ST,,\n")
        labels = self.write("labels.table", "id,R_true,topic_true,badges_true,unsure\n"
                            "a,2.0,st,NONE,\nb,2,bk,cr,yes\nc,,,,\n")
        sources = {"raw": raw, "key": key, "human": labels}
        self.assertEqual(self.report(sources), 0)
        report = self.read_report()
        self.assertEqual([(pair["first"], pair["second"]) for pair in report["pairs"]],
                         [("raw", "key"), ("raw", "human"), ("key", "human")])
        self.assertEqual(report["pairs"][0]["R"]["exact"]["value"], 1)
        self.assertEqual(report["pairs"][0]["missing_first"], ["d"])
        self.assertEqual(report["pairs"][2]["missing_second"], ["c", "d"])
        self.assertEqual(report["sources"]["human"]["unannotated"], 1)
        self.assertEqual(report["sources"]["human"]["unsure"], 1)
        self.assertEqual(self.report(sources, "--pairs", "key:raw,key:human", "--no-correct", "raw",
                                     "--exclude-unsure", "--force"), 0)
        first, second = self.read_report()["pairs"]
        self.assertEqual(first["R"]["exact"]["hits"], 2)
        self.assertAlmostEqual(first["R"]["mean_signed_difference"]["value"], 1 / 3)
        self.assertEqual(second["n"], 1)
        self.assertEqual(second["missing_second"], ["b", "c", "d"])
        self.assertEqual(self.read_report()["sources"]["human"]["excluded_unsure"], 1)
        self.write("labels.table", "id,R_true,topic_true,badges_true,unsure\na,2,,,\n")
        self.assertEqual(self.report(sources, "--force"), 1)
        self.assertIn("all be filled or all be blank", self.stderr.getvalue())

    def test_id_restriction_preserves_unavailable_ids_and_guards_output(self):
        left = self.judgments("left", {"id": "a", "R": 1, "topic": "X", "use": []})
        right = self.judgments("right", {"id": "b", "R": 3, "topic": "BK", "use": []})
        ids = self.write("ids.txt", "# Fictional selected ids\nb\nmissing\n")
        sources = {"left": left, "right": right}
        self.assertEqual(self.report(sources, "--ids", str(ids), out=self.root / "outside.md"), 1)
        self.assertIn("must resolve inside", self.stderr.getvalue())
        self.assertEqual(self.report(sources, "--ids", str(ids)), 0)
        pair, = self.read_report()["pairs"]
        self.assertEqual(pair["n"], 0)
        self.assertEqual(pair["missing_first"], ["b", "missing"])
        self.assertEqual(pair["missing_second"], ["missing"])
        self.assertEqual(self.report(sources), 1)
        self.assertIn("already exists", self.stderr.getvalue())
