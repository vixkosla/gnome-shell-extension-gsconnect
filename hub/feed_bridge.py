# SPDX-FileCopyrightText: GSConnect Developers https://github.com/GSConnect
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""Hybrid GSConnect (Wi-Fi / Tailscale) + Notification Hub + MPRIS + ADB bridge."""
import json
import os
import re
import subprocess
import dbus

serial = "0005014BT000458"

_GS_DEST = "org.gnome.Shell.Extensions.GSConnect"
_GS_PATH = "/org/gnome/Shell/Extensions/GSConnect"
_GS_HUB_PATH = "/org/gnome/Shell/Extensions/GSConnect/Notifications"
_GS_HUB_IFACE = "org.gnome.Shell.Extensions.GSConnect.Notifications"
_MPRIS_PREFIX = "org.mpris.MediaPlayer2."
_MPRIS_PATH = "/org/mpris/MediaPlayer2"
_MPRIS_PLAYER = "org.mpris.MediaPlayer2.Player"

_NICE_PLAYER = {
    "vk": "VK",
    "vkmusic": "VK Музыка",
    "yandexmusic": "Яндекс Музыка",
    "youtube": "YouTube",
    "youtubemusic": "YT Music",
    "firefox": "Firefox",
    "brave": "Brave",
    "chrome": "Chrome",
    "spotify": "Spotify",
    "music": "Музыка",
    "chromium": "Chromium",
    "vivaldi": "Vivaldi",
    "mpv": "mpv",
    "vlc": "VLC",
    "telegram": "Telegram",
}


def _session_bus():
    return dbus.SessionBus()


def _hub_iface(bus=None):
    bus = bus or _session_bus()
    return dbus.Interface(bus.get_object(_GS_DEST, _GS_HUB_PATH), _GS_HUB_IFACE)


def tailscale_phone_info():
    """Return (online, ipv4, hostname) for the Android Tailscale peer."""
    try:
        raw = subprocess.check_output(
            ["tailscale", "status", "--json"],
            stderr=subprocess.DEVNULL,
            timeout=2,
            text=True,
        )
        data = json.loads(raw)
        peers = list((data.get("Peer") or {}).values())
        # Prefer explicit nothing-phone-evox peer first
        for peer in peers:
            if peer.get("HostName") == "nothing-phone-evox":
                ips = peer.get("TailscaleIPs") or []
                ip4 = next((ip for ip in ips if "." in ip), "")
                return bool(peer.get("Online", False)), ip4, "nothing-phone-evox"
        # Fallback: any online Android peer
        for peer in peers:
            if peer.get("OS") == "android" and peer.get("Online"):
                ips = peer.get("TailscaleIPs") or []
                ip4 = next((ip for ip in ips if "." in ip), "")
                return True, ip4, str(peer.get("HostName") or "android")
    except Exception:
        pass
    return False, "", ""


def gsconnect_devices():
    """Return list of managed GSConnect devices sorted (connected paired first)."""
    try:
        bus = _session_bus()
        om = dbus.Interface(
            bus.get_object(_GS_DEST, _GS_PATH),
            "org.freedesktop.DBus.ObjectManager",
        )
        objs = om.GetManagedObjects()
    except Exception:
        return []

    devices = []
    for path, ifaces in objs.items():
        dev = ifaces.get("org.gnome.Shell.Extensions.GSConnect.Device")
        if not dev:
            continue
        devices.append({
            "path": str(path),
            "id": str(dev.get("Id", str(path).rsplit("/", 1)[-1])),
            "name": str(dev.get("Name", "Phone")),
            "connected": bool(dev.get("Connected", False)),
            "paired": bool(dev.get("Paired", False)),
            "type": str(dev.get("Type", "phone")),
        })

    devices.sort(key=lambda d: (not d["connected"], not d["paired"], d["name"]))
    return devices


def gsconnect_status():
    """Return (device_path, device_id, name, battery_pct, charging) for connected paired phone, or None."""
    try:
        bus = _session_bus()
    except Exception:
        return None

    for dev in gsconnect_devices():
        if not dev["connected"] or not dev["paired"]:
            continue
        path = dev["path"]
        pct = None
        charging = False
        try:
            acts = dbus.Interface(bus.get_object(_GS_DEST, path), "org.gtk.Actions")
            desc = acts.Describe("battery")
            if desc and len(desc) >= 3 and desc[2]:
                st = desc[2][0]
                charging = bool(st[0])
                level = int(st[2])
                if 0 <= level <= 100:
                    pct = level
        except Exception:
            pass
        return path, dev["id"], dev["name"], pct, charging
    return None


def gsconnect_service_action(action_name, param=None):
    """Invoke a service-level GSConnect GAction (e.g. 'refresh', 'preferences', 'connect')."""
    try:
        bus = _session_bus()
        acts = dbus.Interface(bus.get_object(_GS_DEST, _GS_PATH), "org.gtk.Actions")
        params = [dbus.String(param)] if param is not None else dbus.Array([], signature="v")
        acts.Activate(action_name, params, dbus.Dictionary({}, signature="sv"))
        return True, "OK"
    except Exception as exc:
        return False, f"GSConnect: {exc}"


def gsconnect_action(action_name, param=None, device_path=None):
    """Invoke a GSConnect action on the connected phone over Wi-Fi / Tailscale."""
    if device_path is None:
        info = gsconnect_status()
        if not info:
            return False, "Телефон не в сети (Wi-Fi / GSConnect)"
        device_path = info[0]
    try:
        bus = _session_bus()
        acts = dbus.Interface(bus.get_object(_GS_DEST, device_path), "org.gtk.Actions")
        if param is None:
            params = dbus.Array([], signature="v")
        elif isinstance(param, tuple):
            params = [dbus.Struct(param)]
        else:
            params = [dbus.String(param)]
        acts.Activate(action_name, params, dbus.Dictionary({}, signature="sv"))
        return True, "OK"
    except Exception as exc:
        return False, f"GSConnect: {exc}"


def gsconnect_share_file(filepath, open_on_device=False):
    if not filepath or not os.path.isfile(filepath):
        return False, "Файл не найден"
    uri = "file://" + os.path.abspath(filepath)
    return gsconnect_action("shareFile", (dbus.String(uri), dbus.Boolean(open_on_device)))


def gsconnect_share_text(text):
    text = (text or "").strip()
    if not text:
        return False, "Пустой текст"
    return gsconnect_action("shareText", text)


def gsconnect_sms():
    return gsconnect_action("sms")


def gsconnect_refresh():
    return gsconnect_service_action("refresh")


def gsconnect_connect_host(host):
    host = (host or "").strip()
    if not host:
        return False, "Не указан адрес"
    uri = host if "://" in host else f"lan://{host}"
    return gsconnect_service_action("connect", uri)


def gsconnect_preferences():
    return gsconnect_service_action("preferences")


def _unpack_hub_item(raw):
    return {
        "deviceId": str(raw.get("deviceId", "")),
        "deviceName": str(raw.get("deviceName", "")),
        "remoteId": str(raw.get("remoteId", "")),
        "appName": str(raw.get("appName", "")),
        "title": str(raw.get("title", "")),
        "text": str(raw.get("text", "")),
        "time": int(raw.get("time", 0) or 0),
        "isClearable": bool(raw.get("isClearable", True)),
        "requestReplyId": str(raw.get("requestReplyId", "")),
        "actions": [str(a) for a in (raw.get("actions") or [])],
        "totpCode": str(raw.get("totpCode", "")),
        "iconPath": str(raw.get("iconPath", "")),
    }


def hub_get_notifications():
    try:
        items = _hub_iface().GetNotifications()
        return [_unpack_hub_item(it) for it in items]
    except Exception:
        return None


def hub_get_config(device_id=""):
    try:
        raw = _hub_iface().GetHubConfig(dbus.String(device_id or ""))
        return {
            "deviceId": str(raw.get("deviceId", "")),
            "deviceName": str(raw.get("deviceName", "")),
            "ignoreOld": bool(raw.get("ignoreOld", True)),
            "syncExisting": bool(raw.get("syncExisting", False)),
            "hubOnly": bool(raw.get("hubOnly", False)),
            "mutedApps": [str(a) for a in (raw.get("mutedApps") or [])],
            "directHosts": [str(h) for h in (raw.get("directHosts") or [])],
            "hubClients": int(raw.get("hubClients", 0) or 0),
        }
    except Exception:
        return None


def hub_set_option(device_id, key, value):
    try:
        if isinstance(value, bool):
            variant = dbus.Boolean(value)
        elif isinstance(value, (list, tuple)):
            variant = dbus.Array([dbus.String(str(x)) for x in value], signature="s")
        else:
            variant = dbus.String(str(value))
        ok = bool(_hub_iface().SetHubOption(dbus.String(device_id or ""), dbus.String(key), variant))
        return ok, "Сохранено" if ok else "Не удалось изменить настройку"
    except Exception as exc:
        return False, f"GSConnect Hub: {exc}"


def hub_set_remote_app_muted(device_id, app_name, muted):
    if not app_name:
        return False, "Неизвестное приложение"
    try:
        ok = bool(
            _hub_iface().SetRemoteAppMuted(
                dbus.String(device_id or ""),
                dbus.String(app_name),
                dbus.Boolean(bool(muted)),
            )
        )
        msg = f"Скрыто: {app_name}" if muted else f"Возвращено: {app_name}"
        return ok, msg if ok else "Не удалось обновить список"
    except Exception as exc:
        return False, f"GSConnect Hub: {exc}"


def hub_register_client(client_name, bus=None):
    try:
        return bool(_hub_iface(bus).RegisterClient(dbus.String(client_name)))
    except Exception:
        return False


def hub_unregister_client(client_name, bus=None):
    try:
        return bool(_hub_iface(bus).UnregisterClient(dbus.String(client_name)))
    except Exception:
        return False


def hub_dismiss_notification(device_id, remote_id):
    if not device_id or not remote_id:
        return False, "Нет идентификатора уведомления"
    try:
        ok = bool(_hub_iface().DismissNotification(dbus.String(device_id), dbus.String(remote_id)))
        return ok, "Закрыто на телефоне" if ok else "Устройство не найдено"
    except Exception as exc:
        return False, f"GSConnect Hub: {exc}"


def hub_reply_notification(device_id, request_reply_id, message):
    if not device_id or not request_reply_id or not (message or "").strip():
        return False, "Пустой ответ"
    try:
        ok = bool(
            _hub_iface().ReplyNotification(
                dbus.String(device_id),
                dbus.String(request_reply_id),
                dbus.String(message.strip()),
            )
        )
        return ok, "Ответ отправлен" if ok else "Не удалось отправить ответ"
    except Exception as exc:
        return False, f"GSConnect Hub: {exc}"


def hub_activate_action(device_id, remote_id, action_label):
    if not device_id or not remote_id or not action_label:
        return False, "Некорректное действие"
    try:
        ok = bool(
            _hub_iface().ActivateAction(
                dbus.String(device_id),
                dbus.String(remote_id),
                dbus.String(action_label),
            )
        )
        return ok, f"Выполнено: {action_label}" if ok else "Не удалось выполнить действие"
    except Exception as exc:
        return False, f"GSConnect Hub: {exc}"


def hub_copy_totp(device_id, remote_id, code):
    if not device_id or not remote_id or not code:
        return False, "Код недоступен"
    try:
        ok = bool(
            _hub_iface().CopyTotp(
                dbus.String(device_id),
                dbus.String(remote_id),
                dbus.String(code),
            )
        )
        return ok, "Код скопирован в буфер" if ok else "Не удалось скопировать код"
    except Exception as exc:
        return False, f"GSConnect Hub: {exc}"


def _clean_mpris_label(bus_name):
    short = bus_name[len(_MPRIS_PREFIX):]
    if short.startswith("GSConnect."):
        tail = short[len("GSConnect."):]
        tail = re.sub(r"^NothingPhone\w*?(?=[A-Z])", "", tail)
        tail = re.sub(r"^NothingPhone\w*", "", tail) or "Телефон"
        key = re.sub(r"[^a-z0-9]", "", tail.lower())
        return "Телефон", _NICE_PLAYER.get(key, tail)
    base = short.split(".")[0].lower()
    return "ПК", _NICE_PLAYER.get(base, short.split(".")[0].capitalize())


def _mpris_players():
    try:
        bus = _session_bus()
        names = bus.list_names()
    except Exception:
        return []

    found = []
    for name in names:
        sname = str(name)
        if not sname.startswith(_MPRIS_PREFIX):
            continue
        if "kdeconnect" in sname.lower():
            continue
        try:
            props = dbus.Interface(
                bus.get_object(sname, _MPRIS_PATH),
                "org.freedesktop.DBus.Properties",
            ).GetAll(_MPRIS_PLAYER)
        except Exception:
            continue
        status = str(props.get("PlaybackStatus", "Stopped"))
        meta = props.get("Metadata", {}) or {}
        title = str(meta.get("xesam:title", "")).strip()
        artists = meta.get("xesam:artist", [])
        artist = ""
        if isinstance(artists, (list, tuple)):
            artist = ", ".join(str(a).strip() for a in artists if str(a).strip())
        elif artists:
            artist = str(artists).strip()
        if artist.startswith(("http://", "https://")):
            artist = ""
        if not title and status == "Stopped":
            continue
        source, app = _clean_mpris_label(sname)
        is_phone = source == "Телефон"
        playing = status == "Playing"
        paused = status == "Paused"
        if playing and is_phone:
            prio = 0
        elif playing:
            prio = 1
        elif paused and is_phone:
            prio = 2
        elif paused:
            prio = 3
        elif is_phone and title:
            prio = 4
        else:
            prio = 5
        found.append((prio, source, app, title or app, artist, playing, sname))

    found.sort(key=lambda x: x[0])
    return found


def player(raw):
    """Parse Android `dumpsys media_session` output (unit checks & ADB fallback)."""
    target = re.search(r"Media button session is ([\w.]+)/", raw)
    if not target or target[1] in ("org.kde.kdeconnect_tp", "com.android.server.telecom"):
        return None
    for block in re.split(r"(?m)^ +package=", raw)[1:]:
        if block.splitlines()[0].strip() != target[1]:
            continue
        state = re.search(r"state=PlaybackState \{state=(\w+)", block)
        if not state or state[1] not in ("PLAYING", "PAUSED", "BUFFERING"):
            continue
        desc = re.search(r"metadata: .*?description=([^\n]+)", block)
        label = target[1].split(".")[-1].capitalize()
        title = re.sub(r"(, null)+$", "", desc[1]) if desc else ""
        return [label, title[:140] or label, state[1] == "PLAYING"]
    return None


def media(key=None, player_index=0):
    """Query or control active media session (Phone via GSConnect/ADB, or PC via MPRIS)."""
    mpris_method = {"previous": "Previous", "play-pause": "PlayPause", "next": "Next"}.get(key)
    players = _mpris_players()
    if players:
        idx = player_index % len(players)
        _, source, app, title, artist, playing, bus_name = players[idx]
        if mpris_method:
            try:
                bus = _session_bus()
                iface = dbus.Interface(bus.get_object(bus_name, _MPRIS_PATH), _MPRIS_PLAYER)
                getattr(iface, mpris_method)()
            except Exception:
                pass
        badge = f"{app} ({source})"
        return [badge, title[:140], playing, artist[:100], len(players), idx]

    cmd = ["adb", "-s", serial, "shell"]
    try:
        raw = subprocess.check_output(
            cmd + ["dumpsys", "media_session"],
            timeout=3,
            stderr=subprocess.DEVNULL,
        ).decode(errors="replace")
    except Exception:
        return None
    session = player(raw)
    if not session:
        return None
    if key and key in ("previous", "play-pause", "next"):
        try:
            subprocess.run(cmd + ["cmd", "media_session", "dispatch", key], timeout=3, check=True)
        except Exception:
            pass
    return [f"{session[0]} (Телефон)", session[1], session[2], "", 1, 0]
