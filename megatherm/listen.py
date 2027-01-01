#!/usr/bin/env python3
"""Listen to Megatherm room units day and night.

  listen.py run [--options FILE]   listen to the USB stick until stopped, and start again after a failure
  listen.py play FILE.cu8          put a recording through the same code

This program only receives. It never transmits. It writes nothing to disk: samples and readings stay in memory.
"""
import os

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")  # before numpy: more threads only cost memory here

import argparse
import collections
import ctypes
import datetime
import json
import pathlib
import queue
import signal
import subprocess
import sys
import threading
import time

import decoder
from decoder import RATE

OPTIONS = "/data/options.json"    # Home Assistant puts the Configuration page here
FREQ = 868_250_000               # the receiver box says 868.3 MHz. Tuned slightly beside it
GAIN = 38.6

CHUNK_BYTES = 262_144            # what the stick delivers at a time: 131 ms
QUEUE_CHUNKS = 10 * RATE * 2 // CHUNK_BYTES  # at most 10 seconds
OVERLAP = 20 * RATE // 1000      # more than one message, so none is lost between two blocks
SAME_MESSAGE = 3 * RATE // 1000  # closer together than two messages can be

COPIES_END = 1.5                 # seconds; the three copies are 0.5 s apart, and one may be missing
COPIES_LIMIT = 10                # seconds; report by then even if the unit keeps sending

SILENT = 5                       # seconds without samples before the stick is restarted
STUCK = 15                       # seconds the driver may take to stop before the program is restarted
STOP_LIMIT = 5                   # seconds the driver may take when the app is stopped. Home Assistant allows 10 in all
STICK_WORKED = 60                # seconds the stick must have run before its failures are forgotten
LONGEST_WAIT = 300               # seconds between attempts to start the stick
LOST_MS = 10                     # per minute; less than this can be the stick's own clock running fast or slow
HOUR = 3600                      # seconds
DAY = 24 * HOUR
MOST_KEYS = 100                  # different things that are logged once a day, so that a flood cannot fill the log
STUCK_EXIT = 75                  # exit code that says the driver is stuck
WORKED = 600                     # seconds the program must have run before its failures are forgotten

# index: number of the first sample. arrived: steady clock when the last sample came. wall: the same in normal time.
Chunk = collections.namedtuple("Chunk", "index data arrived wall")


def steady():
    """A clock that is never adjusted, so that it can be compared with the stick's."""
    return time.clock_gettime(time.CLOCK_MONOTONIC_RAW)


class Stream:
    """Turn chunks of samples into messages, one second at a time."""

    def __init__(self):
        self.buffer = bytearray()
        self.index = 0           # number of the first sample in the buffer
        self.last = -RATE        # where the last message was

    def feed(self, chunk):
        """Yield (sample number, Reading) for each message, including every copy."""
        if chunk.index != self.index + len(self.buffer) // 2:  # samples are missing
            yield from self.flush()
            self.index = chunk.index
        self.buffer += chunk.data
        while len(self.buffer) >= 2 * (RATE + OVERLAP):
            yield from self._decode(RATE + OVERLAP)
            del self.buffer[:2 * RATE]
            self.index += RATE

    def flush(self):
        """Decode what is left, before a gap or at the end."""
        yield from self._decode(len(self.buffer) // 2)
        self.index += len(self.buffer) // 2
        self.buffer.clear()

    def _decode(self, count):
        for reading in decoder.decode(decoder.from_cu8(bytes(self.buffer[:2 * count]))):
            at = self.index + round(reading.at_s * RATE)
            if at - self.last > SAME_MESSAGE:  # not already found in the overlap
                self.last = at
                yield at, reading


class Copies:
    """Combine the copies of each message into one."""

    def __init__(self):
        self.units = {}          # unit ID: [(seconds, (temperature, setpoint)), ...]

    def add(self, at, reading):
        self.units.setdefault(reading.unit_id, []).append((at, (reading.temperature_c, reading.setpoint_c)))

    def finished(self, now=float("inf")):
        """Yield (seconds, unit ID, values) for units that have stopped sending. Values is None if copies disagree."""
        for unit, copies in list(self.units.items()):
            if now - copies[-1][0] < COPIES_END and now - copies[0][0] < COPIES_LIMIT:
                continue
            del self.units[unit]
            count = collections.Counter(values for _, values in copies)
            # The latest that two copies agree on: the setpoint may have been changed twice in a row
            agreed = [c for c in copies if count[c[1]] >= 2 or len(copies) == 1]
            at, values = agreed[-1] if agreed else (copies[-1][0], None)
            yield at, unit, values


class LostSamples:
    """Compare the number of samples with the clock.

    Chunks can arrive late but never early, so the least delayed chunk of each minute shows the true
    distance between the two. If that distance grows from one minute to the next, samples are missing.
    """

    def __init__(self):
        self.restart()

    def restart(self):
        self.previous = self.least = self.minute_start = None

    def add(self, chunk):
        """Return how many ms the samples have fallen behind, once a minute. Otherwise None."""
        behind = chunk.arrived - (chunk.index + len(chunk.data) // 2) / RATE
        if self.minute_start is None:
            self.minute_start, self.least = chunk.arrived, behind
        self.least = min(self.least, behind)
        if chunk.arrived - self.minute_start < 60:
            return None
        change = None if self.previous is None else 1000 * (self.least - self.previous)
        self.previous, self.minute_start, self.least = self.least, chunk.arrived, behind
        return change


class Log:
    """Lines on the screen, which Home Assistant shows as the app's log.

    Home Assistant also saves them on its disk, often a memory card that wears out. Keep them few.
    """

    def __init__(self, debug=False, quiet=False, clock=steady):
        self.show_debug, self.quiet, self.clock = debug, quiet, clock
        self.written = {}        # key: when it was last written

    def write(self, text, wall=None):
        when = datetime.datetime.fromtimestamp(wall or time.time()).astimezone().isoformat(" ", "seconds")
        print(when, text, flush=True)

    def debug(self, text, wall=None):
        if self.show_debug:
            self.write(text, wall)

    def note(self, text, wall=None):
        """Write what is only worth knowing the first time, not each time a failing program is restarted."""
        if self.quiet:
            self.debug(text, wall)
        else:
            self.write(text, wall)

    def once_a_day(self, key, text, wall=None):
        now = self.clock()
        self.written = {k: t for k, t in self.written.items() if now - t < DAY}
        if key in self.written or len(self.written) >= MOST_KEYS:
            self.debug(text, wall)
        else:
            self.written[key] = now
            self.note(text, wall)


class Trouble:
    """Log when the stick fails and when it works again, at most once an hour if it keeps doing both."""

    def __init__(self, log, told_at=float("-inf")):
        self.log, self.told_at = log, told_at
        self.failed_at = None    # when it failed, or None while it works
        self.told = False        # whether the log says so

    def failed(self, at, problem):
        self.log.debug(f"USB stick: {problem}")
        if self.failed_at is None:
            self.problem = problem  # what follows is often only a consequence
        self.failed_at = at

    def tell(self, now):
        """An outage that is not logged at once, because there was one recently, is logged if it lasts."""
        if self.failed_at is not None and not self.told and now - self.told_at >= HOUR:
            self.told, self.told_at = True, now
            self.log.write(f"USB stick: {self.problem}. Trying again until it works")

    def worked(self, at):
        """Samples came at this time. They can be from before the failure."""
        if self.failed_at is not None and at > self.failed_at:
            if self.told:
                self.log.write("USB stick: works again")
            self.failed_at, self.told = None, False


class Summary:
    """Readings, longest silence and lost samples since the last summary. Times are from the steady clock."""

    def __init__(self, units, now):
        self.units = units
        self.last = dict.fromkeys(units, now)
        self.restart(now)

    def restart(self, now):
        """Start a new period. A silence that has begun continues into it."""
        self.start, self.lost_s = now, 0.0
        self.count = dict.fromkeys(self.units, 0)
        self.longest = dict.fromkeys(self.units, 0.0)

    def heard(self, unit, at):
        self.count[unit] += 1
        self.longest[unit] = max(self.longest[unit], at - self.last[unit])
        self.last[unit] = at

    def lines(self, now):
        yield f"Summary of the last {(now - self.start) / 3600:.1f} hours. Lost samples: " + (
            f"{self.lost_s:.2f} s" if self.lost_s else "none")
        for unit, name in self.units.items():
            silence = max(self.longest[unit], now - self.last[unit])
            yield f"  {name}: {self.count[unit]} readings, longest silence {silence / 60:.1f} minutes"


class Listener:
    """From chunks of samples to readings."""

    def __init__(self, units, log, summary):
        self.units, self.log, self.summary = units, log, summary
        self.stream, self.copies, self.lost = Stream(), Copies(), LostSamples()
        self.chunk = None
        self.started = summary.start
        self.counted = 0.0       # seconds of the current outage that are already counted as lost
        self.heard = set()       # listed units heard since the program started

    def feed(self, chunk):
        seconds = len(chunk.data) / 2 / RATE
        if self.chunk:
            gap = chunk.index / RATE - self._end()
        else:
            gap = chunk.arrived - seconds - self.started
            gap = gap if gap > SILENT else 0  # it always takes a moment to start
        if gap:
            self.flush()
            self.lost.restart()
            self.lose(gap - self.counted)
        self.counted = 0.0
        self._messages(self.stream.feed(chunk))
        self.chunk = chunk
        behind = self.lost.add(chunk)
        if behind is not None and behind > LOST_MS:
            self.lose(behind / 1000)
        # Only what is decoded counts as heard, or copies still in the buffer would be missed
        self.report(self.stream.index / RATE)

    def flush(self):
        """Report everything heard so far, before a gap or at the end."""
        self._messages(self.stream.flush())
        self.report()

    def nothing_came(self, now):
        """Handle an outage that is still going on."""
        silence = now - (self.chunk.arrived if self.chunk else self.started)
        if silence > SILENT:
            self.flush()
            self.lose(silence - self.counted)
            self.counted = silence

    def lose(self, seconds):
        if seconds > 0:
            self.summary.lost_s += seconds
            if not self.counted:
                self.log.once_a_day("lost", "Samples were lost. The daily summary shows how much")

    def _end(self):
        """When the last chunk ended, in seconds from the first sample."""
        return (self.chunk.index + len(self.chunk.data) // 2) / RATE

    def _messages(self, messages):
        for at, reading in messages:
            self.report(at / RATE)
            self.copies.add(at / RATE, reading)

    def report(self, now=float("inf")):
        for at_s, unit, values in self.copies.finished(now):
            ago = self._end() - at_s
            wall = self.chunk.wall - ago
            name = self.units.get(unit)
            if values is None:
                self.log.debug(f"Ignored {name or unit}: the copies disagree", wall)
                continue
            text = f"{values[0]} \N{DEGREE SIGN}C, set to {values[1]} \N{DEGREE SIGN}C"
            if name is None:
                self.log.once_a_day(unit, f"Unit {unit} is not on the Configuration page: {text}", wall)
                continue
            self.summary.heard(unit, self.chunk.arrived - ago)
            if unit in self.heard:
                self.log.debug(f"{name}: {text}", wall)
            else:
                self.heard.add(unit)
                self.log.note(f"{name}: {text}", wall)


class Driver:
    """The few functions we need from librtlsdr."""

    CALLBACK = ctypes.CFUNCTYPE(None, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_uint32, ctypes.c_void_p)

    def __init__(self, debug=False):
        for name in ("librtlsdr.so.0", "librtlsdr.so.2", "librtlsdr.so"):
            try:
                self.lib = ctypes.CDLL(name)
                break
            except OSError:
                pass
        else:
            sys.exit("The driver librtlsdr is not installed")
        self.lib.rtlsdr_read_async.argtypes = [
            ctypes.c_void_p, self.CALLBACK, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]
        self.device = None
        self.lock = threading.Lock()  # so that a device is never stopped after it was closed
        if not debug:
            # The driver writes several lines each time it starts. Keep Python's own errors.
            sys.stderr = os.fdopen(os.dup(2), "w", buffering=1)
            os.dup2(os.open(os.devnull, os.O_WRONLY), 2)

    def _call(self, name, *args):
        result = getattr(self.lib, "rtlsdr_" + name)(self.device, *args)
        if result < 0:
            raise OSError(f"{name} failed ({result})")

    def open(self):
        device = ctypes.c_void_p()
        if self.lib.rtlsdr_open(ctypes.byref(device), ctypes.c_uint32(0)) < 0:
            raise OSError("no stick found, or it is busy")
        self.device = device
        self._call("set_sample_rate", ctypes.c_uint32(RATE))
        self._call("set_center_freq", ctypes.c_uint32(FREQ))
        self._call("set_tuner_gain_mode", 1)
        self._call("set_tuner_gain", round(GAIN * 10))
        self._call("reset_buffer")

    def read(self, on_data):
        """Call on_data(bytes) for each chunk until stopped or unplugged."""
        callback = self.CALLBACK(lambda data, size, _: on_data(ctypes.string_at(data, size)))
        self._call("read_async", callback, None, 0, CHUNK_BYTES)

    def stop(self):
        with self.lock:
            if self.device:
                self.lib.rtlsdr_cancel_async(self.device)

    def close(self):
        with self.lock:
            device, self.device = self.device, None
        if device:
            self.lib.rtlsdr_close(device)


class Stick(threading.Thread):
    """Keep the stick running and put its samples in a queue."""

    def __init__(self, driver):
        super().__init__(daemon=True)
        self.driver = driver
        self.queue = queue.Queue(QUEUE_CHUNKS)
        self.problems = queue.SimpleQueue()  # (when, text)
        self.stopping = threading.Event()
        self.attempt = 0         # failed attempts in a row
        self.alive_at = None     # when samples last came, or None while waiting to try again
        self.stopped_at = None   # when a silent stick was asked to stop
        self.index = 0           # number of the next sample
        self.ended_at = steady() # when the sample before it came

    def run(self):
        while not self.stopping.is_set():
            self.alive_at = opened_at = steady()
            self.receiving = False
            try:
                self.driver.open()
                if not self.stopping.is_set():
                    self.driver.read(self._receive)
                problem = "it stopped sending samples"
            except OSError as e:
                problem = str(e)
            if self.receiving and self.alive_at - opened_at > STICK_WORKED:
                self.attempt = 0
            if not self.stopping.is_set():
                self.problems.put((steady(), problem))
            self.alive_at = steady()  # closing can get stuck too
            self.driver.close()
            self.alive_at = None
            wait = restart_wait(self.attempt)
            self.attempt += 1
            self.stopping.wait(wait)

    def _receive(self, data):
        now = steady()
        count = len(data) // 2
        if not self.receiving:
            # Skip the numbers of the samples missed since last time, so that the gap keeps its real length
            self.receiving = True
            self.index += max(0, round((now - self.ended_at) * RATE) - count)
        try:
            self.queue.put_nowait(Chunk(self.index, data, now, time.time()))
        except queue.Full:
            pass  # the listener sees the gap in the numbers
        self.index += count
        self.alive_at = self.ended_at = now

    def check(self):
        """Restart the stick if it is silent. Return False if it cannot be restarted."""
        alive_at = self.alive_at
        if alive_at is None or steady() - alive_at < SILENT:
            self.stopped_at = None
            return True
        if self.stopped_at is None:
            self.stopped_at = steady()
            self.problems.put((self.stopped_at, f"no samples for {SILENT} s"))
        self.driver.stop()  # every time, in case it had not started reading the first time
        return steady() - self.stopped_at < STUCK

    def stop(self):
        self.stopping.set()
        deadline = steady() + STOP_LIMIT
        while self.is_alive() and steady() < deadline:
            self.driver.stop()
            self.join(0.2)


def restart_wait(attempt):
    return min(LONGEST_WAIT, 2 ** min(attempt, 20))


def health(cpu_s, seconds):
    """One line that shows whether the program itself is healthy."""
    def number(file, name):
        lines = pathlib.Path("/proc/self", file).read_text().splitlines()
        return next(int(line.split()[1]) for line in lines if line.startswith(name + ":"))

    memory, written = number("status", "VmRSS") / 1024, number("io", "write_bytes") / 1e6
    return (f"  This program: {100 * cpu_s / seconds:.1f}% of one processor core, {memory:.0f} MB memory, "
            f"{written:.2f} MB written to disk since it started, not counting this log")


def receive(args):
    """Listen until stopped. Ends with an error if only a fresh start can help."""
    units, debug = load_options(args.options)
    log = Log(debug, args.quiet)
    stick = Stick(Driver(debug))
    summary = Summary(units, steady())
    listener = Listener(units, log, summary)
    trouble = Trouble(log, steady() if args.quiet else float("-inf"))
    stop = stop_on_signal()
    log.note(f"Started version {os.environ.get('APP_VERSION', 'unknown')}. Units on the Configuration page: {len(units)}")
    if not units:
        log.note("Every unit that is heard is shown here once a day. Add yours to the Configuration page")
    cpu = time.process_time()
    stick.start()
    while not stop.is_set():
        try:
            chunk = stick.queue.get(timeout=1)
        except queue.Empty:
            chunk = None
            listener.nothing_came(steady())
        while not stick.problems.empty():
            trouble.failed(*stick.problems.get())
        trouble.tell(steady())
        if chunk:
            trouble.worked(chunk.arrived)
            listener.feed(chunk)
        if not stick.check():
            os._exit(STUCK_EXIT)  # a thread stuck in the driver cannot be ended, and it keeps the stick busy
        now = steady()
        if now - summary.start >= args.summary_every:
            for line in summary.lines(now):
                log.write(line)
            log.write(health(time.process_time() - cpu, now - summary.start))
            cpu = time.process_time()
            summary.restart(now)
    stick.stop()
    listener.flush()
    log.write("Stopped")
    os._exit(0)  # do not wait for a driver that does not stop


def stop_on_signal():
    """Return an event that is set when the program is asked to stop. Only use is_set() in the main thread:
    the signal can arrive while it is inside wait(), and then both would wait for each other."""
    stop = threading.Event()
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, lambda *_: stop.set())
    return stop


def keep_running(command, log, stop):
    """Run the command, and start it again whenever it fails."""
    failures = 0
    told_at = float("-inf")
    quiet = []
    while True:
        started = time.monotonic()
        process = subprocess.Popen(command + quiet)
        while process.poll() is None and not stop.is_set():
            time.sleep(0.2)
        if stop.is_set():
            process.terminate()
            try:
                process.wait(STOP_LIMIT + 3)
            except subprocess.TimeoutExpired:
                process.kill()
            return
        if process.returncode == 0:
            return
        now = time.monotonic()
        if now - started > WORKED:
            failures = 0
        wait = restart_wait(failures)
        failures += 1
        quiet = ["--quiet"]
        if now - told_at >= HOUR:
            told_at, quiet = now, []
            reason = ("the USB stick's driver is stuck" if process.returncode == STUCK_EXIT
                      else f"the program failed ({process.returncode})")
            log.write(f"Starting again, because {reason}. If this goes on, it is logged once an hour")
        while time.monotonic() - now < wait and not stop.is_set():
            time.sleep(0.2)
        if stop.is_set():
            return


def run(args):
    load_options(args.options)  # stop here if they are wrong: trying again would not help
    # A separate process, because a stuck or crashed driver can only be cleared by ending its process
    keep_running([sys.executable, __file__, "receive", "--options", str(args.options),
                  "--summary-every", str(args.summary_every)], Log(), stop_on_signal())


def play(args):
    """Print every message in a recording, in the same way as "radio.py analyse"."""
    def show(messages):
        for at, m in messages:
            print(f"    {at / RATE:8.3f} s  {m.unit_id}  {m.temperature_c:.1f} C  set to {m.setpoint_c:.1f}  {m.raw}")
    stream = Stream()
    index = 0
    with open(args.file, "rb") as f:
        while data := f.read(CHUNK_BYTES):
            show(stream.feed(Chunk(index, data, 0, 0)))
            index += len(data) // 2
    show(stream.flush())


def load_options(path):
    """Return ({unit ID: name}, whether to log every reading)."""
    options = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    units = {}
    for unit in options.get("units", []):
        number = unit["id"].lower()
        if number in units:
            sys.exit(f"Unit {number} is on the Configuration page twice")
        units[number] = unit["name"]
    return units, options.get("log_level") == "debug"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(required=True, metavar="{run,play}")
    for name, function in (("run", run), ("receive", receive)):  # "receive" is what "run" keeps running
        p = sub.add_parser(name)
        p.add_argument("--options", default=OPTIONS, help="JSON file with the units and the log level")
        p.add_argument("--summary-every", type=float, default=DAY, metavar="SECONDS", help="for testing")
        p.add_argument("--quiet", action="store_true", help="do not repeat what was logged before a failure")
        p.set_defaults(run=function)
    p = sub.add_parser("play")
    p.add_argument("file")
    p.set_defaults(run=play)
    args = ap.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
