// SPDX-FileCopyrightText: GSConnect Developers https://github.com/GSConnect
//
// SPDX-License-Identifier: GPL-2.0-or-later

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

import Config from '../config.js';

const HUB_IFACE_NAME = 'org.gnome.Shell.Extensions.GSConnect.Notifications';
const HUB_PATH = `${Config.APP_PATH}/Notifications`;
const MAX_ACTIVE_NOTIFICATIONS = 100;


/**
 * Convert a structured notification object into a D-Bus `a{sv}` dictionary.
 *
 * @param {object} item - Structured notification entry
 * @returns {object} Dictionary of GLib.Variant values
 */
function _packNotification(item) {
    return {
        deviceId: new GLib.Variant('s', item.deviceId || ''),
        deviceName: new GLib.Variant('s', item.deviceName || ''),
        remoteId: new GLib.Variant('s', item.remoteId || ''),
        appName: new GLib.Variant('s', item.appName || ''),
        title: new GLib.Variant('s', item.title || ''),
        text: new GLib.Variant('s', item.text || ''),
        time: new GLib.Variant('x', Math.trunc(Number(item.time) || Date.now())),
        isClearable: new GLib.Variant('b', Boolean(item.isClearable)),
        requestReplyId: new GLib.Variant('s', item.requestReplyId || ''),
        actions: new GLib.Variant('as', Array.isArray(item.actions) ? item.actions : []),
        totpCode: new GLib.Variant('s', item.totpCode || ''),
        iconPath: new GLib.Variant('s', item.iconPath || ''),
    };
}


/**
 * D-Bus Notification Hub bridge exported by the GSConnect daemon so companion
 * desktop UIs (e.g. Nothing · Hub) receive structured, filtered phone
 * notifications and can reply, invoke actions, copy OTP codes, and sync
 * dismissals bidirectionally.
 */
export default class NotificationHub {
    constructor(service) {
        this._service = service;
        this._notifications = new Map();
        this._dbus = null;
    }

    export(connection) {
        const info = Config.DBUS.lookup_interface(HUB_IFACE_NAME);

        if (info === null) {
            debug(`Missing D-Bus interface XML: ${HUB_IFACE_NAME}`);
            return;
        }

        this._dbus = Gio.DBusExportedObject.wrapJSObject(info, this);
        this._dbus.export(connection, HUB_PATH);
    }

    unexport() {
        if (this._dbus !== null) {
            this._dbus.unexport();
            this._dbus = null;
        }

        this._notifications.clear();
    }

    _entryKey(deviceId, remoteId) {
        return `${deviceId}\u0000${remoteId}`;
    }

    _getNotificationPlugin(deviceId) {
        const device = this._service?.manager?.devices?.get(deviceId);

        if (!device)
            return null;

        return {
            device: device,
            plugin: device._plugins?.get('notification') || null,
        };
    }

    /**
     * Record a newly accepted remote notification and emit NotificationAdded.
     *
     * @param {object} item - Structured notification payload
     */
    addNotification(item) {
        if (!item?.deviceId || !item?.remoteId)
            return;

        const key = this._entryKey(item.deviceId, item.remoteId);

        // Refresh recency ordering
        if (this._notifications.has(key))
            this._notifications.delete(key);

        this._notifications.set(key, item);

        while (this._notifications.size > MAX_ACTIVE_NOTIFICATIONS) {
            const oldestKey = this._notifications.keys().next().value;
            this._notifications.delete(oldestKey);
        }

        if (this._dbus !== null) {
            this._dbus.emit_signal(
                'NotificationAdded',
                new GLib.Variant('(a{sv})', [_packNotification(item)])
            );
        }
    }

    /**
     * Remove a remote notification and emit NotificationRemoved.
     *
     * @param {string} deviceId - Remote device ID
     * @param {string} remoteId - Remote notification ID
     */
    removeNotification(deviceId, remoteId) {
        if (!deviceId || !remoteId)
            return;

        const key = this._entryKey(deviceId, remoteId);
        if (!this._notifications.delete(key))
            return;

        if (this._dbus !== null) {
            this._dbus.emit_signal(
                'NotificationRemoved',
                new GLib.Variant('(ss)', [String(deviceId), String(remoteId)])
            );
        }
    }

    /**
     * D-Bus method: return active notifications (newest first).
     *
     * @returns {Array<object>} Packed notification dictionaries
     */
    GetNotifications() {
        return Array.from(this._notifications.values())
            .reverse()
            .map(_packNotification);
    }

    /**
     * D-Bus method: dismiss a notification on phone, GNOME Shell, and Hub.
     *
     * @param {string} deviceId - Remote device ID
     * @param {string} remoteId - Remote notification ID
     * @returns {boolean} %true if handled
     */
    DismissNotification(deviceId, remoteId) {
        const entry = this._getNotificationPlugin(deviceId);

        if (entry === null) {
            this.removeNotification(deviceId, remoteId);
            return false;
        }

        const {device, plugin} = entry;
        const stored = this._notifications.get(this._entryKey(deviceId, remoteId));

        if (plugin !== null)
            plugin.closeNotification(remoteId);

        // Withdraw both plain and reply-suffixed GNOME Shell IDs
        device.hideNotification(remoteId);
        if (stored?.requestReplyId)
            device.hideNotification(`${remoteId}|${stored.requestReplyId}`);

        this.removeNotification(deviceId, remoteId);
        return true;
    }

    /**
     * D-Bus method: send an inline reply to a repliable remote notification.
     *
     * @param {string} deviceId - Remote device ID
     * @param {string} requestReplyId - Reply UUID/key from the remote device
     * @param {string} message - Reply message body
     * @returns {boolean} %true if sent
     */
    ReplyNotification(deviceId, requestReplyId, message) {
        if (!requestReplyId || !message)
            return false;

        const entry = this._getNotificationPlugin(deviceId);

        if (entry === null || entry.plugin === null)
            return false;

        entry.plugin.replyNotification(requestReplyId, message, {});
        return true;
    }

    /**
     * D-Bus method: invoke a remote Android notification action button.
     *
     * @param {string} deviceId - Remote device ID
     * @param {string} remoteId - Remote notification ID
     * @param {string} action - Action button label
     * @returns {boolean} %true if sent
     */
    ActivateAction(deviceId, remoteId, action) {
        if (!remoteId || !action)
            return false;

        const entry = this._getNotificationPlugin(deviceId);

        if (entry === null || entry.plugin === null)
            return false;

        entry.plugin.activateNotification(remoteId, action);
        return true;
    }

    /**
     * D-Bus method: copy an OTP code to clipboard and dismiss remotely.
     *
     * @param {string} deviceId - Remote device ID
     * @param {string} remoteId - Remote notification ID
     * @param {string} code - OTP code string
     * @returns {boolean} %true if copied
     */
    CopyTotp(deviceId, remoteId, code) {
        if (!code)
            return false;

        const entry = this._getNotificationPlugin(deviceId);

        if (entry === null || entry.plugin === null)
            return false;

        const stored = this._notifications.get(this._entryKey(deviceId, remoteId));
        entry.plugin.copyText(remoteId, code);
        entry.device.hideNotification(remoteId);
        if (stored?.requestReplyId)
            entry.device.hideNotification(`${remoteId}|${stored.requestReplyId}`);
        this.removeNotification(deviceId, remoteId);
        return true;
    }
}
