"""Decode Megatherm room units from radio samples. Uses only Python and numpy.

    for reading in decode(from_cu8(data)):
        print(reading.unit_id, reading.temperature_c, reading.setpoint_c)

The radio signal and the message are described in docs/message-format.md.
"""
from dataclasses import dataclass

import numpy as np

RATE = 1_000_000             # samples per second that decode() expects
SAMPLES_PER_BIT = RATE / 38_400
SYNC = np.array([int(b) for b in f"{0xD391D391:032b}"], bool)
MESSAGE_BYTES = 28
# Tuned to 868.25 MHz, the units' two tones are heard near +12 and +47 kHz.
CENTRE_HZ = 30_000
OFFSETS_HZ = (CENTRE_HZ, CENTRE_HZ - 20_000, CENTRE_HZ + 20_000)  # for sticks tuned slightly wrong
STEP = 4                     # demodulate the average of every 4 samples: much less work
# Filter for detection: a smooth window around CENTRE_HZ that suppresses other channels
CHANNEL = np.hanning(22)[1:-1] * np.exp(-2j * np.pi * CENTRE_HZ / RATE * np.arange(20))
CHANNEL = (CHANNEL / np.abs(CHANNEL).sum()).astype(np.complex64)
THRESHOLD = 2                # times the noise in the channel
SHORTEST = 5                 # blocks; a message lasts at least 7, weak ones may look shorter
BLOCK = RATE // 1000         # 1 ms, for finding transmissions
WINDOW = 100 * BLOCK         # longest piece demodulated at once
# From the first sync bit to the last message bit, plus one bit of margin
MESSAGE_SAMPLES = int((len(SYNC) + 8 * MESSAGE_BYTES + 1) * SAMPLES_PER_BIT)


@dataclass(frozen=True)
class Reading:
    unit_id: str
    temperature_c: float
    setpoint_c: float
    at_s: float = 0.0        # when the message started, from the first sample
    raw: str = ""            # the message as hex


def from_cu8(data):
    """Convert the USB stick's bytes (I, Q, I, Q, ...) to complex samples."""
    pairs = np.frombuffer(data, np.uint8).astype(np.float32) - 127.5
    return pairs[: len(pairs) // 2 * 2].view(np.complex64)


def crc16_cms(data):
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x8005 if crc & 0x8000 else crc << 1) & 0xFFFF
    return crc


def parse(message, at_s=0.0):
    """Turn the bytes after the sync word into a Reading, or None if damaged or unknown."""
    message = bytes(message[:MESSAGE_BYTES])
    if len(message) < MESSAGE_BYTES or message[0] != 25:
        return None
    if crc16_cms(message[:26]) != int.from_bytes(message[26:], "big"):
        return None
    return Reading(message[1:4].hex(), int.from_bytes(message[5:7], "big", signed=True) / 10,
                   message[7] / 2, at_s, message.hex())


def decode(samples):
    """Return the Readings in complex samples, in the order they were sent."""
    found = {}
    for start, stop in _transmissions(samples):
        length = (stop - start) // STEP * STEP
        piece = samples[start:start + length].reshape(-1, STEP).mean(axis=1)
        for offset in OFFSETS_HZ:
            for position, message in _messages(piece, offset):
                at = start + position * STEP
                # The same message is found at several offsets and in overlapping windows
                if any(abs(at - other) < MESSAGE_SAMPLES // 2 for other in found):
                    continue
                reading = parse(message, round(at / RATE, 4))
                if reading:
                    found[at] = reading
    return [found[at] for at in sorted(found)]


def _transmissions(samples):
    """Yield (start, stop) of the pieces that could hold a message.

    Demodulating is the expensive part, so this keeps other radio traffic away from it.
    """
    blocks = len(samples) // BLOCK
    if not blocks:
        return
    x = samples[: blocks * BLOCK].reshape(-1, len(CHANNEL)) @ CHANNEL
    x = x - x.mean()
    power = (x.real ** 2 + x.imag ** 2).reshape(blocks, -1).mean(axis=1)
    active = np.flatnonzero(power > THRESHOLD * max(np.percentile(power, 20), 0.005))
    for run in _runs(active, 3):
        if run[-1] - run[0] + 1 < SHORTEST:
            continue
        start = max(0, (run[0] - 2) * BLOCK)
        stop = min(len(samples), (run[-1] + 3) * BLOCK)
        # Overlap the windows, so that a message is always whole in one of them
        for at in range(start, max(start + 1, stop - MESSAGE_SAMPLES), WINDOW - 2 * MESSAGE_SAMPLES):
            yield at, min(at + WINDOW, stop)


def _runs(numbers, gap):
    """Split rising numbers wherever they jump by more than gap."""
    return [run for run in np.split(numbers, np.flatnonzero(np.diff(numbers) > gap) + 1) if len(run)]


def _smooth(x, n):
    return np.convolve(x, np.ones(n, np.float32) / n, "same")


def _messages(samples, offset_hz):
    """Yield (position, bytes) wherever the sync word is found.

    The samples and positions are STEP times fewer than those from the stick.
    Everything stays in 32-bit numbers, which halves the work.
    """
    bit_at = np.round(np.arange(len(SYNC) + 8 * MESSAGE_BYTES) * SAMPLES_PER_BIT / STEP).astype(int)
    positions = len(samples) - 1 - bit_at[-1]
    if positions <= 0:
        return
    shift = np.exp(-2j * np.pi * offset_hz * STEP / RATE * np.arange(len(samples))).astype(np.complex64)
    x = _smooth(_smooth(samples * shift, 3), 2)
    freq = _smooth(np.angle(x[1:] * np.conj(x[:-1])), 4)

    # Compare every position with the sync word. Subtracting the mean removes tuning errors.
    seen = np.stack([freq[i:i + positions] for i in bit_at[: len(SYNC)]])
    centred = seen - seen.mean(axis=0)
    want = (SYNC - SYNC.mean()).astype(np.float32)
    match = want @ centred / (np.linalg.norm(centred, axis=0) * np.linalg.norm(want) + 1e-9)
    for run in _runs(np.flatnonzero(match > 0.8), 1):
        # Several neighbouring positions match. Those at the ends read bits at their edges and
        # give wrong messages, which could pass the checksum by chance. Only trust the middle.
        at = run[len(run) // 2]
        # Halfway between the sync word's ones and zeros
        limit = (seen[SYNC, at].mean() + seen[~SYNC, at].mean()) / 2
        bits = freq[at + bit_at[len(SYNC):]] > limit
        yield int(at), np.packbits(bits).tobytes()
