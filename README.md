# Bus board: Kindle e-ink departure board for Stillorgan

A jailbroken **Kindle 8** on the wall shows live departures for stop 4460/444 and the
Stillorgan Luas, drawn by a small Python server (Oracle Ubuntu VM,
`http://busboard.egeefes.com:8080`). The Kindle only downloads pictures and sends touches;
all the logic lives in `busboard.py`.

```
┌──────────────────┬───────────────┬──────────────┐
│ 47               │   12 ⁵⁷  min  │  4 ³⁰ˢ stops │
│ Poolbeg St       │               │              │
├──────────────────┼───────────────┼──────────────┤
│ 11               │   ...         │  ...         │
│ Phoenix Park     │               │              │
├──────────────────┼───────────────┼──────────────┤
│ LUAS             │     6 ¹²  min                │   (no stops info: minutes
│ Broombridge (N)  │                              │    get the full width, bigger)
├──────────────────┴──────────────────────────────┤
│ [TFI logo]                          17:12  ▮ 78%│
└─────────────────────────────────────────────────┘
```

## What it shows

| Item | Meaning |
|---|---|
| Big number | minutes to the next bus/tram ("Due" / "Ann" when it's arriving) |
| Small number by it | minutes to the one after |
| Stops + small `30s` | how many stops away the bus is, and how old that GPS fix is (from TFI's bus GPS). With no stops info the minutes take that column too, in bigger digits |
| **?** on the route number | next time is from the timetable, not live |
| **X** over the minutes | that bus is cancelled (still shown) |
| Small **X** / tiny **?** on the small number | same, for the bus after |
| ⚡ | position from a Transit GO rider (only if `transit.go_field` is set, see below) |
| Name under the number | direction; for the Luas, the destination of the next tram, with (N) towards Parnell/Broombridge and (S) towards Brides Glen/Sandyford |
| "No service" (light, on faint diagonal stripes) | nothing due within 99 min. "No data" (no stripes) = that feed couldn't be reached |
| Footer left | TFI logo on live TFI data; Transit logo when Transit's times are in use; text for problems ("stale since 08:55", "timetable only", "! luas", "! old timetable") |
| Footer right | clock, battery (99 % shows as 100 %), lightning bolt when charging, "Charge me" at 20 % |

* Text alternates English ↔ Irish every minute.
* Bottom row: **116** (towards Parnell Sq, 05:00–12:00) when one is due within 60 min, otherwise the **Luas**.

### Touch (Kindle) / mouse (browser preview)
| Gesture | Does |
|---|---|
| Swipe left/right on a row (drag in the browser) | other direction |
| Swipe down on the bottom row (drag down / scroll in the browser) | LUAS/116 ↔ L25 |
| Double-tap a row | connection check (see below) |
| Swipe up/down on 47 → Poolbeg St / 11 → Phoenix Park | arrival time at stop 768 / 878 for 5 s |
| Long-press a bus row (~3 s) | use Transit for that stop for 10 min, any time of day |
| Hold the footer (~3 s) | stop the board and go back to the normal Kindle screen |
| Single tap | redraw now (wakes the board during night sleep) |

A gesture made while an animation is playing runs right after it; only the latest one is kept.

### Connection check (double-tap)
| Double-tap on | Checks |
|---|---|
| the 11 row (either direction) | next 11 towards Phoenix Park to Clonskeagh Road, then the S4 towards UCD |
| the Luas row | whichever of the 47/11 from 444 gets to the Luas first, then the Luas |
| the 47 row | nothing |

The Luas check uses the live Luas forecast only (it lists the next couple of trams), so for a
bus that's still far off it can show the X even though trams are frequent.
If the connecting bus/tram leaves 0–10 min after you arrive (`transfer_max_wait_minutes`),
the minutes box turns inverted (white on black) showing the wait ("5 S4 wait", "1 47 wait") for 5 s
(`transfer_hold_seconds`), then goes back to normal. If it leaves before you arrive or more than
10 min later, an inverted X shows for 2 s instead.
Arrival at the transfer stop uses the bus's live delay; the connection uses live times
where available ("?" = timetable). The transfer stops are found automatically by
`build_static.py` (it prints them); set `from_stop`/`to_stop` in `transfers` to override,
and `walk_minutes` if you need time to walk between stops.

### Arrival time (swipe up/down)
On the 47 and 11 rows (whichever direction they show), a vertical swipe (or scroll / vertical
drag in the browser) shows, inverted, when the next bus reaches
your destination stop, e.g. "08:57 arrives 16 min" with the stop name, for 5 s. It uses
the bus's live delay ("?" = timetable). Set the stops in `etas` in `config.json`
(`line`, `direction`, `stop`, optional `name`); `build_static.py` prints an `ETA` line for each.

### Night sleep (02:00-06:00)
From 02:00 to 06:00 the server makes no API calls and shows a sleep page with just
your logo, centred (`logo.png` next to `busboard.py`, or set `"sleep_logo"` to another image). The Kindle draws it
once, turns Wi-Fi off, and turns it back on at 06:00, which saves a lot of battery. Tap the
screen to wake it for 10 minutes; after that it goes back to sleep.
Change it in `config.json`: `"sleep": {"from": "02:00", "to": "06:00"}` (crossing midnight is
fine, e.g. 23:30-06:00), `"wake_minutes": 10`, or `"sleep": false` to turn it off.

### Weekly timetable update
TFI changes timetables every few weeks, and an old `static.json` makes times fall back to
"?" or go missing. The server rebuilds it by itself once it is 7 days old
(`timetable_refresh_days`), at night during the sleep window: it runs `build_static.py`,
checks the result, keeps the old file as `static.json.prev`, and swaps the new one in with
no restart. If the download or build fails it keeps the old timetable and tries again
3 hours later. `board.json` shows the timetable age and the last error; if it ever gets
older than 14 days the footer shows "! old timetable".
The service user must be able to write in the busboard folder
(`sudo chown -R busboard /opt/busboard`).

### Font
The board uses **Lexend** (in `fonts/`, SIL Open Font License, see `fonts/OFL.txt`).
To change it, put .ttf/.otf files in `fonts/` and set `"font_regular"` and `"font_bold"` in
`config.json` to their file names (or full paths). If the files are missing it falls back to DejaVu Sans.

### 116 (morning, Parnell Sq only)
The bottom row shows the 116 only towards Parnell Sq, only between 05:00 and 12:00, and
only when one is due within 60 minutes; otherwise it shows the Luas. Set per line in
`config.json`: `"hide_directions": [1]` (never show the 2nd direction, swiping won't flip to it)
and `"active_hours": ["05:00-12:00"]`.

### Footer logo
When the board is on live TFI data the footer shows `tfi_logo.png` (put your own copy of the
logo next to `busboard.py`; any size, black on white or transparent works best). Without
that file it just says "TFI". Stale data or a warning shows as text, with no logo.
Wherever the footer would say "Transit" it shows `transit_logo.png` instead (mono).

### Battery
The Kindle reports its battery level with every check-in (read once a minute). The footer
shows a battery icon and percentage next to the clock, with a lightning bolt while charging
and "Charge me" / "Luchtaigh mé" at 20 % or below (`battery_warn_percent`).
Open `http://busboard.egeefes.com:8080/battery` for the current level, a 7-day chart and an
estimate of hours left; `/battery.csv` has the full history (logged every 5 min and on every
change, in `battery.csv` next to `busboard.py`). `board.json` includes it too.

### Animations (Kindle needs FBInk)
| When | Animation |
|---|---|
| Swipe | the row slides left/right into the other direction |
| Swipe down on bottom row | the row slides into LUAS/116 ↔ L25 |
| A bus becomes Due | its minutes roll up into "Due"/"Ann" |
| While the bus is under 3 min away (incl. Due) | the minutes box inverts for 1.5 s, back to normal for 5 s, repeats |
| While the bus is fewer than 3 stops away | the stops box does the same; if both apply they invert together |

The Luas row never inverts. A gesture made while an animation is playing runs right after it (only the latest one is kept, so they never pile up). A touch keeps the board's current language (Irish/English) until that interaction is done.

Slides use FBInk's fast black-and-white `DU` mode and finish with a non-flashing `GL16` redraw (no black blink).
Inverting and going back to normal both flash just that box (`GC16`) so no shadow is left. Tune with `anim_frames` (2), `invert_seconds` (1.5), `normal_seconds` (5) and `transfer_hold_seconds` (5) in `config.json`,
and `FRAME_US` (pause between frames) in `kindle/busboard.sh`. The browser preview plays
the same animations.

After **5 minutes** without a touch it goes back to the default table:
**47 Poolbeg St · 11 Phoenix Park · 116/Luas (Parnell / Broombridge)**. L25 opens on Dundrum.

## Data sources and refresh rates

| What | Source | How often |
|---|---|---|
| Bus arrival times, delays, cancellations | NTA GTFS-Realtime (TripUpdates) | ~every 2 min (1 key), ~1 min (2 keys), ~30 s (4 keys) |
| Bus positions → stops away | NTA GTFS-Realtime (Vehicles) | same as above |
| Bus times (fresher, when available) | Transit app API | weekdays 08:00–12:00, ~1 call / 4 min per stop, plus long-press boosts; each answer is used for 90 s, TFI in between |
| Luas times | Luas Forecasting API | every 61 s |
| Timetable (`static.json`) | NTA GTFS schedule zip (~160 MB) | weekly, automatic (see above) |
| Kindle battery | the Kindle | with each check-in, read once a minute |
| Server redraw | none (calculated locally) | every 10 s |
| Kindle check for changes | none | every 10 s, redraws only the changed rectangles |
| Full flashing refresh (clears ghosting) | none | every 60 redraws (~10 min) |

**Limits:**
* **NTA:** one GTFS-Realtime call per key per 60 s. The server uses each key at most once
  every 61 s, alternating TripUpdates/Vehicles. With one key each feed refreshes ~every 2 min;
  with two keys (`NTA_API_KEY_2`) ~every 1 min; with four (`NTA_API_KEY_2`…`_4`) ~every 30 s.
  Up to 9 keys are read (`NTA_API_KEY_2`…`NTA_API_KEY_9`). A key that gets HTTP 429 waits 85 s. The countdown
  still ticks every minute, because it's calculated from predicted arrival times.
* **Transit (free plan):** 5 calls/min, 1,500/month. Calls are spread over `transit.hours`
  and stop at the monthly cap (usage is in `transit_usage.json`). One call to a stop covers
  every line at that stop.

## Files

| File | What |
|---|---|
| `busboard.py` | the server: fetches data, renders the PNG, serves it over HTTP |
| `build_static.py` | builds `static.json` (your routes/stops from the TFI timetable) |
| `config.json` | stops, directions, Irish names, timings, Transit settings |
| `env.example` | template for `.env` (API keys) |
| `busboard.service` | systemd unit |
| `requirements.txt` | Python packages |
| `kindle/busboard.sh` | Kindle client (download + partial redraw loop) |
| `kindle/touchd` / `touchd.c` | Kindle touch gesture reader (static ARM binary + source) |
| `kindle/busboard.conf` | autostart job (upstart) |
| `kindle/install-autostart.sh` / `uninstall-autostart.sh` | turn autostart on/off |
| `kindle/start.sh` / `stop.sh` | start / stop the board by hand |
| `kindle/kual-extension/busboard/` | KUAL menu (Start, Stop, autostart on/off): copy to `/mnt/us/extensions/` |
| `fonts/` | Lexend Regular/Bold/Light (SIL OFL) |
| `logo.png` | night-sleep page |
| `tfi_logo.png` / `transit_logo.png` | footer logos (TFI's and Transit's own marks, for personal use; if you make the repo public consider leaving them out, the footer then falls back to text) |

HTTP endpoints: `/` (browser preview, upright and clickable), `/board.json` (raw data, data
ages, timetable age, battery), `/battery` (battery page), `/battery.csv`, `/board.png` (Kindle
image), `/landscape.png`, `/update`, `/tile`, `/touch`.

---

## Server setup (Ubuntu, e.g. Oracle Cloud)

```bash
sudo apt update && sudo apt install -y python3-venv fonts-dejavu-core git
sudo git clone https://github.com/<you>/busboard.git /opt/busboard
sudo useradd -r -M -d /opt/busboard busboard && sudo chown -R busboard /opt/busboard
cd /opt/busboard
sudo -u busboard python3 -m venv venv
sudo -u busboard venv/bin/pip install -r requirements.txt
sudo -u busboard cp env.example .env
sudo -u busboard nano .env
```
`.env`:
```
NTA_API_KEY=<primary key from developer.nationaltransport.ie>
TRANSIT_API_KEY=<key from transitapp.com/apis>   # optional
NTA_API_KEY_2=<a second NTA key>                   # optional: doubles the NTA refresh rate
```

Build the timetable slice (prints the trips found per stop/direction):
```bash
sudo -u busboard venv/bin/python build_static.py
```

Fill in Transit stop IDs (uses 2 Transit calls; only exact stop-number matches are written):
```bash
sudo -u busboard sh -c 'set -a; . ./.env; set +a; venv/bin/python busboard.py transit-setup'
```

Test, then run as a service:
```bash
sudo -u busboard sh -c 'set -a; . ./.env; set +a; venv/bin/python busboard.py'   # Ctrl+C to stop
sudo cp busboard.service /etc/systemd/system/
sudo systemctl enable --now busboard
sudo journalctl -u busboard -f        # live log
```

The timetable then refreshes itself every week (no cron needed). Cap the system log so it
can't fill the disk:
```bash
sudo mkdir -p /etc/systemd/journald.conf.d
printf '[Journal]\nSystemMaxUse=200M\n' | sudo tee /etc/systemd/journald.conf.d/size.conf
sudo systemctl restart systemd-journald
```

### Firewall (Oracle Cloud)
1. Oracle console: VCN → subnet → Security List → ingress rule, TCP port 8080
   (ideally source = your home IP `/32`).
2. On the server, Oracle's Ubuntu images use iptables (ufw doesn't apply):
   ```bash
   sudo iptables -I INPUT -p tcp --dport 8080 -j ACCEPT
   sudo apt install -y iptables-persistent && sudo netfilter-persistent save
   ```
3. DNS: Cloudflare A record `busboard` → server IP, **DNS only (grey cloud)**.
   Use `http://busboard.egeefes.com:8080/` with `http://` and the port.

### Updating the server later
```bash
cd /opt/busboard && sudo -u busboard git pull && sudo systemctl restart busboard
```
Your live `config.json` has the Transit stop IDs `transit-setup` filled in. If `git pull`
complains about it, keep yours: `sudo -u busboard git stash && sudo -u busboard git pull && sudo -u busboard git stash pop`.
`.env`, `static.json`, `battery.csv` and the other generated files are ignored by git.

---

## Kindle 8 (firmware 5.12) setup

0. **Settings → Device Options → Device Info**: firmware must be below 5.18.1. Turn on
   **Airplane mode** so it can't update.
1. **Jailbreak (WinterBreak)**: follow kindlemodding.org/jailbreaking/WinterBreak. Extract
   `WinterBreak.tar.gz` on your computer and copy the files to the Kindle (including the hidden
   `.active_content_sandbox` folder on a Mac), eject, open the Kindle Store, allow Wi-Fi, tap
   WinterBreak, and wait for the burst of text. Turn Airplane mode back on.
2. **Hotfix**: kindlemodding.org "Setting Up A Hotfix" (`Update_hotfix_universal.bin`, then
   "Run Hotfix" from the library).
3. **KUAL + MRPI**: kindlemodding.org "Installing KUAL & MRPI" (PEKI version for K5+;
   type `;log mrpi` in the search bar). Needs ~220 MB free.
4. **USBNetwork (SSH)**: NiLuJe's snapshots thread on MobileRead. Put the `install_pw2_and_up`
   `.bin` in `mrpackages`, install from KUAL, enable SSH over Wi-Fi (KUAL menu or
   `/mnt/us/usbnet/etc/config`). Put your public key in `usbnet/etc/authorized_keys`.
   Then `ssh root@<kindle-ip>`.
5. **FBInk** (for partial redraws and animations): USBNetwork already includes it
   (`/mnt/us/usbnet/bin/fbink`), and so does KOReader (`/mnt/us/koreader/fbink`); the script
   finds either automatically. Without FBInk the board still works but redraws the whole screen
   every time.
6. **Install the board**: copy the `kindle` folder to the Kindle's top level as `busboard`
   (→ `/mnt/us/busboard/`). `BASE` in `busboard.sh` is already set to
   `http://busboard.egeefes.com:8080`. Then over SSH:
   ```sh
   chmod +x /mnt/us/busboard/touchd
   nohup sh /mnt/us/busboard/busboard.sh > /tmp/busboard.log 2>&1 &
   ```
   Stop: `sh /mnt/us/busboard/stop.sh`
   **KUAL menu:** `cp -r /mnt/us/busboard/kual-extension/busboard /mnt/us/extensions/`, then
   reopen KUAL → **Bus board** (Start / Stop / autostart on/off).
7. **Start automatically on boot** (once the board works when started by hand):
   ```sh
   sh /mnt/us/busboard/install-autostart.sh
   ```
   After each reboot the board starts by itself about a minute after the home screen appears.
   * **Off switch:** create an empty file named `DISABLE` in the `busboard` folder (over USB,
     from your computer, or `touch /mnt/us/busboard/DISABLE` over SSH), then reboot.
     The Kindle starts normally. Delete the file to turn the board back on.
   * **Remove completely:** `sh /mnt/us/busboard/uninstall-autostart.sh`
   * To use the Kindle normally for a while: `sh /mnt/us/busboard/stop.sh`.
     It comes back at the next reboot.
   * If the board script ever exits on its own, the autostart job restarts it after 15 s.
8. **Orientation / touch**: board upside down → `"rotate": 270` in `config.json`.
   Swipes on the wrong row or direction → watch `journalctl -u busboard -f` while tapping,
   then adjust `touch.swap_xy`, `flip_x`, `flip_y`. Kindle log: `/tmp/busboard.log`.

---

## config.json reference

| Key | Default | Meaning |
|---|---|---|
| `screen` | `[600, 800]` | Kindle resolution in portrait (Kindle 8). PW2: `[758, 1024]`, PW3: `[1072, 1448]` |
| `rotate` | `90` | `90` or `270` depending on which way the Kindle hangs |
| `port` | `8080` | HTTP port |
| `poll_seconds` | `10` | server redraw interval |
| `reset_after_minutes` | `5` | back to default rows after no touch |
| `nta_min_gap_seconds` | `61` | gap between NTA calls (min 60) |
| `nta_backoff_seconds` | `85` | wait after an NTA 429 |
| `luas_refresh_seconds` | `61` | Luas API interval |
| `anim_frames` | `2` | in-between frames per slide/roll animation |
| `pulse_under_stops` | `3` | also invert when the bus is fewer than this many stops away |
| `invert_under_minutes` | `3` | invert the minutes box when the bus is fewer than this many minutes away |
| `invert_seconds` | `1.5` | how long the Due / near box stays inverted |
| `normal_seconds` | `5` | how long it then stays normal before inverting again |
| `lookahead_minutes` | `99` | how far ahead to show departures |
| `rows` | 47, 11, auto[116, LUAS] alt L25 | what each row shows |
| `lines.<n>.default` | `0` | default direction index |
| `lines.<n>.directions[]` | | `en`/`ga` names, `stops` (pole numbers), `match` (headsign words that pick the direction), `transit_stop` |
| `lines.116.active_within_minutes` | `60` | when the 116 replaces the Luas |
| `lines.<n>.hide_directions` | | directions never shown, e.g. `[1]` for the 116's Whitechurch |
| `lines.<n>.active_hours` | | e.g. `["05:00-12:00"]`: the line only shows in these hours |
| `sleep` | `{"from": "02:00", "to": "06:00"}` | night sleep window, or `false` |
| `wake_minutes` | `10` | how long a tap wakes the board at night |
| `timetable_refresh_days` | `7` | automatic timetable rebuild |
| `battery_warn_percent` | `20` | "Charge me" below this |
| `font_regular` / `font_bold` / `font_light` | Lexend | font files in `fonts/` |
| `sleep_logo`, `footer_logo`, `footer_transit_logo` | `logo.png`, `tfi_logo.png`, `transit_logo.png` | images |
| `lines.LUAS.directions[].luas_stop` | `Stillorgan` | name or code; looked up automatically |
| `lines.LUAS.names_ga` | | Irish names for tram destinations |
| `transit.hours` / `weekdays_only` | commute hours, weekdays | when Transit is used automatically |
| `transit.monthly_limit` / `per_minute` | `1500` / `5` | Transit plan limits |
| `transit.boost_minutes` | `10` | long-press duration |
| `transit.max_age_seconds` | `90` | how long a Transit response is used |
| `transit.go_field` | `""` | name of a Transit field marking GO-rider data (none documented; leave empty) |
| `text` | | the en/ga words: Due/Ann, min/nóim, stops/stad, No service/Gan seirbhís |
| `touch` | all false | `swap_xy`, `flip_x`, `flip_y` calibration |

## Troubleshooting

| Symptom | Fix |
|---|---|
| `ModuleNotFoundError: zoneinfo` | Python 3.8: `venv/bin/pip install backports.zoneinfo` |
| `HTTP Error 429` from NTA | too many calls. Make sure only one copy of the server runs; it backs off automatically |
| Stops away shows "–" | bus hasn't left its terminus yet (47 Belarmine, 11 Sandyford are close by), or the position is older than 5 min |
| A direction shows no buses | check the `build_static.py` output; fix `stops` or `match` |
| Page times out | Oracle security list + iptables (see Firewall); use `http://…:8080` |
| Browser forces https on the subdomain | browser/HSTS setting; the raw IP or the Kindle are unaffected |
| Kindle stuck or won't show the normal screen | over USB, create `busboard/DISABLE` and reboot (hold power ~40 s) |
| Transit never used | outside `transit.hours`, monthly cap reached, or `transit_stop` empty (run `transit-setup`) |

## Running unattended for weeks

**Server**
* systemd restarts it if it crashes (`Restart=always`); an internal watchdog exits the
  process if the update loop ever stalls for 3 minutes, so systemd restarts that too.
* Memory stays flat: only the last few images, animations and pulses are kept.
* Timetable refreshes itself weekly at night; if it fails the old `static.json` is kept.
* Disk use stays flat: one timetable backup, the 160 MB download is deleted after each
  rebuild, `battery.csv` is capped at 2 MB, and the journal at 200 MB (see setup).
* **Oracle Always Free:** Oracle may stop "idle" free VMs (CPU under 20% at the 95th
  percentile for 7 days, plus low network use), and this server is that light. To avoid it,
  upgrade the account to Pay As You Go (Always Free resources stay free; set a budget alert),
  or run other work on the VM. Use a **reserved public IP** so the address survives a
  stop/start, and keep the Cloudflare record pointing at it.

**Kindle**
* Autostart restarts the board script if it exits; touchd is restarted if it dies.
* Can't reach the server for 2 min: an "Offline – times may be out of date" bar appears along
  the bottom, inverting stops, and Wi-Fi is restarted every 5 min until it reconnects. Then the
  full board redraws.
* Night sleep: Wi-Fi off between the sleep hours; it wakes at the end of the window or on a tap.
* Every ~10 min it re-applies "keep screen awake", refreshes the offline bar image and keeps
  the log under 1 MB.
* Keep it plugged in, and keep Amazon updates blocked (WinterBreak blocks them; also see
  kindlemodding.org "Disabling OTA Updates"), since an update would reboot it and can
  remove the jailbreak.
