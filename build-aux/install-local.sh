#!/usr/bin/env bash

# SPDX-FileCopyrightText: GSConnect Developers https://github.com/GSConnect
#
# SPDX-License-Identifier: GPL-2.0-or-later

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_ID="org.gnome.Shell.Extensions.GSConnect"
UUID="gsconnect@andyholmes.github.io"
EXT_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/gnome-shell/extensions/${UUID}"
PACKAGE_VERSION="$(sed -n "s/^[[:space:]]*version:[[:space:]]*'\([^']*\)'.*/\1/p" "$REPO_ROOT/meson.build" | head -n 1)"
PACKAGE_URL="https://github.com/vixkosla/gnome-shell-extension-gsconnect"

if [ -z "$PACKAGE_VERSION" ]; then
    echo "Failed to read package version from meson.build" >&2
    exit 1
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

mkdir -p "$TMP_DIR/data" "$EXT_DIR/schemas"

# Copy JS sources into extension directory
cp -a "$REPO_ROOT/src/." "$EXT_DIR/"

# Copy Nautilus extension if present
if [ -f "$REPO_ROOT/nautilus-extension/nautilus-gsconnect.py" ]; then
    cp -a "$REPO_ROOT/nautilus-extension/nautilus-gsconnect.py" "$EXT_DIR/"
fi

# Generate config.js
sed \
    -e "s|@PACKAGE_VERSION@|${PACKAGE_VERSION}|g" \
    -e "s|@PACKAGE_URL@|${PACKAGE_URL}|g" \
    -e "s|@PACKAGE_BUGREPORT@|${PACKAGE_URL}/issues/new|g" \
    -e "s|@PACKAGE_DATADIR@|${EXT_DIR}|g" \
    -e "s|@PACKAGE_LOCALEDIR@|${EXT_DIR}/locale|g" \
    -e "s|@GSETTINGS_SCHEMA_DIR@|${EXT_DIR}/schemas|g" \
    -e "s|@GNOME_SHELL_LIBDIR@|/usr/lib/x86_64-linux-gnu|g" \
    -e "s|@APPLICATION_ID@|${APP_ID}|g" \
    -e "s|@APPLICATION_PATH@|/org/gnome/Shell/Extensions/GSConnect|g" \
    -e "s|@OPENSSL_PATH@|openssl|g" \
    -e "s|@SSHADD_PATH@|ssh-add|g" \
    -e "s|@SSHKEYGEN_PATH@|ssh-keygen|g" \
    -e "s|@FFMPEG_PATH@|ffmpeg|g" \
    "$REPO_ROOT/data/config.js.in" > "$EXT_DIR/config.js"

# Generate metadata.json if missing (preserve existing version metadata if installed)
if [ ! -f "$EXT_DIR/metadata.json" ]; then
    sed \
        -e "s|@PACKAGE_VERSION@|${PACKAGE_VERSION}|g" \
        -e "s|@PACKAGE_URL@|${PACKAGE_URL}|g" \
        "$REPO_ROOT/data/metadata.json.in" > "$EXT_DIR/metadata.json"
fi

# Compile GSettings schema
cp "$REPO_ROOT/data/${APP_ID}.gschema.xml" "$EXT_DIR/schemas/"
glib-compile-schemas "$EXT_DIR/schemas"

# Prepare desktop files and compile GResource bundle
cp "$REPO_ROOT/data/${APP_ID}.desktop.in" "$TMP_DIR/data/${APP_ID}.desktop"
cp "$REPO_ROOT/data/${APP_ID}.Preferences.desktop.in" "$TMP_DIR/data/${APP_ID}.Preferences.desktop"

glib-compile-resources \
    --sourcedir="$TMP_DIR/data" \
    --sourcedir="$REPO_ROOT/data" \
    --target="$EXT_DIR/${APP_ID}.gresource" \
    "$REPO_ROOT/data/${APP_ID}.gresource.xml"

# Ensure executable permissions
chmod +x \
    "$EXT_DIR/gsconnect" \
    "$EXT_DIR/gsconnect-preferences" \
    "$EXT_DIR/service/daemon.js" \
    "$EXT_DIR/service/nativeMessagingHost.js"

# Restart the running GSConnect daemon via D-Bus activation so updated
# plugin code, schemas, and UI resources load immediately
DAEMON_PID="$(busctl --user call org.freedesktop.DBus /org/freedesktop/DBus \
    org.freedesktop.DBus GetConnectionUnixProcessID s "$APP_ID" 2>/dev/null | awk '{print $2}' || true)"

if [ -n "$DAEMON_PID" ]; then
    echo "Restarting GSConnect daemon (PID ${DAEMON_PID})..."
    gapplication action "$APP_ID" quit 2>/dev/null || true
    for _ in 1 2 3 4 5; do
        kill -0 "$DAEMON_PID" 2>/dev/null || break
        sleep 0.3
    done
    if kill -0 "$DAEMON_PID" 2>/dev/null; then
        kill "$DAEMON_PID" 2>/dev/null || true
        sleep 0.5
    fi
fi

busctl --user call org.freedesktop.DBus /org/freedesktop/DBus \
    org.freedesktop.DBus StartServiceByName su "$APP_ID" 0 >/dev/null
sleep 2

# Install integrated Nothing · Hub files and restart its user service if enabled
HUB_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/mobile-tabs"
if [ -d "$REPO_ROOT/hub" ]; then
    mkdir -p "$HUB_DIR"
    cp -a \
        "$REPO_ROOT/hub/tabs.py" \
        "$REPO_ROOT/hub/feed_bridge.py" \
        "$REPO_ROOT/hub/feed_input.py" \
        "$REPO_ROOT/hub/feed_ui.py" \
        "$REPO_ROOT/hub/check_feed.py" \
        "$HUB_DIR/"
    chmod +x "$HUB_DIR/tabs.py" "$HUB_DIR/check_feed.py"

    if systemctl --user list-unit-files a142-tab-widget.service >/dev/null 2>&1; then
        echo "Restarting a142-tab-widget.service..."
        systemctl --user restart a142-tab-widget.service || true
    fi
fi

echo "Installed GSConnect fork to ${EXT_DIR} and Nothing · Hub to ${HUB_DIR}"
