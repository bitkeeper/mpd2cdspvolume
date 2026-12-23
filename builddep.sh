#!/bin/bash
#########################################################################
#
# Build script mpd2cdspvolume debian package
#
# (C) bitkeeper 2023 https://github.com/bitkeeper/mpd2cdspvolume
# License: MIT
#
#########################################################################


if [ -z "$PKGNAME" ]
then
PKGNAME="mpd2cdspvolume"
fi

if [ -z "$PKGVERSION" ]
then
PKGVERSION="3.0.0"
fi

if [ -z "$DEBVER" ]
then
DEBVER="1"
fi

if [ -z "$DEBLOC" ]
then
DEBLOC=""
fi

if [ -z "$DEBEMAIL" ]
then
echo "Error: DEBEMAIL is not set. Set it to the maintainer, e.g.: DEBEMAIL=\"Your Name <you@example.com>\" ./builddep.sh" >&2
exit 1
fi

#------------------------------------------------------------
# Prep root to pack (start clean, so no files of a previous build are packed)
rm -rf root
mkdir -p root/usr/local/bin
cp mpd2cdspvolume.py root/usr/local/bin/mpd2cdspvolume
mkdir -p root/usr/lib/tmpfiles.d
cp etc/mpd2cdspvolume.conf root/usr/lib/tmpfiles.d/
mkdir -p root/etc
cp etc/mpd2cdspvolume.config root/etc

chmod a+x root/usr/local/bin/mpd2cdspvolume

# build the package
fpm -s dir -t deb -n "$PKGNAME" -v "$PKGVERSION" \
--license MIT \
--category misc \
-S moode \
--iteration "$DEBVER$DEBLOC" \
-a all \
--deb-priority optional \
--url https://github.com/bitkeeper/mpd2cdspvolume \
-m "$DEBEMAIL" \
--description "Service for synchronizing MPD volume to CamillaDSP and optionally back." \
--deb-systemd etc/mpd2cdspvolume.service \
--depends python3-mpd \
--depends python3-websocket \
--depends python3-yaml \
--depends 'python3-camilladsp >= 4.0.0' \
--after-install etc/postinstall.sh \
root/usr/=/usr/. \
root/etc/=/etc/.

