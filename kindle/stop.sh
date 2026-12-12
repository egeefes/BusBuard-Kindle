#!/bin/sh
# Pause the board until the next reboot and bring back the normal Kindle screen.
touch /tmp/busboard.stop
[ -f /tmp/busboard.pid ] && kill "$(cat /tmp/busboard.pid)" 2>/dev/null
killall touchd 2>/dev/null
pkill -f /mnt/us/busboard/busboard.sh 2>/dev/null
sleep 2
start lab126_gui 2>/dev/null
echo "Board paused. It starts again at the next reboot (or run busboard.sh by hand)."
