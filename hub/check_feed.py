#!/usr/bin/python3
# SPDX-FileCopyrightText: GSConnect Developers https://github.com/GSConnect
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""Headless smoke tests for the integrated Nothing · Hub UI & bridge."""
from pathlib import Path
import time

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk

import feed_bridge
import feed_input

# 1. Media parser checks
assert feed_bridge.player(
    "Media button session is org.mozilla.firefox/test\n"
    "  package=org.mozilla.firefox\n"
    "  state=PlaybackState {state=PLAYING(3)\n"
    "  metadata: size=3, description=Music"
) == ["Firefox", "Music", True]
assert not feed_bridge.player("Media button session is org.kde.kdeconnect_tp/test")
assert feed_bridge._clean_mpris_label("org.mpris.MediaPlayer2.GSConnect.NothingPhone2aVKMusic") == (
    "Телефон",
    "VK Музыка",
)

# 2. Structured Hub event formatting + secret/OTP masking checks
ev_normal = feed_input.format_hub_event({
    "deviceId": "dev1",
    "deviceName": "Nothing Phone 2a",
    "remoteId": "notif-tg-1",
    "appName": "Telegram",
    "title": "Иван",
    "text": "Скинул архив 2026",
    "time": int(time.time() * 1000),
    "isClearable": True,
    "requestReplyId": "reply-uuid-1",
    "actions": ["Отметить прочитанным"],
    "totpCode": "",
})
assert ev_normal["origin"] == "Телефон"
assert ev_normal["app"] == "Telegram"
assert ev_normal["title"] == "Иван"
assert ev_normal["body"] == "Скинул архив 2026"
assert ev_normal["request_reply_id"] == "reply-uuid-1"
assert ev_normal["actions"] == ["Отметить прочитанным"]
assert not ev_normal["is_secret"]

ev_otp = feed_input.format_hub_event({
    "deviceId": "dev1",
    "deviceName": "Nothing Phone 2a",
    "remoteId": "notif-bank-1",
    "appName": "Т-Банк",
    "title": "Т-Банк",
    "text": "Код подтверждения: 482910. Никому не сообщайте.",
    "time": int(time.time() * 1000),
    "isClearable": True,
    "requestReplyId": "",
    "actions": [],
    "totpCode": "482910",
})
assert ev_otp["is_secret"]
assert "482910" not in ev_otp["title"]
assert "482910" not in ev_otp["body"]
assert ev_otp["totp_code"] == "482910"

# 3. Offscreen GTK3 UI + interactive controls + two-way dismiss test
dismissed = []
feed_input.start = lambda on_add, on_remove=None: None
feed_bridge.media = lambda key=None, player_index=0: None
feed_bridge.hub_dismiss_notification = lambda d, r: dismissed.append((d, r)) or (True, "OK")

source = (Path(__file__).parent / "tabs.py").read_text()
source = source[: source.index("lock = open")] + source[source.index("css = Gtk.CssProvider()"):]
source = (
    source[: source.index('update("Подключение')]
    .replace('Gtk.Window(title="Nothing · Hub")', "Gtk.OffscreenWindow()")
    .replace("AI.IndicatorStatus.ACTIVE", "AI.IndicatorStatus.PASSIVE")
)
exec(source)

update(
    "Firefox  ·  Вкладки: 2",
    "⚡ 53%  ·  FlClashX ✓",
    True,
    [
        ("GitHub — Nothing Phone 2a", "github.com", "https://github.com"),
        ("SonicXBoy Portfolio", "sonicxboy.dev", "https://sonicxboy.dev"),
    ],
)

feed.receive_event(ev_normal)
feed.receive_event(ev_otp)
feed.receive("ПК", "Файлы", "Загрузка завершена", "Архив сохранён в Main", "pc-1")

feed.filter("Телефон")
assert len(feed.rows.get_children()) == 2
feed.filter("Все")
assert len(feed.rows.get_children()) == 3

# Simulate remote dismissal signal from phone
feed.remove_uid(ev_otp["uid"])
assert len(feed.events) == 2

# Simulate local dismissal in Hub -> triggers GSConnect Hub DismissNotification
feed.dismiss(ev_normal["uid"])
assert len(feed.events) == 1
time.sleep(0.1)
assert ("dev1", "notif-tg-1") in dismissed

w.show_all()


def finish():
    feed.apply(["Телефон · VK Музыка", "GASER", True, "neabonent prod.", 2, 0])
    assert feed.switch_player_btn.get_visible()
    Gtk.main_quit()


GLib.timeout_add(300, finish)
Gtk.main()
print("ALL HUB CHECKS PASSED")
