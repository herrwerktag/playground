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


    def test_declared_severity_beats_keywords(self):
        # found on a real g++ template error: hundreds of "note: ... failed" lines were counted as errors
        self.assertEqual(sq.classify("/usr/include/c++/13/ostream:554:5: note:   template argument deduction/substitution failed:"), "plain")
        self.assertEqual(sq.classify("main.cpp:15:12: error: 'x' was not declared in this scope"), "error")
        self.assertEqual(sq.classify("main.c:3:1: warning: unused variable 'y'"), "warning")
        # found on a real npm/node-gyp run: a harmless probe at verbose level looked like the failure
        self.assertEqual(sq.classify("gyp verb `which` failed Error: not found: python2"), "plain")
        self.assertEqual(sq.classify("gyp ERR! configure error"), "error")


class GroupTest(unittest.TestCase):
    def test_runs_differing_only_in_numbers_collapse(self):
        entries = sq.group([f"step {i} ok" for i in range(50)] + ["end"])
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0].count, 50)
        self.assertEqual(entries[0].last_text, "step 49 ok")

    def test_distinct_errors_are_never_merged(self):
        entries = sq.group([f"FAILED tests/test_{i}.py" for i in range(5)])
        self.assertEqual(len(entries), 5)


    def test_stack_frames_collapse_to_first(self):
        lines = ["Error: boom"] + [f"    at fn{i} (/app/x{i}.js:{i}:3)" for i in range(8)] + ["after"]
        entries = sq.group(lines)
        self.assertEqual([e.mode for e in entries], ["same", "frames", "same"])
        self.assertEqual(entries[1].count, 8)
        out = sq.render(sq.analyse(lines, 0, 0, 0, 10), 300)
        self.assertIn("7 more stack frames (L3–L9)", out)

    def test_one_line_warnings_with_common_prefix_list_their_names(self):
        lines = [f"npm warn deprecated pkg{c}@1.0: old stuff" for c in "abcde"]
        entries = sq.group(lines)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].items, ["pkga@1.0", "pkgb@1.0", "pkgc@1.0", "pkgd@1.0", "pkge@1.0"])

    def test_multiline_warning_blocks_are_not_prefix_merged(self):
        lines = ["npm warn EBADENGINE Unsupported engine {",
                 "npm warn EBADENGINE   package: 'karma@1.7.1',",
                 "npm warn EBADENGINE   current: { node: 'v22' }",
                 "npm warn EBADENGINE }"]
        self.assertEqual(len(sq.group(lines)), 4)


class AnalyseTest(unittest.TestCase):
    def test_spare_budget_shows_plain_lines(self):
        # regression: "added 493 packages" sat between warnings and the tail and was hidden
        lines = [f"warning: w{c}" for c in "abcdefghij"] + ["added 493 packages"] + [f"t{c}" for c in "abcdefghij"]
        rep = sq.analyse(lines, head=0, tail=5, context=0, budget=60)
        self.assertEqual(len(rep.shown), len(rep.entries))

    def test_key_errors_first_last_block_and_user_files(self):
        lines = (["lib/a.c:1:1: error: first"] + ["filler"] * 10 +
                 ["/usr/include/x.h:5:1: error: in a system header"] + ["filler"] * 10 +
                 ["src/me.c:9:2: error: in my file"] + ["filler"] * 10 +
                 ["/usr/include/y.h:1:1: error: late"] + ["filler"] * 10 +
                 ["make: *** [all] Error 1", "error: build failed"])
        entries = sq.group(lines)
        key = {entries[i].text for i in sq.key_errors(entries)}
        self.assertIn("lib/a.c:1:1: error: first", key)
        self.assertIn("src/me.c:9:2: error: in my file", key)
        self.assertIn("make: *** [all] Error 1", key)
        self.assertIn("error: build failed", key)
        self.assertNotIn("/usr/include/x.h:5:1: error: in a system header", key)

    def test_absolute_user_paths_count_system_paths_do_not(self):
        rep = sq.analyse(["/home/me/proj/src/a.cpp:7:3: error: boom",
                          "/usr/include/c++/13/bits/stl_algo.h:9:1: error: deep"], 0, 0, 0, 10)
        self.assertEqual(rep.locations, ["/home/me/proj/src/a.cpp:7"])

    def test_warnings_next_to_errors_are_not_locations(self):
        rep = sq.analyse(["src/util.py:88: DeprecationWarning: old", "Traceback (most recent call last):",
                          '  File "src/app.py", line 42, in main', "ValueError: x"], 0, 0, 2, 10)
        self.assertEqual(rep.locations, ["src/app.py:42"])

    def test_pseudo_files_are_not_locations(self):
        rep = sq.analyse(['  File "<string>", line 1', "SyntaxError: bad"], 0, 0, 2, 10)
        self.assertEqual(rep.locations, [])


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


FIXTURES = os.path.join(HERE, "fixtures")


def squeeze_fixture(name, budget=60):
    with open(os.path.join(FIXTURES, name + ".log"), encoding="utf-8") as f:
        lines = sq.clean(f.read())
    rep = sq.analyse(lines, head=5, tail=15, context=2, budget=budget, failed=True)
    return rep, sq.render(rep, 300)


class RealWorldTest(unittest.TestCase):
    """Real outputs captured from real tools. Each test pins down what once went wrong."""

    def test_gcc_template_errors(self):
        rep, out = squeeze_fixture("gcc_templates")
        self.assertEqual(rep.errors, 7)  # was 49: "note: ... failed" lines counted as errors
        self.assertEqual(rep.locations, ["main.cpp:14", "main.cpp:15", "main.cpp:11", "main.cpp:13"])
        for user_line in ("main.cpp:11:17:   required from here", "main.cpp:13:14:   required from here"):
            self.assertIn(user_line, out)

    def test_npm_node_gyp_root_cause_survives(self):
        rep, out = squeeze_fixture("npm_node_gyp")
        self.assertIn("SyntaxError: Missing parentheses in call to 'print'", out)
        self.assertNotIn("gyp verb `which` failed", out)  # a harmless probe, not the failure
        self.assertEqual(rep.error_blocks, 2)
        self.assertNotIn("<string>:1", rep.locations)

    def test_npm_success_line_is_visible(self):
        _, out = squeeze_fixture("npm_deprecations")
        self.assertIn("added 493 packages", out)  # was hidden despite free budget
        self.assertIn("more 'npm warn deprecated'", out)

    def test_java_stack_shows_user_frames(self):
        rep, out = squeeze_fixture("java_exception")
        self.assertIn("at App.depth(App.java:3)  (×31)", out)
        self.assertIn("at App.main(App.java:4)", out)
        self.assertEqual(rep.locations, ["App.java:3", "App.java:4"])  # was the JDK's Preconditions.java

    def test_go_build_errors_without_severity_word(self):
        rep, _ = squeeze_fixture("go_build")
        self.assertEqual(rep.errors, 4)  # was 0
        self.assertEqual(rep.locations, ["main.go:2", "main.go:4", "main.go:5"])

    def test_go_test_panic(self):
        rep, out = squeeze_fixture("go_test_panic")
        self.assertIn("m_test.go:5", rep.locations)
        self.assertIn("index out of range [5] with length 1", out)

    def test_compilers_that_already_worked(self):
        self.assertEqual(squeeze_fixture("cargo")[0].locations, ["src/main.rs:6", "src/main.rs:7"])
        self.assertEqual(squeeze_fixture("tsc")[0].locations, ["a.ts:2", "a.ts:3", "a.ts:4"])
        self.assertEqual(squeeze_fixture("javac")[0].locations, ["Bad.java:2"])

    def test_pytest_keeps_summary_and_every_failure(self):
        rep, out = squeeze_fixture("pytest")
        self.assertIn("6 failed, 41 passed", out)
        for case in ["test_bad[0]", "test_bad[4]", "test_key"]:
            self.assertIn(f"FAILED test_calc.py::{case}", out)
        self.assertEqual(rep.locations, ["test_calc.py:2", "test_calc.py:6", "test_calc.py:9"])

    def test_tight_budget_still_keeps_the_essentials(self):
        _, out = squeeze_fixture("gcc_templates", budget=12)
        self.assertIn("main.cpp:14:35: error: no match for ‘operator<<’", out)  # the first error
        _, out = squeeze_fixture("npm_node_gyp", budget=12)
        self.assertIn("npm error command failed", out)  # the verdict


if __name__ == "__main__":
    unittest.main()
