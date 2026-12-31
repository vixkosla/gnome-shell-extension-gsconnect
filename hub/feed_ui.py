# SPDX-FileCopyrightText: GSConnect Developers https://github.com/GSConnect
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""Minimalist unified hub UI (Media + Quick Actions + Browser Tabs + Interactive Notifications)."""
from datetime import datetime
import subprocess
import threading

from gi.repository import Gdk, GLib, Gtk, Pango
import feed_bridge
import feed_input


def box(vertical=False, gap=6):
    return Gtk.Box(
        orientation=Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL,
        spacing=gap,
    )


def label(text, style="muted", max_chars=42):
    lbl = Gtk.Label(label=text, xalign=0)
    lbl.set_ellipsize(Pango.EllipsizeMode.END)
    lbl.set_max_width_chars(max_chars)
    lbl.get_style_context().add_class(style)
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
        btn.get_style_context().add_class(style)
    btn.connect("clicked", lambda *_: fn())
    return btn


class Feed:
    def __init__(self, window, root, scroll, entry, send, actions, indicator, toast_lbl, on_clip, on_refresh):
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
        self.toast_lbl = toast_lbl
        self._toast_timer = None

        # Detach legacy children from root so we compose a clean hierarchy
        for child in (entry, send, actions, scroll):
            if child.get_parent() == root:
                root.remove(child)

        # 1. Media Player Card (Phone via GSConnect/ADB + PC MPRIS)
        player_card = box(True, 4)
        player_card.get_style_context().add_class("card")
        player_top = box(False, 6)
        meta_col = box(True, 2)
        badge_row = box(False, 4)
        self.player_badge = label("МЕДИА", "section", 26)
        self.switch_player_btn = button(
            "⇄",
            self.cycle_player,
            False,
            "Переключить активный плеер (Телефон / ПК)",
        )
        self.switch_player_btn.set_no_show_all(True)
        badge_row.pack_start(self.player_badge, True, True, 0)
        badge_row.pack_end(self.switch_player_btn, False, False, 0)
        self.track = label("Нет активного плеера", "primary", 32)
        self.artist = label("", "muted", 34)
        self.artist.set_no_show_all(True)
        meta_col.add(badge_row)
        meta_col.add(self.track)
        meta_col.add(self.artist)
        player_top.pack_start(meta_col, True, True, 0)

        ctrl_box = box(False, 4)
        ctrl_box.set_valign(Gtk.Align.CENTER)
        self.controls = []
        for key, icon, tip in [
            ("previous", "skip-backward", "Предыдущий трек"),
            ("play-pause", "playback-start", "Пауза / Воспроизведение"),
            ("next", "skip-forward", "Следующий трек"),
        ]:
            b = button("media-" + icon + "-symbolic", lambda k=key: self.poll(k), True, tip, "icon-btn")
            ctrl_box.add(b)
            b.set_sensitive(False)
            self.controls.append(b)
        player_top.pack_end(ctrl_box, False, False, 0)
        player_card.add(player_top)
        root.add(player_card)

        # 2. Compact Quick Actions Row (works over Wi-Fi GSConnect or USB)
        quick = box(False, 6)
        quick.add(button("Буфер → Тел.", on_clip, False, "Открыть URL или отправить текст из буфера на телефон"))
        quick.add(button("Файл", self.pick_file, False, "Отправить файл на телефон по Wi-Fi (GSConnect)"))
        quick.add(button("SMS", self.open_sms, False, "Открыть SMS / Сообщения GSConnect"))
        quick.add(button("Найти", self.ring_phone, False, "Позвонить на телефон (GSConnect Wi-Fi)"))
        self.expand = button("URL ›", self.toggle, False, "Отправить URL/текст или искать по вкладкам")
        quick.pack_start(self.expand, True, True, 0)
        quick.add(button("view-refresh-symbolic", lambda: self._refresh_all(on_refresh), True, "Обновить данные и переподключить GSConnect", "icon-btn"))
        root.add(quick)

        # Toast bar (auto-hidden unless message set)
        if toast_lbl.get_parent() == root:
            root.remove(toast_lbl)
        toast_lbl.set_no_show_all(True)
        toast_lbl.get_style_context().add_class("toast")
        root.add(toast_lbl)

        # Collapsible URL & Tab Search Drawer
        self.more = Gtk.Revealer(transition_duration=140)
        extras = box(True, 6)
        extras.get_style_context().add_class("card")
        extras.add(send)
        extras.add(entry)
        self.more.add(extras)
        root.add(self.more)

        # 3. Browser Tabs Section
        tabs_head = box(False, 6)
        self.heading = label("ВКЛАДКИ", "section", 48)
        tabs_head.pack_start(self.heading, True, True, 2)
        root.add(tabs_head)

        self.scroll = scroll
        scroll.set_no_show_all(True)
        scroll.set_min_content_height(110)
        scroll.set_max_content_height(168)
        scroll.set_propagate_natural_height(True)
        root.pack_start(scroll, False, True, 0)

        # 4. Notifications Filter Bar
        bar = box(False, 6)
        self.filters = {}
        for name in ("Все", "Телефон", "ПК"):
            self.filters[name] = button(name, lambda n=name: self.filter(n))
            bar.add(self.filters[name])
        self.clear_btn = button("Очистить", self.clear, False, "Очистить текущий список")
        bar.pack_end(self.clear_btn, False, False, 0)
        root.add(bar)

        # 5. Scrollable Grouped Notification Feed
        self.rows = box(True, 8)
        area = Gtk.ScrolledWindow()
        area.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        area.set_min_content_height(240)
        area.add(self.rows)
        root.pack_start(area, True, True, 0)

        self.filter("Все")
        self.monitor = feed_input.start(self.receive_event, self.remove_uid)
        window.connect(
            "key-press-event",
            lambda w, e: (w.hide() or True) if e.keyval == Gdk.KEY_Escape else False,
        )
        window.connect("show", self.shown)
        GLib.timeout_add_seconds(4, self.tick)

    def _refresh_all(self, on_refresh):
        threading.Thread(target=feed_bridge.gsconnect_refresh, daemon=True).start()
        on_refresh()
        self.poll()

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
            GLib.idle_add(
                self.show_toast,
                "Телефон звонит (GSConnect)" if ok else msg,
            )

        threading.Thread(target=worker, daemon=True).start()

    def open_sms(self):
        def worker():
            ok, msg = feed_bridge.gsconnect_sms()
            if not ok:
                GLib.idle_add(self.show_toast, msg)

        threading.Thread(target=worker, daemon=True).start()

    def pick_file(self):
        dlg = Gtk.FileChooserDialog(
            title="Отправить файл на телефон (GSConnect)",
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
            GLib.idle_add(
                self.show_toast,
                f"Отправка файла: {name}" if ok else msg,
            )

        threading.Thread(target=worker, daemon=True).start()

    def cycle_player(self):
        if self.player_count > 1:
            self.player_index = (self.player_index + 1) % self.player_count
            self.poll()

    def tabs(self, message, pill, data):
        self.scroll.set_visible(bool(data))
        if data:
            self.scroll.get_child().show_all()
        self.heading.set_text(message if pill else "Вкладки браузера · подключите USB")

    def shown(self, *args):
        self.unread = 0
        self.ind.set_label("", "")
        self.poll()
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
            self.player_badge.set_text(badge.upper())
            self.switch_player_btn.set_visible(self.player_count > 1)
            self.track.set_text(title)
            self.track.set_tooltip_text(f"{title} — {subtitle}" if subtitle else title)
            if subtitle:
                self.artist.set_text(subtitle)
                self.artist.show()
            else:
                self.artist.hide()
            icon = "pause" if playing else "start"
        else:
            self.player_count = 0
            self.switch_player_btn.hide()
            self.player_badge.set_text("МЕДИА")
            self.track.set_text("Нет активного плеера")
            self.track.set_tooltip_text(None)
            self.artist.hide()
            icon = "start"
        self.controls[1].set_image(
            Gtk.Image.new_from_icon_name(
                "media-playback-" + icon + "-symbolic",
                Gtk.IconSize.BUTTON,
            )
        )

    def toggle(self):
        opening = not self.more.get_reveal_child()
        self.more.set_reveal_child(opening)
        self.expand.set_label("Свернуть" if opening else "URL ›")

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
            "is_clearable": True,
            "is_secret": False,
        })

    def receive_event(self, event):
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
        self.events = [event] + self.events[:99]
        if not self.window.get_visible():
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
        self.render()

    def dismiss_group(self, key):
        removed = [e for e in self.events if (e["origin"], e["app"]) == key]
        self.events = [e for e in self.events if (e["origin"], e["app"]) != key]
        self.open_groups.discard(key)
        self._dismiss_remote_batch(removed)
        self.render()

    def filter(self, name):
        self.scope = name
        for n, b in self.filters.items():
            ctx = b.get_style_context()
            (ctx.add_class if n == name else ctx.remove_class)("accent")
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
            b.set_label(f"{n} ({counts[n]})" if counts[n] else n)

        groups = {}
        for e in self.events:
            if self.scope in ("Все", e["origin"]):
                groups.setdefault((e["origin"], e["app"]), []).append(e)
        if not groups:
            empty = label("Новых уведомлений пока нет", "muted", 42)
            empty.set_margin_top(12)
            self.rows.add(empty)
        for key, items in groups.items():
            origin, app = key
            card = box(True, 4)
            card.get_style_context().add_class("card")
            head = box(False, 6)
            dot = "●" if origin == "Телефон" else "○"
            head.pack_start(label(f"{dot}  {origin}  ·  {app}", "section", 36), True, True, 0)
            if len(items) > 1:
                head.add(
                    button(
                        "Скрыть" if key in self.open_groups else f"+{len(items) - 1}",
                        lambda k=key: self.group(k),
                    )
                )
                head.add(button("× все", lambda k=key: self.dismiss_group(k)))
            card.add(head)
            for ev in (items if key in self.open_groups else items[:1]):
                title = ev["title"]
                body = ev["body"]
                uid = ev["uid"]
                stamp = ev["stamp"]
                line = box(False, 6)
                line.pack_start(label(title or body, "primary", 34), True, True, 0)
                line.add(label(stamp.strftime("%H:%M"), "muted", 8))
                line.add(button("×", lambda u=uid: self.dismiss(u), False, "Закрыть (синхронно с телефоном)"))
                card.add(line)
                if title and body:
                    detail = label(body, "muted", 46)
                    detail.set_line_wrap(True)
                    detail.set_lines(3)
                    detail.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
                    detail.set_tooltip_text(body)
                    card.add(detail)

                # Interactive remote controls (OTP copy, inline reply, Android actions)
                has_controls = bool(
                    ev.get("totp_code")
                    or ev.get("request_reply_id")
                    or ev.get("actions")
                )
                if has_controls and ev.get("device_id"):
                    ctrl_row = box(False, 6)
                    if ev.get("totp_code"):
                        ctrl_row.add(
                            button(
                                "Копировать код",
                                lambda e=ev: self._copy_totp(e),
                                False,
                                "Скопировать код подтверждения в буфер без показа на экране",
                                "accent",
                            )
                        )
                    if ev.get("request_reply_id"):
                        ctrl_row.add(
                            button(
                                "Отмена" if self.replying_uid == uid else "Ответить",
                                lambda u=uid: self._toggle_reply(u),
                            )
                        )
                    for act_label in ev.get("actions") or []:
                        ctrl_row.add(
                            button(
                                act_label[:22],
                                lambda e=ev, a=act_label: self._activate_remote_action(e, a),
                            )
                        )
                    card.add(ctrl_row)

                if self.replying_uid == uid and ev.get("request_reply_id"):
                    reply_row = box(False, 6)
                    reply_entry = Gtk.Entry(placeholder_text="Быстрый ответ…")
                    send_btn = button(
                        "Отпр.",
                        lambda e=ev, en=reply_entry: self._send_reply(e, en),
                        False,
                        "Отправить ответ на телефон",
                        "accent",
                    )
                    reply_entry.connect("activate", lambda en, e=ev: self._send_reply(e, en))
                    reply_row.pack_start(reply_entry, True, True, 0)
                    reply_row.pack_end(send_btn, False, False, 0)
                    card.add(reply_row)
            self.rows.add(card)
        self.rows.show_all()
