import io
import os
import subprocess
import sys
import tempfile
import unittest

import squeeze as sq

HERE = os.path.dirname(os.path.abspath(__file__))


def run_cli(args, stdin=None):
    with tempfile.TemporaryDirectory() as d:
        log = os.path.join(d, "out.log")
        p = subprocess.run(
            [sys.executable, os.path.join(HERE, "squeeze.py"), "--log", log, *args],
            input=stdin, capture_output=True, text=True,
        )
        with open(log, encoding="utf-8") as f:
            return p, f.read()


class CleanTest(unittest.TestCase):
    def test_strips_ansi_and_resolves_carriage_returns(self):
        raw = "\x1b[31mred\x1b[0m\n10%\r50%\r100%\ndone\n"
        self.assertEqual(sq.clean(raw), ["red", "100%", "done"])


class ClassifyTest(unittest.TestCase):
    def test_errors(self):
        for line in ["error: x", "FAILED test_a", "KeyError: 'k'", "thread 'main' panicked at",
                     "npm ERR! code 1", "ld: undefined reference to `foo'"]:
            self.assertEqual(sq.classify(line), "error", line)

    def test_benign_success_lines(self):
        for line in ["0 errors, 2 warnings", "Found no failures", "errors: 0"]:
            self.assertNotEqual(sq.classify(line), "error", line)

    def test_warnings(self):
        self.assertEqual(sq.classify("x.py:1: DeprecationWarning: old"), "warning")
        self.assertEqual(sq.classify("warning: unused variable"), "warning")


class GroupTest(unittest.TestCase):
    def test_runs_differing_only_in_numbers_collapse(self):
        entries = sq.group([f"step {i} ok" for i in range(50)] + ["end"])
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0].count, 50)
        self.assertEqual(entries[0].last_text, "step 49 ok")

    def test_distinct_errors_are_never_merged(self):
        entries = sq.group([f"FAILED tests/test_{i}.py" for i in range(5)])
        self.assertEqual(len(entries), 5)


class AnalyseTest(unittest.TestCase):
    def test_budget_prefers_errors_over_head(self):
        lines = [f"noise line {chr(65 + i % 26)}{i}" for i in range(500)]
        lines[250] = "error: the real problem"
        rep = sq.analyse(lines, head=5, tail=5, context=1, budget=4)
        shown_text = [rep.entries[i].text for i in rep.shown]
        self.assertIn("error: the real problem", shown_text)
        self.assertLessEqual(len(rep.shown), 4)

    def test_traceback_kept_whole_and_locations_found(self):
        lines = ["x"] * 3 + [
            "Traceback (most recent call last):",
            '  File "a.py", line 1, in <module>',
            "    f()",
            '  File "b.py", line 9, in f',
            "    raise ValueError('bad')",
            "ValueError: bad",
        ] + ["y"] * 3
        rep = sq.analyse(lines, head=0, tail=0, context=0, budget=50)
        shown_text = [rep.entries[i].text for i in rep.shown]
        self.assertIn('  File "b.py", line 9, in f', shown_text)
        self.assertIn("ValueError: bad", shown_text)
        self.assertIn("b.py:9", rep.locations)

    def test_compiler_style_locations(self):
        lines = ["src/main.rs:12:5: error: mismatched types", "app.ts(3,7): error TS2322: nope"]
        rep = sq.analyse(lines, 0, 0, 0, 10)
        self.assertEqual(rep.locations, ["src/main.rs:12", "app.ts:3"])


class CliTest(unittest.TestCase):
    def test_exit_code_is_passed_through_and_gaps_reference_log_lines(self):
        prog = "import sys\nfor i in range(300): print(f'ok {i}')\nprint('error: boom')\n" \
               "for i in range(300): print(f'fine {i}', 'x'*(i%3))\nsys.exit(3)"
        p, log = run_cli(["--", sys.executable, "-c", prog])
        self.assertEqual(p.returncode, 3)
        self.assertIn("exit 3", p.stdout)
        self.assertIn("301!│ error: boom", p.stdout)
        self.assertEqual(log.splitlines()[300], "error: boom")  # line numbers match the log
        self.assertIn("lines omitted (L", p.stdout)

    def test_short_output_is_shown_in_full(self):
        p, _ = run_cli([], stdin="a\nb\nc\n")
        self.assertEqual(p.returncode, 0)
        for s in ("1 │ a", "2 │ b", "3 │ c"):
            self.assertIn(s, p.stdout)
        self.assertNotIn("omitted", p.stdout)

    def test_missing_command(self):
        p, _ = run_cli(["--", "definitely-not-a-command-xyz"])
        self.assertEqual(p.returncode, 127)

    def test_timeout(self):
        p, _ = run_cli(["--timeout", "0.5", "--", sys.executable, "-c", "import time; time.sleep(5)"])
        self.assertEqual(p.returncode, 124)
        self.assertIn("timeout", p.stdout)


if __name__ == "__main__":
    unittest.main()
