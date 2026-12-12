#!/bin/sh
# Bus board client for a jailbroken Kindle.
# - every 10 s asks the server what changed; redraws only the changed rectangles
#   (no flash), does a full flashing refresh every FULL_EVERY redraws to clear ghosting
# - touchd turns taps/swipes into requests: swipe a row = change direction,
#   double-tap the bottom row = toggle LUAS/116 <-> L25, single tap = refresh now,
#   long press a bus row = use Transit for that stop for 10 min
#
# Normally started at boot by /etc/upstart/busboard.conf (install-autostart.sh),
# which also restarts it if it ever exits.
# Start by hand:  nohup sh /mnt/us/busboard/busboard.sh > /tmp/busboard.log 2>&1 &
# Pause (until reboot) and get the normal Kindle back:  sh /mnt/us/busboard/stop.sh

export PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH

BASE="http://busboard.egeefes.com:8080"   # your server
INTERVAL=10
FULL_EVERY=60
FRAME_US=120000     # pause between animation frames (microseconds)
DIR=/mnt/us/busboard

FBINK=""
for f in fbink /usr/bin/fbink /mnt/us/usbnet/bin/fbink /mnt/us/libkh/bin/fbink /mnt/us/koreader/fbink "$DIR/fbink"; do
    command -v "$f" >/dev/null 2>&1 && { FBINK=$(command -v "$f"); break; }
done
[ -z "$FBINK" ] && echo "FBInk not found - using eips, full-screen redraws only"

echo $$ > /tmp/busboard.pid
rmdir /tmp/bb.lock 2>/dev/null          # stale lock from a previous run
rm -f /tmp/bb.failsince /tmp/bb.offline /tmp/busboard.stop /tmp/bb.sleep /tmp/bb.asleep /tmp/bb.wake
echo 0 > /tmp/bb.lastkick
echo -1 > /tmp/bb.ver
echo 0 > /tmp/bb.count
echo -1 > /tmp/bb.anim
: > /tmp/bb.pulses; rm -f /tmp/bbp.*.png /tmp/bbs.*

cleanup() { kill $TOUCH_PID $WORKER_PID 2>/dev/null; killall touchd 2>/dev/null; rmdir /tmp/bb.lock 2>/dev/null
            start lab126_gui 2>/dev/null; exit 0; }
trap cleanup INT TERM

# Stop the Kindle UI so it doesn't draw over us; keep the screen on.
stop lab126_gui 2>/dev/null || /etc/init.d/framework stop 2>/dev/null
lipc-set-prop com.lab126.powerd preventScreenSaver 1 2>/dev/null

lock()   { while ! mkdir /tmp/bb.lock 2>/dev/null; do sleep 1; done; }
unlock() { rmdir /tmp/bb.lock 2>/dev/null; }

draw() {   # draw FILE X Y FLASH   (FLASH: 1 = flash-clean, 0 = greyscale GL16, no flash)
    if [ -n "$FBINK" ]; then
        if [ "$4" = 1 ]; then "$FBINK" -q -f -W GC16 -g file="$1",x="$2",y="$3"
        else "$FBINK" -q -W GL16 -g file="$1",x="$2",y="$3"; fi
    elif [ "$4" = 1 ]; then eips -f -g "$1"
    else eips -g "$1"; fi
}

full() {   # full VERSION FLASH
    wget -q -T 10 -O /tmp/bb.png "$BASE/board.png?v=$1" || return 1
    draw /tmp/bb.png 0 0 "$2"
}

# play_anims REPLYFILE : download every frame first, then play them back to back
play_anims() {
    [ -n "$FBINK" ] || return
    grep -q '^anim ' "$1" || return
    awk '/^anim /{id=$2} /^f /{print id, $2, $3, $4, $5, $6, $7, $8}' "$1" > /tmp/bb.frames
    while read -r ID I X Y W H WAVE US; do
        wget -q -T 5 -O "/tmp/bb.f$ID.$I.png" "$BASE/frame?id=$ID&i=$I" || return
    done < /tmp/bb.frames
    while read -r ID I X Y W H WAVE US; do
        if [ "$WAVE" = AUTO ]; then
            "$FBINK" -q -g file="/tmp/bb.f$ID.$I.png",x="$X",y="$Y"
        elif [ "$WAVE" = FLASH ]; then             # into/out of inverted: flash this area clean
            "$FBINK" -q -f -W GC16 -g file="/tmp/bb.f$ID.$I.png",x="$X",y="$Y"
            [ "${US:-0}" -gt 0 ] 2>/dev/null && { usleep "$US" 2>/dev/null || sleep $((US / 1000000)); }
        elif [ "$WAVE" = GC16 ]; then              # clean final frame (no flash)
            "$FBINK" -q -W GL16 -g file="/tmp/bb.f$ID.$I.png",x="$X",y="$Y"
        else
            "$FBINK" -q -W "$WAVE" -g file="/tmp/bb.f$ID.$I.png",x="$X",y="$Y"
            [ "${US:-0}" -gt "$FRAME_US" ] 2>/dev/null || US=$FRAME_US
            usleep "$US" 2>/dev/null || sleep 1
        fi
    done < /tmp/bb.frames
    rm -f /tmp/bb.f*.png
}

# update_pulses REPLYFILE : fetch frames for new pulses, drop old ones
update_pulses() {
    grep '^pulse ' "$1" > /tmp/bb.pulses.new 2>/dev/null
    if [ -n "$FBINK" ]; then
        while read -r _ KEY PN X Y W H US PH P; do
            j=0
            while [ $j -lt "$PN" ]; do
                [ -s "/tmp/bbp.$KEY.$j.png" ] || wget -q -T 5 -O "/tmp/bbp.$KEY.$j.png" "$BASE/pframe?key=$KEY&i=$j"
                j=$((j + 1))
            done
        done < /tmp/bb.pulses.new
    fi
    mv /tmp/bb.pulses.new /tmp/bb.pulses
    for f in /tmp/bbp.*.png; do
        [ -e "$f" ] || continue
        k=${f#/tmp/bbp.}; k=${k%%.*}
        grep -q " $k " /tmp/bb.pulses || rm -f "$f" "/tmp/bbs.$k"
    done
}

# unpulse : put every inverted box back to normal before something else is drawn
unpulse() {
    [ -s /tmp/bb.pulses ] && [ -n "$FBINK" ] || return
    while read -r _ KEY PN X Y W H _US PH P; do
        L=$((PN - 1))
        S=$(cat "/tmp/bbs.$KEY" 2>/dev/null || echo $L)
        [ "$S" = "$L" ] && continue
        [ -s "/tmp/bbp.$KEY.$L.png" ] && "$FBINK" -q -f -W GC16 -g file="/tmp/bbp.$KEY.$L.png",x="$X",y="$Y"
        echo $L > "/tmp/bbs.$KEY"
    done < /tmp/bb.pulses
}

# idle SECONDS : wait, flashing Due / near-stop boxes: inverted INV ms, normal NORM ms, repeat.
# The state comes from the uptime clock, so the rhythm carries across updates.
idle() {
    END=$(( $(date +%s) + $1 ))
    if [ -z "$FBINK" ]; then sleep "$1"; return; fi
    while [ "$(date +%s)" -lt "$END" ]; do
        if [ ! -s /tmp/bb.pulses ] || [ -f /tmp/bb.offline ]; then sleep 1; continue; fi
        MS=$(awk '{printf "%d", $1 * 1000}' /proc/uptime)
        lock
        while read -r _ KEY PN X Y W H INV PH NORM; do
            INV=$((INV / 1000)); NORM=$((${NORM:-5000000} / 1000))
            [ $((INV + NORM)) -gt 0 ] || continue
            if [ $((MS % (INV + NORM))) -lt "$INV" ]; then j=0; else j=$((PN - 1)); fi
            S=$(cat "/tmp/bbs.$KEY" 2>/dev/null || echo $((PN - 1)))   # unknown = normal
            [ "$S" = "$j" ] && continue
            [ -s "/tmp/bbp.$KEY.$j.png" ] && "$FBINK" -q -f -W GC16 -g file="/tmp/bbp.$KEY.$j.png",x="$X",y="$Y" \
                && echo $j > "/tmp/bbs.$KEY"
        done < /tmp/bb.pulses
        unlock
        usleep 200000 2>/dev/null || sleep 1
    done
}

# battery_q : "&bat=NN&chg=0/1" for the server (read at most once a minute)
battery_q() {
    NOW=$(date +%s); LAST=$(cat /tmp/bb.battime 2>/dev/null || echo 0)
    if [ $((NOW - LAST)) -ge 60 ] || [ ! -s /tmp/bb.bat ]; then
        P=$(lipc-get-prop com.lab126.powerd battLevel 2>/dev/null)
        [ -n "$P" ] || P=$(gasgauge-info -c 2>/dev/null)
        [ -n "$P" ] || P=$(cat /sys/devices/system/yoshi_battery/yoshi_battery0/battery_capacity \
                              /sys/class/power_supply/*/capacity 2>/dev/null | head -1)
        P=$(echo "$P" | tr -dc '0-9')
        C=$(lipc-get-prop com.lab126.powerd isCharging 2>/dev/null | tr -dc '0-9')
        [ -n "$C" ] || C=0
        if [ -n "$P" ]; then echo "&bat=$P&chg=$C" > /tmp/bb.bat; else : > /tmp/bb.bat; fi
        echo "$NOW" > /tmp/bb.battime
    fi
    cat /tmp/bb.bat 2>/dev/null
}

# sync PATH-AND-QUERY : ask the server, play animations, apply the answer
sync() {
    lock
    V=$(cat /tmp/bb.ver); N=$(cat /tmp/bb.count); A=$(cat /tmp/bb.anim)
    case "$1" in *\?*) SEP='&';; *) SEP='?';; esac
    if ! wget -q -T 10 -O /tmp/bb.txt "$BASE$1${SEP}have=$V&anim=$A$(battery_q)"; then
        [ -f /tmp/bb.failsince ] || date +%s > /tmp/bb.failsince
        unlock; return
    fi
    rm -f /tmp/bb.failsince
    if grep -q '^stop' /tmp/bb.txt; then       # long press on the footer
        unlock
        sh "$DIR/stop.sh"
        exit 0
    fi
    read -r KIND NEWV < /tmp/bb.txt
    if [ -f /tmp/bb.offline ]; then           # back online: redraw everything
        rm -f /tmp/bb.offline
        KIND=full; NEWV=${NEWV:-$V}
    fi
    # anything about to be drawn? put inverted boxes back to normal first
    if [ "$KIND" = full ] || [ "$KIND" = patch ] || grep -q '^anim ' /tmp/bb.txt; then unpulse; fi
    UPTO=$(awk '/^anims /{print $2; exit}' /tmp/bb.txt)
    [ "$A" -ge 0 ] 2>/dev/null && play_anims /tmp/bb.txt
    [ -n "$UPTO" ] && echo "$UPTO" > /tmp/bb.anim
    update_pulses /tmp/bb.txt
    awk '/^sleep /{print $2; exit}' /tmp/bb.txt > /tmp/bb.sleep     # server says: night, sleep N s
    case "$KIND" in
        full|patch) ;;
        *) date +%s > /tmp/bb.done; unlock; return ;;
    esac
    N=$((N + 1))
    FLASH=0; [ $((N % FULL_EVERY)) -eq 0 ] && FLASH=1
    if [ "$KIND" = full ] || [ "$FLASH" = 1 ] || [ -z "$FBINK" ]; then
        full "$NEWV" "$FLASH" && echo "$NEWV" > /tmp/bb.ver
    else
        OK=1
        grep '^box ' /tmp/bb.txt > /tmp/bb.boxes
        while read -r _ X Y W H; do
            if wget -q -T 10 -O /tmp/bb.tile.png "$BASE/tile?v=$NEWV&x=$X&y=$Y&w=$W&h=$H"; then
                draw /tmp/bb.tile.png "$X" "$Y" 0
            else
                OK=0
            fi
        done < /tmp/bb.boxes
        if [ "$OK" = 1 ]; then echo "$NEWV" > /tmp/bb.ver
        else full "$NEWV" 0 && echo "$NEWV" > /tmp/bb.ver; fi
    fi
    echo "$N" > /tmp/bb.count
    date +%s > /tmp/bb.done
    unlock
}

# Touch handling in the background, in two parts:
#  - the reader keeps only the NEWEST gesture in /tmp/bb.gesture (a newer one replaces it)
#  - the worker runs it as soon as the screen is free
# So a gesture made during an animation runs right after it, but they can never pile up.
rm -f /tmp/bb.gesture /tmp/bb.gnow
if [ -x "$DIR/touchd" ]; then
    while true; do                          # restart touchd if it ever dies
        "$DIR/touchd" | while read -r LINE; do
            if [ -f /tmp/bb.asleep ]; then touch /tmp/bb.wake; continue; fi   # tap = wake up
            echo "$LINE" > /tmp/bb.gesture.tmp && mv /tmp/bb.gesture.tmp /tmp/bb.gesture
        done
        sleep 5
    done &
    TOUCH_PID=$!
    while true; do
        if [ -f /tmp/bb.gesture ] && mv /tmp/bb.gesture /tmp/bb.gnow 2>/dev/null; then
            set -- $(cat /tmp/bb.gnow)
            G=$1; A=$2; B=$3; C=$4; D=$5
            case "$G" in
                tap)   sync "/update" ;;
                dtap)  sync "/touch?g=dtap&x0=$A&y0=$B" ;;
                swipe) sync "/touch?g=swipe&x0=$A&y0=$B&x1=$C&y1=$D" ;;
                lpress) sync "/touch?g=lpress&x0=$A&y0=$B" ;;
            esac
        else
            usleep 100000 2>/dev/null || sleep 1
        fi
    done &
    WORKER_PID=$!
fi

# offline_check : banner after 2 min without the server, kick Wi-Fi every 5 min
offline_check() {
    [ -f /tmp/bb.failsince ] || return
    NOW=$(date +%s); SINCE=$(cat /tmp/bb.failsince)
    if [ $((NOW - SINCE)) -ge 120 ] && [ ! -f /tmp/bb.offline ] && [ -s "$DIR/offline.png" ]; then
        lock
        read -r OX OY < "$DIR/offline.pos" 2>/dev/null
        draw "$DIR/offline.png" "${OX:-0}" "${OY:-0}" 0
        touch /tmp/bb.offline
        unlock
    fi
    LAST=$(cat /tmp/bb.lastkick)
    if [ $((NOW - SINCE)) -ge 300 ] && [ $((NOW - LAST)) -ge 300 ]; then
        echo "$(date) no server for $((NOW - SINCE))s - restarting Wi-Fi"
        lipc-set-prop com.lab126.wifid enable 0 2>/dev/null; sleep 5
        lipc-set-prop com.lab126.wifid enable 1 2>/dev/null
        echo "$NOW" > /tmp/bb.lastkick
    fi
}

# sleep_mode : night time - Wi-Fi off, screen keeps the sleep page, wake at the time
# the server gave or as soon as the screen is tapped
sleep_mode() {
    SECS=$(cat /tmp/bb.sleep 2>/dev/null); rm -f /tmp/bb.sleep
    [ "$SECS" -gt 0 ] 2>/dev/null || return
    WAKE=$(( $(date +%s) + SECS ))
    echo "$(date) sleeping for ${SECS}s"
    lock
    full "$(cat /tmp/bb.ver)" 1                 # one clean flashing redraw of the sleep page
    : > /tmp/bb.pulses; rm -f /tmp/bbp.*.png /tmp/bbs.* /tmp/bb.wake
    touch /tmp/bb.asleep
    unlock
    lipc-set-prop com.lab126.wifid enable 0 2>/dev/null
    while [ "$(date +%s)" -lt "$WAKE" ] && [ ! -f /tmp/bb.wake ] && [ ! -f /tmp/busboard.stop ]; do
        sleep 5
    done
    Q=""; [ -f /tmp/bb.wake ] && Q="?wake=1"
    echo "$(date) waking up${Q:+ (tapped)}"
    lipc-set-prop com.lab126.wifid enable 1 2>/dev/null
    rm -f /tmp/bb.asleep /tmp/bb.failsince
    i=0                                         # give Wi-Fi up to a minute to reconnect
    while [ $i -lt 12 ] && ! wget -q -T 5 -O /dev/null "$BASE/board.json"; do sleep 5; i=$((i + 1)); done
    rm -f /tmp/bb.wake
    sync "/update$Q"
}

# housekeeping : every ~10 min keep the screen awake, refresh the offline banner, trim the log
housekeeping() {
    lipc-set-prop com.lab126.powerd preventScreenSaver 1 2>/dev/null
    wget -q -T 10 -O "$DIR/offline.png.new" "$BASE/offline.png" && mv "$DIR/offline.png.new" "$DIR/offline.png"
    wget -q -T 10 -O "$DIR/offline.pos.new" "$BASE/offline.pos" && mv "$DIR/offline.pos.new" "$DIR/offline.pos"
    rm -f "$DIR/offline.png.new" "$DIR/offline.pos.new"
    for L in /tmp/busboard.log "$DIR/log.txt"; do
        [ -f "$L" ] && [ "$(wc -c < "$L")" -gt 500000 ] && : > "$L"
    done
}

# First draw: full flash.
lock; wget -q -T 10 -O /tmp/bb.txt "$BASE/update?have=-1&anim=-1"
V=$(awk '{print $2; exit}' /tmp/bb.txt); awk '/^anims /{print $2; exit}' /tmp/bb.txt > /tmp/bb.anim
[ -n "$V" ] && full "$V" 1 && echo "$V" > /tmp/bb.ver; unlock

housekeeping
LOOPS=0
while [ ! -f /tmp/busboard.stop ]; do
    idle "$INTERVAL"
    sync "/update"
    [ -s /tmp/bb.sleep ] && sleep_mode
    offline_check
    LOOPS=$((LOOPS + 1))
    [ $((LOOPS % 60)) -eq 0 ] && housekeeping
done
cleanup
