# Bus board: Kindle e-ink departure board for Stillorgan

A jailbroken **Kindle 8** on the wall shows live departures for stop 4460/444 and the
Stillorgan Luas, drawn by a small Python server (Oracle Ubuntu VM,
`http://busboard.egeefes.com:8080`).

```
┌──────────────────┬───────────────┬──────────────┐
│ 47               │   12 ⁵⁷  min  │  4 ³⁰ˢ stops │
│ Poolbeg St       │               │              │
├──────────────────┼───────────────┼──────────────┤
│ 11               │   ...         │  ...         │
│ Phoenix Park     │               │              │
├──────────────────┼───────────────┼──────────────┤
│ 116 / LUAS       │   ...         │  ...         │
│ Parnell Sq / Broombridge          │              │
├──────────────────┴───────────────┴──────────────┤
│ Transit                                   17:12 │
└─────────────────────────────────────────────────┘
```

## What it shows

| Item | Meaning |
|---|---|
| Big number | minutes to the next bus/tram ("Due" / "Ann" when it's arriving) |
| Small number by it | minutes to the one after |
| Stops + small `30s` | how many stops away the bus is, and how old that GPS fix is (Luas: estimated from minutes) |
| **?** on the route number | next time is from the timetable, not live |
| **X** over the minutes | that bus is cancelled (still shown) |
| Small **X** / tiny **?** on the small number | same, for the bus after |
| ⚡ | position from a Transit GO rider (only if `transit.go_field` is set, see below) |
| Name under the number | direction; for the Luas, the destination of the next tram |
| Footer left | `Transit` when Transit data is in use, otherwise `TFI` (plus warnings) |
| Footer right | clock |

* Text alternates English ↔ Irish every minute.
* Bottom row: **116** when one is due within 60 min, otherwise the **Luas**.

### Touch (Kindle) / mouse (browser preview)
| Gesture | Does |
|---|---|
| Swipe left/right on a row (drag in the browser) | other direction |
| Double-tap the bottom row | LUAS/116 ↔ L25 |
| Long-press a bus row (~0.7 s) | use Transit for that stop for 10 min, any time of day |
| Single tap | redraw now |

After **5 minutes** without a touch it goes back to the default table:
**47 Poolbeg St · 11 Phoenix Park · 116/Luas (Parnell / Broombridge)**. L25 opens on Dundrum.

## Data sources and refresh rates

| What | Source | How often |
|---|---|---|
| Bus arrival times, delays, cancellations | NTA GTFS-Realtime (TripUpdates) | ~every 2 min |
| Bus positions → stops away | NTA GTFS-Realtime (Vehicles) | ~every 2 min |
| Bus times (fresher, when available) | Transit app API | weekdays 07:30–09:30 & 16:30–18:30, ~1 call / 4 min per stop, plus long-press boosts |
| Luas times | Luas Forecasting API | every 2 min |
| Timetable (`static.json`) | NTA GTFS schedule zip (~160 MB) | weekly (cron) |
| Server redraw | none (calculated locally) | every 10 s |
| Kindle check for changes | none | every 10 s, redraws only the changed rectangles |
| Full flashing refresh (clears ghosting) | none | every 60 redraws (~10 min) |

**Limits:**
* **NTA:** one GTFS-Realtime call per key per 60 s. The server makes one call every 61 s,
  alternating TripUpdates/Vehicles, and waits 85 s after an HTTP 429. The countdown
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

HTTP endpoints: `/` (browser preview, upright and clickable), `/board.json` (raw data),
`/board.png` (Kindle image), `/landscape.png`, `/update`, `/tile`, `/touch`.

---

## Server setup (Ubuntu, e.g. Oracle Cloud)

```bash
sudo apt update && sudo apt install -y python3-venv fonts-dejavu-core unzip
sudo useradd -r -m -d /opt/busboard busboard
sudo unzip busboard.zip -d /opt && sudo chown -R busboard /opt/busboard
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

Weekly timetable refresh (`sudo crontab -e`):
```
0 4 * * 1 cd /opt/busboard && sudo -u busboard venv/bin/python build_static.py && systemctl restart busboard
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
Don't overwrite your live `config.json`, because it has the Transit stop IDs `transit-setup`
filled in. Copy only the changed `.py` files, then `sudo systemctl restart busboard`.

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
5. **FBInk** (for no-flash partial redraws): install **KOReader** via MRPI. It includes
   `/mnt/us/koreader/fbink`, which the script finds automatically. Without FBInk the
   board still works but redraws the whole screen every time.
6. **Install the board**: copy the `kindle` folder to the Kindle's top level as `busboard`
   (→ `/mnt/us/busboard/`). `BASE` in `busboard.sh` is already set to
   `http://busboard.egeefes.com:8080`. Then over SSH:
   ```sh
   chmod +x /mnt/us/busboard/touchd
   nohup sh /mnt/us/busboard/busboard.sh > /tmp/busboard.log 2>&1 &
   ```
   Stop: `kill $(cat /tmp/busboard.pid); start lab126_gui`
7. **Start automatically on boot** (once the board works when started by hand):
   ```sh
   sh /mnt/us/busboard/install-autostart.sh
   ```
   After each reboot the board starts by itself about a minute after the home screen appears.
   * **Off switch:** create an empty file named `DISABLE` in the `busboard` folder (over USB,
     from your computer, or `touch /mnt/us/busboard/DISABLE` over SSH), then reboot.
     The Kindle starts normally. Delete the file to turn the board back on.
   * **Remove completely:** `sh /mnt/us/busboard/uninstall-autostart.sh`
   * To use the Kindle normally for a while without rebooting:
     `kill $(cat /tmp/busboard.pid); start lab126_gui`. It comes back at the next reboot.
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
| `luas_refresh_seconds` | `120` | Luas API interval |
| `lookahead_minutes` | `99` | how far ahead to show departures |
| `rows` | 47, 11, auto[116, LUAS] alt L25 | what each row shows |
| `lines.<n>.default` | `0` | default direction index |
| `lines.<n>.directions[]` | | `en`/`ga` names, `stops` (pole numbers), `match` (headsign words that pick the direction), `transit_stop` |
| `lines.116.active_within_minutes` | `60` | when the 116 replaces the Luas |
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
