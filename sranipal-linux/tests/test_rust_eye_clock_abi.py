"""Caller-storage and integer-boundary checks for the eye clock C ABI."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import tempfile
import unittest

from sranipal_linux.rust_eye_clock import RustEyeClock
from sranipal_linux.rust_library import default_library


class EyeClockAbiTests(unittest.TestCase):
    def test_c_header_alias_and_error_atomicity(self):
        source = r"""
#include <assert.h>
#include <math.h>
#include <stddef.h>
#include <string.h>
#include "sranipal_eye_clock.h"

int main(void) {
    SrlEyeClockDecision decision = {0};
    assert(sizeof(SrlEyeClockSchedule) == 24);
    assert(sizeof(SrlEyeClockDecision) == 40);
    assert(offsetof(SrlEyeClockDecision, completion_token) == 24);

    /* In-place transition including the maximum representable caller token. */
    assert(srl_eye_clock_begin(&decision.schedule, 2., UINT64_MAX, 1, &decision) == 0);
    assert(decision.due == 1 && decision.schedule.pending_token == UINT64_MAX);
    assert(srl_eye_clock_finish(&decision.schedule, 2, 3., 5., 2, &decision) == 0);
    assert(decision.schedule.pending_attempts == 1 && decision.schedule.next_sync == 8.);
    assert(srl_eye_clock_finish(&decision.schedule, 1, 4., 5., 2, &decision) == 0);
    assert(decision.completion_token == UINT64_MAX && decision.completion_status == 0);
    assert(decision.schedule.pending_token == 0 && decision.schedule.next_sync == 9.);

    SrlEyeClockDecision prior = decision;
    SrlEyeClockSchedule state = {0};
    assert(srl_eye_clock_begin(NULL, 0., 0, 1, &decision) == 1);
    assert(srl_eye_clock_begin(&state, 0., 0, 1, NULL) == 1);
    assert(srl_eye_clock_begin(&state, 0., 0, 2, &decision) == 1);
    assert(srl_eye_clock_finish(&state, 4, 0., 1., 1, &decision) == 1);
    assert(srl_eye_clock_finish(&state, 2, 0., 1., 0, &decision) == 1);
    state.pending_attempts = 1;
    assert(srl_eye_clock_finish(&state, 0, 0., 1., 1, &decision) == 1);
    state.pending_attempts = 0;
    state.has_next_sync = 2;
    assert(srl_eye_clock_begin(&state, 0., 0, 1, &decision) == 1);
    assert(memcmp(&decision, &prior, sizeof(prior)) == 0);
    assert(srl_eye_clock_gate(1, 1, UINT64_MAX - 1000, UINT64_MAX, 1, .001) == 0);
    assert(srl_eye_clock_gate(1, 2, 0, 0, 0, 0.) == -1);
    assert(srl_eye_clock_pump(1, 0, NAN, 1.) == -1);
    return 0;
}
"""
        include = Path(__file__).resolve().parents[1] / 'rust/include'
        with tempfile.TemporaryDirectory() as directory:
            program = Path(directory) / 'clock'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                            '-I', str(include), '-x', 'c', '-', '-x', 'none',
                            str(default_library()), '-o', str(program)],
                           input=source, text=True, check=True, capture_output=True)
            subprocess.run([program], check=True, capture_output=True)

    def test_python_integer_inputs_cannot_wrap_to_other_requests(self):
        clock = RustEyeClock()
        for value in (0, -1, 1 << 64, True):
            with self.subTest(token=value), self.assertRaises(ValueError):
                clock.begin(None, None, 0., value, True)
        for attempts in (-1, 999, 1 << 32, True):
            with self.subTest(attempts=attempts), self.assertRaises(ValueError):
                clock.finish(None, (1, attempts), 'accepted', 0., 1., 1)
        with self.assertRaises(ValueError):
            clock.gate(True, 0, 1 << 64, .001)

    def test_concurrent_callers_receive_their_own_decisions(self):
        clock = RustEyeClock()

        def exchange(token):
            pending, due = clock.begin(100., None, 0., token, True)
            self.assertTrue(due)
            return clock.finish(100., pending, 'not-submitted', 1., 5., 1)

        with ThreadPoolExecutor(max_workers=4) as pool:
            actual = list(pool.map(exchange, range(1, 401)))
        self.assertEqual(actual, [(100., None, (i, 13)) for i in range(1, 401)])
