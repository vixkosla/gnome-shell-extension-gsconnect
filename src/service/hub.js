// SPDX-FileCopyrightText: GSConnect Developers https://github.com/GSConnect
//
// SPDX-License-Identifier: GPL-2.0-or-later

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

import Config from '../config.js';

const HUB_IFACE_NAME = 'org.gnome.Shell.Extensions.GSConnect.Notifications';
const HUB_PATH = `${Config.APP_PATH}/Notifications`;
const MAX_ACTIVE_NOTIFICATIONS = 100;

const PLUGIN_BOOL_OPTIONS = new Set([
    'ignore-old-notifications',
    'sync-existing-notifications',
    'hub-only-notifications',
]);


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
 * notifications and can reply, invoke actions, copy OTP codes, configure
 * filters/direct hosts, and sync dismissals bidirectionally.
 */
export default class NotificationHub {
    constructor(service) {
        this._service = service;
        this._notifications = new Map();
        this._clients = new Map();
        this._connection = null;
        this._dbus = null;
    }

    get hasClients() {
        return this._clients.size > 0;
    }

    export(connection) {
        const info = Config.DBUS.lookup_interface(HUB_IFACE_NAME);

        if (info === null) {
            debug(`Missing D-Bus interface XML: ${HUB_IFACE_NAME}`);
            return;
        }

        this._connection = connection;
        this._dbus = Gio.DBusExportedObject.wrapJSObject(info, this);
        this._dbus.export(connection, HUB_PATH);
    }

    unexport() {
        for (const watchId of this._clients.values()) {
            if (watchId > 0)
                Gio.bus_unwatch_name(watchId);
        }

        this._clients.clear();

        if (this._dbus !== null) {
            this._dbus.unexport();
            this._dbus = null;
        }

        this._connection = null;
        this._notifications.clear();
    }

    _entryKey(deviceId, remoteId) {
        return `${deviceId}\u0000${remoteId}`;
    }

    _resolveDevice(deviceId) {
        const devices = this._service?.manager?.devices;

        if (!devices)
            return null;

        if (deviceId && devices.has(deviceId))
            return devices.get(deviceId);

        for (const dev of devices.values()) {
            if (dev.connected && dev.paired)
                return dev;
        }

        for (const dev of devices.values()) {
            if (dev.paired)
                return dev;
        }

        return null;
    }

    _getNotificationPlugin(deviceId) {
        const device = this._resolveDevice(deviceId);

        if (!device)
            return null;

        return {
            device: device,
            plugin: device._plugins?.get('notification') || null,
        };
    }

    _emitConfigChanged(deviceId) {
        if (this._dbus !== null) {
            this._dbus.emit_signal(
                'ConfigChanged',
                new GLib.Variant('(s)', [String(deviceId || '')])
            );
        }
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

    /**
     * D-Bus method: return current Hub & notification filter settings.
     *
     * @param {string} deviceId - Optional device ID (defaults to active paired device)
     * @returns {object} Packed configuration dictionary
     */
    GetHubConfig(deviceId) {
        const entry = this._getNotificationPlugin(deviceId);
        const pluginSettings = entry?.plugin?.settings || null;
        const serviceSettings = this._service?.settings || null;

        let directHosts = [];
        try {
            if (serviceSettings !== null)
                directHosts = serviceSettings.get_strv('direct-hosts');
        } catch {
            directHosts = [];
        }

        return {
            deviceId: new GLib.Variant('s', entry?.device?.id || ''),
            deviceName: new GLib.Variant('s', entry?.device?.name || ''),
            ignoreOld: new GLib.Variant(
                'b',
                pluginSettings ? pluginSettings.get_boolean('ignore-old-notifications') : true
            ),
            syncExisting: new GLib.Variant(
                'b',
                pluginSettings ? pluginSettings.get_boolean('sync-existing-notifications') : false
            ),
            hubOnly: new GLib.Variant(
                'b',
                pluginSettings ? pluginSettings.get_boolean('hub-only-notifications') : false
            ),
            mutedApps: new GLib.Variant(
                'as',
                pluginSettings ? pluginSettings.get_strv('muted-remote-apps') : []
            ),
            directHosts: new GLib.Variant('as', directHosts),
            hubClients: new GLib.Variant('u', this._clients.size),
        };
    }

    /**
     * D-Bus method: update a supported Hub or notification filter setting.
     *
     * @param {string} deviceId - Optional device ID
     * @param {string} key - GSettings key name
     * @param {GLib.Variant} value - New value variant
     * @returns {boolean} %true if updated
     */
    SetHubOption(deviceId, key, value) {
        const unpacked = value instanceof GLib.Variant ? value.deepUnpack() : value;

        if (key === 'direct-hosts') {
            if (!Array.isArray(unpacked) || !this._service?.settings)
                return false;

            const hosts = [...new Set(
                unpacked.map(h => String(h).trim()).filter(Boolean)
            )];
            this._service.settings.set_strv('direct-hosts', hosts);
            this._service.manager?._identifyDirectHosts?.();
            this._emitConfigChanged(deviceId);
            return true;
        }

        if (!PLUGIN_BOOL_OPTIONS.has(key))
            return false;

        const entry = this._getNotificationPlugin(deviceId);

        if (entry === null || entry.plugin === null)
            return false;

        entry.plugin.settings.set_boolean(key, Boolean(unpacked));
        this._emitConfigChanged(entry.device.id);
        return true;
    }

    /**
     * D-Bus method: mute or unmute incoming notifications for a remote app.
     *
     * @param {string} deviceId - Optional device ID
     * @param {string} appName - Android application name
     * @param {boolean} muted - %true to mute, %false to unmute
     * @returns {boolean} %true if updated
     */
    SetRemoteAppMuted(deviceId, appName, muted) {
        const name = String(appName || '').trim();

        if (!name)
            return false;

        const entry = this._getNotificationPlugin(deviceId);

        if (entry === null || entry.plugin === null)
            return false;

        const lower = name.toLowerCase();
        const current = entry.plugin.settings.get_strv('muted-remote-apps');
        const next = current.filter(item => item.toLowerCase() !== lower);

        if (muted)
            next.push(name);

        next.sort((a, b) => a.localeCompare(b));
        entry.plugin.settings.set_strv('muted-remote-apps', next);

        if (muted) {
            for (const item of Array.from(this._notifications.values())) {
                if (item.deviceId === entry.device.id &&
                    (item.appName || '').toLowerCase() === lower)
                    this.removeNotification(item.deviceId, item.remoteId);
            }
        }

        this._emitConfigChanged(entry.device.id);
        return true;
    }

    /**
     * D-Bus method: register an active Hub UI client (auto-cleaned on vanish).
     *
     * @param {string} clientName - Unique D-Bus bus name of the client
     * @returns {boolean} %true if registered
     */
    RegisterClient(clientName) {
        const name = String(clientName || '').trim();

        if (!name)
            return false;

        if (this._clients.has(name))
            return true;

        let watchId = 0;

        if (this._connection !== null) {
            watchId = Gio.bus_watch_name_on_connection(
                this._connection,
                name,
                Gio.BusNameWatcherFlags.NONE,
                null,
                () => this.UnregisterClient(name)
            );
        }

        this._clients.set(name, watchId);
        return true;
    }

    /**
     * D-Bus method: unregister a Hub UI client.
     *
     * @param {string} clientName - Unique D-Bus bus name of the client
     * @returns {boolean} %true if unregistered
     */
    UnregisterClient(clientName) {
        const name = String(clientName || '').trim();

        if (!this._clients.has(name))
            return false;

        const watchId = this._clients.get(name);
        this._clients.delete(name);

        if (watchId > 0)
            Gio.bus_unwatch_name(watchId);

        return true;
    }
}
