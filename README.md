# octofand

Runs an Octominer chassis (X12 Ultra and relatives) on plain Ubuntu: no reboot
loop, quiet fans driven by temperature, and a useful OLED display. It replaces
what the mining OS did for the chassis's fan controller board.

One Python file, standard library only, talking to the board over USB. It does
not need the vendor's `fan_controller_cli`.

> **Status: not yet run against real hardware.** The protocol was reverse
> engineered from the vendor's tools and firmware, and the logic is tested
> against a simulated board. Follow [First run](#first-run) on one rig before
> rolling it out.

## Why the rig reboots

The fan controller has a hardware watchdog wired to the motherboard's reset
line. The mining OS arms it and feeds it every 5 seconds. The armed state is
stored in the board's EEPROM, so under any other OS the board is still armed,
nothing feeds it, and it resets the motherboard again and again. You do not
need to unplug the board: the watchdog can be switched off, or fed.

Details and evidence: [docs/PROTOCOL.md](docs/PROTOCOL.md).

## First run

Leave the reset cable disconnected (as you have it now) until step 3 passes.

1. Copy this folder to the rig and check the board answers:

       sudo ./octofand.py status

   This only reads. It prints firmware and hardware versions, the watchdog's
   mode and timeouts, temperatures, and each fan channel.

2. Switch the watchdog off and confirm the board agrees:

       sudo ./octofand.py watchdog disable

   It should print `watchdog mode 0`. If it reports another mode, the command
   exits with an error: set `mode = feed` in the config instead.

3. Check fan control by ear, then find which channels have fans:

       sudo ./octofand.py fan all 80
       sudo ./octofand.py sweep

4. Install the service:

       sudo ./install.sh
       journalctl -u octofand -f

5. Reconnect the reset cable and leave the rig idle for longer than its long
   timeout (shown by `status`, typically 25 minutes) to confirm it stays up.

## What the daemon does

- **Watchdog.** `mode = disable` (default) switches it off at start and checks
  the board's reply; it also keeps feeding, so a board that ignores the
  disable is still covered. `mode = feed` keeps the watchdog armed, so a hung
  machine gets reset; with `disable_on_exit = yes` stopping the service does
  not reboot the rig.
- **Fans.** Every 5 seconds it reads the configured sensors, takes the highest
  PWM any curve asks for, and writes it to every channel. Fans speed up at
  once and slow down only after the temperature has fallen by `hysteresis`
  degrees.
- **Fail-safe.** If a required sensor gives no reading for 3 polls, or nothing
  is readable, fans go to `failsafe_pwm` (full speed). On exit the fans are
  set to `exit_pwm` (full speed), because nothing is watching temperatures
  after that.
- **Boot.** `default_pwm` is stored in the board as the startup speed, so the
  rig is quiet from power-on until the daemon starts.
- **Display.** Hostname, IP address, sensor temperatures, intake and outlet
  temperature, fan percentage and RPM.

## Configuration

`/etc/octofand.conf` (created by `install.sh`; `octofand print-config` prints
the defaults). Restart the service after editing.

```ini
[watchdog]
mode = disable          # disable | feed | ignore
short_timeout = 120     # feed mode: seconds without a feed before a reset
long_timeout = 1500     # feed mode: seconds allowed for a reboot
feed_interval = 5
disable_on_exit = yes

[fans]
poll_seconds = 5
min_pwm = 40            # never below this (0-255)
max_pwm = 255
failsafe_pwm = 255
hysteresis = 3
default_pwm = 110       # power-on speed stored in the board; empty = leave alone
exit_pwm = 255          # speed left behind when the daemon stops; empty = leave alone

[oled]
enabled = yes
erase_saved_text = no   # yes once, to remove the mining OS's saved labels
title =                 # first line; defaults to the hostname

[sensor:cpu]
type = hwmon            # hottest temp*_input of the named hwmon drivers
names = coretemp,k10temp,zenpower
curve = 45:40, 60:90, 75:180, 85:255     # temperature:pwm, interpolated

[sensor:gpu]
type = nvidia           # nvidia-smi; or type = command with command = ...
optional = yes          # missing readings do not trigger the fail-safe
curve = 45:40, 60:100, 72:180, 80:255

[sensor:outlet]
type = board            # the fan board's own sensors: 0 intake, 1 outlet
index = 1
optional = yes
curve = 30:40, 40:110, 50:255
```

Defining any `[sensor:…]` section replaces all the default sensors. For AMD
GPUs use `type = hwmon` with `names = amdgpu`. If GPUs are the main heat
source, drop `optional = yes` from the GPU sensor so that losing its reading
triggers the fail-safe.

The default curves are starting points, not measurements from this chassis.
Watch temperatures under your real load and raise them if needed.

## Commands

    octofand status                     board, watchdog, temperatures, fans
    octofand watchdog status|feed|disable
    octofand watchdog set 120 1500      arm it as HiveOS does
    octofand fan all 80                 set PWM 0-255 on all channels (or one)
    octofand sweep                      find which channels have fans
    octofand led 2 3                    LED 2, blink 1 s
    octofand oled -y 3 "hello"          write text; --erase-saved clears stored text
    octofand run [-c FILE]              the daemon

Do not run the daemon and manual `fan` commands together: the daemon
overwrites manual settings at its next poll.

## Things to know

- octofand never sends the board's reset, power or bootloader commands.
- With `mode = feed` and `disable_on_exit = no`, stopping the service means the
  board resets the rig when the timeout runs out.
- Do not run it alongside HiveOS's `octofan` or another fan daemon.
- PSU telemetry and the BME280 climate sensors of newer boards are not read.

## Tests

    python3 -m unittest -v

## Uninstall

    sudo systemctl disable --now octofand
    sudo rm /usr/local/sbin/octofand /etc/systemd/system/octofand.service /etc/octofand.conf
    sudo rm -r /usr/local/share/doc/octofand

The watchdog stays in whatever mode it was left in (off, by default).

## License

[MIT](LICENSE).

## Credits

Protocol worked out for interoperability from the vendor's publicly shipped
tools; no vendor code is included. Not affiliated with Octominer. Prior work:
[octofan-watchdog](https://github.com/mpoletiek/octofan-watchdog) and
[octominer-x12-drivers](https://github.com/Zutfen-LLC/octominer-x12-drivers).
