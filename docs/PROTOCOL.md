# Octominer fan controller: USB protocol

The board is an ATmega324PB running V-USB, on USB as `16c0:05dc`, manufacturer
`info@octominer.com`, product `Fan-Controller`. (`16c0:05dc` is a shared id; match
the strings too.) In its bootloader it appears as `www.fischl.de` / `USBasp`.

## Where this comes from

| Source | What it established |
|---|---|
| `fan_controller_cli` from HiveOS (sha256 `0db34fe6…f309d`, dynamic, libusb-0.1) | every request the mining OS sends, and how replies are decoded |
| `fan_controller_cli` as shipped on an X12 Ultra (static build, CLI 3.1) | the same, plus hw 1.2 = 12 fan channels and the newer requests |
| `firmware_09.hex` (board firmware for hw 0.9, from HiveOS) | what the board *does* with the watchdog requests |
| HiveOS `octofan` and `watchdog-octofan` scripts | how the mining OS uses the CLI |
| Community reports ([octofan-watchdog], [octominer-x12-drivers]) | behaviour seen on real X12 hardware |

Method: static analysis only; nothing was executed against a board. The two
CLI builds were decompiled with REA and Ghidra 12.2 (see `re/README.md` to
reproduce), which confirmed every row of the request table. The firmware
was read from an `avr-objdump` disassembly only: Ghidra's AVR decompiler did
not produce usable output for it, so the watchdog section has had one reading,
not two. **No request here has been sent to real
hardware by this project yet.** Firmware for hw 1.2 (the X12 Ultra's board,
firmware 3.0) is not published, so firmware behaviour below is observed in the
hw 0.9 image and *inferred* for hw 1.2. Two independent points support the
inference: a status reply captured from a real rig decodes exactly as the
hw 0.9 firmware lays it out, and an X12 owner reports that `-w 0 -v 0`
disables the watchdog, which is what that firmware does.

[octofan-watchdog]: https://github.com/mpoletiek/octofan-watchdog
[octominer-x12-drivers]: https://github.com/Zutfen-LLC/octominer-x12-drivers

## Requests

Every request is a vendor control-IN transfer: `bmRequestType` 0xC0, `wLength`
256, timeout 5 s. Replies are short; multi-byte values are little-endian.

| bRequest | wValue | wIndex | Reply | CLI option |
|---|---|---|---|---|
| 0x00 | 0 | 0 | none | `-s` feed the watchdog |
| 0x01 | 0 | fan | u8 startup PWM | |
| 0x02 | pwm | fan | none | `-d` set startup PWM (EEPROM) |
| 0x03 | 0 | fan | u16 RPM | |
| 0x04 | pwm 0-255 | fan | none | `-f` set PWM |
| 0x05 | 0 off, 1 on, 2 blink 0.1 s, 3 blink 1 s, 4+ blink 3 s | led | none | `-l` |
| 0x06 | 0 | 0 | 9 bytes, see below | watchdog status |
| 0x07 | short timeout, s | `0x6400 + long timeout in minutes` | none | `-w S -v L` |
| 0x08 | 0 | sensor 0-3 | i16 °C (0 intake, 1 outlet per HiveOS) | |
| 0x09 | 0 | fan | u8 current PWM | |
| 0x0A | 0 | 0 | fw×10, hw×10 the firmware targets, bootloader×10, hw×10 actually fitted (newer boards) | |
| 0x0B | 0 | 0 | 10-byte serial | |
| 0x0D | 0 | 0 | none | `-t` measure max RPM (slow) |
| 0x0E | 0 | fan | u16 max RPM | |
| 0x0F | rpm | fan | none | `-m` set max RPM |
| 0x10, 0x12, 0x15 | 0 | psu | PSU telemetry (not decoded here) | |
| 0x13 | 0 | sensor | BME280 climate sensor (newer boards; not decoded here) | |
| 0x14 | 0 | rail 0-3 | i16, × 0.006451613 = volts (newer boards) | |
| 0x11 | `flag<<8 \| char` | `y<<8 \| x` | none | `-o x,y,flag` OLED text |
| 0x91 / 0x92 / 0x93 | | | | reset rig / power rig / enter bootloader. **octofand never sends these.** |

OLED: 20 columns × 8 rows of small text. Flags: 0 small, 1 big (each character
takes two columns), 2 and 3 the same but saved to EEPROM, 4 erases the saved
text (`wValue` 0x0400, `wIndex` 0). One character per request.

Fan channels by hardware byte (reply to 0x0A, second byte): ≤4 → 6, 5-7 → 18,
8-9 → 9, 12 → 12.

The older HiveOS build sends `0x0100 + minutes` as `wIndex` for 0x07; the build
shipped on the X12 Ultra sends `0x6400 + minutes`. The high byte is a retry
budget (below).

## The watchdog (from the hw 0.9 firmware)

State lives in the board's EEPROM at 0x64-0x6C, and request 0x06 returns those
nine bytes verbatim:

| Byte | Meaning |
|---|---|
| 0 | mode: 0 off, 1 waiting with the long timeout, 2 running with the short timeout |
| 1 | tries left before the next motherboard reset |
| 2 | motherboard resets still allowed (set from the high byte of `wIndex`) |
| 3-4 | short timeout in 3 s ticks |
| 5-6 | long timeout in 3 s ticks |
| 7-8 | resets done so far |

A status captured from a real rig, `01 02 5a 28 00 f4 01 5c`, reads: mode 1,
2 tries, 90 of 100 resets left, 120 s, 1500 s, 92 resets.

Behaviour:

- **Feed (0x00)** zeroes the tick counter and restores the tries. It does not
  change the mode.
- **Set (0x07)** first stores mode 0. If the minutes byte is non-zero it stores
  the long timeout and mode 1; if the short timeout is also non-zero it stores
  that and mode 2. So **`wValue` 0 with a zero minutes byte leaves the watchdog
  off**, and because the mode is in EEPROM it stays off across power cycles.
  This is what `fan_controller_cli -w 0 -v 0` sends.
- **On expiry** in mode 2 the board pulses the motherboard reset line, counts
  the reset and drops to mode 1. In mode 1 it keeps resetting on the long
  timeout until the allowed resets run out, then turns itself off.
- Because the mode is persistent, a board last used by a mining OS is still
  armed when another OS boots, with nothing feeding it. That is the reboot
  loop.

Not established: why one rig resets after 25 minutes and another after 30-60
seconds. The stored timeouts differ per board; `octofand status` shows them.

## Fans

- PWM written with 0x04 is not persistent. The startup PWM (0x02) is what the
  fans run at from power-on until software takes over.
- A community report says the fans return to full speed a few minutes after a
  manual write. The cause was not found in this analysis; octofand re-sends
  every channel on every poll, which also covers it.
- On the X12's stock wiring the fans are reported on even channels (0, 2, 4,
  6, 8), with a write to an even channel mirrored to the next odd one. Verify
  per chassis with `octofand sweep`.
