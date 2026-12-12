#!/bin/sh
# Start the bus board in the background (used by the KUAL menu).
rm -f /tmp/busboard.stop
if [ -f /tmp/busboard.pid ] && kill -0 "$(cat /tmp/busboard.pid)" 2>/dev/null; then
    exit 0                                   # already running
fi
cd /mnt/us/busboard
nohup sh /mnt/us/busboard/busboard.sh >> /mnt/us/busboard/log.txt 2>&1 &
