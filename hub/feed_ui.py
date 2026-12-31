# SPDX-FileCopyrightText: GSConnect Developers https://github.com/GSConnect
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""Nothing Hub UI — industrial monochrome desktop hub integrated with GSConnect."""
from datetime import datetime
import json
import os
import subprocess
import threading

import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango

import feed_bridge
import feed_input

_HISTORY_PATH = os.path.join(
    os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
    "gsconnect",
    "hub-history.json",
)
_HISTORY_MAX = 80


def box(vertical=False, gap=6):
    return Gtk.Box(
        orientation=Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL,
        spacing=gap,
    )


def label(text, style="muted", max_chars=44):
    lbl = Gtk.Label(label=text, xalign=0)
    lbl.set_ellipsize(Pango.EllipsizeMode.END)
    lbl.set_max_width_chars(max_chars)
    for cls in style.split():
        lbl.get_style_context().add_class(cls)
    return lbl


def button(text, fn, icon=False, tooltip=None, style=None):
    btn = (
        Gtk.Button.new_from_icon_name(text, Gtk.IconSize.BUTTON)
        if icon
        else Gtk.Button(label=text)
    )
    if tooltip:
        btn.set_tooltip_text(tooltip)
    if style:
        for cls in style.split():
            btn.get_style_context().add_class(cls)
    btn.connect("clicked", lambda *_: fn())
    return btn


class Feed:
    def __init__(
        self,
        window,
        root,
        scroll,
        entry,
        send,
        actions,
        indicator,
        toast_lbl,
        settings_btn,
        on_clip,
        on_refresh,
        on_mirror,
    ):
        self.events = []
        self.scope = "Все"
        self.open_groups = set()
        self.replying_uid = None
        self.ind = indicator
        self.window = window
        self.busy = False
        self.unread = 0
        self.player_index = 0
        self.player_count = 0
        self.usb_connected = False
        self.phone_online = False
        self.toast_lbl = toast_lbl
        self._toast_timer = None
        self._history_timer = None
        self._icon_cache = {}
        self._hub_config = None
        self._syncing_settings = False
        self._on_refresh = on_refresh

        for child in (entry, send, actions, scroll):
            if child.get_parent() == root:
                root.remove(child)

        # 0. Collapsible Inline Settings & Tailscale Drawer (toggled via header gear)
        self.settings_revealer = Gtk.Revealer(transition_duration=140)
        self._build_settings_drawer()
        root.add(self.settings_revealer)
        settings_btn.connect("clicked", lambda *_: self.toggle_settings())

        # 1. Compact Media Control Strip
        self.player_card = box(False, 8)
        self.player_card.get_style_context().add_class("media-strip")

        play_dot_box = box(True, 1)
        play_head = box(False, 6)
        self.play_dot = label("●", "nothing-dot", 2)
        self.play_dot.set_no_show_all(True)
        self.track = label("Плеер не активен", "primary", 30)
        play_head.add(self.play_dot)
        play_head.pack_start(self.track, True, True, 0)

        self.player_meta = label("Телефон и ПК", "muted", 36)
        play_dot_box.add(play_head)
        play_dot_box.add(self.player_meta)
        self.player_card.pack_start(play_dot_box, True, True, 0)

        ctrl_box = box(False, 3)
        ctrl_box.set_valign(Gtk.Align.CENTER)
        self.switch_player_btn = button(
            "⇄",
            self.cycle_player,
            False,
            "Переключить активный плеер",
            "ghost-btn",
        )
        self.switch_player_btn.set_no_show_all(True)
        ctrl_box.add(self.switch_player_btn)

        self.controls = []
        for key, icon, tip in [
            ("previous", "skip-backward", "Предыдущий трек"),
            ("play-pause", "playback-start", "Пауза / Воспроизведение"),
            ("next", "skip-forward", "Следующий трек"),
        ]:
            b = button(
                "media-" + icon + "-symbolic",
                lambda k=key: self.poll(k),
                True,
                tip,
                "icon-btn",
            )
            ctrl_box.add(b)
            b.set_sensitive(False)
            self.controls.append(b)
        self.player_card.pack_end(ctrl_box, False, False, 0)
        root.add(self.player_card)

        # 2. Compact Action Dock
        quick = box(False, 5)
        quick.add(button("Буфер", on_clip, False, "Открыть ссылку или отправить текст из буфера на телефон"))
        quick.add(button("Файл", self.pick_file, False, "Отправить файл на телефон по Wi-Fi"))
        quick.add(button("SMS", self.open_sms, False, "Открыть сообщения GSConnect"))
        quick.add(button("Найти", self.ring_phone, False, "Позвонить на телефон"))

        self.mirror_btn = button("Экран", on_mirror, False, "Открыть экран телефона через scrcpy (USB)")
        self.mirror_btn.set_no_show_all(True)
        quick.add(self.mirror_btn)

        self.expand = button("Отправить", self.toggle_drawer, False, "Отправить URL/текст или искать вкладки")
        quick.pack_start(self.expand, True, True, 0)
        quick.add(
            button(
                "view-refresh-symbolic",
                lambda: self._refresh_all(on_refresh),
                True,
                "Обновить статус и переподключить GSConnect",
                "icon-btn",
            )
        )
        root.add(quick)

        # Toast notification strip
        if toast_lbl.get_parent() == root:
            root.remove(toast_lbl)
        toast_lbl.set_no_show_all(True)
        toast_lbl.get_style_context().add_class("toast")
        root.add(toast_lbl)

        # Collapsible Send / Search Drawer
        self.more = Gtk.Revealer(transition_duration=140)
        extras = box(True, 6)
        extras.get_style_context().add_class("drawer")
        extras.add(send)
        extras.add(entry)
        self.more.add(extras)
        root.add(self.more)

        # 3. Browser Tabs Container (hidden completely when no USB tabs are present)
        self.tabs_wrap = box(True, 6)
        self.tabs_wrap.set_no_show_all(True)
        self.heading = label("Вкладки телефона", "subhead", 44)
        self.tabs_wrap.add(self.heading)
        self.scroll = scroll
        scroll.set_min_content_height(96)
        scroll.set_max_content_height(152)
        scroll.set_propagate_natural_height(True)
        self.tabs_wrap.add(scroll)
        root.add(self.tabs_wrap)

        # 4. Segmented Notifications Filter Bar
        bar = box(False, 5)
        self.filters = {}
        for name in ("Все", "Телефон", "ПК"):
            b = button(name, lambda n=name: self.filter(n), False, None, "seg-btn")
            self.filters[name] = b
            bar.add(b)
        self.clear_btn = button("Очистить", self.clear, False, "Закрыть показанные уведомления", "ghost-btn")
        bar.pack_end(self.clear_btn, False, False, 0)
        root.add(bar)

        # 5. Scrollable Grouped Notification Feed
        self.rows = box(True, 7)
        area = Gtk.ScrolledWindow()
        area.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        area.set_min_content_height(260)
        area.add(self.rows)
        root.pack_start(area, True, True, 0)

        self._load_history()
        self.filter("Все")
        self.monitor = feed_input.start(self.receive_event, self.remove_uid, self.load_hub_config)
        self.load_hub_config()

        window.connect(
            "key-press-event",
            lambda w, e: (w.hide() or True) if e.keyval == Gdk.KEY_Escape else False,
        )
        window.connect("show", self.shown)
        GLib.timeout_add_seconds(4, self.tick)

    def _build_settings_drawer(self):
        panel = box(True, 8)
        panel.get_style_context().add_class("drawer")

        top = box(False, 6)
        top.pack_start(label("Настройки интеграции", "subhead", 32), True, True, 0)
        top.pack_end(
            button(
                "Все настройки GSConnect",
                lambda: threading.Thread(target=feed_bridge.gsconnect_preferences, daemon=True).start(),
                False,
                "Открыть полное окно настроек GSConnect",
                "chip-btn",
            ),
            False,
            False,
            0,
        )
        panel.add(top)

        self._switches = {}
        rows_meta = [
            ("ignore-old-notifications", "Скрывать старые и повторные", "Не показывать старую шторку при переподключении"),
            ("hub-only-notifications", "Только в Hub (без дублей GNOME)", "Отключать баннеры GNOME, пока этот Hub запущен"),
            ("sync-existing-notifications", "Загружать шторку при подключении", "Запрашивать активные уведомления при входе телефона"),
        ]
        for key, title_txt, tip in rows_meta:
            row = box(False, 8)
            lbl = label(title_txt, "setting-lbl", 34)
            lbl.set_tooltip_text(tip)
            sw = Gtk.Switch()
            sw.set_valign(Gtk.Align.CENTER)
            sw.set_tooltip_text(tip)
            sw.connect("notify::active", lambda s, _p, k=key: self._on_switch_toggled(k, s.get_active()))
            row.pack_start(lbl, True, True, 0)
            row.pack_end(sw, False, False, 0)
            self._switches[key] = sw
            panel.add(row)

        # Tailscale direct auto-connect row
        ts_row = box(False, 6)
        self.ts_lbl = label("Tailscale автосвязь: проверка…", "muted", 30)
        self.ts_btn = button("Включить", self._toggle_tailscale_host, False, "Автоматически подключаться к телефону через Tailscale (4G/Wi-Fi)", "chip-btn")
        ts_row.pack_start(self.ts_lbl, True, True, 0)
        ts_row.pack_end(self.ts_btn, False, False, 0)
        panel.add(ts_row)

        # Muted Android apps chips container
        self.muted_wrap = box(True, 4)
        self.muted_wrap.set_no_show_all(True)
        self.muted_wrap.add(label("Скрытые приложения телефона", "muted", 36))
        self.muted_chips = Gtk.FlowBox()
        self.muted_chips.set_selection_mode(Gtk.SelectionMode.NONE)
        self.muted_chips.set_row_spacing(4)
        self.muted_chips.set_column_spacing(4)
        self.muted_chips.set_max_children_per_line(3)
        self.muted_wrap.add(self.muted_chips)
        panel.add(self.muted_wrap)

        self.settings_revealer.add(panel)

    def toggle_settings(self):
        opening = not self.settings_revealer.get_reveal_child()
        self.settings_revealer.set_reveal_child(opening)
        if opening:
            self.load_hub_config()

    def load_hub_config(self):
        def worker():
            cfg = feed_bridge.hub_get_config("")
            ts_online, ts_ip, ts_host = feed_bridge.tailscale_phone_info()
            GLib.idle_add(self._apply_hub_config, cfg, ts_online, ts_ip, ts_host)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_hub_config(self, cfg, ts_online, ts_ip, ts_host):
        self._hub_config = cfg
        self._ts_info = (ts_online, ts_ip, ts_host)
        self._syncing_settings = True
        try:
            if cfg:
                self._switches["ignore-old-notifications"].set_active(cfg["ignoreOld"])
                self._switches["hub-only-notifications"].set_active(cfg["hubOnly"])
                self._switches["sync-existing-notifications"].set_active(cfg["syncExisting"])
                for sw in self._switches.values():
                    sw.set_sensitive(True)

                hosts = cfg.get("directHosts") or []
                ts_enabled = bool(ts_ip and ts_ip in hosts)
                if ts_ip:
                    state_txt = "вкл." if ts_enabled else "выкл."
                    self.ts_lbl.set_text(f"Tailscale ({ts_ip}): {state_txt}")
                    self.ts_btn.set_label("Отключить" if ts_enabled else "Включить")
                    self.ts_btn.set_sensitive(True)
                else:
                    self.ts_lbl.set_text("Tailscale: телефон не найден")
                    self.ts_btn.set_label("Нет IP")
                    self.ts_btn.set_sensitive(False)

                # Update muted apps chips
                for ch in self.muted_chips.get_children():
                    self.muted_chips.remove(ch)
                muted = cfg.get("mutedApps") or []
                for app_name in muted:
                    chip = button(
                        f"{app_name} ×",
                        lambda a=app_name: self._set_app_muted(a, False),
                        False,
                        f"Вернуть уведомления от {app_name}",
                        "chip-btn",
                    )
                    self.muted_chips.add(chip)
                if muted:
                    for child in self.muted_wrap.get_children():
                        child.show_all()
                    self.muted_wrap.show()
                else:
                    self.muted_wrap.hide()
            else:
                for sw in self._switches.values():
                    sw.set_sensitive(False)
                self.ts_btn.set_sensitive(False)
                self.muted_wrap.hide()
        finally:
            self._syncing_settings = False
        return False

    def _on_switch_toggled(self, key, active):
        if self._syncing_settings:
            return
        dev_id = (self._hub_config or {}).get("deviceId", "")

        def worker():
            ok, msg = feed_bridge.hub_set_option(dev_id, key, bool(active))
            if not ok:
                GLib.idle_add(self.show_toast, msg)
                self.load_hub_config()

        threading.Thread(target=worker, daemon=True).start()

    def _toggle_tailscale_host(self):
        cfg = self._hub_config or {}
        _online, ts_ip, _host = getattr(self, "_ts_info", (False, "", ""))
        if not ts_ip:
            self.show_toast("Tailscale IP телефона не обнаружен")
            return
        hosts = list(cfg.get("directHosts") or [])
        if ts_ip in hosts:
            hosts = [h for h in hosts if h != ts_ip]
            toast_ok = f"Tailscale {ts_ip} убран из автоподключения"
        else:
            hosts.append(ts_ip)
            toast_ok = f"Tailscale {ts_ip} добавлен — пробую подключиться"

        def worker():
            ok, msg = feed_bridge.hub_set_option(cfg.get("deviceId", ""), "direct-hosts", hosts)
            GLib.idle_add(self.show_toast, toast_ok if ok else msg)
            self.load_hub_config()

        threading.Thread(target=worker, daemon=True).start()

    def _set_app_muted(self, app_name, muted):
        dev_id = (self._hub_config or {}).get("deviceId", "")

        def worker():
            ok, msg = feed_bridge.hub_set_remote_app_muted(dev_id, app_name, muted)
            GLib.idle_add(self.show_toast, msg)
            if ok and muted:
                GLib.idle_add(self._drop_app_events, app_name)
            self.load_hub_config()

        threading.Thread(target=worker, daemon=True).start()

    def _drop_app_events(self, app_name):
        low = app_name.casefold()
        self.events = [
            e for e in self.events
            if not (e["origin"] == "Телефон" and e["app"].casefold() == low)
        ]
        self._schedule_history_save()
        self.render()
        return False

    def _load_history(self):
        try:
            if not os.path.isfile(_HISTORY_PATH):
                return
            with open(_HISTORY_PATH, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if not isinstance(raw, list):
                return
            loaded = []
            for item in raw[:_HISTORY_MAX]:
                if not isinstance(item, dict) or not item.get("uid"):
                    continue
                ts = float(item.get("ts") or 0)
                loaded.append({
                    "origin": str(item.get("origin") or "ПК"),
                    "app": str(item.get("app") or ""),
                    "title": str(item.get("title") or ""),
                    "body": str(item.get("body") or ""),
                    "uid": str(item["uid"]),
                    "stamp": datetime.fromtimestamp(ts) if ts > 0 else datetime.now(),
                    "device_id": str(item.get("device_id") or ""),
                    "remote_id": str(item.get("remote_id") or ""),
                    "request_reply_id": "",
                    "actions": [],
                    "totp_code": "",
                    "icon_path": str(item.get("icon_path") or ""),
                    "is_clearable": bool(item.get("is_clearable", True)),
                    "is_secret": bool(item.get("is_secret", False)),
                })
            self.events = loaded
        except Exception:
            self.events = []

    def _schedule_history_save(self):
        if self._history_timer:
            GLib.source_remove(self._history_timer)
        self._history_timer = GLib.timeout_add(1500, self._save_history)

    def _save_history(self):
        self._history_timer = None
        try:
            os.makedirs(os.path.dirname(_HISTORY_PATH), exist_ok=True)
            serialized = []
            for ev in self.events[:_HISTORY_MAX]:
                serialized.append({
                    "origin": ev["origin"],
                    "app": ev["app"],
                    "title": ev["title"],
                    "body": "" if ev.get("is_secret") else ev["body"],
                    "uid": ev["uid"],
                    "ts": ev["stamp"].timestamp(),
                    "device_id": ev.get("device_id", ""),
                    "remote_id": ev.get("remote_id", ""),
                    "icon_path": ev.get("icon_path", ""),
                    "is_clearable": bool(ev.get("is_clearable", True)),
                    "is_secret": bool(ev.get("is_secret", False)),
                })
            tmp = _HISTORY_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(serialized, fh, ensure_ascii=False)
            os.replace(tmp, _HISTORY_PATH)
        except Exception:
            pass
        return False

    def _load_icon_widget(self, ev):
        path = ev.get("icon_path") or ""
        if path and os.path.isfile(path):
            pix = self._icon_cache.get(path)
            if pix is None:
                try:
                    pix = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, 20, 20, True)
                    self._icon_cache[path] = pix
                except Exception:
                    pix = None
            if pix is not None:
                img = Gtk.Image.new_from_pixbuf(pix)
                img.set_valign(Gtk.Align.CENTER)
                return img

        icon_name = "smartphone-symbolic" if ev["origin"] == "Телефон" else "computer-symbolic"
        img = Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.MENU)
        img.set_pixel_size(16)
        img.set_valign(Gtk.Align.CENTER)
        img.get_style_context().add_class("muted-icon")
        return img

    def _refresh_all(self, on_refresh):
        threading.Thread(target=feed_bridge.gsconnect_refresh, daemon=True).start()
        on_refresh()
        self.poll()
        self.load_hub_config()

    def show_toast(self, text, seconds=4):
        if self._toast_timer:
            GLib.source_remove(self._toast_timer)
            self._toast_timer = None
        if not text:
            self.toast_lbl.hide()
            return
        self.toast_lbl.set_text(text)
        self.toast_lbl.show()
        self._toast_timer = GLib.timeout_add_seconds(seconds, self._hide_toast)

    def _hide_toast(self):
        self._toast_timer = None
        self.toast_lbl.hide()
        return False

    def ring_phone(self):
        def worker():
            ok, msg = feed_bridge.gsconnect_action("ring")
            GLib.idle_add(self.show_toast, "Телефон звонит" if ok else msg)

        threading.Thread(target=worker, daemon=True).start()

    def open_sms(self):
        def worker():
            ok, msg = feed_bridge.gsconnect_sms()
            if not ok:
                GLib.idle_add(self.show_toast, msg)

        threading.Thread(target=worker, daemon=True).start()

    def pick_file(self):
        dlg = Gtk.FileChooserDialog(
            title="Отправить файл на телефон",
            parent=self.window if isinstance(self.window, Gtk.Window) else None,
            action=Gtk.FileChooserAction.OPEN,
        )
        dlg.add_buttons(
            Gtk.STOCK_CANCEL,
            Gtk.ResponseType.CANCEL,
            "Отправить",
            Gtk.ResponseType.OK,
        )
        resp = dlg.run()
        path = dlg.get_filename() if resp == Gtk.ResponseType.OK else None
        dlg.destroy()
        if not path:
            return

        def worker():
            ok, msg = feed_bridge.gsconnect_share_file(path)
            name = path.rsplit("/", 1)[-1]
            GLib.idle_add(self.show_toast, f"Отправка файла: {name}" if ok else msg)

        threading.Thread(target=worker, daemon=True).start()

    def cycle_player(self):
        if self.player_count > 1:
            self.player_index = (self.player_index + 1) % self.player_count
            self.poll()

    def set_connection_state(self, usb_connected, phone_online, tabs_title, tabs_data):
        self.usb_connected = bool(usb_connected)
        self.phone_online = bool(phone_online)
        self.mirror_btn.set_visible(self.usb_connected)
        has_tabs = bool(tabs_data)
        self.tabs_wrap.set_visible(has_tabs)
        if has_tabs:
            self.heading.set_text(tabs_title)
            self.tabs_wrap.show_all()
        if not self.events:
            self.render()

    def shown(self, *_args):
        self.unread = 0
        self.ind.set_label("", "")
        self.poll()
        self.load_hub_config()
        self.render()

    def tick(self):
        if self.window.get_visible():
            self.poll()
        return True

    def poll(self, key=None):
        if self.busy and not key:
            return
        self.busy = True
        idx = self.player_index

        def run():
            try:
                state = feed_bridge.media(key, idx)
            except (OSError, subprocess.SubprocessError):
                state = None
            GLib.idle_add(self.apply, state)
            if key:
                GLib.timeout_add(450, self.poll)

        threading.Thread(target=run, daemon=True).start()

    def apply(self, state):
        self.busy = False
        for b in self.controls:
            b.set_sensitive(bool(state))
        if state:
            badge = state[0]
            title = state[1]
            playing = bool(state[2])
            subtitle = state[3] if len(state) > 3 else ""
            self.player_count = int(state[4]) if len(state) > 4 else 1
            if len(state) > 5:
                self.player_index = int(state[5])
            self.play_dot.set_visible(playing)
            self.track.set_text(title)
            self.track.set_tooltip_text(f"{title} — {subtitle}" if subtitle else title)
            meta = f"{badge} — {subtitle}" if subtitle else badge
            self.player_meta.set_text(meta)
            self.switch_player_btn.set_visible(self.player_count > 1)
            icon = "pause" if playing else "start"
        else:
            self.player_count = 0
            self.play_dot.hide()
            self.switch_player_btn.hide()
            self.track.set_text("Плеер не активен")
            self.track.set_tooltip_text(None)
            self.player_meta.set_text("Телефон и ПК")
            icon = "start"
        self.controls[1].set_image(
            Gtk.Image.new_from_icon_name(
                "media-playback-" + icon + "-symbolic",
                Gtk.IconSize.BUTTON,
            )
        )

    def toggle_drawer(self):
        opening = not self.more.get_reveal_child()
        self.more.set_reveal_child(opening)
        self.expand.set_label("Свернуть" if opening else "Отправить")

    def receive(self, origin, app, title, body, uid):
        """Legacy tuple entrypoint kept compatible with older tests."""
        self.receive_event({
            "origin": origin,
            "app": app,
            "title": title,
            "body": body,
            "uid": uid,
            "stamp": datetime.now(),
            "device_id": "",
            "remote_id": "",
            "request_reply_id": "",
            "actions": [],
            "totp_code": "",
            "icon_path": "",
            "is_clearable": True,
            "is_secret": False,
        })

    def receive_event(self, event, silent=False):
        now = event.get("stamp") or datetime.now()
        uid = event["uid"]
        sig = (event["origin"], event["app"], event["title"], event["body"])
        self.events = [
            e
            for e in self.events
            if e["uid"] != uid
            and not (
                (e["origin"], e["app"], e["title"], e["body"]) == sig
                and abs((now - e["stamp"]).total_seconds()) < 60
            )
        ]
        self.events = [event] + self.events[: _HISTORY_MAX - 1]
        self._schedule_history_save()
        if not silent and not self.window.get_visible():
            self.unread = min(self.unread + 1, len(self.events))
            self.ind.set_label(f" {self.unread}", " 99")
        else:
            self.render()

    def remove_uid(self, uid):
        before = len(self.events)
        self.events = [e for e in self.events if e["uid"] != uid]
        if len(self.events) == before:
            return
        if self.replying_uid == uid:
            self.replying_uid = None
        self._schedule_history_save()
        if not self.window.get_visible():
            self.unread = min(self.unread, len(self.events))
            self.ind.set_label(f" {self.unread}" if self.unread else "", " 99")
        else:
            self.render()

    def _dismiss_remote_batch(self, items):
        def worker():
            for ev in items:
                if ev.get("device_id") and ev.get("remote_id"):
                    feed_bridge.hub_dismiss_notification(ev["device_id"], ev["remote_id"])

        if items:
            threading.Thread(target=worker, daemon=True).start()

    def clear(self):
        removed = [
            e for e in self.events
            if self.scope == "Все" or e["origin"] == self.scope
        ]
        self.events = [
            e for e in self.events
            if self.scope != "Все" and e["origin"] != self.scope
        ]
        self.replying_uid = None
        self._dismiss_remote_batch(removed)
        self._schedule_history_save()
        self.render()

    def dismiss_group(self, key):
        removed = [e for e in self.events if (e["origin"], e["app"]) == key]
        self.events = [e for e in self.events if (e["origin"], e["app"]) != key]
        self.open_groups.discard(key)
        self._dismiss_remote_batch(removed)
        self._schedule_history_save()
        self.render()

    def filter(self, name):
        self.scope = name
        for n, b in self.filters.items():
            ctx = b.get_style_context()
            (ctx.add_class if n == name else ctx.remove_class)("tab-active")
        self.render()

    def group(self, key):
        self.open_groups.symmetric_difference_update([key])
        self.render()

    def dismiss(self, uid):
        target = next((e for e in self.events if e["uid"] == uid), None)
        self.events = [e for e in self.events if e["uid"] != uid]
        if self.replying_uid == uid:
            self.replying_uid = None
        if target:
            self._dismiss_remote_batch([target])
        self._schedule_history_save()
        self.render()

    def _copy_totp(self, ev):
        def worker():
            ok, msg = feed_bridge.hub_copy_totp(
                ev["device_id"], ev["remote_id"], ev["totp_code"]
            )
            GLib.idle_add(self.show_toast, msg)
            if ok:
                GLib.idle_add(self.remove_uid, ev["uid"])

        threading.Thread(target=worker, daemon=True).start()

    def _activate_remote_action(self, ev, action_label):
        def worker():
            ok, msg = feed_bridge.hub_activate_action(
                ev["device_id"], ev["remote_id"], action_label
            )
            GLib.idle_add(self.show_toast, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _toggle_reply(self, uid):
        self.replying_uid = None if self.replying_uid == uid else uid
        self.render()

    def _send_reply(self, ev, entry_widget):
        text = entry_widget.get_text().strip()
        if not text:
            return
        entry_widget.set_sensitive(False)

        def worker():
            ok, msg = feed_bridge.hub_reply_notification(
                ev["device_id"], ev["request_reply_id"], text
            )

            def done():
                self.show_toast(msg)
                if ok:
                    self.replying_uid = None
                    self.render()
                else:
                    entry_widget.set_sensitive(True)
                return False

            GLib.idle_add(done)

        threading.Thread(target=worker, daemon=True).start()

    def render(self):
        for c in self.rows.get_children():
            c.destroy()
        counts = {"Все": len(self.events), "Телефон": 0, "ПК": 0}
        for e in self.events:
            if e["origin"] in counts:
                counts[e["origin"]] += 1
        for n, b in self.filters.items():
            b.set_label(f"{n}  {counts[n]}" if counts[n] else n)

        groups = {}
        for e in self.events:
            if self.scope in ("Все", e["origin"]):
                groups.setdefault((e["origin"], e["app"]), []).append(e)

        if not groups:
            empty_box = box(True, 6)
            empty_box.set_margin_top(26)
            empty_box.set_halign(Gtk.Align.CENTER)
            if self.phone_online:
                msg_main = "Новых уведомлений нет"
                msg_sub = "Старые уведомления при переподключении скрыты фильтром"
            else:
                msg_main = "Телефон не подключён"
                msg_sub = "Проверьте Wi-Fi или включите Tailscale-автосвязь в ⚙"
            t1 = label(msg_main, "primary", 40)
            t1.set_halign(Gtk.Align.CENTER)
            t2 = label(msg_sub, "muted", 44)
            t2.set_halign(Gtk.Align.CENTER)
            empty_box.add(t1)
            empty_box.add(t2)
            if not self.phone_online:
                retry = button(
                    "Переподключить GSConnect",
                    lambda: self._refresh_all(self._on_refresh),
                    False,
                    None,
                    "chip-btn",
                )
                retry.set_halign(Gtk.Align.CENTER)
                retry.set_margin_top(4)
                empty_box.add(retry)
            self.rows.add(empty_box)
            self.rows.show_all()
            return

        for key, items in groups.items():
            origin, app = key
            card = box(True, 5)
            card.get_style_context().add_class("card")

            head = box(False, 7)
            head.add(self._load_icon_widget(items[0]))
            head.pack_start(label(app, "app-name", 26), True, True, 0)

            if self.scope == "Все":
                tag = label(origin, "origin-tag", 10)
                head.add(tag)

            if origin == "Телефон":
                mute_btn = button(
                    "notifications-disabled-symbolic",
                    lambda a=app: self._set_app_muted(a, True),
                    True,
                    f"Скрыть все будущие уведомления от {app} на ПК",
                    "ghost-btn",
                )
                head.add(mute_btn)

            if len(items) > 1:
                head.add(
                    button(
                        "Свернуть" if key in self.open_groups else f"+{len(items) - 1}",
                        lambda k=key: self.group(k),
                        False,
                        None,
                        "chip-btn",
                    )
                )
                head.add(
                    button(
                        "× все",
                        lambda k=key: self.dismiss_group(k),
                        False,
                        "Закрыть всю группу",
                        "ghost-btn",
                    )
                )
            card.add(head)

            shown_items = items if key in self.open_groups else items[:1]
            for ev in shown_items:
                title = ev["title"]
                body = ev["body"]
                uid = ev["uid"]
                stamp = ev["stamp"]

                line = box(False, 6)
                line.pack_start(label(title or body, "primary", 34), True, True, 0)
                line.add(label(stamp.strftime("%H:%M"), "muted mono", 8))
                line.add(
                    button(
                        "×",
                        lambda u=uid: self.dismiss(u),
                        False,
                        "Закрыть (синхронно с телефоном)",
                        "ghost-btn",
                    )
                )
                card.add(line)

                if title and body:
                    detail = label(body, "body-text", 48)
                    detail.set_line_wrap(True)
                    detail.set_lines(3)
                    detail.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
                    detail.set_tooltip_text(body)
                    card.add(detail)

                has_controls = bool(
                    ev.get("totp_code")
                    or ev.get("request_reply_id")
                    or ev.get("actions")
                )
                if has_controls and ev.get("device_id"):
                    ctrl_row = box(False, 6)
                    ctrl_row.set_margin_top(2)
                    if ev.get("totp_code"):
                        ctrl_row.add(
                            button(
                                "Скопировать код",
                                lambda e=ev: self._copy_totp(e),
                                False,
                                "Скопировать код в буфер без показа на экране",
                                "otp-btn",
                            )
                        )
                    if ev.get("request_reply_id"):
                        ctrl_row.add(
                            button(
                                "Отмена" if self.replying_uid == uid else "Ответить",
                                lambda u=uid: self._toggle_reply(u),
                                False,
                                None,
                                "chip-btn",
                            )
                        )
                    for act_label in ev.get("actions") or []:
                        ctrl_row.add(
                            button(
                                act_label[:22],
                                lambda e=ev, a=act_label: self._activate_remote_action(e, a),
                                False,
                                None,
                                "chip-btn",
                            )
                        )
                    card.add(ctrl_row)

                if self.replying_uid == uid and ev.get("request_reply_id"):
                    reply_row = box(False, 6)
                    reply_row.set_margin_top(2)
                    reply_entry = Gtk.Entry(placeholder_text="Быстрый ответ…")
                    send_btn = button(
                        "Отправить",
                        lambda e=ev, en=reply_entry: self._send_reply(e, en),
                        False,
                        "Отправить ответ на телефон",
                        "otp-btn",
                    )
                    send_btn.set_valign(Gtk.Align.CENTER)
                    reply_entry.connect("activate", lambda en, e=ev: self._send_reply(e, en))
                    reply_row.pack_start(reply_entry, True, True, 0)
                    reply_row.pack_end(send_btn, False, False, 0)
                    card.add(reply_row)
            self.rows.add(card)
        self.rows.show_all()
