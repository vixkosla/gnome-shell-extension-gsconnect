#!/usr/bin/python3
# SPDX-FileCopyrightText: GSConnect Developers https://github.com/GSConnect
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""Nothing · Hub — unified desktop hub integrated with the GSConnect fork."""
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
        return (
            "Firefox  ·  Вкладки: " + str(len(tabs))
            if tabs
            else "Firefox  ·  нет открытых веб-страниц"
        ), tabs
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
        return (
            f"{label}  ·  {len(tabs)} вкладок" if tabs else f"{label}  ·  нет открытых страниц"
        ), tabs
    finally:
        if port:
            try:
                adb("forward", "--remove", "tcp:" + str(port))
            except Exception:
                pass


def tailscale_phone_online():
    """Return True if nothing-phone-evox is online in Tailscale."""
    try:
        raw = sp.check_output(["tailscale", "status", "--json"], stderr=sp.DEVNULL, timeout=2, text=True)
        data = json.loads(raw)
        for peer in (data.get("Peer") or {}).values():
            if peer.get("HostName") == "nothing-phone-evox":
                return bool(peer.get("Online", False))
    except Exception:
        pass
    return False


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
    meta = read_device_meta()
    if meta is None:
        # Wireless mode: distinguish GSConnect Wi-Fi and Tailscale honestly
        # without pretending FlClashX VPN state was verified (vpn_state=None).
        gs = feed_bridge.gsconnect_status()
        ts_up = tailscale_phone_online()
        if gs:
            _, _name, pct, charging = gs
            bat = (f"⚡ {pct}%" if charging else f"{pct}%") if pct is not None else ""
            net_tag = "Wi-Fi + TS" if ts_up else "Wi-Fi"
            pill = f"{bat}  ·  {net_tag}" if bat else net_tag
            return "Вкладки браузера · нужен USB", pill, None, []
        if ts_up:
            return "На связи по Tailscale (4G/Wi-Fi)", "Tailscale", None, []
        return "Телефон не подключён (USB / Wi-Fi)", "Не в сети", False, []
    bat, vpn_label, vpn_up, jelly_pid, unix_raw = meta
    pill = f"{bat}  ·  {vpn_label}" if bat else vpn_label

    # 1. Firefox Gecko remote debugging socket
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
            return msg, pill, vpn_up, tabs
        except Exception:
            continue

    # 2. Chromium / Brave remote debugging sockets
    cdp_socks = list(
        dict.fromkeys(
            re.findall(r"@((?:chrome|brave)_devtools_remote(?:_\d+)?)\s*$", unix_raw, re.M)
        )
    )
    for sock in cdp_socks:
        try:
            res = read_cdp_tabs(sock, prefer_pkg="com.brave.browser")
            if res:
                return res[0], pill, vpn_up, res[1]
        except Exception:
            continue

    # 3. Fallback: Jelly browser WebView socket
    if jelly_pid:
        sock = f"webview_devtools_remote_{jelly_pid.split()[0]}"
        if f"@{sock}" in unix_raw:
            try:
                res = read_cdp_tabs(sock, prefer_pkg="org.lineageos.jelly")
                if res and res[1]:
                    return res[0], pill, vpn_up, res[1]
            except Exception:
                pass

    if ff_socks:
        return "Firefox спит · откройте браузер на телефоне", pill, vpn_up, []
    return "Откройте Firefox на телефоне для списка вкладок", pill, vpn_up, []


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
    """Send URL (open on phone) or plain text (share to phone clipboard)."""
    text = (raw_text or "").strip()
    if not text:
        return False, "Пусто"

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
            return False, "Телефон недоступен (ни USB, ни Wi-Fi)"

    ok, msg = feed_bridge.gsconnect_share_text(text)
    if ok:
        return True, "Текст отправлен на телефон (Wi-Fi)"
    return False, msg


if "--test" in sys.argv:
    msg, pill, vpn, tabs = readtabs()
    media_st = feed_bridge.media()
    hub_items = feed_bridge.hub_get_notifications()
    hub_count = len(hub_items) if hub_items is not None else "unavailable"
    print(
        f"{msg} | {pill} | vpn={vpn} | tabs={len(tabs)} | hub_notifs={hub_count} | media={media_st}"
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
    window#phone, #phone {background-color:#0f0f14;color:#f4f2fa}
    #phone scrolledwindow, #phone viewport {background:transparent; border:0}
    #phone button {background:#1c1b25; color:#ebe7f7; border:1px solid #2b2938; border-radius:10px; box-shadow:none; padding:5px 10px; transition:background 120ms ease}
    #phone button:hover {background:#2a2838; border-color:#3f3a55}
    #phone button.accent {background:#5b42a8; color:#ffffff; border-color:#7458cc}
    #phone button.accent:hover {background:#6e52c2}
    #phone button.icon-btn {padding:5px 8px; min-width:30px}
    #phone entry {background:#16151e; color:#ffffff; border:1px solid #2e2c3d; border-radius:10px; padding:6px 10px}
    #phone entry:focus {border-color:#7c5ce0}
    #phone label {text-shadow:none}
    #phone .pill-ok {color:#6ee7b7; font-size:12px; font-weight:bold}
    #phone .pill-off {color:#fca5a5; font-size:12px; font-weight:bold}
    #phone .pill-unknown {color:#c4b5fd; font-size:12px; font-weight:bold}
    #phone .section {color:#a78bfa; font-size:11px; font-weight:bold; letter-spacing:0.4px}
    #phone .primary {color:#f8f7fc; font-weight:bold}
    #phone .card {background:#181721; border:1px solid #262434; border-radius:12px; padding:10px 12px}
    #phone .card button {padding:2px 7px; min-height:20px; background:#252333; border-color:#333046}
    #phone .card button:hover {background:#34314a}
    #phone .card button.accent {background:#5b42a8; border-color:#7458cc; color:#ffffff}
    #phone .card button.accent:hover {background:#6e52c2}
    #phone .muted {color:#948ca8; font-size:12px}
    #phone .toast {background:#221e33; color:#d8ccff; border:1px solid #49387a; border-radius:9px; padding:6px 10px; font-size:12px}
    """
)
Gtk.StyleContext.add_provider_for_screen(
    Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
)

w = Gtk.Window(title="Nothing · Hub")
w.set_name("phone")
w.set_default_size(468, 690)
w.set_icon_name("phone")
w.connect("delete-event", lambda *a: w.hide() or True)

box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=14)
w.add(box)

hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
title = Gtk.Label(xalign=0)
title.set_markup('<span size="large" weight="bold">Nothing · Hub</span>')
pill_lbl = Gtk.Label(xalign=1)
pill_lbl.get_style_context().add_class("muted")
hdr.pack_start(title, True, True, 0)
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
send_entry = Gtk.Entry(placeholder_text="URL или текст → на телефон (USB / Wi-Fi)")
send_btn = Gtk.Button(label="Отправить")
send_btn.get_style_context().add_class("accent")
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
        lbl.set_max_width_chars(40)
        lbl.set_markup(
            "<b>"
            + GLib.markup_escape_text(name)
            + '</b>\n<span size="small" foreground="#a78bfa">'
            + GLib.markup_escape_text(host)
            + "</span>"
        )
        btn.add(lbl)
        btn.connect("clicked", lambda _, u=url: launch_pc(u))
        rows.add(btn)
    rows.show_all()


def update(message, pill, vpn_up, tabs):
    global data, busy, last_state, menu
    busy = False
    state = (message, pill, vpn_up, tuple(tabs))
    if state == last_state:
        return False
    last_state = state
    data = tabs
    feed.tabs(message, pill, tabs)
    pill_lbl.set_text(pill)
    ctx = pill_lbl.get_style_context()
    ctx.remove_class("pill-ok")
    ctx.remove_class("pill-off")
    ctx.remove_class("pill-unknown")
    if pill:
        if vpn_up is True:
            ctx.add_class("pill-ok")
        elif vpn_up is False:
            ctx.add_class("pill-off")
        else:
            ctx.add_class("pill-unknown")
    render()
    menu = Gtk.Menu()

    def item(label_txt, fn):
        it = Gtk.MenuItem(label=label_txt)
        it.connect("activate", fn)
        menu.append(it)

    item("Открыть Nothing · Hub  (Super+Shift+N)", lambda *_: w.show_all() or w.present())
    if pill:
        item(pill, lambda *_: refresh())
    item(message, lambda *_: refresh())
    if data:
        menu.append(Gtk.SeparatorMenuItem())
        for name, _host, url in data[:16]:
            item(name[:46], lambda _, u=url: launch_pc(u))
    menu.append(Gtk.SeparatorMenuItem())
    item("Из буфера → на телефон", send_clipboard)
    item("Отправить файл на телефон", lambda *_: w.show_all() or feed.pick_file())
    item("SMS / Сообщения", lambda *_: feed.open_sms())
    item("Найти телефон (звонок)", lambda *_: feed.ring_phone())
    item("Настройки GSConnect", lambda *_: threading.Thread(target=feed_bridge.gsconnect_preferences, daemon=True).start())
    item("Обновить", lambda *_: feed._refresh_all(refresh))
    item("Закрыть виджет", lambda *_: Gtk.main_quit())
    menu.show_all()
    ind.set_menu(menu)
    return False


snapshot = None


def poll_tabs():
    global snapshot
    msg, pill, vpn, tab_rows = readtabs()
    if tab_rows:
        snapshot = (time.monotonic(), list(tab_rows))
    elif pill and msg.startswith(("Откройте Firefox", "Firefox спит", "Firefox не отвечает")) and snapshot:
        age = int(time.monotonic() - snapshot[0])
        if age <= 180:
            return f"Снимок вкладок · {age} с назад", pill, vpn, snapshot[1]
        snapshot = None
    else:
        snapshot = None
    return msg, pill, vpn, tab_rows


def refresh(*_):
    global busy
    if not busy:
        busy = True
        threading.Thread(
            target=lambda: GLib.idle_add(update, *poll_tabs()), daemon=True
        ).start()
    return True


import feed_ui

feed = feed_ui.Feed(w, box, scroll, entry, send_box, act_box, ind, status, send_clipboard, refresh)
entry.connect("search-changed", render)
update("Подключение…", "", None, [])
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
