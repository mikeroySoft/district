"""Tests that kill the cosmic-ray survivors in district/streak.py::first_error and ::_stderr_detail."""

import unittest

from district.streak import first_error

HEADER = "command failed (exit 1); stderr tail:"
NO_PR = "no pull requests found for branch agent/1"
SKIPPED = "triage ok"  # BENIGN: never a candidate
BOUNDARY = "factory.service: Main process exited, code=exited, status=1/FAILURE"
NEUTRAL = "Starting factory pass"
ERROR = "dispatch failed: boom"
TB = "Traceback (most recent call last):"
FRAME = '  File "factory/dispatch.py", line 1, in escalate'
CPE = "subprocess.CalledProcessError: Command '['gh', 'api']' returned non-zero exit status 1."


def pad(n: int, line: str = NEUTRAL) -> list[str]:
    return [line] * n


class TestStandingNoPullRequestPair(unittest.TestCase):
    def test_pair_never_masks_or_hides_an_error_at_any_position(self):
        for a in range(4):
            for b in range(4):
                for c in range(4):
                    with self.subTest(a=a, b=b, c=c):
                        before = pad(a) + [ERROR] + pad(b) + [HEADER, NO_PR] + pad(c)
                        after = pad(a) + [HEADER, NO_PR] + pad(b) + [ERROR] + pad(c)
                        self.assertEqual(first_error(before), ERROR)
                        self.assertEqual(first_error(after), ERROR)

    def test_pair_at_the_very_end_is_still_skipped(self):
        for k in range(1, 6):
            with self.subTest(k=k):
                self.assertEqual(first_error([ERROR, *pad(k), HEADER, NO_PR]), ERROR)


class TestCommandFailedHeader(unittest.TestCase):
    def test_header_takes_its_following_stderr_line(self):
        for k in range(5):
            for m in range(2 * k + 4):
                with self.subTest(k=k, m=m):
                    rows = pad(k, SKIPPED) + [HEADER, "gh: api rate limit"] + pad(m, SKIPPED)
                    self.assertEqual(first_error(rows), f"{HEADER} gh: api rate limit")

    def test_header_never_absorbs_a_skipped_next_line(self):
        for k in range(4):
            for nxt in (BOUNDARY, SKIPPED):
                with self.subTest(k=k, nxt=nxt):
                    self.assertEqual(first_error([*pad(k), HEADER, nxt]), HEADER)

    def test_header_as_the_last_line(self):
        for k in range(4):
            with self.subTest(k=k):
                self.assertEqual(first_error([*pad(k), HEADER]), HEADER)

    def test_header_as_the_last_line_of_a_long_pass(self):
        # Real Tank passes run to hundreds of lines (past CPython's small-int cache).
        self.assertEqual(first_error([*pad(300), HEADER]), HEADER)
        self.assertEqual(first_error([ERROR, *pad(300), HEADER, NO_PR]), ERROR)


class TestRankingAndFrames(unittest.TestCase):
    def test_exception_beats_a_later_hard_error_or_header(self):
        self.assertEqual(first_error([TB, FRAME, "RuntimeError: x", ERROR]), "RuntimeError: x")
        self.assertEqual(first_error([TB, FRAME, "RuntimeError: x", HEADER, "stderr"]), "RuntimeError: x")

    def test_hard_error_beats_a_later_neutral_line(self):
        self.assertEqual(first_error([ERROR, NEUTRAL]), ERROR)

    def test_indented_frames_are_never_candidates(self):
        self.assertEqual(first_error([ERROR, "  error in handler"]), ERROR)

    def test_only_a_leading_space_marks_a_frame(self):
        self.assertEqual(first_error(["a failed: boom"]), "a failed: boom")
        self.assertEqual(first_error([NEUTRAL, " x failed: frame"]), NEUTRAL)


class TestStderrDetail(unittest.TestCase):
    def test_header_stderr_before_the_traceback(self):
        for k in range(5):
            for m in range(4):
                with self.subTest(k=k, m=m):
                    rows = pad(k) + [HEADER, "inner boom stderr"] + pad(m) + [TB, FRAME, CPE]
                    self.assertEqual(first_error(rows), f"{CPE} (stderr: inner boom stderr)")

    def test_repr_stderr_before_the_traceback_is_the_exact_group(self):
        repr_row = "CalledProcessError(1, ['gh', 'api'], '', 'inner repr text')"
        for k in range(5):
            with self.subTest(k=k):
                rows = [repr_row, *pad(k), TB, FRAME, CPE]
                self.assertEqual(first_error(rows), f"{CPE} (stderr: inner repr text)")

    def test_no_detail_when_a_header_directly_precedes_the_traceback(self):
        for k in range(4):
            with self.subTest(k=k):
                self.assertEqual(first_error([*pad(k), HEADER, TB, FRAME, CPE]), CPE)

    def test_detail_is_only_searched_before_the_traceback(self):
        self.assertEqual(first_error([TB, FRAME, CPE, HEADER, "late stderr"]), CPE)
        self.assertEqual(first_error([TB, HEADER, "inner stderr", CPE]), CPE)
        self.assertEqual(first_error([NEUTRAL, TB, HEADER, "inner stderr", CPE]), CPE)

    def test_frame_source_line_is_not_the_detail(self):
        frame = "    raise CalledProcessError(1, cmd, 'frame text')"
        for k in range(4):
            with self.subTest(k=k):
                rows = pad(k) + [HEADER, "real stderr", TB, FRAME, frame, CPE]
                self.assertEqual(first_error(rows), f"{CPE} (stderr: real stderr)")

    def test_detail_without_a_traceback_header_ignores_a_trailing_traceback_row(self):
        rows = [HEADER, "inner stderr", CPE, TB]
        self.assertEqual(first_error(rows), f"{CPE} (stderr: inner stderr)")


if __name__ == "__main__":
    unittest.main()
