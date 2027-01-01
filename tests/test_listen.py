"""Tests for listen.py. They never open a real stick. The README says how to run them."""
import argparse
import contextlib
import io
import json
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import listen
import radio
from decoder import RATE, Reading
from listen import DAY, HOUR, Chunk, Copies, Listener, Log, LostSamples, Stick, Stream, Summary, Trouble
from signals import UNITS, clip, quiet

KITCHEN = {"0a0001": "Kitchen"}


def chunks(data, size=listen.CHUNK_BYTES, index=0, late=0.0):
    for at in range(0, len(data), size):
        part = data[at:at + size]
        end = (index + (at + len(part)) // 2) / RATE + late
        yield Chunk(index + at // 2, part, end, end)


class FakeLog(Log):
    def __init__(self, **options):
        super().__init__(clock=lambda: self.now, **options)
        self.now, self.lines = 0, []

    def write(self, text, wall=None):
        self.lines.append(text)
        self.wall = wall


class Streaming(unittest.TestCase):
    def messages(self, parts):
        stream = Stream()
        out = [m for c in parts for m in stream.feed(c)]
        return out + list(stream.flush())

    def test_message_anywhere_around_a_joint_is_found_once(self):
        for ms in range(960, 1040, 4):
            with self.subTest(ms=ms):
                data = quiet(ms / 1000) + clip() + quiet(0.5)
                self.assertEqual([r.unit_id for _, r in self.messages(chunks(data))], ["0a0001"])

    def test_same_as_analyse(self):
        data = b"".join(quiet(0.37, i) + clip(unit) for i, unit in enumerate(UNITS))
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder) / "x_868.25M_1000k.cu8"
            path.write_bytes(data)
            want = [(r.unit_id, r.raw) for r in radio.readings(path)]
        self.assertEqual(len(want), 11)
        self.assertEqual([(r.unit_id, r.raw) for _, r in self.messages(chunks(data))], want)

    def test_missing_samples_do_not_join_unrelated_parts(self):
        before, after = quiet(0.3) + clip("0a0001"), clip("0a0002") + quiet(0.3)
        got = self.messages([*chunks(before), *chunks(after, index=5 * RATE)])
        self.assertEqual([r.unit_id for _, r in got], ["0a0001", "0a0002"])
        self.assertGreaterEqual(got[1][0], 5 * RATE)


class CombiningCopies(unittest.TestCase):
    def result(self, *copies):
        c = Copies()
        for i, values in enumerate(copies):
            c.add(i * 0.5, Reading("0a0001", *values))
        return [values for _, _, values in c.finished()]

    def test_agreement(self):
        a, b, c = (20.0, 19.0), (20.0, 19.5), (20.0, 5.0)
        for copies, want in (([a, a, a], a), ([a], a), ([a, b, a], a), ([b, a, a], a), ([a, a, b], a),
                             ([a, b], None), ([a, b, c], None), ([a, a, a, b, b, b], b)):
            with self.subTest(copies):
                self.assertEqual(self.result(*copies), [want])

    def test_waits_for_all_copies(self):
        c = Copies()
        c.add(10, Reading("0a0001", 20.0, 19.0))
        self.assertEqual(list(c.finished(11.4)), [])
        self.assertEqual(len(list(c.finished(11.6))), 1)
        self.assertEqual(list(c.finished()), [])

    def test_a_unit_that_keeps_sending_is_still_reported(self):
        c = Copies()
        for i in range(21):
            c.add(i / 2, Reading("0a0001", 20.0, 19.0))
        self.assertEqual(len(list(c.finished(10))), 1)


class Listening(unittest.TestCase):
    def listen(self, parts, units=KITCHEN, log=None, flush=True):
        log = log or FakeLog()
        self.summary = Summary(units, 0)
        self.listener = Listener(units, log, self.summary)
        for c in parts:
            self.listener.feed(c)
        if flush:
            self.listener.flush()
        return log

    def test_three_copies_give_one_reading_with_the_right_time(self):
        log = self.listen(chunks(quiet(1) + (clip() + quiet(0.47)) * 3 + quiet(3)))
        self.assertEqual(log.lines, ["Kitchen: 20.3 \N{DEGREE SIGN}C, set to 19.5 \N{DEGREE SIGN}C"])
        self.assertAlmostEqual(log.wall, 2.01, delta=0.05)
        self.assertEqual(self.summary.count, {"0a0001": 1})
        self.assertAlmostEqual(self.summary.last["0a0001"], 2.01, delta=0.05)

    def test_a_reading_does_not_wait_for_the_next_one(self):
        self.listen(chunks(clip() + quiet(4)), flush=False)
        self.assertEqual(self.summary.count, {"0a0001": 1})

    def test_disagreeing_copies_are_not_a_reading(self):
        log = self.listen(chunks(clip() + quiet(0.5) + clip(setpoint=5) + quiet(3)))
        self.assertEqual((log.lines, self.summary.count), ([], {"0a0001": 0}))

    def test_a_listed_unit_is_logged_the_first_time_only(self):
        twice = clip() + quiet(3) + clip() + quiet(3)
        self.assertEqual(len(self.listen(chunks(twice)).lines), 1)
        self.assertEqual(self.summary.count, {"0a0001": 2})
        self.assertEqual(len(self.listen(chunks(twice), log=FakeLog(debug=True)).lines), 2)

    def test_an_unlisted_unit_is_logged_once_a_day_and_not_counted(self):
        log = FakeLog()
        for log.now in (0, DAY - 1, DAY, DAY + 1):
            self.listen(chunks(clip() + quiet(3)), {}, log)
        self.assertEqual(len(log.lines), 2)
        self.assertIn("0a0001", log.lines[0])
        self.assertIn("20.3", log.lines[0])
        self.assertEqual(self.summary.count, {})

    def test_a_flood_of_units_does_not_fill_the_log(self):
        log = FakeLog()
        for i in range(1000):
            log.once_a_day(i, "x")
        self.assertEqual((len(log.lines), len(log.written)), (listen.MOST_KEYS, listen.MOST_KEYS))
        log.now = DAY
        log.once_a_day("next day", "x")
        self.assertEqual(len(log.lines), listen.MOST_KEYS + 1)

    def test_nothing_is_repeated_after_a_failure(self):
        self.assertEqual(self.listen(chunks(clip() + quiet(3)), log=FakeLog(quiet=True)).lines, [])


class Losing(unittest.TestCase):
    listen = Listening.listen

    def changes(self, lose_at=None, lose=0, ppm=0, jitter=0.0):
        rng = listen.decoder.np.random.default_rng(1)
        lost, size = LostSamples(), listen.CHUNK_BYTES // 2
        data, index, extra, out = bytes(2 * size), 0, 0, []
        for i in range(2300):  # 5 minutes
            if i == lose_at:
                extra = lose / RATE
            index += size
            at = index / RATE * (1 + ppm / 1e6) + extra + rng.random() * jitter
            out.append(lost.add(Chunk(index - size, data, at, at)))
        return [x for x in out if x is not None]

    def test_nothing_lost(self):
        got = self.changes(ppm=60, jitter=0.1)
        self.assertGreaterEqual(len(got), 3)
        self.assertLess(max(got), listen.LOST_MS)

    def test_small_loss_is_found_once(self):
        got = self.changes(lose_at=1100, lose=20_000, jitter=0.1)
        self.assertEqual(sum(x > listen.LOST_MS for x in got), 1)

    def test_small_loss_is_in_the_summary(self):
        second = bytes([127, 128]) * RATE
        parts = [c for s in range(190) for c in chunks(second, len(second), s * RATE, 0.05 if s > 90 else 0)]
        log = self.listen(parts)
        self.assertAlmostEqual(self.summary.lost_s, 0.05, places=3)
        self.assertEqual(len(log.lines), 1)

    def test_a_gap_is_in_the_summary(self):
        self.listen([*chunks(quiet(1)), *chunks(quiet(1), index=3 * RATE)])
        self.assertAlmostEqual(self.summary.lost_s, 2, places=3)
        self.listen(chunks(quiet(1)))
        self.assertEqual(self.summary.lost_s, 0)

    def test_an_outage_counts_while_it_lasts_and_only_once(self):
        self.listen(chunks(quiet(1)))
        self.listener.nothing_came(3)
        self.assertEqual(self.summary.lost_s, 0)  # can still be a short delay
        self.listener.nothing_came(11)
        self.assertAlmostEqual(self.summary.lost_s, 10)
        self.listener.nothing_came(21)
        self.assertAlmostEqual(self.summary.lost_s, 20)
        self.summary.restart(21)
        for c in chunks(quiet(1), index=31 * RATE):
            self.listener.feed(c)
        self.assertAlmostEqual(self.summary.lost_s, 10)

    def test_a_stick_that_is_missing_from_the_start(self):
        self.listen([])
        self.listener.nothing_came(60)
        self.assertEqual(self.summary.lost_s, 60)
        for c in chunks(quiet(1), index=100 * RATE):
            self.listener.feed(c)
        self.assertAlmostEqual(self.summary.lost_s, 100)

    def test_a_delay_does_not_split_the_copies(self):
        self.listen(chunks(clip() + quiet(1.2)), flush=False)
        self.listener.nothing_came(3)
        for c in chunks(clip() + quiet(3), index=len(clip() + quiet(1.2)) // 2):
            self.listener.feed(c)
        self.assertEqual(self.summary.count, {"0a0001": 1})


class Troubles(unittest.TestCase):
    def test_every_lasting_outage_is_logged(self):
        log = FakeLog()
        t = Trouble(log)
        t.failed(10, "gone")
        t.tell(10)
        t.tell(11)
        t.worked(9)   # samples from before the failure
        self.assertEqual(len(log.lines), 1)
        t.worked(20)
        self.assertEqual(log.lines[1:], ["USB stick: works again"])
        t.failed(30, "gone again")
        t.tell(30)
        self.assertEqual(len(log.lines), 2)  # too soon after the first
        t.tell(10 + HOUR)
        self.assertIn("gone again", log.lines[2])
        t.worked(20 + HOUR)
        self.assertEqual(len(log.lines), 4)

    def test_a_flapping_stick_does_not_fill_the_log(self):
        log = FakeLog()
        t = Trouble(log)
        for at in range(0, DAY, 60):
            t.failed(at, "gone")
            t.tell(at)
            t.worked(at + 30)
        self.assertEqual(len(log.lines), 48)


class FakeDriver:
    """Each time it is opened it plays the next item, then ends. After the last one it waits until it is stopped."""

    def __init__(self, *plays, stops=True, pause=0.0):
        self.plays, self.stops, self.pause = list(plays), stops, pause
        self.stopped = threading.Event()
        self.opened = self.closed = 0

    def open(self):
        self.opened += 1
        self.stopped.clear()
        if self.plays and self.plays[0] is OSError:
            raise self.plays.pop(0)("no stick")

    def read(self, on_data):
        data = self.plays.pop(0) if self.plays else b""
        for at in range(0, len(data) - listen.CHUNK_BYTES + 1, listen.CHUNK_BYTES):
            on_data(data[at:at + listen.CHUNK_BYTES])
            time.sleep(self.pause)
        if not self.plays:
            self.stopped.wait()

    def stop(self):
        if self.stops:
            self.stopped.set()

    def close(self):
        self.closed += 1


class Sticks(unittest.TestCase):
    def test_waits_longer_each_time_up_to_5_minutes(self):
        waits = [listen.restart_wait(n) for n in range(12)]
        self.assertEqual(waits[:4], [1, 2, 4, 8])
        self.assertEqual(waits[-1], 300)

    def run_stick(self, driver, opened, **const):
        waits = []
        with mock.patch.multiple(listen, restart_wait=lambda n: waits.append(n) or 0.01, **const):
            stick = Stick(driver)
            stick.start()
            deadline = time.monotonic() + 5
            while (driver.opened < opened or driver.plays) and time.monotonic() < deadline:
                time.sleep(0.01)
            stick.stop()
        self.assertFalse(stick.is_alive())
        self.assertEqual(driver.opened, driver.closed)
        return stick, waits

    def test_tries_again_and_drops_when_the_queue_is_full(self):
        data = bytes((listen.QUEUE_CHUNKS + 5) * listen.CHUNK_BYTES)
        stick, waits = self.run_stick(FakeDriver(OSError, OSError, data), 3)
        self.assertEqual(waits[:3], [0, 1, 2])
        self.assertEqual(stick.queue.qsize(), listen.QUEUE_CHUNKS)
        first = stick.queue.get().index
        self.assertEqual(stick.index - first, len(data) // 2)  # the dropped samples have numbers too
        self.assertLessEqual(listen.QUEUE_CHUNKS * listen.CHUNK_BYTES, 10 * RATE * 2)

    def test_failures_are_forgotten_after_it_worked(self):
        data = bytes(2 * listen.CHUNK_BYTES)
        _, waits = self.run_stick(FakeDriver(OSError, data, data, pause=0.02), 3, STICK_WORKED=0.01)
        self.assertEqual(waits[:2], [0, 0])

    def test_a_stopped_or_closed_device_is_left_alone(self):
        driver = object.__new__(listen.Driver)
        driver.lib, driver.device, driver.lock = mock.Mock(), 7, threading.Lock()
        driver.lib.rtlsdr_close.side_effect = lambda _: driver.stop()  # at the worst moment
        driver.close()
        driver.close()
        driver.lib.rtlsdr_close.assert_called_once_with(7)
        driver.lib.rtlsdr_cancel_async.assert_not_called()


class Receiving(unittest.TestCase):
    """The whole program with a fake driver."""

    def receive(self, driver, seconds, summary_every=100, **const):
        stop = threading.Event()
        timer = threading.Timer(seconds, stop.set)
        timer.start()
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as folder:
            options = pathlib.Path(folder) / "options.json"
            options.write_text(json.dumps({"units": [{"id": "0a0001", "name": "Kitchen"}]}))
            with mock.patch.multiple(listen, Driver=lambda debug: driver, stop_on_signal=lambda: stop,
                                     restart_wait=lambda n: 0.3, **const), \
                    mock.patch.object(listen.os, "_exit", side_effect=SystemExit) as leave, \
                    contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
                started = time.monotonic()
                listen.receive(argparse.Namespace(options=options, summary_every=summary_every, quiet=False))
        timer.cancel()
        self.took = time.monotonic() - started
        return out.getvalue(), leave.call_args[0][0]

    def test_goes_on_after_the_stick_was_unplugged(self):
        play = quiet(0.2) + clip() + quiet(3)
        out, code = self.receive(FakeDriver(play, play), 2.6, summary_every=2)
        self.assertEqual(code, 0)
        self.assertEqual(out.count("USB stick: it stopped sending samples"), 1)
        self.assertEqual(out.count("works again"), 1)
        self.assertLess(out.index("it stopped"), out.index("works again"))
        self.assertIn("Lost samples: 0.", out)
        self.assertIn("Kitchen: 2 readings", out)
        self.assertTrue(out.endswith("Stopped\n"))

    def test_a_silent_stick_is_restarted(self):
        driver = FakeDriver(quiet(1))
        out, code = self.receive(driver, 2.5, SILENT=0.5)
        self.assertEqual(code, 0)
        self.assertIn("no samples", out)
        self.assertGreater(driver.opened, 1)

    def test_a_working_stick_is_not_restarted(self):
        driver = FakeDriver(quiet(2), pause=0.13)
        out, _ = self.receive(driver, 1.8, SILENT=0.5)
        self.assertEqual(driver.opened, 1)
        self.assertNotIn("USB stick", out)
        self.assertLess(self.took, 4)  # it is told to stop, not waited for

    def test_a_stuck_driver_ends_the_program(self):
        for stuck_in in ("read", "close"):
            with self.subTest(stuck_in):
                driver = FakeDriver(quiet(1), b"", stops=False) if stuck_in == "close" else FakeDriver(quiet(1), stops=False)
                if stuck_in == "close":
                    driver.close = lambda: time.sleep(20)
                _, code = self.receive(driver, 8, SILENT=0.3, STUCK=1)
                self.assertEqual(code, listen.STUCK_EXIT)
                self.assertLess(self.took, 7)

    def test_stops_in_time_while_the_stick_is_opened_or_stuck(self):
        slow, stuck = FakeDriver(), FakeDriver(stops=False)
        slow.open = lambda: time.sleep(1.5)
        for driver, limit in ((slow, 4), (stuck, 7)):
            out, code = self.receive(driver, 0.3)
            self.assertEqual(code, 0)
            self.assertIn("Stopped", out)
            self.assertLess(self.took, limit)
        self.assertLess(listen.STOP_LIMIT + 3, 10)  # when Home Assistant loses patience


class KeepRunning(unittest.TestCase):
    def keep(self, code, waits=None, **const):
        log = FakeLog()
        with mock.patch.multiple(listen, restart_wait=lambda n: (waits if waits is not None else []).append(n) or 0, **const):
            listen.keep_running([sys.executable, "-c", code], log, threading.Event())
        return log

    def test_starts_again_after_failures_until_it_succeeds(self):
        with tempfile.TemporaryDirectory() as folder:
            code = (f"import os, sys\nn = len(os.listdir({folder!r}))\nif n == 3: sys.exit(0)\n"
                    f"open({folder!r} + '/' + str(n) + ''.join(sys.argv[1:]), 'w')\nos.abort()")
            waits = []
            log = self.keep(code, waits)
            # The first failure is logged, so the program may say that it started. The next ones are quiet.
            self.assertEqual(sorted(p.name for p in pathlib.Path(folder).iterdir()), ["0", "1", "2--quiet"])
        self.assertEqual(len(log.lines), 1)
        self.assertEqual(waits, [0, 1, 2])

    def test_failures_are_forgotten_after_it_worked(self):
        with tempfile.TemporaryDirectory() as folder:
            code = (f"import os, sys\nn = len(os.listdir({folder!r}))\nif n == 2: sys.exit(0)\n"
                    f"open({folder!r} + '/' + str(n), 'w')\nsys.exit({listen.STUCK_EXIT})")
            waits = []
            log = self.keep(code, waits, WORKED=0)
        self.assertEqual(waits, [0, 0])
        self.assertIn("driver is stuck", log.lines[0])

    def test_wrong_options_are_not_tried_again(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(listen, "keep_running") as keep:
            options = pathlib.Path(folder) / "options.json"
            options.write_text(json.dumps({"units": [{"id": "0a0001", "name": "A"}, {"id": "0A0001", "name": "B"}]}))
            with self.assertRaises(SystemExit):
                listen.run(argparse.Namespace(options=options, summary_every=DAY))
        keep.assert_not_called()


class Summaries(unittest.TestCase):
    def test_silence_includes_the_start_the_end_and_the_day_before(self):
        s = Summary({"a": "A", "b": "B"}, 0)
        for at in (120, 1320, 1400):
            s.heard("a", at)
        lines = list(s.lines(1500))
        self.assertIn("none", lines[0])
        self.assertEqual(lines[1:], ["  A: 3 readings, longest silence 20.0 minutes",
                                     "  B: 0 readings, longest silence 25.0 minutes"])
        s.restart(1500)
        s.lost_s = 1.5
        s.heard("a", 1580)
        lines = list(s.lines(1600))
        self.assertIn("1.50 s", lines[0])
        self.assertEqual(lines[1], "  A: 1 readings, longest silence 3.0 minutes")


class Options(unittest.TestCase):
    def test_options(self):
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder) / "options.json"
            for level in ("info", "debug"):
                path.write_text(json.dumps({"units": [{"id": "0A00FF", "name": "K\u00f8kken"}], "log_level": level}))
                self.assertEqual(listen.load_options(path), ({"0a00ff": "K\u00f8kken"}, level == "debug"))


class Playing(unittest.TestCase):
    def test_play(self):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(out):
            path = pathlib.Path(folder) / "x.cu8"
            path.write_bytes(clip())
            listen.play(argparse.Namespace(file=path))
        self.assertIn("0a0001  20.3 C  set to 19.5", out.getvalue())
