#!/usr/bin/python3
# SPDX-FileCopyrightText: GSConnect Developers https://github.com/GSConnect
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""Headless smoke tests + visual screenshot render for the redesigned Nothing Hub."""
import os
from pathlib import Path
import sys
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
ev_tg_1 = feed_input.format_hub_event({
    "deviceId": "dev1",
    "deviceName": "Nothing Phone 2a",
    "remoteId": "notif-tg-1",
    "appName": "Telegram",
    "title": "Иван",
    "text": "Скинул финальные рендеры и архив 2026, посмотри как освободишься",
    "time": int(time.time() * 1000) - 90_000,
    "isClearable": True,
    "requestReplyId": "reply-uuid-1",
    "actions": ["Прочитано"],
    "totpCode": "",
    "iconPath": "",
})
ev_tg_2 = feed_input.format_hub_event({
    "deviceId": "dev1",
    "deviceName": "Nothing Phone 2a",
    "remoteId": "notif-tg-2",
    "appName": "Telegram",
    "title": "Дизайн-чат",
    "text": "Обновили макеты главной страницы",
    "time": int(time.time() * 1000) - 30_000,
    "isClearable": True,
    "requestReplyId": "reply-uuid-2",
    "actions": [],
    "totpCode": "",
    "iconPath": "",
})
ev_otp = feed_input.format_hub_event({
    "deviceId": "dev1",
    "deviceName": "Nothing Phone 2a",
    "remoteId": "notif-bank-1",
    "appName": "Т-Банк",
    "title": "Т-Банк",
    "text": "Код подтверждения: 482910. Никому не сообщайте.",
    "time": int(time.time() * 1000) - 10_000,
    "isClearable": True,
    "requestReplyId": "",
    "actions": [],
    "totpCode": "482910",
    "iconPath": "",
})
assert ev_otp["is_secret"]
assert "482910" not in ev_otp["title"]
assert "482910" not in ev_otp["body"]
assert ev_otp["totp_code"] == "482910"

# 3. Offscreen GTK3 UI + interactive controls + two-way dismiss + screenshot render
dismissed = []
feed_input.start = lambda on_add, on_remove=None, on_config=None: None
feed_bridge.media = lambda key=None, player_index=0: None
feed_bridge.hub_get_config = lambda dev="": {
    "deviceId": "dev1",
    "deviceName": "Nothing Phone 2a",
    "ignoreOld": True,
    "syncExisting": False,
    "hubOnly": False,
    "mutedApps": ["Сервисы Google Play"],
    "directHosts": ["100.87.198.105"],
    "hubClients": 1,
}
feed_bridge.tailscale_phone_info = lambda: (True, "100.87.198.105", "nothing-phone-evox")
feed_bridge.hub_dismiss_notification = lambda d, r: dismissed.append((d, r)) or (True, "OK")

# Isolate history file during tests
import feed_ui
feed_ui._HISTORY_PATH = "/tmp/nothing-hub-test-history.json"
if os.path.exists(feed_ui._HISTORY_PATH):
    os.unlink(feed_ui._HISTORY_PATH)

source = (Path(__file__).parent / "tabs.py").read_text()
source = source[: source.index("lock = open")] + source[source.index("css = Gtk.CssProvider()"):]
source = (
    source[: source.index('update("Nothing Phone 2a"')]
    .replace('Gtk.Window(title="Nothing Hub")', "Gtk.OffscreenWindow()")
    .replace("AI.IndicatorStatus.ACTIVE", "AI.IndicatorStatus.PASSIVE")
)
exec(source)

update("Nothing Phone 2a", "Вкладки телефона", "20%  Wi-Fi + TS", "link", False, True, [])

feed.receive_event(ev_tg_1)
feed.receive_event(ev_tg_2)
feed.receive_event(ev_otp)
feed.receive("ПК", "Файлы", "Загрузка завершена", "gsconnect-v74.zip сохранён в Загрузки", "pc-1")

feed.filter("Телефон")
assert len(feed.rows.get_children()) == 2
feed.filter("Все")
assert len(feed.rows.get_children()) == 3

w.set_size_request(484, 700)
w.show_all()

shot_path = sys.argv[1] if len(sys.argv) > 1 else ""


def finish():
    feed.apply(["VK Музыка (Телефон)", "Никак", True, "Артем Пора Домой, FADE031", 3, 0])
    assert feed.switch_player_btn.get_visible()
    assert feed.play_dot.get_visible()
    assert not feed.tabs_wrap.get_visible()

    if shot_path:
        while Gtk.events_pending():
            Gtk.main_iteration()
        pix = w.get_pixbuf()
        if pix:
            pix.savev(shot_path, "png", [], [])

    # Verify remote & local dismiss after screenshot capture
    feed.remove_uid(ev_otp["uid"])
    assert len(feed.events) == 3
    feed.dismiss(ev_tg_1["uid"])
    assert len(feed.events) == 2
    time.sleep(0.1)
    assert ("dev1", "notif-tg-1") in dismissed
    if os.path.exists(feed_ui._HISTORY_PATH):
        os.unlink(feed_ui._HISTORY_PATH)
    Gtk.main_quit()


GLib.timeout_add(350, finish)
Gtk.main()
print("ALL HUB CHECKS PASSED")
