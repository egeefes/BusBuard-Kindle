#!/bin/sh
# Bus board client for a jailbroken Kindle.
# - every 10 s asks the server what changed; redraws only the changed rectangles
#   (no flash), does a full flashing refresh every FULL_EVERY redraws to clear ghosting
# - touchd turns taps/swipes into requests: swipe a row = change direction,
#   double-tap the bottom row = toggle LUAS/116 <-> L25, single tap = refresh now,
#   long press a bus row = use Transit for that stop for 10 min
#
# Start (over SSH):  nohup sh /mnt/us/busboard/busboard.sh > /tmp/busboard.log 2>&1 &
# Stop:             kill $(cat /tmp/busboard.pid); start lab126_gui

export PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH

BASE="http://busboard.egeefes.com:8080"   # your server
INTERVAL=10
FULL_EVERY=60
DIR=/mnt/us/busboard

FBINK=""
for f in fbink /usr/bin/fbink /mnt/us/libkh/bin/fbink /mnt/us/koreader/fbink "$DIR/fbink"; do
    command -v "$f" >/dev/null 2>&1 && { FBINK=$(command -v "$f"); break; }
done
[ -z "$FBINK" ] && echo "FBInk not found - using eips, full-screen redraws only"

echo $$ > /tmp/busboard.pid
echo -1 > /tmp/bb.ver
echo 0 > /tmp/bb.count

cleanup() { kill $TOUCH_PID 2>/dev/null; rmdir /tmp/bb.lock 2>/dev/null; start lab126_gui 2>/dev/null; exit 0; }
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

# sync PATH-AND-QUERY : ask the server, apply the answer
sync() {
    lock
    V=$(cat /tmp/bb.ver); N=$(cat /tmp/bb.count)
    case "$1" in *\?*) SEP='&';; *) SEP='?';; esac
    if ! wget -q -T 10 -O /tmp/bb.txt "$BASE$1${SEP}have=$V"; then unlock; return; fi
    read -r KIND NEWV < /tmp/bb.txt
    case "$KIND" in
        same) unlock; return ;;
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
    "$DIR/touchd" | while read -r G A B C D; do
        case "$G" in
            tap)   sync "/update" ;;
            dtap)  sync "/touch?g=dtap&x0=$A&y0=$B" ;;
            swipe) sync "/touch?g=swipe&x0=$A&y0=$B&x1=$C&y1=$D" ;;
            lpress) sync "/touch?g=lpress&x0=$A&y0=$B" ;;
        esac
    done &
    TOUCH_PID=$!
fi

# First draw: full flash.
lock; V=$(wget -q -T 10 -O - "$BASE/update?have=-1" | awk '{print $2; exit}')
[ -n "$V" ] && full "$V" 1 && echo "$V" > /tmp/bb.ver; unlock

while true; do
    sleep "$INTERVAL"
    sync "/update"
done
