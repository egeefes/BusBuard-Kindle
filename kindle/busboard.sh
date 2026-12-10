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
for f in fbink /usr/bin/fbink /mnt/us/libkh/bin/fbink /mnt/us/koreader/fbink "$DIR/fbink"; do
    command -v "$f" >/dev/null 2>&1 && { FBINK=$(command -v "$f"); break; }
done
[ -z "$FBINK" ] && echo "FBInk not found - using eips, full-screen redraws only"

echo $$ > /tmp/busboard.pid
rmdir /tmp/bb.lock 2>/dev/null          # stale lock from a previous run
rm -f /tmp/bb.failsince /tmp/bb.offline /tmp/busboard.stop
echo 0 > /tmp/bb.lastkick
echo -1 > /tmp/bb.ver
echo 0 > /tmp/bb.count
echo -1 > /tmp/bb.anim
: > /tmp/bb.pulses; rm -f /tmp/bbp.*.png

cleanup() { kill $TOUCH_PID 2>/dev/null; killall touchd 2>/dev/null; rmdir /tmp/bb.lock 2>/dev/null
            start lab126_gui 2>/dev/null; exit 0; }
trap cleanup INT TERM

# Stop the Kindle UI so it doesn't draw over us; keep the screen on.
stop lab126_gui 2>/dev/null || /etc/init.d/framework stop 2>/dev/null
lipc-set-prop com.lab126.powerd preventScreenSaver 1 2>/dev/null

lock()   { while ! mkdir /tmp/bb.lock 2>/dev/null; do sleep 1; done; }
unlock() { rmdir /tmp/bb.lock 2>/dev/null; }

draw() {   # draw FILE X Y FLASH
    if [ -n "$FBINK" ]; then
        if [ "$4" = 1 ]; then "$FBINK" -q -f -g file="$1",x="$2",y="$3"
        else "$FBINK" -q -g file="$1",x="$2",y="$3"; fi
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
        while read -r _ KEY N X Y W H US PH P; do
            j=0
            while [ $j -lt "$N" ]; do
                [ -s "/tmp/bbp.$KEY.$j.png" ] || wget -q -T 5 -O "/tmp/bbp.$KEY.$j.png" "$BASE/pframe?key=$KEY&i=$j"
                j=$((j + 1))
            done
        done < /tmp/bb.pulses.new
    fi
    mv /tmp/bb.pulses.new /tmp/bb.pulses
    for f in /tmp/bbp.*.png; do
        [ -e "$f" ] || continue
        k=${f#/tmp/bbp.}; k=${k%%.*}
        grep -q " $k " /tmp/bb.pulses || rm -f "$f"
    done
}

# idle SECONDS : wait, animating any pulses ("breathing" Due / near-stop boxes)
idle() {
    END=$(( $(date +%s) + $1 ))
    if [ -z "$FBINK" ]; then sleep "$1"; return; fi
    STEP=0
    while [ "$(date +%s)" -lt "$END" ]; do
        if [ ! -s /tmp/bb.pulses ] || [ -f /tmp/bb.offline ]; then sleep 1; continue; fi
        US=$(awk '{print $8; exit}' /tmp/bb.pulses)
        lock
        while read -r _ KEY N X Y W H _US PH P; do
            j=$(( (STEP + PH) % (N + ${P:-0}) ))
            [ $j -lt "$N" ] || continue          # resting between pulses: draw nothing
            [ -s "/tmp/bbp.$KEY.$j.png" ] && "$FBINK" -q -W GL16 -g file="/tmp/bbp.$KEY.$j.png",x="$X",y="$Y"
        done < /tmp/bb.pulses
        unlock
        STEP=$((STEP + 1))
        usleep "${US:-380000}" 2>/dev/null || sleep 1
    done
    # leave every pulsing box clean (last frame = the normal picture)
    if [ -s /tmp/bb.pulses ]; then
        lock
        while read -r _ KEY N X Y W H _US PH P; do
            j=$((N - 1))
            [ -s "/tmp/bbp.$KEY.$j.png" ] && "$FBINK" -q -g file="/tmp/bbp.$KEY.$j.png",x="$X",y="$Y"
        done < /tmp/bb.pulses
        unlock
    fi
}

# sync PATH-AND-QUERY : ask the server, play animations, apply the answer
sync() {
    lock
    V=$(cat /tmp/bb.ver); N=$(cat /tmp/bb.count); A=$(cat /tmp/bb.anim)
    case "$1" in *\?*) SEP='&';; *) SEP='?';; esac
    if ! wget -q -T 10 -O /tmp/bb.txt "$BASE$1${SEP}have=$V&anim=$A"; then
        [ -f /tmp/bb.failsince ] || date +%s > /tmp/bb.failsince
        unlock; return
    fi
    rm -f /tmp/bb.failsince
    read -r KIND NEWV < /tmp/bb.txt
    if [ -f /tmp/bb.offline ]; then           # back online: redraw everything
        rm -f /tmp/bb.offline
        KIND=full; NEWV=${NEWV:-$V}
    fi
    UPTO=$(awk '/^anims /{print $2; exit}' /tmp/bb.txt)
    [ "$A" -ge 0 ] 2>/dev/null && play_anims /tmp/bb.txt
    [ -n "$UPTO" ] && echo "$UPTO" > /tmp/bb.anim
    update_pulses /tmp/bb.txt
    case "$KIND" in
        full|patch) ;;
        *) unlock; return ;;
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
    unlock
}

# Touch handling in the background.
if [ -x "$DIR/touchd" ]; then
    while true; do                          # restart touchd if it ever dies
        "$DIR/touchd" | while read -r G A B C D; do
            case "$G" in
                tap)   sync "/update" ;;
                dtap)  sync "/touch?g=dtap&x0=$A&y0=$B" ;;
                swipe) sync "/touch?g=swipe&x0=$A&y0=$B&x1=$C&y1=$D" ;;
                lpress) sync "/touch?g=lpress&x0=$A&y0=$B" ;;
            esac
        done
        sleep 5
    done &
    TOUCH_PID=$!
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

# housekeeping : every ~10 min keep the screen awake, refresh the offline banner, trim the log
housekeeping() {
    lipc-set-prop com.lab126.powerd preventScreenSaver 1 2>/dev/null
    wget -q -T 10 -O "$DIR/offline.png.new" "$BASE/offline.png" && mv "$DIR/offline.png.new" "$DIR/offline.png"
    wget -q -T 10 -O "$DIR/offline.pos.new" "$BASE/offline.pos" && mv "$DIR/offline.pos.new" "$DIR/offline.pos"
    rm -f "$DIR/offline.png.new" "$DIR/offline.pos.new"
    [ -f /tmp/busboard.log ] && [ "$(wc -c < /tmp/busboard.log)" -gt 1000000 ] && : > /tmp/busboard.log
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
    offline_check
    LOOPS=$((LOOPS + 1))
    [ $((LOOPS % 60)) -eq 0 ] && housekeeping
done
cleanup
