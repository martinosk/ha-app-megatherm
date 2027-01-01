"""Tests for decoder.py. The README says how to run them."""
import unittest

import numpy as np

import decoder
from decoder import RATE, crc16_cms, decode, from_cu8, parse
from signals import UNITS, carrier, clip, message, modulate, noise, quiet


def values(readings):
    return [(r.unit_id, r.temperature_c, r.setpoint_c) for r in readings]


class Messages(unittest.TestCase):
    def test_checksum(self):
        self.assertEqual(crc16_cms(b"123456789"), 0xAEE7)  # the published check value for CRC-16/CMS

    def test_a_message_byte_by_byte(self):
        body = bytes.fromhex("19 0a000a c1 00d8 2a 303132333435363738393a3b3c3d3e3f4041")
        reading = parse(body + crc16_cms(body).to_bytes(2, "big"))
        self.assertEqual(values([reading]), [("0a000a", 21.6, 21.0)])

    def test_values(self):
        # 25.6 degrees and above needs both temperature bytes
        for want in (("0a0001", 20.6, 18.0), ("0a0002", 30.1, 11.5), ("ffffff", -0.5, 5.0)):
            with self.subTest(want):
                self.assertEqual(values([parse(message(*want))]), [want])

    def test_extra_bytes_at_the_end_are_ignored(self):
        self.assertEqual(parse(message() + b"\xd5"), parse(message()))

    def test_every_single_bit_error_is_rejected(self):
        for bit in range(8 * len(message())):
            broken = bytearray(message())
            broken[bit // 8] ^= 1 << bit % 8
            self.assertIsNone(parse(broken), bit)

    def test_other_message_types_are_ignored(self):
        self.assertIsNone(parse(message(kind=41)))

    def test_too_short(self):
        self.assertIsNone(parse(b""))
        self.assertIsNone(parse(message()[:27]))


class Radio(unittest.TestCase):
    def test_bytes_from_the_stick(self):
        for unit in UNITS:
            with self.subTest(unit):
                self.assertEqual(values(decode(from_cu8(clip(unit)))), [(unit, 20.3, 19.5)])

    def test_gaps_shorter_than_15_ms(self):
        rng = np.random.default_rng(1)
        one, two = (modulate(message(unit)) * 30 for unit in UNITS[:2])
        for gap in range(1, 15):
            with self.subTest(gap_ms=gap):
                samples = np.concatenate([noise(20, rng), one, noise(gap, rng), two, noise(20, rng)])
                self.assertEqual([r.unit_id for r in decode(samples)], UNITS[:2])

    def test_long_transmission(self):
        # Longer than one demodulation window: nothing may be lost or repeated at the joints
        rng = np.random.default_rng(1)
        samples = np.concatenate([noise(300, rng), np.tile(modulate(message()) * 30, 40), noise(300, rng)])
        self.assertEqual(len(decode(samples)), 40)

    def test_weak_signal(self):
        rng = np.random.default_rng(1)
        signal = modulate(message())
        for db in (20, 6, 3, 1):
            for _ in range(10):
                with self.subTest(db=db):
                    samples = noise(60, rng)
                    samples[25_000:25_000 + len(signal)] += signal * 10 ** (db / 20)
                    self.assertEqual([r.raw for r in decode(samples)], [message().hex()])

    def test_stick_tuned_slightly_wrong(self):
        rng = np.random.default_rng(1)
        signal = modulate(message()) * 10 ** (1 / 20)
        for error in (-30_000, -15_000, 15_000, 30_000):
            for _ in range(5):
                with self.subTest(error_hz=error):
                    samples = noise(60, rng)
                    samples[25_000:25_000 + len(signal)] += signal
                    shift = np.exp(2j * np.pi * error / RATE * np.arange(len(samples)))
                    self.assertEqual([r.raw for r in decode((samples * shift).astype(np.complex64))], [message().hex()])

    def test_only_the_right_bit_position_is_tried(self):
        # Wrong positions give damaged messages, and about 1 in 65,536 of those passes the checksum
        small = from_cu8(clip()).copy()
        small = small[: len(small) // decoder.STEP * decoder.STEP].reshape(-1, decoder.STEP).mean(axis=1)
        tried = [m.hex() for _, m in decoder._messages(small, decoder.CENTRE_HZ)]
        self.assertEqual([m for m in tried if m.startswith("19")], [message().hex()])

    def test_steady_signal_on_another_channel(self):
        rng = np.random.default_rng(1)
        signal = modulate(message()) * 10 ** (15 / 20)
        for hz in (-300_000, 250_000):
            with self.subTest(hz=hz):
                samples = noise(100, rng) + carrier(100, hz, 10)
                samples[50_000:50_000 + len(signal)] += signal
                self.assertEqual(len(decode(samples)), 1)

    def test_other_traffic_is_not_demodulated(self):
        # Demodulating is the expensive part, and a Raspberry Pi has little to spare
        rng = np.random.default_rng(1)
        other_channel = noise(200, rng)
        other_channel[50_000:150_000] += carrier(100, -110_000, 10)
        short_bursts = noise(200, rng)
        for start in range(20_000, 180_000, 20_000):
            short_bursts[start:start + 3000] += carrier(3, decoder.CENTRE_HZ, 20)
        for name, samples in (("other channel", other_channel), ("short bursts", short_bursts)):
            with self.subTest(name):
                self.assertEqual(list(decoder._transmissions(samples)), [])

    def test_nothing_to_hear(self):
        self.assertEqual(decode(from_cu8(quiet(1))), [])
        self.assertEqual(decode(from_cu8(b"")), [])
