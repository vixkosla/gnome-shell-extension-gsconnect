#!/usr/bin/python3
# SPDX-FileCopyrightText: GSConnect Developers https://github.com/GSConnect
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""Nothing · Hub — unified desktop hub integrated with the GSConnect fork."""
import atexit
import fcntl
import html
import http.client
import json
import os
import re
import shlex
import signal
import socket
import subprocess as sp
import sys
import threading
import time
import urllib.parse

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3 as AI
from gi.repository import Gdk, GLib, Gtk

import feed_bridge

SERIAL = "0005014BT000458"


def adb(*args, timeout=4):
    return sp.check_output(
        ["adb", "-s", SERIAL, *args],
        stderr=sp.DEVNULL,
        timeout=timeout,
        text=True,
    ).strip()


def fetch_http_json(port, path):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        c.request("GET", path)
        return json.loads(c.getresponse().read(4194304))
    finally:
        c.close()


def recv_gecko_packet(sock):
    header = bytearray()
    while True:
        ch = sock.recv(1)
        if not ch:
            raise EOFError("closed")
        if ch == b":" and header:
            break
        if not ch.isdigit() or len(header) >= 8:
            raise ValueError("bad gecko header")
        header.extend(ch)
    size = int(header)
    if size > 8388608:
        raise ValueError("oversized gecko packet")
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(min(65536, size - len(data)))
        if not chunk:
            raise EOFError("truncated")
        data.extend(chunk)
    return json.loads(data)


def tab_response(sock):
    for _ in range(16):
        event = recv_gecko_packet(sock)
        if event.get("from") != "root":
            continue
        if "error" in event:
            raise ValueError("Firefox rejected tab list")
        if isinstance(event.get("tabs"), list):
            return event
    raise ValueError("Firefox did not return tab list")


def read_firefox_tabs(sock_name):
    port = None
    try:
        port = int(adb("forward", "tcp:0", "localabstract:" + sock_name))
        with socket.create_connection(("127.0.0.1", port), timeout=2.5) as s:
            s.settimeout(2.5)
            _greeting = recv_gecko_packet(s)
            payload = b'{"to":"root","type":"listTabs"}'
            s.sendall(f"{len(payload)}:".encode("ascii") + payload)
            resp = tab_response(s)
        tabs = []
        for t in resp.get("tabs", []):
            if t.get("isPrivate") or t.get("isPrivateBrowsing") or t.get("privateBrowsingId"):
                continue
            url = t.get("url", "")
            try:
                u = urllib.parse.urlsplit(url)
            except (TypeError, ValueError):
                continue
            if u.scheme not in ("http", "https") or not u.hostname or u.username:
                continue
            if u.hostname in (
                "login.tailscale.com",
                "accounts.google.com",
                "login.microsoftonline.com",
            ) or re.search(
                r"(?i)(?:[?&#](?:access_token|code|id_token|token|key)=|/(?:oauth2?|auth|login|loginflow|authorize|signin|sign-in)(?:[/?#]|$))",
                url,
            ):
                continue
            title = " ".join(html.unescape(t.get("title") or u.hostname).split())[:140]
            tabs.append((title, u.hostname, url))
        return (f"Вкладки Firefox ({len(tabs)})" if tabs else "Firefox: нет открытых страниц"), tabs
    finally:
        if port:
            try:
                adb("forward", "--remove", "tcp:" + str(port))
            except Exception:
                pass


def read_cdp_tabs(sock_name, prefer_pkg=None):
    port = None
    try:
        port = int(adb("forward", "tcp:0", "localabstract:" + sock_name))
        ver = fetch_http_json(port, "/json/version")
        pkg = ver.get("Android-Package", "")
        if prefer_pkg and pkg != prefer_pkg:
            return None
        tabs = []
        for t in fetch_http_json(port, "/json/list"):
            url = t.get("url", "")
            if t.get("type") != "page" or t.get("incognito") or t.get("isIncognito"):
                continue
            try:
                u = urllib.parse.urlsplit(url)
            except (TypeError, ValueError):
                continue
            if u.scheme not in ("http", "https") or not u.hostname or u.username:
                continue
            if u.hostname in (
                "login.tailscale.com",
                "accounts.google.com",
                "login.microsoftonline.com",
            ) or re.search(
                r"(?i)(?:[?&#](?:access_token|code|id_token|token|key)=|/(?:oauth2?|auth|login|loginflow|authorize|signin|sign-in)(?:[/?#]|$))",
                url,
            ):
                continue
            title = " ".join(html.unescape(t.get("title") or u.hostname).split())[:140]
            tabs.append((title, u.hostname, url))
        label = (
            "Brave"
            if pkg == "com.brave.browser"
            else ("Jelly" if "jelly" in pkg else (ver.get("Browser") or "Браузер").split("/")[0])
        )
        return (f"Вкладки {label} ({len(tabs)})" if tabs else f"{label}: нет открытых страниц"), tabs
    finally:
        if port:
            try:
                adb("forward", "--remove", "tcp:" + str(port))
            except Exception:
                pass


def read_device_meta():
    try:
        out = adb(
            "shell",
            "dumpsys battery | grep -E 'level:|status:'; echo ---; "
            "dumpsys connectivity | grep -m1 -E 'Transports: .*VPN|sessionId=FlClashX' || true; echo ---; "
            "settings get secure always_on_vpn_app; echo ---; "
            "pidof org.lineageos.jelly || true; echo ---; "
            "cat /proc/net/unix | grep -E ' 00010000 0001 01 ' || true",
            timeout=4,
        )
    except Exception:
        return None
    parts = out.split("---")
    if len(parts) < 5:
        return None
    bat_raw, tun_raw, vpn_app, jelly_pid, unix_raw = (
        parts[0],
        parts[1],
        parts[2].strip(),
        parts[3].strip(),
        parts[4],
    )
    lvl = re.search(r"level:\s*(\d+)", bat_raw)
    st = re.search(r"status:\s*(\d+)", bat_raw)
    bat = f"{lvl.group(1)}%" if lvl else ""
    if st and st.group(1) == "2":
        bat = f"⚡ {bat}"
    vpn_up = bool(tun_raw.strip())
    vpn_name = (
        "FlClashX"
        if vpn_app == "com.follow.clashx"
        else (vpn_app if vpn_app and vpn_app != "null" else "VPN")
    )
    vpn_label = f"{vpn_name} ✓" if vpn_up else f"{vpn_name} OFF"
    return bat, vpn_label, vpn_up, jelly_pid, unix_raw


def readtabs():
    """Return (device_name, tabs_title, pill, pill_style, usb_connected, online, tabs)."""
    gs = feed_bridge.gsconnect_status()
    dev_name = gs[2] if gs else "Nothing Phone 2a"
    meta = read_device_meta()

    if meta is None:
        ts_up, _ts_ip, _ts_host = feed_bridge.tailscale_phone_info()
        if gs:
            _, _, name, pct, charging = gs
            bat = (f"⚡ {pct}%" if charging else f"{pct}%") if pct is not None else ""
            net_tag = "Wi-Fi + TS" if ts_up else "Wi-Fi"
            pill = f"{bat}  {net_tag}" if bat else net_tag
            return name, "Вкладки телефона", pill, "link", False, True, []
        if ts_up:
            return dev_name, "Вкладки телефона", "Tailscale", "link", False, True, []
        return dev_name, "Вкладки телефона", "Не в сети", "warn", False, False, []

    bat, vpn_label, vpn_up, jelly_pid, unix_raw = meta
    pill = f"{bat}  {vpn_label}" if bat else vpn_label
    pill_style = "ok" if vpn_up else "warn"

    ff_socks = list(
        dict.fromkeys(
            re.findall(
                r"@((?:org\.mozilla\.[a-zA-Z0-9_.]+/)?firefox-debugger-socket)\s*$",
                unix_raw,
                re.M,
            )
        )
    )
    for sock in ff_socks:
        try:
            msg, tabs = read_firefox_tabs(sock)
            return dev_name, msg, pill, pill_style, True, True, tabs
        except Exception:
            continue

    cdp_socks = list(
        dict.fromkeys(
            re.findall(r"@((?:chrome|brave)_devtools_remote(?:_\d+)?)\s*$", unix_raw, re.M)
        )
    )
    for sock in cdp_socks:
        try:
            res = read_cdp_tabs(sock, prefer_pkg="com.brave.browser")
            if res:
                return dev_name, res[0], pill, pill_style, True, True, res[1]
        except Exception:
            continue

    if jelly_pid:
        sock = f"webview_devtools_remote_{jelly_pid.split()[0]}"
        if f"@{sock}" in unix_raw:
            try:
                res = read_cdp_tabs(sock, prefer_pkg="org.lineageos.jelly")
                if res and res[1]:
                    return dev_name, res[0], pill, pill_style, True, True, res[1]
            except Exception:
                pass

    return dev_name, "Вкладки телефона", pill, pill_style, True, True, []


def _looks_like_url(raw):
    text = (raw or "").strip()
    if not text or "\n" in text or " " in text:
        return None
    if re.match(r"^https?://", text, re.I):
        u = urllib.parse.urlsplit(text)
        return text if (u.scheme in ("http", "https") and u.hostname) else None
    if "." in text and re.match(r"^[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}(?:/.*)?$", text):
        url = "https://" + text
        u = urllib.parse.urlsplit(url)
        return url if u.hostname else None
    return None


def send_url_to_phone(raw_text):
    text = (raw_text or "").strip()
    if not text:
        return False, "Буфер обмена пуст"

    url = _looks_like_url(text)
    if url:
        u = urllib.parse.urlsplit(url)
        try:
            adb("shell", f"am start -a android.intent.action.VIEW -d {shlex.quote(url)}")
            return True, f"Открыто по USB: {u.hostname}"
        except Exception:
            ok, _msg = feed_bridge.gsconnect_action("shareUri", url)
            if ok:
                return True, f"Отправлено по Wi-Fi: {u.hostname}"
            return False, "Телефон недоступен"

    ok, msg = feed_bridge.gsconnect_share_text(text)
    if ok:
        return True, "Текст отправлен на телефон"
    return False, msg


if "--test" in sys.argv:
    dev_name, msg, pill, style, usb, online, tabs = readtabs()
    media_st = feed_bridge.media()
    hub_items = feed_bridge.hub_get_notifications()
    hub_cfg = feed_bridge.hub_get_config()
    hub_count = len(hub_items) if hub_items is not None else "unavailable"
    print(
        f"{dev_name} | {pill} ({style}) | usb={usb} online={online} tabs={len(tabs)} "
        f"| hub_notifs={hub_count} hub_clients={hub_cfg['hubClients'] if hub_cfg else 'n/a'} | media={media_st}"
    )
    sys.exit(0)

lock = open(os.environ["XDG_RUNTIME_DIR"] + "/a142-tabs.lock", "a+")
lock.seek(0)
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    try:
        os.kill(int(lock.read()), signal.SIGUSR1)
    except (ValueError, ProcessLookupError):
        pass
    sys.exit(0)
lock.truncate(0)
lock.write(str(os.getpid()))
lock.flush()

css = Gtk.CssProvider()
css.load_from_data(
    b"""
    window#phone, #phone, #phone .root-canvas {
        background-color: #0d0e11;
        color: #f2f3f5;
        font-family: "Inter", "Adwaita Sans", sans-serif;
        font-size: 13px;
    }
    #phone .root-canvas {
        padding: 14px;
    }
    #phone scrolledwindow, #phone viewport {
        background: transparent;
        border: 0;
    }
    #phone label {
        text-shadow: none;
    }
    #phone .mono {
        font-family: "JetBrains Mono", monospace;
        font-size: 11px;
    }
    #phone .device-title {
        font-size: 15px;
        font-weight: 600;
        color: #f5f6f8;
    }
    #phone .subhead {
        font-size: 12px;
        font-weight: 600;
        color: #c9ced8;
    }
    #phone .app-name {
        font-size: 12px;
        font-weight: 600;
        color: #dce0e8;
    }
    #phone .origin-tag {
        font-size: 10px;
        font-weight: 500;
        color: #8b92a1;
        background: #1c1f27;
        border: 1px solid #282c38;
        border-radius: 6px;
        padding: 1px 6px;
    }
    #phone .primary {
        color: #f2f3f5;
        font-size: 13px;
        font-weight: 500;
    }
    #phone .body-text {
        color: #9ba1b0;
        font-size: 12px;
    }
    #phone .muted {
        color: #858c9b;
        font-size: 12px;
    }
    #phone .setting-lbl {
        color: #d6dae3;
        font-size: 12px;
    }
    #phone .nothing-dot {
        color: #e63946;
        font-size: 10px;
    }
    #phone .status-pill {
        background: #171920;
        color: #cfd4de;
        border: 1px solid #272b36;
        border-radius: 999px;
        padding: 3px 10px;
        font-family: "JetBrains Mono", monospace;
        font-size: 11px;
        font-weight: 500;
    }
    #phone .status-pill.ok {
        background: #10241c;
        color: #34d399;
        border-color: #1e4b3a;
    }
    #phone .status-pill.warn {
        background: #231316;
        color: #f87171;
        border-color: #4f2027;
    }
    #phone .status-pill.link {
        background: #171a22;
        color: #d6dae3;
        border-color: #2c3140;
    }
    #phone button {
        background: #181a21;
        color: #e2e5ec;
        border: 1px solid #272b36;
        border-radius: 9px;
        box-shadow: none;
        padding: 5px 9px;
        font-size: 12px;
        font-weight: 500;
        min-height: 26px;
    }
    #phone button:hover {
        background: #21252f;
        border-color: #373d4e;
    }
    #phone button:disabled {
        opacity: 0.45;
    }
    #phone button.icon-btn {
        padding: 4px 7px;
        min-width: 28px;
    }
    #phone button.ghost-btn {
        background: transparent;
        border-color: transparent;
        color: #8f95a3;
        padding: 2px 6px;
        min-height: 20px;
        min-width: 22px;
        border-radius: 7px;
    }
    #phone button.ghost-btn:hover {
        background: #21252f;
        color: #f2f3f5;
    }
    #phone button.seg-btn {
        background: #14161b;
        border-color: #232630;
        color: #9ba1b0;
        border-radius: 999px;
        padding: 4px 12px;
        font-size: 12px;
        font-weight: 500;
    }
    #phone button.seg-btn:hover {
        background: #1d2029;
        color: #e2e5ec;
    }
    #phone button.seg-btn.tab-active {
        background: #f2f3f5;
        border-color: #f2f3f5;
        color: #0d0e11;
        font-weight: 600;
    }
    #phone button.chip-btn {
        background: #1e212a;
        border: 1px solid #2d3240;
        color: #dce0e8;
        border-radius: 7px;
        padding: 3px 9px;
        min-height: 22px;
        font-size: 11px;
        font-weight: 500;
    }
    #phone button.chip-btn:hover {
        background: #292d3a;
        border-color: #41485b;
    }
    #phone button.otp-btn {
        background: #f2f3f5;
        border: 1px solid #f2f3f5;
        color: #0d0e11;
        border-radius: 7px;
        padding: 3px 10px;
        min-height: 22px;
        font-size: 11px;
        font-weight: 600;
    }
    #phone button.otp-btn:hover {
        background: #ffffff;
    }
    #phone entry {
        background: #0f1116;
        color: #f2f3f5;
        border: 1px solid #2a2e3a;
        border-radius: 8px;
        padding: 6px 10px;
        font-size: 12px;
    }
    #phone entry:focus {
        border-color: #f2f3f5;
    }
    #phone .media-strip, #phone .card {
        background: #14161b;
        border: 1px solid #22252e;
        border-radius: 12px;
        padding: 10px 12px;
    }
    #phone .drawer {
        background: #12141a;
        border: 1px solid #262a35;
        border-radius: 12px;
        padding: 10px 12px;
    }
    #phone .toast {
        background: #1b1f29;
        color: #e5e8f0;
        border: 1px solid #343a4b;
        border-radius: 9px;
        padding: 7px 11px;
        font-size: 12px;
    }
    #phone switch {
        background: #232732;
        border: 1px solid #343a4b;
        border-radius: 999px;
    }
    #phone switch slider {
        background: #9ba1b0;
        border: none;
        border-radius: 999px;
    }
    #phone switch:checked {
        background: #f2f3f5;
        border-color: #f2f3f5;
    }
    #phone switch:checked slider {
        background: #0d0e11;
        border: none;
    }
    """
)
Gtk.StyleContext.add_provider_for_screen(
    Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
)

w = Gtk.Window(title="Nothing Hub")
w.set_name("phone")
w.set_default_size(484, 700)
w.set_icon_name("phone")
w.connect("delete-event", lambda *a: w.hide() or True)

box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
box.get_style_context().add_class("root-canvas")
w.add(box)

hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
title = Gtk.Label(label="Nothing Phone 2a", xalign=0)
title.set_ellipsize(3)
title.get_style_context().add_class("device-title")
pill_lbl = Gtk.Label(label="Подключение…", xalign=1)
pill_lbl.get_style_context().add_class("status-pill")
settings_btn = Gtk.Button.new_from_icon_name("emblem-system-symbolic", Gtk.IconSize.BUTTON)
settings_btn.set_tooltip_text("Настройки фильтров и Tailscale")
settings_btn.get_style_context().add_class("icon-btn")
hdr.pack_start(title, True, True, 0)
hdr.pack_end(settings_btn, False, False, 0)
hdr.pack_end(pill_lbl, False, False, 0)
box.add(hdr)

status = Gtk.Label(xalign=0)
status.set_line_wrap(True)
box.add(status)

entry = Gtk.SearchEntry(placeholder_text="Фильтр по вкладкам телефона…")
box.add(entry)

scroll = Gtk.ScrolledWindow()
scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
box.pack_start(scroll, True, True, 0)

rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
scroll.add(rows)

send_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
send_entry = Gtk.Entry(placeholder_text="Ссылка или текст → на телефон")
send_btn = Gtk.Button(label="Отправить")
send_btn.get_style_context().add_class("otp-btn")
send_box.pack_start(send_entry, True, True, 0)
send_box.pack_end(send_btn, False, False, 0)
box.add(send_box)

act_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
box.add(act_box)

ind = AI.Indicator.new("a142-tabs", "phone-symbolic", AI.IndicatorCategory.APPLICATION_STATUS)
ind.set_status(AI.IndicatorStatus.ACTIVE)

data = []
busy = False
last_state = None
menu = None


def launch_pc(url):
    sp.Popen(["xdg-open", url], stdout=sp.DEVNULL, stderr=sp.DEVNULL)


def launch_mirror():
    try:
        sp.Popen(
            ["scrcpy", "-s", SERIAL, "--max-size=1600", "--max-fps=60", "--no-audio"],
            stdout=sp.DEVNULL,
            stderr=sp.DEVNULL,
        )
        feed.show_toast("Запуск scrcpy…")
    except Exception as exc:
        feed.show_toast(f"scrcpy: {exc}")


def do_send(url_or_text):
    def worker():
        ok, msg = send_url_to_phone(url_or_text)

        def ui():
            feed.show_toast(msg)
            if ok:
                send_entry.set_text("")
            return False

        GLib.idle_add(ui)

    threading.Thread(target=worker, daemon=True).start()


def send_clipboard(*_):
    cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
    txt = cb.wait_for_text() or ""
    do_send(txt)


send_btn.connect("clicked", lambda *_: do_send(send_entry.get_text()))
send_entry.connect("activate", lambda *_: do_send(send_entry.get_text()))


def render(*_):
    for ch in rows.get_children():
        rows.remove(ch)
    q = entry.get_text().casefold()
    for name, host, url in data:
        if q not in (name + " " + host).casefold():
            continue
        btn = Gtk.Button()
        lbl = Gtk.Label(xalign=0)
        lbl.set_ellipsize(3)
        lbl.set_max_width_chars(42)
        lbl.set_markup(
            "<b>"
            + GLib.markup_escape_text(name)
            + '</b>\n<span size="small" foreground="#8f95a3">'
            + GLib.markup_escape_text(host)
            + "</span>"
        )
        btn.add(lbl)
        btn.connect("clicked", lambda _, u=url: launch_pc(u))
        rows.add(btn)
    rows.show_all()


def update(dev_name, tabs_title, pill, pill_style, usb_connected, online, tabs):
    global data, busy, last_state, menu
    busy = False
    state = (dev_name, tabs_title, pill, pill_style, usb_connected, online, tuple(tabs))
    if state == last_state:
        return False
    last_state = state
    data = tabs
    title.set_text(dev_name)
    pill_lbl.set_text(pill)
    ctx = pill_lbl.get_style_context()
    for cls in ("ok", "warn", "link"):
        ctx.remove_class(cls)
    if pill_style:
        ctx.add_class(pill_style)

    feed.set_connection_state(usb_connected, online, tabs_title, tabs)
    render()

    menu = Gtk.Menu()

    def item(label_txt, fn):
        it = Gtk.MenuItem(label=label_txt)
        it.connect("activate", fn)
        menu.append(it)

    item("Открыть Nothing Hub  (Super+Shift+N)", lambda *_: w.show_all() or w.present())
    if pill:
        item(f"{dev_name} — {pill}", lambda *_: refresh())
    if data:
        menu.append(Gtk.SeparatorMenuItem())
        for name, _host, url in data[:16]:
            item(name[:46], lambda _, u=url: launch_pc(u))
    menu.append(Gtk.SeparatorMenuItem())
    item("Буфер → на телефон", send_clipboard)
    item("Отправить файл на телефон", lambda *_: w.show_all() or feed.pick_file())
    item("SMS / Сообщения", lambda *_: feed.open_sms())
    item("Найти телефон", lambda *_: feed.ring_phone())
    if usb_connected:
        item("Экран телефона (scrcpy)", lambda *_: launch_mirror())
    item("Настройки GSConnect", lambda *_: threading.Thread(target=feed_bridge.gsconnect_preferences, daemon=True).start())
    item("Обновить", lambda *_: feed._refresh_all(refresh))
    item("Закрыть виджет", lambda *_: Gtk.main_quit())
    menu.show_all()
    ind.set_menu(menu)
    return False


snapshot = None


def poll_tabs():
    global snapshot
    dev_name, msg, pill, style, usb, online, tab_rows = readtabs()
    if tab_rows:
        snapshot = (time.monotonic(), list(tab_rows))
    elif usb and snapshot:
        age = int(time.monotonic() - snapshot[0])
        if age <= 180:
            return dev_name, f"Снимок вкладок ({age} с назад)", pill, style, usb, online, snapshot[1]
        snapshot = None
    else:
        snapshot = None
    return dev_name, msg, pill, style, usb, online, tab_rows


def refresh(*_):
    global busy
    if not busy:
        busy = True
        threading.Thread(
            target=lambda: GLib.idle_add(update, *poll_tabs()), daemon=True
        ).start()
    return True


import feed_ui

feed = feed_ui.Feed(
    w,
    box,
    scroll,
    entry,
    send_box,
    act_box,
    ind,
    status,
    settings_btn,
    send_clipboard,
    refresh,
    launch_mirror,
)
atexit.register(lambda: getattr(feed.monitor, "close", lambda: None)())
entry.connect("search-changed", render)
update("Nothing Phone 2a", "Вкладки телефона", "Подключение…", "link", False, False, [])
refresh()
GLib.timeout_add_seconds(8, refresh)
if "--panel" not in sys.argv:
    w.show_all()


def toggle_feed():
    if w.is_active():
        w.hide()
    else:
        w.show_all()
        w.present()
    return True


try:
    from gi.repository import GLibUnix

    GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, toggle_feed)
except Exception:
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, toggle_feed)

Gtk.main()
