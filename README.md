<p align="center"><img src="stampede/web/logo.svg" width="88" alt=""></p>

<h1 align="center">Stampede</h1>
<p align="center">A small admin page for a Raspberry Pi NAS server.<br>
Watches the WiFi, the NAS share, Nextcloud and the Pi itself, keeps 30 days of history, and has buttons for the usual fixes.</p>

![Overview](docs/overview.png)

## What it watches

| | |
|---|---|
| **Network** | WiFi signal (dBm), link speed, band, every disconnect logged, live traffic, Tailscale state |
| **NAS share** | Mounted / not mounted / **stuck** (a dead CIFS share that would hang `df` is detected with a timeout instead of freezing everything), space used, ping to the NAS, whether its SMB port answers, a hint if the fstab line is missing `nofail,_netdev` |
| **Nextcloud** | Container state, restarts, memory, whether the web page actually answers (and how fast), version, maintenance mode, available updates |
| **Pi** | CPU, temperature, memory, SSD, load, under-voltage / throttling flags, uptime, and whether the last restart was a clean shutdown or a power cut |

**Buttons:** start / stop / restart containers, remount the share (force-remount when it's stuck), check for Nextcloud updates, reboot (type the hostname to confirm).

Everything is graphed over 1 h / 6 h / 24 h / 7 d / 30 d, and changes (WiFi drops, NAS going away, power cuts…) land in an event log.

## How it's built

- **Python standard library only**, plain HTML/CSS/JS page, no internet needed, no build step.
- **Two services.** `stampede-agent` runs as root: it samples every 5 s, writes history to SQLite every 30 s, and carries out the few allowed actions. `stampede-web` runs as an unprivileged `stampede` user behind a locked-down systemd unit. It can only pass a fixed list of requests to the agent over a local socket, so the page itself can't touch the system.
- Login is a PBKDF2-hashed password, rate-limited. The session cookie is HttpOnly and SameSite=Strict, POSTs require a custom header plus an Origin check, and a strict CSP blocks anything from outside.
- `/run/stampede/attention` always holds `ok`, `warn` or `bad` plus the reasons, ready for a status LED.

## Install

On the Pi:

```bash
git clone https://github.com/craykev13/stampede.git
cd stampede
sudo python3 install.py            # asks a few questions, detects your share + Nextcloud
```

Then open `http://<pi-address>:8490`, or the Tailscale address from anywhere.

Optional extras it uses if present: `iw` (WiFi link speed: `sudo apt install iw`), `vcgencmd`, `docker`, `tailscale`.

```bash
sudo python3 install.py --dry-run          # show what it would do
sudo python3 install.py --uninstall        # keeps settings + history
sudo python3 install.py --uninstall --purge
```

Updating: `git pull && sudo python3 install.py` (your settings are kept).

## Maintenance mode

For upgrades that restart NetworkManager (see [raspberrypi/trixie-feedback#137](https://github.com/raspberrypi/trixie-feedback/issues/137): restarting it with a CIFS share mounted over WiFi can freeze the Pi), take the share down first:

```bash
stampede nas prepare      # stop Nextcloud, then unmount the share (normal unmount)
sudo apt full-upgrade
stampede nas online       # mount, check it answers, start Nextcloud, wait for its page
                          # (or just reboot: a reboot ends maintenance mode on its own)
stampede nas detach       # emergency: lazy-unmount a stuck/unreachable share, Nextcloud untouched
stampede nas              # show the current state
```

The same buttons are on the NAS page (Maintenance card, and Emergency detach in its danger zone).

- While maintenance is on, the share being gone and Nextcloud being stopped don't raise alarms. The LED shows slow red ↔ cyan and the graphs show "no data" instead of "down".
- If stopping Nextcloud fails, nothing is unmounted. If the unmount fails (busy, timeout), Nextcloud is started again and you're told what's holding the share.
- If mounting fails on the way back, Nextcloud stays stopped and maintenance stays on.
- It survives an agent restart. A reboot ends it, because fstab and Docker bring everything back at boot.
- After 3 hours (`[thresholds] maintenance_nag_hours`) it reminds you it's still on. Turn the whole feature off with `[actions] maintenance = false`.

## Status LED (optional)

One RGB LED that replaces a plain power LED:

| LED | Meaning |
|---|---|
| solid red | all good |
| red ↔ **blue** | network (WiFi down or very weak, Tailscale) |
| red ↔ **green** | NAS share / LinkStation |
| red ↔ **white** | Nextcloud |
| red ↔ **yellow** | Pi too hot, SSD or memory full |
| red ↔ **magenta** | power (under-voltage, or the last restart was a power cut) |
| slow red ↔ **cyan** | maintenance mode is on (shown even with `show = "bad"`, so you don't forget it) |
| slow red blink | Stampede isn't getting fresh readings |
| off | Pi is off, or still booting |

Three quick flashes mean a real problem. Several problems play one after another, with a solid-red pause between rounds. By default it only flashes for real problems; set `show = "warn"` to include heads-ups too, like weak WiFi or an available update.

**Wiring** (common-cathode RGB LED, one resistor per color leg):

```
physical pin  9  GND      ── LED longest leg (common)
physical pin 11  GPIO 17  ── 220 Ω ── red leg
physical pin 13  GPIO 27  ── 100 Ω ── green leg
physical pin 15  GPIO 22  ── 100 Ω ── blue leg
```

Those four pins sit next to each other in the same row. On an Argon ONE, keep off GPIO 2, 3 and 4 (fan and power button).
If your LED is **common anode** (longest leg to 3.3 V, physical pin 1), set `common_anode = true`.

Then add this to `/etc/stampede/stampede.toml`:

```toml
[led]
enabled = true
```

```bash
sudo systemctl restart stampede-agent
stampede led-test      # cycles red, green, blue, yellow, cyan, magenta, white, off
```

If the colors come out swapped, swap the pin numbers in `[led]`. If it's lit when it should be off, flip `common_anode`. Colors and pins are all settings (`stampede config --example`).

## Command line

Anything that takes a while (installing, maintenance steps, the LED test) shows a progress bar: a bison running down a dusty trail, with each finished step ticked off and timed. In logs or pipes it falls back to plain lines. Set `STAMPEDE_ASCII=1` if your terminal can't show the emoji.

![progress bar](docs/progress.gif)


```bash
stampede status        # the whole picture in the terminal (exit code 0 = all good)
stampede events        # the event log
stampede led-test      # cycle the status LED through every color
stampede nas prepare   # before risky upgrades (see Maintenance mode); online / detach to undo
sudo stampede password # change the admin page password
stampede config        # the settings in use
```

## Settings

`/etc/stampede/stampede.toml`. Every option is listed with its default (`stampede config --example`). Unknown names and wrong types are rejected. After editing, run `sudo systemctl restart stampede-agent stampede-web`.

## Working on the page

```bash
python3 tools/demo.py          # fake Pi with 30 days of made-up history → http://127.0.0.1:8490 (password: demo)
python3 tools/demo.py --bad    # same, with a stuck NAS share
python3 -m unittest discover -s tests
```
