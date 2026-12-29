"""log_parser 测试：未提供、各测试框架输出、失败行/计数、行号与截断。"""
from __future__ import annotations

import time
import unittest

from info_lens.log_parser import (
    MAX_LINE_CHARS,
    has_trusted_output,
    parse_test_log,
    shows_pass,
)


def line_nos(items) -> list[int]:
    return [item.line_no for item in items]


def texts(items) -> list[str]:
    return [item.text for item in items]


class NotProvidedAndClaimTests(unittest.TestCase):
    def test_none_blank_and_whitespace_are_not_provided(self) -> None:
        for raw in (None, "", "   ", "\n\t\r\n"):
            with self.subTest(raw=raw):
                result = parse_test_log(raw)
                self.assertFalse(result.provided)
                self.assertEqual(result.knowledge_level, "未提供")
                self.assertFalse(result.actually_ran)
                self.assertFalse(result.has_failures)
                self.assertEqual(result.total_lines, 0)
                self.assertEqual(result.size_bytes, 0)
                self.assertEqual(
                    (
                        result.summary_lines,
                        result.trace_lines,
                        result.failure_lines,
                        result.claim_lines,
                    ),
                    ([], [], [], []),
                )
                self.assertEqual(result.counts, {})

    def test_claim_only_text_is_just_a_claim(self) -> None:
        cases = [
            "测试通过\n",
            "所有测试通过\n",
            "全部测试均通过\n",
            "已通过\n",
            "All tests passed.\n",
            "✅ 测试通过\n",
            "  测试通过  \n",
        ]
        for text in cases:
            with self.subTest(text=text):
                result = parse_test_log(text)
                self.assertTrue(result.provided)
                self.assertEqual(result.knowledge_level, "仅有声称")
                self.assertFalse(result.actually_ran)
                self.assertFalse(result.has_failures)
                self.assertEqual(result.counts, {})
                self.assertEqual(line_nos(result.claim_lines), [1])
                self.assertEqual(result.summary_lines, [])
                self.assertEqual(result.trace_lines, [])
                self.assertEqual(result.failure_lines, [])

        trimmed = parse_test_log("  测试通过  \n")
        self.assertEqual(texts(trimmed.claim_lines), ["测试通过"])

    def test_claim_line_does_not_hide_real_run_trace(self) -> None:
        result = parse_test_log("测试通过\nRan 3 tests in 0.01s\nOK\n")
        self.assertEqual(result.knowledge_level, "看到了运行痕迹")
        self.assertTrue(result.actually_ran)
        self.assertFalse(result.has_failures)
        self.assertEqual(line_nos(result.claim_lines), [1])
        self.assertEqual(line_nos(result.summary_lines), [2, 3])
        self.assertEqual(line_nos(result.trace_lines), [2])
        self.assertEqual(result.counts, {"total": 3})


class UnittestOutputTests(unittest.TestCase):
    def test_unittest_ok(self) -> None:
        text = "\n".join(
            [
                "..",
                "-" * 70,
                "Ran 2 tests in 0.010s",
                "",
                "OK",
            ]
        ) + "\n"
        result = parse_test_log(text)
        self.assertTrue(result.provided)
        self.assertEqual(result.total_lines, 5)
        self.assertEqual(result.size_bytes, len(text.encode("utf-8")))
        self.assertEqual(result.knowledge_level, "看到了运行痕迹")
        self.assertTrue(result.actually_ran)
        self.assertFalse(result.has_failures)
        self.assertEqual(result.counts, {"total": 2})
        self.assertEqual(line_nos(result.summary_lines), [3, 5])
        self.assertEqual(texts(result.summary_lines), ["Ran 2 tests in 0.010s", "OK"])
        self.assertEqual(line_nos(result.trace_lines), [3])
        self.assertEqual(result.failure_lines, [])
        self.assertEqual(result.claim_lines, [])

    def test_ran_and_ok_counts_as_trace_and_actually_ran(self) -> None:
        result = parse_test_log("Ran 3 tests in 0.01s\nOK\n")
        self.assertEqual(result.total_lines, 2)
        self.assertEqual(result.knowledge_level, "看到了运行痕迹")
        self.assertTrue(result.actually_ran)
        self.assertFalse(result.has_failures)
        self.assertEqual(result.counts, {"total": 3})
        self.assertEqual(line_nos(result.summary_lines), [1, 2])
        self.assertEqual(line_nos(result.trace_lines), [1])

    def test_unittest_failed(self) -> None:
        text = "\n".join(
            [
                "FAIL: test_add (tests.test_calc.CalcTest.test_add)",
                "-" * 70,
                "Traceback (most recent call last):",
                '  File "tests/test_calc.py", line 12, in test_add',
                "    self.assertEqual(1, 2)",
                "AssertionError: 1 != 2",
                "",
                "-" * 70,
                "Ran 1 test in 0.002s",
                "",
                "FAILED (failures=1)",
            ]
        ) + "\n"
        result = parse_test_log(text)
        self.assertEqual(result.total_lines, 11)
        self.assertEqual(result.knowledge_level, "看到了运行痕迹")
        self.assertTrue(result.actually_ran)
        self.assertTrue(result.has_failures)
        self.assertEqual(result.counts, {"total": 1, "failed": 1})
        self.assertEqual(line_nos(result.failure_lines), [1, 3, 6, 11])
        self.assertTrue(result.failure_lines[0].text.startswith("FAIL: test_add"))
        self.assertEqual(result.failure_lines[-1].text, "FAILED (failures=1)")
        self.assertEqual(line_nos(result.trace_lines), [3, 4, 9])
        self.assertIn(9, line_nos(result.summary_lines))
        self.assertEqual(result.claim_lines, [])

    def test_unittest_errors_counted(self) -> None:
        text = "\n".join(
            [
                "ERROR: test_boom (tests.test_calc.CalcTest.test_boom)",
                "-" * 70,
                "Ran 1 test in 0.001s",
                "",
                "FAILED (errors=1)",
            ]
        ) + "\n"
        result = parse_test_log(text)
        self.assertEqual(result.knowledge_level, "看到了运行痕迹")
        self.assertTrue(result.actually_ran)
        self.assertTrue(result.has_failures)
        self.assertEqual(result.counts, {"total": 1, "errors": 1})
        self.assertEqual(line_nos(result.failure_lines), [1, 5])
        self.assertIn(5, line_nos(result.summary_lines))

    def test_unittest_verbose_lines(self) -> None:
        text = "\n".join(
            [
                "test_ok (tests.test_calc.CalcTest.test_ok) ... ok",
                "test_bad (tests.test_calc.CalcTest.test_bad) ... FAIL",
                "",
                "-" * 70,
                "Ran 2 tests in 0.003s",
                "",
                "FAILED (failures=1)",
            ]
        ) + "\n"
        result = parse_test_log(text)
        self.assertEqual(result.knowledge_level, "看到了运行痕迹")
        self.assertTrue(result.actually_ran)
        self.assertTrue(result.has_failures)
        self.assertEqual(result.counts, {"total": 2, "failed": 1})
        self.assertEqual(line_nos(result.failure_lines), [2, 7])
        self.assertIn("test_bad", result.failure_lines[0].text)
        self.assertEqual(line_nos(result.trace_lines), [1, 2, 5])
        self.assertEqual(line_nos(result.summary_lines), [5, 7])

    def test_unittest_failure_and_error_counts(self) -> None:
        for summary, expected in (
            ("FAILED (failures=2)", {"total": 3, "failed": 2}),
            ("FAILED (failures=1, errors=2)", {"total": 3, "failed": 1, "errors": 2}),
        ):
            with self.subTest(summary=summary):
                result = parse_test_log(f"Ran 3 tests in 0.01s\n{summary}\n")
                self.assertEqual(result.counts, expected)
                self.assertTrue(result.has_failures)
                self.assertTrue(result.actually_ran)
                self.assertEqual(line_nos(result.failure_lines), [2])


class PytestOutputTests(unittest.TestCase):
    def test_pytest_passed_verbose(self) -> None:
        text = "\n".join(
            [
                "=" * 29 + " test session starts " + "=" * 29,
                "collected 3 items",
                "",
                "tests/test_math.py::test_add PASSED                                     [ 33%]",
                "tests/test_math.py::test_sub PASSED                                     [ 66%]",
                "tests/test_math.py::test_mul[2 3] PASSED                                [100%]",
                "",
                "=" * 30 + " 3 passed in 0.04s " + "=" * 29,
            ]
        ) + "\n"
        result = parse_test_log(text)
        self.assertEqual(result.total_lines, 8)
        self.assertEqual(result.knowledge_level, "看到了运行痕迹")
        self.assertTrue(result.actually_ran)
        self.assertFalse(result.has_failures)
        self.assertEqual(result.counts, {"total": 3, "passed": 3})
        self.assertEqual(line_nos(result.summary_lines), [2, 8])
        self.assertEqual(line_nos(result.trace_lines), [4, 5, 6, 8])
        self.assertIn("test_mul[2 3] PASSED", result.trace_lines[2].text)
        self.assertEqual(result.failure_lines, [])
        self.assertEqual(result.claim_lines, [])

    def test_passed_without_duration_is_output_only(self) -> None:
        result = parse_test_log("12 passed\n")
        self.assertTrue(result.provided)
        self.assertEqual(result.knowledge_level, "看到了输出")
        self.assertFalse(result.actually_ran)
        self.assertFalse(result.has_failures)
        self.assertEqual(result.counts, {"passed": 12})
        self.assertEqual(line_nos(result.summary_lines), [1])
        self.assertEqual(texts(result.summary_lines), ["12 passed"])
        self.assertEqual(result.trace_lines, [])
        self.assertEqual(result.failure_lines, [])
        self.assertEqual(result.claim_lines, [])

        with_duration = parse_test_log("12 passed in 0.01s\n")
        self.assertEqual(with_duration.knowledge_level, "看到了运行痕迹")
        self.assertTrue(with_duration.actually_ran)
        self.assertEqual(with_duration.counts, {"passed": 12})
        self.assertEqual(line_nos(with_duration.trace_lines), [1])

    def test_pytest_single_item_collect_line(self) -> None:
        text = "\n".join(
            [
                "collected 1 item",
                "tests/test_one.py::test_only PASSED",
                "",
                "1 passed in 0.02s",
            ]
        ) + "\n"
        result = parse_test_log(text)
        self.assertEqual(result.knowledge_level, "看到了运行痕迹")
        self.assertTrue(result.actually_ran)
        self.assertFalse(result.has_failures)
        self.assertEqual(result.counts, {"total": 1, "passed": 1})
        self.assertEqual(line_nos(result.summary_lines), [1, 4])
        self.assertEqual(line_nos(result.trace_lines), [2, 4])

    def test_pytest_failed_verbose_and_counts(self) -> None:
        text = "\n".join(
            [
                "=" * 29 + " test session starts " + "=" * 29,
                "collected 2 items",
                "",
                "tests/test_math.py::test_ok PASSED                                        [ 50%]",
                "tests/test_math.py::test_bad FAILED                                       [100%]",
                "",
                "=" * 35 + " FAILURES " + "=" * 34,
                "_" * 35 + " test_bad " + "_" * 35,
                "    def test_bad():",
                ">       assert 1 == 2",
                "E       assert 1 == 2",
                "",
                "=" * 25 + " 1 failed, 1 passed in 0.12s " + "=" * 25,
            ]
        ) + "\n"
        result = parse_test_log(text)
        self.assertEqual(result.total_lines, 13)
        self.assertEqual(result.knowledge_level, "看到了运行痕迹")
        self.assertTrue(result.actually_ran)
        self.assertTrue(result.has_failures)
        self.assertEqual(result.counts, {"total": 2, "passed": 1, "failed": 1})
        self.assertEqual(line_nos(result.failure_lines), [5, 13])
        self.assertIn("test_bad FAILED", result.failure_lines[0].text)
        self.assertEqual(line_nos(result.summary_lines), [2, 13])
        self.assertEqual(line_nos(result.trace_lines), [4, 5, 13])
        self.assertEqual(result.claim_lines, [])

    def test_zero_failed_is_not_a_failure(self) -> None:
        cases = [
            ("0 failed\n", {"failed": 0}, "看到了输出", False),
            (
                "Tests: 0 failed, 3 passed, 3 total\n",
                {"total": 3, "passed": 3, "failed": 0},
                "看到了输出",
                False,
            ),
            (
                "0 failed, 2 passed in 0.01s\n",
                {"failed": 0, "passed": 2},
                "看到了运行痕迹",
                True,
            ),
        ]
        for text, counts, level, ran in cases:
            with self.subTest(text=text):
                result = parse_test_log(text)
                self.assertFalse(result.has_failures)
                self.assertEqual(result.knowledge_level, level)
                self.assertEqual(result.actually_ran, ran)
                self.assertEqual(result.counts, counts)
                self.assertEqual(result.failure_lines, [])
                self.assertIn(1, line_nos(result.summary_lines))


class JestOutputTests(unittest.TestCase):
    def test_jest_pass(self) -> None:
        text = "\n".join(
            [
                " PASS  src/App.test.js",
                "  ✓ renders title (5 ms)",
                "  ✓ handles click (3 ms)",
                "",
                "Test Suites: 1 passed, 1 total",
                "Tests:       2 passed, 2 total",
                "Snapshots:   0 total",
                "Time:        1.234 s",
                "Ran all test suites.",
            ]
        ) + "\n"
        result = parse_test_log(text)
        self.assertEqual(result.total_lines, 9)
        self.assertEqual(result.knowledge_level, "看到了运行痕迹")
        self.assertTrue(result.actually_ran)
        self.assertFalse(result.has_failures)
        self.assertEqual(result.counts, {"total": 2, "passed": 2})
        self.assertEqual(line_nos(result.summary_lines), [1, 5, 6])
        self.assertEqual(line_nos(result.trace_lines), [2, 3])
        self.assertEqual(
            texts(result.trace_lines),
            ["✓ renders title (5 ms)", "✓ handles click (3 ms)"],
        )
        self.assertEqual(result.failure_lines, [])
        self.assertEqual(result.claim_lines, [])

    def test_jest_failure(self) -> None:
        text = "\n".join(
            [
                " FAIL  src/App.test.js",
                "  ✓ renders title (5 ms)",
                "  ✕ handles click (3 ms)",
                "",
                "Test Suites: 1 failed, 1 passed, 2 total",
                "Tests:       1 failed, 1 passed, 2 total",
                "Snapshots:   0 total",
                "Time:        1.234 s",
                "Ran all test suites.",
            ]
        ) + "\n"
        result = parse_test_log(text)
        self.assertEqual(result.total_lines, 9)
        self.assertEqual(result.knowledge_level, "看到了运行痕迹")
        self.assertTrue(result.actually_ran)
        self.assertTrue(result.has_failures)
        self.assertEqual(result.counts, {"total": 2, "passed": 1, "failed": 1})
        self.assertEqual(line_nos(result.failure_lines), [1, 3, 5, 6])
        self.assertEqual(result.failure_lines[0].text, "FAIL  src/App.test.js")
        self.assertEqual(result.failure_lines[1].text, "✕ handles click (3 ms)")
        self.assertEqual(line_nos(result.summary_lines), [1, 5, 6])
        self.assertEqual(line_nos(result.trace_lines), [2, 3])
        self.assertEqual(result.claim_lines, [])


class GoTestOutputTests(unittest.TestCase):
    def test_go_test_failure(self) -> None:
        text = "\n".join(
            [
                "=== RUN   TestAdd",
                "--- PASS: TestAdd (0.00s)",
                "=== RUN   TestSub",
                "--- FAIL: TestSub (0.00s)",
                "    main_test.go:12: got 0, want 1",
                "FAIL",
                "FAIL\texample.com/demo\t0.004s",
            ]
        ) + "\n"
        result = parse_test_log(text)
        self.assertEqual(result.total_lines, 7)
        self.assertEqual(result.knowledge_level, "看到了运行痕迹")
        self.assertTrue(result.actually_ran)
        self.assertTrue(result.has_failures)
        self.assertEqual(result.counts, {})
        self.assertEqual(line_nos(result.summary_lines), [6, 7])
        # 裸 FAIL（第 6 行）也是失败
        self.assertEqual(line_nos(result.failure_lines), [4, 6, 7])
        self.assertEqual(line_nos(result.trace_lines), [2, 4])
        self.assertTrue(result.failure_lines[0].text.startswith("--- FAIL: TestSub"))
        self.assertEqual(result.claim_lines, [])

    def test_go_test_pass(self) -> None:
        text = "\n".join(
            [
                "=== RUN   TestAdd",
                "--- PASS: TestAdd (0.00s)",
                "PASS",
                "ok  \texample.com/demo\t0.004s",
            ]
        ) + "\n"
        result = parse_test_log(text)
        self.assertEqual(result.total_lines, 4)
        self.assertEqual(result.knowledge_level, "看到了运行痕迹")
        self.assertTrue(result.actually_ran)
        self.assertFalse(result.has_failures)
        self.assertEqual(result.counts, {})
        self.assertEqual(line_nos(result.summary_lines), [3, 4])
        self.assertEqual(line_nos(result.trace_lines), [2])
        self.assertEqual(result.failure_lines, [])


    def test_go_build_failure(self) -> None:
        text = "\n".join(
            [
                "# example.com/demo",
                "./main.go:5:2: undefined: foo",
                "FAIL\texample.com/demo [build failed]",
                "FAIL",
            ]
        ) + "\n"
        result = parse_test_log(text)
        self.assertTrue(result.has_failures)
        self.assertEqual(line_nos(result.failure_lines), [2, 3, 4])
        self.assertFalse(result.actually_ran)

    def test_bare_fail_only_is_failure(self) -> None:
        result = parse_test_log("FAIL\n")
        self.assertTrue(result.has_failures)
        self.assertEqual(line_nos(result.failure_lines), [1])

    def test_strong_pass_lines_are_not_failures(self) -> None:
        cases = [
            ("  ✓ handles 1 failed login (5 ms)\n", {}),
            ("tests/test_x.py::test_msg[1 error] PASSED\n", {}),
            ("# covered AssertionError paths\n", {}),
        ]
        for text, expected_counts in cases:
            with self.subTest(text=text):
                result = parse_test_log(text)
                self.assertFalse(result.has_failures)
                self.assertEqual(result.failure_lines, [])
                self.assertEqual(result.counts, expected_counts)
        comment_only = parse_test_log("# covered AssertionError paths\n")
        self.assertEqual(comment_only.knowledge_level, "仅有声称")

    def test_real_failures_still_detected(self) -> None:
        cases = [
            "✕ handles click (3 ms)\n",
            "AssertionError: 1 != 2\n",
            "pkg.AssertionError: bad\n",
            "tests/test_x.py::test_bad FAILED\n",
            "1 failed, 1 passed in 0.1s\n",
            "ERROR tests/test_x.py - fixture\n",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertTrue(parse_test_log(text).has_failures)


class TraceAndExitCodeTests(unittest.TestCase):
    def test_claim_text_with_in_time_is_not_trace(self) -> None:
        result = parse_test_log("All tests passed in 1.2s\n")
        self.assertEqual(result.trace_lines, [])
        self.assertFalse(result.actually_ran)
        self.assertEqual(result.knowledge_level, "仅有声称")
        self.assertEqual(line_nos(result.claim_lines), [1])

    def test_check_mark_claim_is_not_trace(self) -> None:
        result = parse_test_log("✓ 所有测试通过\n")
        self.assertEqual(result.trace_lines, [])
        self.assertFalse(result.actually_ran)
        self.assertEqual(result.knowledge_level, "仅有声称")
        self.assertEqual(line_nos(result.claim_lines), [1])

    def test_build_duration_without_test_count_is_not_trace(self) -> None:
        result = parse_test_log("Build completed in 12s\n")
        self.assertEqual(result.trace_lines, [])
        self.assertEqual(result.knowledge_level, "仅有声称")

    def test_in_time_with_test_count_is_trace(self) -> None:
        result = parse_test_log("1 passed in 0.03s\n")
        self.assertEqual(line_nos(result.trace_lines), [1])
        self.assertTrue(result.actually_ran)

    def test_exit_code_nonzero_alone_is_failure_not_trace(self) -> None:
        result = parse_test_log("Process finished with exit code 1\n")
        self.assertEqual(result.exit_code, 1)
        self.assertTrue(result.has_failures)
        self.assertEqual(line_nos(result.failure_lines), [1])
        self.assertEqual(line_nos(result.summary_lines), [1])
        self.assertEqual(result.trace_lines, [])
        self.assertEqual(result.knowledge_level, "看到了输出")
        self.assertFalse(result.actually_ran)

    def test_exit_code_zero_is_parsed(self) -> None:
        result = parse_test_log("exit code: 0\n")
        self.assertEqual(result.exit_code, 0)
        self.assertFalse(result.has_failures)
        self.assertEqual(result.trace_lines, [])
        self.assertEqual(line_nos(result.summary_lines), [1])

    def test_nonzero_exit_code_after_pass_marks_failure(self) -> None:
        result = parse_test_log("1 passed in 0.03s\nexit code: 1\n")
        self.assertEqual(result.exit_code, 1)
        self.assertTrue(result.has_failures)
        self.assertEqual(line_nos(result.failure_lines), [2])
        self.assertEqual(result.knowledge_level, "看到了运行痕迹")
        self.assertFalse(shows_pass(result))
        self.assertFalse(has_trusted_output(result))

    def test_strong_pass_name_mentioning_exit_code_is_not_exit_code(self) -> None:
        result = parse_test_log("  ✓ handles exit code 1 (5 ms)\n")
        self.assertIsNone(result.exit_code)
        self.assertFalse(result.has_failures)

    def test_any_nonzero_exit_code_marks_failure(self) -> None:
        result = parse_test_log("exit code: 1\nexit code: 0\n")
        self.assertTrue(result.has_failures)
        self.assertEqual(result.exit_code, 1)
        self.assertIn(1, line_nos(result.failure_lines))
        self.assertEqual(line_nos(result.summary_lines), [1, 2])

    def test_jest_real_output_keeps_trace_without_time_line(self) -> None:
        text = "\n".join(
            [
                " PASS  src/App.test.js",
                "  ✓ renders title (5 ms)",
                "Test Suites: 1 passed, 1 total",
                "Tests:       1 passed, 1 total",
                "Time:        0.123 s",
            ]
        ) + "\n"
        result = parse_test_log(text)
        self.assertEqual(line_nos(result.trace_lines), [2])
        self.assertTrue(result.actually_ran)
        self.assertNotIn(5, line_nos(result.trace_lines))


class RanZeroAndBareSummaryTests(unittest.TestCase):
    def test_ran_zero_patterns(self) -> None:
        cases = [
            "Ran 0 tests in 0.000s\nOK\n",
            "no tests ran in 0.01s\n",
            "collected 0 items\n",
            "Tests:       0 passed, 0 total\n",
            "No tests found, exiting with code 1\n",
            "no tests were collected\n",
        ]
        for text in cases:
            with self.subTest(text=text):
                result = parse_test_log(text)
                self.assertTrue(result.ran_zero)
                self.assertFalse(has_trusted_output(result))
                self.assertFalse(shows_pass(result))

    def test_ran_zero_with_ok_keeps_ok_as_summary(self) -> None:
        result = parse_test_log("Ran 0 tests in 0.000s\nOK\n")
        self.assertTrue(result.ran_zero)
        self.assertEqual(line_nos(result.summary_lines), [1, 2])
        self.assertIn("OK", texts(result.summary_lines))

    def test_bare_ok_without_ran_is_claim(self) -> None:
        result = parse_test_log("已完成修改，测试通过\nOK\n")
        self.assertEqual(result.summary_lines, [])
        self.assertEqual(result.knowledge_level, "仅有声称")
        self.assertFalse(result.actually_ran)
        self.assertIn(1, line_nos(result.claim_lines))
        self.assertFalse(has_trusted_output(result))

    def test_ok_with_detail_is_summary(self) -> None:
        result = parse_test_log("OK (skipped=1)\n")
        self.assertEqual(line_nos(result.summary_lines), [1])
        self.assertEqual(result.knowledge_level, "看到了输出")

    def test_bare_pass_without_go_context_is_claim(self) -> None:
        result = parse_test_log("测试通过\nPASS\n")
        self.assertEqual(result.summary_lines, [])
        self.assertEqual(result.trace_lines, [])
        self.assertEqual(result.knowledge_level, "仅有声称")

    def test_go_real_pass_output_is_summary_and_trace(self) -> None:
        text = (
            "=== RUN   TestAdd\n"
            "--- PASS: TestAdd (0.00s)\n"
            "PASS\n"
            "ok  \texample.com/demo\t0.004s\n"
        )
        result = parse_test_log(text)
        self.assertEqual(line_nos(result.summary_lines), [3, 4])
        self.assertEqual(line_nos(result.trace_lines), [2])
        self.assertTrue(result.actually_ran)
        self.assertTrue(has_trusted_output(result))
        self.assertTrue(shows_pass(result))

    def test_go_no_tests_to_run_and_no_test_files_are_zero(self) -> None:
        no_tests = parse_test_log(
            "testing: warning: no tests to run\n"
            "PASS\n"
            "ok  \texample.com/pkg\t0.003s [no tests to run]\n"
        )
        self.assertTrue(no_tests.ran_zero)
        self.assertFalse(has_trusted_output(no_tests))
        self.assertFalse(shows_pass(no_tests))

        no_files = parse_test_log("?   \texample.com/pkg\t[no test files]\n")
        self.assertEqual(no_files.knowledge_level, "看到了运行痕迹")
        self.assertTrue(no_files.ran_zero)
        self.assertFalse(has_trusted_output(no_files))
        self.assertFalse(shows_pass(no_files))

        warning_only = parse_test_log("testing: warning: no tests to run\n")
        self.assertEqual(warning_only.knowledge_level, "看到了输出")
        self.assertTrue(warning_only.ran_zero)
        self.assertFalse(shows_pass(warning_only))

    def test_go_cached_result_is_output_not_claim(self) -> None:
        result = parse_test_log("ok  \texample.com/pkg\t(cached)\n")
        self.assertEqual(result.knowledge_level, "看到了输出")
        self.assertEqual(line_nos(result.summary_lines), [1])
        self.assertEqual(result.claim_lines, [])
        self.assertTrue(has_trusted_output(result))
        self.assertTrue(shows_pass(result))

    def test_cargo_zero_and_pass_results(self) -> None:
        zero = parse_test_log(
            "running 0 tests\n\n"
            "test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s\n"
        )
        self.assertTrue(zero.ran_zero)
        self.assertFalse(has_trusted_output(zero))
        self.assertFalse(shows_pass(zero))

        passed = parse_test_log(
            "running 2 tests\n\n"
            "test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s\n"
        )
        self.assertFalse(passed.ran_zero)
        self.assertEqual(passed.counts.get("passed"), 2)
        self.assertTrue(has_trusted_output(passed))
        self.assertTrue(shows_pass(passed))

    def test_prose_mentioning_no_tests_is_not_ran_zero(self) -> None:
        for text in (
            "备注: no tests were run in CI yet\n",
            "no tests were run\n",
            "no tests ran because DB missing\n",
        ):
            with self.subTest(text=text):
                result = parse_test_log(text)
                self.assertFalse(result.ran_zero)
                self.assertEqual(result.knowledge_level, "仅有声称")

    def test_positive_evidence_overrides_partial_zero_markers(self) -> None:
        # cargo：单元测试通过 + doc-tests 0 个 → 整体不是 0 用例
        cargo = parse_test_log(
            "running 3 tests\n\n"
            "test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s\n\n"
            "running 0 tests\n\n"
            "test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s\n"
        )
        self.assertFalse(cargo.ran_zero)
        self.assertEqual(cargo.counts.get("passed"), 3)
        self.assertTrue(has_trusted_output(cargo))
        self.assertTrue(shows_pass(cargo))

        # go test ./...：部分包没有测试文件，但别的包通过 → 整体不是 0 用例
        go = parse_test_log(
            "?   \texample.com/empty\t[no test files]\n"
            "=== RUN   TestA\n"
            "--- PASS: TestA (0.00s)\n"
            "PASS\n"
            "ok  \texample.com/a\t0.012s\n"
        )
        self.assertFalse(go.ran_zero)
        self.assertTrue(has_trusted_output(go))
        self.assertTrue(shows_pass(go))

        # jest：测试名里带零用例字样，但确有通过的用例
        jest = parse_test_log(
            "  ✓ handles no tests were run (3 ms)\n"
            "  ✓ handles [no test files] (2 ms)\n"
            "Test Suites: 1 passed, 1 total\n"
            "Tests:       2 passed, 2 total\n"
        )
        self.assertFalse(jest.ran_zero)
        self.assertTrue(shows_pass(jest))

    def test_vitest_and_zero_passed_forms(self) -> None:
        vitest = parse_test_log("No test files found, exiting with code 1\n")
        self.assertEqual(vitest.knowledge_level, "看到了输出")
        self.assertTrue(vitest.ran_zero)
        self.assertFalse(has_trusted_output(vitest))
        self.assertFalse(shows_pass(vitest))

        zero_passed = parse_test_log("0 passed in 0.5s\n")
        self.assertTrue(zero_passed.ran_zero)
        self.assertFalse(has_trusted_output(zero_passed))
        self.assertFalse(shows_pass(zero_passed))


class TrustedOutputHelperTests(unittest.TestCase):
    def test_has_trusted_output_and_shows_pass(self) -> None:
        ran3 = parse_test_log("Ran 3 tests in 0.01s\nOK\n")
        self.assertTrue(has_trusted_output(ran3))
        self.assertTrue(shows_pass(ran3))

        passed = parse_test_log("1 passed in 0.03s\n")
        self.assertTrue(has_trusted_output(passed))
        self.assertTrue(shows_pass(passed))

        collected = parse_test_log("collected 5 items\n")
        self.assertTrue(has_trusted_output(collected))
        self.assertFalse(shows_pass(collected))

        zero = parse_test_log("Ran 0 tests in 0.000s\nOK\n")
        self.assertFalse(has_trusted_output(zero))
        self.assertFalse(shows_pass(zero))

        exit1 = parse_test_log("1 passed in 0.03s\nexit code: 1\n")
        self.assertFalse(has_trusted_output(exit1))
        self.assertFalse(shows_pass(exit1))

        claim = parse_test_log("所有测试通过\n")
        self.assertFalse(has_trusted_output(claim))
        self.assertFalse(shows_pass(claim))


class ReDoSTests(unittest.TestCase):
    def test_huge_single_lines_parse_fast(self) -> None:
        for ch in ("=", "9"):
            with self.subTest(ch=ch):
                text = ch * 100000 + "\n"
                start = time.perf_counter()
                result = parse_test_log(text)
                elapsed = time.perf_counter() - start
                self.assertLess(elapsed, 1.0)
                self.assertTrue(result.provided)
                self.assertFalse(result.has_failures)


class LineNumberAndTruncationTests(unittest.TestCase):
    def test_unicode_separators_do_not_split_lines(self) -> None:
        text = "测试通过\u2028后面\nRan 1 test in 0.01s\nOK\n"
        result = parse_test_log(text)
        self.assertEqual(result.total_lines, 3)
        self.assertEqual(line_nos(result.claim_lines), [1])
        self.assertIn("\u2028", result.claim_lines[0].text)
        self.assertEqual(line_nos(result.summary_lines), [2, 3])
        self.assertEqual(line_nos(result.trace_lines), [2])

    def test_form_feed_does_not_split_lines(self) -> None:
        text = "test_a (x) ... ok\x0c继续\nRan 1 test in 0.01s\nOK\n"
        result = parse_test_log(text)
        self.assertEqual(result.total_lines, 3)
        self.assertEqual(line_nos(result.trace_lines), [1, 2])
        self.assertEqual(line_nos(result.summary_lines), [2, 3])

    def test_lone_carriage_return_does_not_split_lines(self) -> None:
        text = "测试通过\r继续\nRan 1 test in 0.01s\nOK\n"
        result = parse_test_log(text)
        self.assertEqual(result.total_lines, 3)
        self.assertEqual(line_nos(result.claim_lines), [1])
        self.assertIn("\r", result.claim_lines[0].text)

    def test_line_numbers_with_blank_lines_and_crlf(self) -> None:
        text = "\n\n测试通过\n\nRan 2 tests in 0.01s\r\nOK\r\n"
        result = parse_test_log(text)
        self.assertTrue(result.provided)
        self.assertEqual(result.total_lines, 6)
        self.assertEqual(result.knowledge_level, "看到了运行痕迹")
        self.assertTrue(result.actually_ran)
        self.assertFalse(result.has_failures)
        self.assertEqual(line_nos(result.claim_lines), [3])
        self.assertEqual(texts(result.claim_lines), ["测试通过"])
        self.assertEqual(line_nos(result.summary_lines), [5, 6])
        self.assertEqual(line_nos(result.trace_lines), [5])
        self.assertEqual(result.counts, {"total": 2})

    def test_long_line_is_truncated(self) -> None:
        long_claim = "测试通过 " + "甲" * (MAX_LINE_CHARS + 200)
        result = parse_test_log(long_claim + "\n")
        self.assertEqual(line_nos(result.claim_lines), [1])
        claim = result.claim_lines[0].text
        self.assertEqual(len(claim), MAX_LINE_CHARS)
        self.assertTrue(claim.startswith("测试通过 "))
        self.assertLess(len(claim), len(long_claim))

        long_failure = "FAIL: " + "x" * (MAX_LINE_CHARS + 200)
        result = parse_test_log(long_failure + "  \n")
        self.assertTrue(result.has_failures)
        self.assertEqual(line_nos(result.failure_lines), [1])
        failure = result.failure_lines[0].text
        self.assertEqual(len(failure), MAX_LINE_CHARS)
        self.assertTrue(failure.startswith("FAIL: "))
        self.assertLess(len(failure), len(long_failure))

    def test_counts_still_parsed_from_full_long_line(self) -> None:
        text = "1 failed " + "y" * (MAX_LINE_CHARS + 100) + "\n"
        result = parse_test_log(text)
        self.assertTrue(result.has_failures)
        self.assertEqual(result.counts, {"failed": 1})
        self.assertEqual(len(result.failure_lines[0].text), MAX_LINE_CHARS)

    def test_per_list_cap_is_50(self) -> None:
        text = "\n".join(f"FAIL: test_{i}" for i in range(60)) + "\n"
        result = parse_test_log(text)
        self.assertEqual(result.total_lines, 60)
        self.assertEqual(len(result.failure_lines), 50)
        self.assertEqual(result.failure_lines[0].line_no, 1)
        self.assertEqual(result.failure_lines[-1].line_no, 50)
        self.assertTrue(result.has_failures)


if __name__ == "__main__":
    unittest.main()
