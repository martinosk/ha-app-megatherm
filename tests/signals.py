"""Radio signals for the tests. Everything is made up: units, values and the bytes whose meaning is unknown."""
import numpy as np

from decoder import RATE, crc16_cms

UNITS = [f"0a00{n:02x}" for n in range(1, 12)]


def message(unit="0a0001", temperature=20.3, setpoint=19.5, kind=25):
    """The bytes of a message, with a correct checksum."""
    body = (bytes([kind]) + bytes.fromhex(unit) + b"\xc1" + round(temperature * 10).to_bytes(2, "big", signed=True)
            + bytes([round(setpoint * 2)]) + bytes(range(0x30, 0x42)))
    return body + crc16_cms(body).to_bytes(2, "big")


def modulate(data):
    """A clean radio signal with a power of 1: preamble, sync word and message."""
    bits = np.unpackbits(np.frombuffer(bytes.fromhex("aaaaaaaad391d391") + data, np.uint8))
    bit = (np.arange(int(len(bits) * RATE / 38_400)) * 38_400 / RATE).astype(int)
    tone_hz = np.where(bits[bit] == 1, 47_000, 12_000)
    return np.exp(2j * np.pi * np.cumsum(tone_hz) / RATE).astype(np.complex64)


def noise(ms, rng):
    """Receiver noise with an average power of 1."""
    return rng.normal(0, 0.5 ** 0.5, (round(ms * RATE / 1000), 2)).astype(np.float32).view(np.complex64)[:, 0]


def carrier(ms, hz, db):
    return (10 ** (db / 20) * np.exp(2j * np.pi * hz / RATE * np.arange(ms * 1000))).astype(np.complex64)


def to_cu8(samples):
    """The bytes the USB stick would deliver."""
    return np.clip(np.round(samples.view(np.float32) + 127.5), 0, 255).astype(np.uint8).tobytes()


def quiet(seconds, seed=1):
    return to_cu8(noise(1000 * seconds, np.random.default_rng(seed)))


def clip(unit="0a0001", temperature=20.3, setpoint=19.5):
    """One message with 10 ms of noise on each side, as bytes from the stick."""
    signal = modulate(message(unit, temperature, setpoint)) * 30
    samples = noise(20 + 1000 * len(signal) / RATE, np.random.default_rng(1))
    samples[10_000:10_000 + len(signal)] += signal
    return to_cu8(samples)
