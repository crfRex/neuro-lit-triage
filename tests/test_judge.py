import hashlib
import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from neuro_lit_triage import judge


ROOT = Path(__file__).resolve().parents[1]
FAKE_CLI = '''\
import json
import os
import sys
import time
from pathlib import Path

assert sys.argv[sys.argv.index("--model") + 1] == "fictional-model-1"
if "--prompt" in sys.argv:
    with Path(sys.argv[sys.argv.index("--prompt") + 1]).open(encoding="utf-8") as source:
        prompt = source.read()
else:
    prompt = sys.stdin.read()
log = Path("calls.jsonl")
with log.open("a", encoding="utf-8") as out:
    out.write(json.dumps(prompt) + "\\n")
calls = len(log.read_text(encoding="utf-8").splitlines())
mode = os.environ.get("FAKE_MODE")
if mode == "quota" and calls == 2:
    print("Fictional QUOTA reached", file=sys.stderr)
    sys.exit(5)
if mode == "error":
    sys.exit(7)
if mode == "timeout":
    time.sleep(10)
if mode == "invalid" or (mode == "retry" and "Previous output was invalid." not in prompt):
    print("Fictional invalid response")
else:
    record = next(json.loads(line) for line in prompt.splitlines() if line.startswith('{"id":'))
    print('Preface {"id": "discarded"}')
    print("```json")
    print(json.dumps(dict(id=str(record["id"]), topic="BK", alt="ST", R="3",
                          use=["CR", "CR"], conf="mid", why=("Mentions quota and 429 in a valid answer" if mode == "valid_quota_text" else "Fictional reason"),
                          why_use="Fictional badge reason")))
    print("```")
'''


class JudgeTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(dir=ROOT)
        self.addCleanup(temporary.cleanup)
        workspace = Path(temporary.name)
        repo = workspace / "repo"
        repo.mkdir()
        self.data = repo / "data"
        self.cwd = workspace / "empty-runner"
        self.cwd.mkdir()
        (self.cwd / "fake_judge.py").write_text(FAKE_CLI, encoding="utf-8")
        self.prompt = repo / "template.md"
        self.prompt.write_text("<READER_PROFILE>\n<TOPIC_DEFINITIONS>\n<RECORD>\n", encoding="utf-8")
        self.records = repo / "records.jsonl"
        self.write_records(
            {"id": "row-a", "pmid": 201, "title": "Fictional A", "abstract": "Fictional abstract",
             "mystery": "private-extra"},
            {"id": "row-b", "pmid": 202, "title": "Fictional B"},
            {"id": "row-c", "pmid": 203, "title": "Fictional C"},
        )
        self.out = self.data / "out.jsonl"
        self.meta = self.out.with_name(self.out.name + ".meta.json")
        self.raw = self.data / "raw"
        self.runner_file = repo / "runner.json"
        self.runner = {
            "name": "fake-judge", "model": "fictional-model-1",
            "command": ["{python}", "fake_judge.py", "--model", "{model}", "--print"],
            "prompt_via": "stdin", "cwd": str(self.cwd), "env": {},
            "quota_patterns": ["quota", "rate limit", "429", "resource exhausted"], "timeout_seconds": 20,
        }
        for target, value in (("neuro_lit_triage.judge.REPO_ROOT", repo),
                              ("neuro_lit_triage.evaluation.DATA_DIR", self.data),
                              ("neuro_lit_triage.judge.tempfile.tempdir", str(workspace))):
            replacement = patch(target, value)
            replacement.start()
            self.addCleanup(replacement.stop)
        self.stdout, self.stderr = io.StringIO(), io.StringIO()

    def run_judge(self, *extra, out=None, sleep="0"):
        self.runner_file.write_text(json.dumps(self.runner), encoding="utf-8")
        args = ["--config", str(ROOT / "configs" / "toy"), "--prompt", str(self.prompt),
                "--records", str(self.records), "--runner", str(self.runner_file),
                "--out", str(out or self.out), "--raw-dir", str(self.raw), "--sleep", sleep, *extra]
        with redirect_stdout(self.stdout), redirect_stderr(self.stderr):
            return judge.main(args)

    def write_records(self, *records):
        self.records.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")

    def rows(self):
        return [json.loads(line) for line in self.out.read_text(encoding="utf-8").splitlines()]

    def calls(self):
        path = self.cwd / "calls.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def test_fenced_output_projection_and_prompt_id(self):
        self.assertEqual(self.run_judge("--prompt-id-field", "pmid", "--limit", "1"), 0)
        row, = self.rows()
        self.assertEqual((row["id"], row["prompt_id"], row["R"], row["use"]), ("row-a", 201, 3, ["CR"]))
        self.assertEqual((row["status"], row["attempts"], row["judge"]), ("ok", 1, "fake-judge"))
        prompt, = self.calls()
        self.assertIn("<READER_PROFILE>", prompt)
        self.assertIn("## 分类定义", prompt)
        self.assertIn("BK", prompt)
        self.assertNotIn("private-extra", prompt)
        self.assertNotIn("row-a", prompt)
        self.assertNotIn("row-b", prompt)
        self.assertIn('"id": 201', prompt)
        self.assertNotIn('"pmid"', prompt)
        self.assertEqual(row["prompt_sha256"], hashlib.sha256(prompt.encode()).hexdigest())
        self.assertIn("Fictional reason", (self.raw / "1.txt").read_text(encoding="utf-8"))

    def test_guards_and_filters_judgment_fields(self):
        self.write_records(
            {"id": "row-a", "title": "Fictional A", "abstract": "Fictional abstract", "topic": "secret-topic",
             "R": 9876, "use": ["secret-badge"], "why": "secret-reason", "model_note": "secret-model"},
        )
        self.assertEqual(self.run_judge(), 1)
        self.assertIn("judgment fields present", self.stderr.getvalue())
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.run_judge("--allow-extra-fields", "--prompt-id-field", "topic"), 1)
        self.assertEqual(self.run_judge("--allow-extra-fields", "--fields", "title,R"), 1)
        self.assertEqual(self.run_judge("--allow-extra-fields", "--fields", "title"), 0)
        prompt, = self.calls()
        self.assertIn('"title": "Fictional A"', prompt)
        self.assertNotIn("secret", prompt)
        self.assertNotIn("9876", prompt)
        self.assertNotIn("Fictional abstract", prompt)
        self.assertNotIn('"topic"', prompt)
        self.assertNotIn('"R"', prompt)

    def test_retry_then_success_and_delay(self):
        self.runner["env"] = {"FAKE_MODE": "retry"}
        with patch("neuro_lit_triage.judge.time.sleep") as delay:
            self.assertEqual(self.run_judge("--limit", "1", sleep="2"), 0)
            delay.assert_called_once_with(2)
        first, second = self.calls()
        self.assertTrue(second.startswith(first))
        self.assertIn("no JSON object found", second)
        row, = self.rows()
        self.assertEqual((row["status"], row["attempts"]), ("ok", 2))
        self.assertEqual(row["prompt_sha256"], hashlib.sha256(second.encode()).hexdigest())
        self.assertEqual(sorted(path.name for path in self.raw.iterdir()), ["1.txt", "2.txt"])

    def test_exhausted_and_capped_retries(self):
        self.runner["env"] = {"FAKE_MODE": "invalid"}
        self.assertEqual(self.run_judge("--limit", "1"), 0)
        row, = self.rows()
        self.assertEqual((row["status"], row["attempts"]), ("parse_error", 2))
        self.assertFalse({"R", "topic", "use"} & row.keys())
        self.assertEqual(self.run_judge("--force", "--max-calls", "1"), 0)
        row, = self.rows()
        self.assertEqual((row["status"], row["attempts"]), ("parse_error", 1))
        self.assertEqual(len(self.calls()), 3)

    def test_nonzero_exit_and_timeout(self):
        self.runner["env"] = {"FAKE_MODE": "error"}
        self.assertEqual(self.run_judge("--limit", "1"), 0)
        row, = self.rows()
        self.assertEqual((row["status"], row["attempts"], row["error"]),
                         ("call_error", 1, "command exited with code 7"))
        self.runner.update(env={"FAKE_MODE": "timeout"}, timeout_seconds=0.1)
        self.assertEqual(self.run_judge("--force", "--limit", "1"), 0)
        row, = self.rows()
        self.assertEqual((row["status"], row["attempts"], row["error"]),
                         ("call_error", 1, "command timed out"))

    def test_quota_stops_and_resume_skips_completed_records(self):
        self.runner["env"] = {"FAKE_MODE": "quota"}
        self.assertEqual(self.run_judge(), 3)
        self.assertIn("Resume with --resume", self.stderr.getvalue())
        self.assertEqual([row["id"] for row in self.rows()], ["row-a"])
        self.assertEqual(json.loads(self.meta.read_text())["counts"]["ok"], 1)
        self.assertEqual(self.run_judge("--resume"), 0)
        self.assertEqual([row["id"] for row in self.rows()], ["row-a", "row-b", "row-c"])
        self.assertEqual(len(self.calls()), 4)
        self.assertEqual(sorted(path.name for path in self.raw.iterdir()), ["1.txt", "2.txt", "3.txt", "4.txt"])

    def test_quota_words_in_a_valid_judgment_do_not_stop_the_run(self):
        self.runner["env"] = {"FAKE_MODE": "valid_quota_text"}
        self.assertEqual(self.run_judge(), 0)
        self.assertEqual([row["status"] for row in self.rows()], ["ok", "ok", "ok"])

    def test_dry_run_and_path_guards(self):
        self.prompt.write_text("Fictional template", encoding="utf-8")
        self.assertEqual(self.run_judge("--dry-run"), 0)
        self.assertIn("## 待判记录", self.stdout.getvalue())
        self.assertIn("Fictional A", self.stdout.getvalue())
        self.assertNotIn("Fictional B", self.stdout.getvalue())
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.data.exists())
        outside = self.out.parent.parent / "outside.jsonl"
        self.assertEqual(self.run_judge(out=outside), 1)
        self.assertIn("--force-path", self.stderr.getvalue())
        self.assertEqual(self.run_judge("--force-path", "--max-calls", "1", out=outside), 0)
        self.assertEqual(self.run_judge("--force-path", out=outside), 1)
        self.runner["cwd"] = str(self.runner_file.parent)
        self.assertEqual(self.run_judge(), 1)
        self.assertIn("cwd must be outside", self.stderr.getvalue())

    def test_file_mode_cleanup_and_deterministic_sidecar(self):
        self.runner["prompt_via"] = "file"
        self.runner["command"][1] = str(self.cwd / "fake_judge.py")
        self.runner["command"].extend(["--prompt", "{prompt_file}"])
        self.assertEqual(self.run_judge("--limit", "1"), 0)
        initial = self.meta.read_bytes()
        self.assertEqual(self.run_judge("--limit", "1", "--force"), 0)
        self.assertEqual(self.meta.read_bytes(), initial)
        meta = json.loads(initial)
        self.assertEqual(meta["command"], ["{python}", "fake_judge.py", "--model", "{model}", "--print",
                                           "--prompt", "{prompt_file}"])
        for field in ("template", "taxonomy", "rules", "records"):
            self.assertEqual(len(meta[field + "_sha256"]), 64)
        self.assertNotIn(str(self.cwd).encode(), initial)
        self.assertNotIn(sys.executable.encode(), initial)
        self.assertFalse(list(self.cwd.parent.rglob("prompt.md")))
