#!/bin/sh
# Remove the autostart:  sh /mnt/us/busboard/uninstall-autostart.sh
mntroot rw
rm -f /etc/upstart/busboard.conf
mntroot ro
echo "Autostart removed."
