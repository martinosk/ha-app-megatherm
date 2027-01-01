# Megatherm radio messages

Found by listening to one Megatherm RF2012 system. Other systems may differ.

## Radio

- 868.3 MHz, 2-FSK, 38,400 bit/s (26.04 µs per bit). Not encrypted.
  Tuned to 868.25 MHz, the two tones are heard near +12 and +47 kHz.
- Each message starts with the sync word `D391 D391`, followed by the 28 bytes below. Ignore any extra bits at the end.
- Each unit transmits about every 175 seconds, and right after a setpoint change.
  It normally sends three copies, about 0.5 s apart.

## Message from a room unit

Example: 21.6 °C, set to 21.0 °C.

    19 | 0a 00 0a | c1 | 00 d8 | 2a | 18 unknown bytes | crc crc

| Byte | Content |
|---|---|
| 0 | Length, always 25 (`19`) |
| 1-3 | Unit ID |
| 4 | Always `c1` so far. Meaning unknown |
| 5-6 | Room temperature x 10, high byte first. Below zero has not been seen, and is assumed to be two's complement |
| 7 | Setpoint x 2 |
| 8-25 | Meaning unknown. Almost the same in every message from all units. They could identify the heating system |
| 26-27 | Checksum of bytes 0-25: CRC-16/CMS (polynomial `8005`, start `FFFF`, not reflected), high byte first |

Only trust a message with a correct checksum. Damaged messages can contain believable temperatures.
