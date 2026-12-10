#!/bin/sh
# Run once on the Kindle (over SSH):  sh /mnt/us/busboard/install-autostart.sh
set -e
[ -f /mnt/us/busboard/busboard.conf ] || { echo "busboard.conf not found"; exit 1; }
mntroot rw
cp /mnt/us/busboard/busboard.conf /etc/upstart/busboard.conf
chmod 644 /etc/upstart/busboard.conf
mntroot ro
echo "Autostart installed. The board will start ~1 minute after each reboot."
echo "To turn it off: create /mnt/us/busboard/DISABLE, or run uninstall-autostart.sh"
