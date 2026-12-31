# SPDX-FileCopyrightText: GSConnect Developers https://github.com/GSConnect
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""Unified notification input: GSConnect Native Hub D-Bus + PC desktop monitor."""
from datetime import datetime
import hashlib
import html
import re
import unicodedata

import dbus
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib

import feed_bridge

_FDO = 'org.freedesktop.Notifications'
_GTK = 'org.gtk.Notifications'
_GS = 'org.gnome.Shell.Extensions.GSConnect'
_GS_HUB_PATH = '/org/gnome/Shell/Extensions/GSConnect/Notifications'
_GS_HUB_IFACE = 'org.gnome.Shell.Extensions.GSConnect.Notifications'

_RULES = [
    f"type='method_call',interface='{iface}',member='{method}',path='{path}'"
    for iface, method, path in (
        (_FDO, 'Notify', '/org/freedesktop/Notifications'),
        (_GTK, 'AddNotification', '/org/gtk/Notifications'),
        (_GTK, 'RemoveNotification', '/org/gtk/Notifications'),
    )
]

# Redact only real authentication/OTP/password notifications.
_SECRET_KW = re.compile(
    r'\b(?:код(?:а|ом|ы|у)?\s+(?:подтверждени\w*|входа|доступа|безопасности|авторизаци\w*)|'
    r'одноразов\w*\s+код\w*|проверочн\w*\s+код\w*|'
    r'парол\w*|otp|totp|2fa|mfa|passcode|password|one[\s-]time\s+code|'
    r'verification\s+code|security\s+code|auth(?:entication)?\s+code|'
    r'cvv|cvc|pin[\s-]?код\w*|пин[\s-]?код\w*|никому\s+не\s+сообщай\w*)\b',
    re.I,
)
_STANDALONE_OTP = re.compile(
    r'^(?:(?:code|код|otp|pin)[:\s#-]{0,4})?\d{4,8}$',
    re.I,
)
_TAGS = re.compile(r'<[^>]*>')


def _clean(text):
    if not isinstance(text, str):
        return ''
    text = unicodedata.normalize('NFKC', html.unescape(_TAGS.sub('', text)))
    return ' '.join(''.join(c for c in text if unicodedata.category(c) != 'Cf').split())


def _is_secret(app, title, body):
    joined = ' '.join(p for p in (app, title, body) if p)
    if _SECRET_KW.search(joined):
        return True
    if body and _STANDALONE_OTP.match(body.strip()):
        return True
    if not body and title and _STANDALONE_OTP.match(title.strip()):
        return True
    return False


def make_remote_uid(device_id, remote_id):
    return hashlib.blake2s(
        repr(('Телефон', str(device_id), str(remote_id))).encode(),
        digest_size=16,
    ).hexdigest()


def make_gtk_uid(appid, notif_id):
    return hashlib.blake2s(
        repr(('ПК', str(appid), str(notif_id))).encode(),
        digest_size=16,
    ).hexdigest()


def format_hub_event(raw):
    """Convert a GSConnect Hub D-Bus notification dictionary into a Feed event."""
    device_id = str(raw.get('deviceId', ''))
    remote_id = str(raw.get('remoteId', ''))
    app = _clean(str(raw.get('appName', ''))) or str(raw.get('deviceName', '')) or 'Телефон'
    title = _clean(str(raw.get('title', '')))
    body = _clean(str(raw.get('text', '')))
    totp_code = str(raw.get('totpCode', '')).strip()

    if not title and not body:
        return None

    if title == app and body:
        title, body = body, ''

    is_secret = _is_secret(app, title, body) or bool(totp_code)
    if is_secret:
        if _SECRET_KW.search(app):
            app = 'Телефон'
        title = 'Защищённое уведомление (код скрыт)'
        body = ''

    ts_ms = int(raw.get('time', 0) or 0)
    try:
        stamp = datetime.fromtimestamp(ts_ms / 1000.0) if ts_ms > 1e12 else datetime.now()
    except (OverflowError, OSError, ValueError):
        stamp = datetime.now()

    return {
        'origin': 'Телефон',
        'app': app[:80] or 'Телефон',
        'title': title[:180],
        'body': body[:700],
        'uid': make_remote_uid(device_id, remote_id),
        'stamp': stamp,
        'device_id': device_id,
        'remote_id': remote_id,
        'request_reply_id': str(raw.get('requestReplyId', '')),
        'actions': [str(a) for a in (raw.get('actions') or []) if str(a).strip()][:3],
        'totp_code': totp_code,
        'icon_path': str(raw.get('iconPath', '')),
        'is_clearable': bool(raw.get('isClearable', True)),
        'is_secret': is_secret,
    }


def _parse_local(interface, member, args, sender, serial, skip_gsconnect=True):
    if interface == _GTK and member == 'RemoveNotification':
        appid, uid = args[:2]
        if skip_gsconnect and str(appid).removesuffix('.desktop') == _GS:
            return None
        return ('remove', make_gtk_uid(appid, uid))

    if interface == _GTK and member == 'AddNotification':
        appid, uid, props = args[:3]
        if skip_gsconnect and str(appid).removesuffix('.desktop') == _GS:
            return None
        title = _clean(props.get('title'))
        body = _clean(props.get('body'))
        app = str(appid).rsplit('.', 1)[-1]
        event_uid = make_gtk_uid(appid, uid)
    elif interface == _FDO and member == 'Notify':
        app, replaces, _, title, body, _, hints, _ = args[:8]
        appid = hints.get('desktop-entry', app)
        if skip_gsconnect and str(appid).removesuffix('.desktop') == _GS:
            return None
        app = _clean(app) or _clean(appid)
        title, body = _clean(title), _clean(body)
        key = (sender, 'replace', replaces) if replaces else (sender, 'new', serial)
        event_uid = hashlib.blake2s(repr(('ПК', *key)).encode(), digest_size=16).hexdigest()
    else:
        return None

    if not title and not body:
        return None

    phone = str(appid).removesuffix('.desktop') == _GS or app in ('GSConnect', 'Nothing Phone 2a')
    if phone and skip_gsconnect:
        return None

    if phone and title and body:
        app, title, body = title, body, ''
        if ': ' in title:
            title, body = title.split(': ', 1)

    is_secret = _is_secret(app, title, body)
    if is_secret:
        if _SECRET_KW.search(app):
            app = ''
        title, body = 'Защищённое уведомление (код скрыт)', ''

    origin = 'Телефон' if phone else 'ПК'
    return (
        'add',
        {
            'origin': origin,
            'app': (app[:80] or origin),
            'title': title[:180],
            'body': body[:700],
            'uid': event_uid,
            'stamp': datetime.now(),
            'device_id': '',
            'remote_id': '',
            'request_reply_id': '',
            'actions': [],
            'totp_code': '',
            'icon_path': '',
            'is_clearable': True,
            'is_secret': is_secret,
        },
    )


class InputHandle:
    """Keeps both D-Bus connections alive and cleanly unregisters on exit."""

    def __init__(self, monitor_bus, signal_bus, client_name):
        self.monitor_bus = monitor_bus
        self.signal_bus = signal_bus
        self.client_name = client_name

    def close(self):
        try:
            feed_bridge.hub_unregister_client(self.client_name, self.signal_bus)
        except Exception:
            pass
        for b in (self.monitor_bus, self.signal_bus):
            try:
                b.close()
            except Exception:
                pass


def start(on_add, on_remove=None, on_config=None):
    """Start native GSConnect Hub subscription + local PC D-Bus monitor."""
    loop = DBusGMainLoop()
    signal_bus = dbus.SessionBus(private=True, mainloop=loop)
    monitor_bus = dbus.SessionBus(private=True, mainloop=loop)
    client_name = signal_bus.get_unique_name()
    hub_active = {'value': False}

    def deliver_add(event, silent=False):
        on_add(event, silent=silent)
        return GLib.SOURCE_REMOVE

    def deliver_remove(uid):
        if on_remove:
            on_remove(uid)
        return GLib.SOURCE_REMOVE

    def deliver_config():
        if on_config:
            on_config()
        return GLib.SOURCE_REMOVE

    def hydrate_from_hub():
        registered = feed_bridge.hub_register_client(client_name, signal_bus)
        items = feed_bridge.hub_get_notifications()
        if items is None:
            hub_active['value'] = False
            return False
        hub_active['value'] = bool(registered or items is not None)
        for raw in reversed(items):
            ev = format_hub_event(raw)
            if ev:
                GLib.idle_add(deliver_add, ev, True)
        GLib.idle_add(deliver_config)
        return True

    def on_hub_added(raw_dict):
        hub_active['value'] = True
        ev = format_hub_event(raw_dict)
        if ev:
            GLib.idle_add(deliver_add, ev, False)

    def on_hub_removed(device_id, remote_id):
        uid = make_remote_uid(device_id, remote_id)
        GLib.idle_add(deliver_remove, uid)

    def on_hub_config_changed(_device_id):
        GLib.idle_add(deliver_config)

    def on_name_owner_changed(name, _old_owner, new_owner):
        if str(name) == _GS:
            if str(new_owner):
                GLib.timeout_add(450, lambda: (hydrate_from_hub() and False) or False)
            else:
                hub_active['value'] = False

    signal_bus.add_signal_receiver(
        on_hub_added,
        dbus_interface=_GS_HUB_IFACE,
        signal_name='NotificationAdded',
        bus_name=_GS,
        path=_GS_HUB_PATH,
    )
    signal_bus.add_signal_receiver(
        on_hub_removed,
        dbus_interface=_GS_HUB_IFACE,
        signal_name='NotificationRemoved',
        bus_name=_GS,
        path=_GS_HUB_PATH,
    )
    signal_bus.add_signal_receiver(
        on_hub_config_changed,
        dbus_interface=_GS_HUB_IFACE,
        signal_name='ConfigChanged',
        bus_name=_GS,
        path=_GS_HUB_PATH,
    )
    signal_bus.add_signal_receiver(
        on_name_owner_changed,
        dbus_interface='org.freedesktop.DBus',
        signal_name='NameOwnerChanged',
        arg0=_GS,
    )

    hydrate_from_hub()

    def receive_local(_connection, message):
        if message.get_type() != dbus.lowlevel.MESSAGE_TYPE_METHOD_CALL:
            return
        try:
            parsed = _parse_local(
                message.get_interface(),
                message.get_member(),
                message.get_args_list(byte_arrays=True),
                message.get_sender(),
                message.get_serial(),
                skip_gsconnect=hub_active['value'],
            )
        except (TypeError, ValueError, AttributeError, dbus.DBusException):
            return
        if not parsed:
            return
        kind, payload = parsed
        if kind == 'add':
            GLib.idle_add(deliver_add, payload, False)
        elif kind == 'remove':
            GLib.idle_add(deliver_remove, payload)
        return dbus.lowlevel.HANDLER_RESULT_HANDLED

    monitor_bus.add_message_filter(receive_local)
    try:
        monitor_bus.call_blocking(
            'org.freedesktop.DBus',
            '/org/freedesktop/DBus',
            'org.freedesktop.DBus.Monitoring',
            'BecomeMonitor',
            'asu',
            (_RULES, 0),
            timeout=3,
        )
    except Exception:
        monitor_bus.close()
        signal_bus.close()
        raise

    return InputHandle(monitor_bus, signal_bus, client_name)
