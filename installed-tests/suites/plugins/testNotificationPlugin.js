// SPDX-FileCopyrightText: GSConnect Developers https://github.com/GSConnect
//
// SPDX-License-Identifier: GPL-2.0-or-later

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

import NotificationHub from '../src/service/hub.js';
import * as Utils from '../fixtures/utils.js';


const nowString = () => `${Date.now()}`;

const Notifications = {
    withoutIcon: {
        appName: 'Application',
        id: 'test-notification-without-icon',
        title: 'Notification Title',
        text: 'Notification Body',
        ticker: 'Notification Title - Notification Body',
        time: nowString(),
        isClearable: true,
    },
    withIcon: {
        appName: 'Application',
        id: 'test-notification-with-icon',
        title: 'Notification Title',
        text: 'Notification Body',
        ticker: 'Notification Title - Notification Body',
        time: nowString(),
        isClearable: true,
        icon: new Gio.FileIcon({
            file: Gio.File.new_for_uri(Utils.getDataUri('album.png')),
        }),
    },
    repliable: {
        appName: 'Application',
        id: 'test-notification-repliable',
        title: 'Notification Title',
        text: 'Notification Body',
        ticker: 'Notification Title - Notification Body',
        time: nowString(),
        isClearable: true,
        requestReplyId: GLib.uuid_string_random(),
    },
    actionable: {
        appName: 'Application',
        id: 'test-notification-actionable',
        title: 'Notification Title',
        text: 'Notification Body',
        ticker: 'Notification Title - Notification Body',
        time: nowString(),
        isClearable: true,
        actions: ['One', 'Two', 'Three'],
    },
};


describe('The notification plugin', function () {
    let testRig;
    let localPlugin, remotePlugin;

    beforeAll(async function () {
        await Utils.mockComponents();

        testRig = new Utils.TestRig();
        await testRig.prepare({
            localDevice: {
                incomingCapabilities: [
                    'kdeconnect.notification',
                    'kdeconnect.notification.action',
                    'kdeconnect.notification.reply',
                    'kdeconnect.notification.request',
                ],
                outgoingCapabilities: [
                    'kdeconnect.notification',
                    'kdeconnect.notification.action',
                    'kdeconnect.notification.reply',
                    'kdeconnect.notification.request',
                ],
            },
            remoteDevice: {
                incomingCapabilities: [
                    'kdeconnect.notification',
                    'kdeconnect.notification.action',
                    'kdeconnect.notification.reply',
                    'kdeconnect.notification.request',
                ],
                outgoingCapabilities: [
                    'kdeconnect.notification',
                    'kdeconnect.notification.action',
                    'kdeconnect.notification.reply',
                    'kdeconnect.notification.request',
                ],
            },
        });
        testRig.setPaired(true);
    });

    afterAll(function () {
        testRig.destroy();
    });

    beforeEach(function () {
        if (localPlugin && remotePlugin) {
            spyOn(localPlugin, 'handlePacket').and.callThrough();
            spyOn(localPlugin.device, 'hideNotification');
            spyOn(localPlugin.device, 'showNotification');

            spyOn(remotePlugin, 'handlePacket').and.callThrough();
            spyOn(remotePlugin.device, 'hideNotification');
            spyOn(remotePlugin.device, 'showNotification');
        }
    });

    it('can be loaded', async function () {
        await testRig.loadPlugins();

        localPlugin = testRig.localDevice._plugins.get('notification');
        remotePlugin = testRig.remoteDevice._plugins.get('notification');

        expect(localPlugin).toBeDefined();
        expect(remotePlugin).toBeDefined();
    });

    it('enables its GActions when connected', function () {
        testRig.setConnected(true);

        for (const action in localPlugin._meta.actions)
            expect(localPlugin.device.get_action_enabled(action)).toBeTrue();
    });

    it('does not request existing notifications on connect by default', function () {
        spyOn(localPlugin.device, 'sendPacket').and.callThrough();

        localPlugin.connected();

        expect(localPlugin.device.sendPacket).not.toHaveBeenCalled();
    });

    it('requests existing notifications when sync-existing-notifications is enabled', async function () {
        spyOn(remotePlugin, '_handleNotificationRequest');
        localPlugin.settings.set_boolean('sync-existing-notifications', true);

        try {
            localPlugin.connected();

            await remotePlugin.awaitPacket('kdeconnect.notification.request', {
                request: true,
            });

            expect(remotePlugin._handleNotificationRequest).toHaveBeenCalled();
        } finally {
            localPlugin.settings.set_boolean('sync-existing-notifications', false);
        }
    });

    describe('can send and receive notifications', function () {
        it('without icons', async function () {
            localPlugin._listener.fakeNotification(Notifications.withoutIcon);

            await remotePlugin.awaitPacket('kdeconnect.notification',
                Notifications.withoutIcon);

            expect(remotePlugin.device.showNotification).toHaveBeenCalled();
        });

        it('with icons', async function () {
            const expected = {...Notifications.withIcon};
            delete expected.icon;

            localPlugin._listener.fakeNotification(Notifications.withIcon);

            await remotePlugin.awaitPacket('kdeconnect.notification', expected);

            // while (!remotePlugin.device.showNotification.calls.any())
            //     await Promise.idle();

            // expect(remotePlugin.device.showNotification).toHaveBeenCalled();
        });
    });

    describe('filters old and duplicate notifications', function () {
        beforeEach(function () {
            remotePlugin.clearCache();
            remotePlugin.settings.set_boolean('ignore-old-notifications', true);
            remotePlugin._lastConnectedAt = Date.now();
            remotePlugin._lastChannel = remotePlugin.device.channel;
        });

        afterEach(function () {
            remotePlugin.clearCache();
            remotePlugin.settings.set_boolean('ignore-old-notifications', true);
        });

        it('suppresses exact duplicates re-sent on reconnect', async function () {
            const now = Date.now();
            const packet = {
                id: now,
                type: 'kdeconnect.notification',
                hasPayload: () => false,
                body: {
                    appName: 'Telegram',
                    id: 'dup-1',
                    title: 'Alice',
                    text: 'Hello',
                    time: String(now - 500),
                },
            };

            remotePlugin.handlePacket(packet);
            await Promise.resolve();
            expect(remotePlugin.device.showNotification.calls.count()).toBe(1);

            // Reconnect and re-send the exact same notification
            remotePlugin.connected();
            remotePlugin.handlePacket({
                ...packet,
                id: now + 5000,
            });
            await Promise.resolve();
            expect(remotePlugin.device.showNotification.calls.count()).toBe(1);
        });

        it('persists seen notifications across plugin reload', async function () {
            const now = Date.now();
            const packet = {
                id: now,
                type: 'kdeconnect.notification',
                hasPayload: () => false,
                body: {
                    appName: 'Telegram',
                    id: 'persist-1',
                    title: 'Bob',
                    text: 'Already seen before reboot',
                    time: String(now - 1000),
                },
            };

            remotePlugin.handlePacket(packet);
            await Promise.resolve();
            expect(remotePlugin.device.showNotification.calls.count()).toBe(1);

            // Flush to disk and reload from disk (simulates daemon restart)
            remotePlugin._saveSeenNotificationsSync();
            remotePlugin._seenNotifications = {};
            remotePlugin._loadSeenNotifications();

            remotePlugin.connected();
            remotePlugin.handlePacket({
                ...packet,
                id: now + 600000,
            });
            await Promise.resolve();
            expect(remotePlugin.device.showNotification.calls.count()).toBe(1);
        });

        it('suppresses unseen silent notifications on connect', async function () {
            const now = Date.now();
            const packet = {
                id: now,
                type: 'kdeconnect.notification',
                hasPayload: () => false,
                body: {
                    appName: 'Gmail',
                    id: 'silent-old-1',
                    title: 'Old mail',
                    text: 'From yesterday',
                    time: String(now - 3600 * 1000),
                    silent: true,
                },
            };

            remotePlugin.handlePacket(packet);
            await Promise.resolve();
            expect(remotePlugin.device.showNotification).not.toHaveBeenCalled();
        });

        it('suppresses unseen stale notifications during connect burst without silent flag', async function () {
            const now = Date.now();
            const packet = {
                id: now,
                type: 'kdeconnect.notification',
                hasPayload: () => false,
                body: {
                    appName: 'Gmail',
                    id: 'stale-burst-1',
                    title: 'Old mail',
                    text: 'Posted 10 minutes ago',
                    time: String(now - 10 * 60 * 1000),
                },
            };

            remotePlugin.handlePacket(packet);
            await Promise.resolve();
            expect(remotePlugin.device.showNotification).not.toHaveBeenCalled();
        });

        it('shows genuine new notifications arriving during connect burst', async function () {
            const now = Date.now();
            const packet = {
                id: now,
                type: 'kdeconnect.notification',
                hasPayload: () => false,
                body: {
                    appName: 'Bank',
                    id: 'fresh-burst-1',
                    title: 'Security',
                    text: 'Code 123456',
                    time: String(now - 1000),
                    silent: false,
                },
            };

            remotePlugin.handlePacket(packet);
            await Promise.resolve();
            expect(remotePlugin.device.showNotification.calls.count()).toBe(1);
        });

        it('shows updated chat message content outside connect burst even when silent', async function () {
            const now = Date.now();
            const basePacket = {
                id: now,
                type: 'kdeconnect.notification',
                hasPayload: () => false,
                body: {
                    appName: 'Telegram',
                    id: 'chat-1',
                    title: 'Alice',
                    text: 'First message',
                    time: String(now - 500),
                    silent: false,
                },
            };

            remotePlugin.handlePacket(basePacket);
            await Promise.resolve();
            expect(remotePlugin.device.showNotification.calls.count()).toBe(1);

            // Simulate connection being stable (past 30s connect burst window)
            remotePlugin._lastConnectedAt = now - 60 * 1000;

            // Older kdeconnect-android FLAG_ONLY_ALERT_ONCE chat update
            remotePlugin.handlePacket({
                ...basePacket,
                id: now + 60 * 1000,
                body: {
                    ...basePacket.body,
                    text: 'Second message',
                    silent: true,
                },
            });
            await Promise.resolve();
            expect(remotePlugin.device.showNotification.calls.count()).toBe(2);
        });

        it('shows repeated identical text with newer timestamp outside connect burst', async function () {
            const now = Date.now();
            remotePlugin._lastConnectedAt = now - 120 * 1000;

            remotePlugin.handlePacket({
                id: now,
                type: 'kdeconnect.notification',
                hasPayload: () => false,
                body: {
                    appName: 'Reminder',
                    id: 'rem-1',
                    title: 'Drink water',
                    text: 'Time to hydrate',
                    time: String(now - 200),
                },
            });
            await Promise.resolve();
            expect(remotePlugin.device.showNotification.calls.count()).toBe(1);

            remotePlugin.handlePacket({
                id: now + 60 * 1000,
                type: 'kdeconnect.notification',
                hasPayload: () => false,
                body: {
                    appName: 'Reminder',
                    id: 'rem-1',
                    title: 'Drink water',
                    text: 'Time to hydrate',
                    time: String(now + 60 * 1000 - 200),
                },
            });
            await Promise.resolve();
            expect(remotePlugin.device.showNotification.calls.count()).toBe(2);
        });

        it('detects channel swaps without connected() firing', async function () {
            const now = Date.now();
            remotePlugin._lastConnectedAt = now - 120 * 1000;

            // Simulate fast channel swap where device.channel changed object
            remotePlugin._lastChannel = {};

            remotePlugin.handlePacket({
                id: now,
                type: 'kdeconnect.notification',
                hasPayload: () => false,
                body: {
                    appName: 'Mail',
                    id: 'swap-stale-1',
                    title: 'Old email',
                    text: 'From earlier',
                    time: String(now - 10 * 60 * 1000),
                },
            });
            await Promise.resolve();
            expect(remotePlugin.device.showNotification).not.toHaveBeenCalled();
        });

        it('respects ignore-old-notifications=false and lowers priority for silent', async function () {
            remotePlugin.settings.set_boolean('ignore-old-notifications', false);
            const now = Date.now();

            remotePlugin.handlePacket({
                id: now,
                type: 'kdeconnect.notification',
                hasPayload: () => false,
                body: {
                    appName: 'Mail',
                    id: 'raw-silent-1',
                    title: 'Silent mail',
                    text: 'Shown with low priority',
                    time: String(now - 3600 * 1000),
                    silent: true,
                },
            });
            await Promise.resolve();
            expect(remotePlugin.device.showNotification.calls.count()).toBe(1);

            const notif = remotePlugin.device.showNotification.calls.first().args[0];
            expect(notif.priority).toBe(Gio.NotificationPriority.LOW);
        });

        it('persists seen cache asynchronously and clears it on clearCache()', async function () {
            const now = Date.now();
            const packet = {
                id: now,
                type: 'kdeconnect.notification',
                hasPayload: () => false,
                body: {
                    appName: 'Telegram',
                    id: 'async-cache-1',
                    title: 'Carol',
                    text: 'Persist me async',
                    time: String(now - 500),
                },
            };

            remotePlugin.handlePacket(packet);
            await remotePlugin._saveSeenNotificationsAsync();

            const cacheFile = remotePlugin._getSeenCacheFile();
            expect(cacheFile.query_exists(null)).toBeTrue();

            remotePlugin.clearCache();
            expect(cacheFile.query_exists(null)).toBeFalse();

            // After clearCache(), the same notification is treated as unseen
            remotePlugin._lastConnectedAt = now - 60 * 1000;
            remotePlugin.handlePacket({
                ...packet,
                id: now + 1000,
            });
            await Promise.resolve();
            expect(remotePlugin.device.showNotification.calls.count()).toBe(2);
        });
    });

    describe('NotificationHub D-Bus bridge', function () {
        let hub;

        beforeEach(function () {
            const devices = new Map([[remotePlugin.device.id, remotePlugin.device]]);
            hub = new NotificationHub({manager: {devices}});
        });

        it('tracks notifications, supports reply/action/copyTotp and idempotent dismiss', function () {
            spyOn(remotePlugin, 'closeNotification').and.callThrough();
            spyOn(remotePlugin, 'replyNotification');
            spyOn(remotePlugin, 'activateNotification');
            spyOn(remotePlugin, 'copyText').and.callThrough();

            hub.addNotification({
                deviceId: remotePlugin.device.id,
                deviceName: remotePlugin.device.name,
                remoteId: 'hub-1',
                appName: 'Telegram',
                title: 'Alice',
                text: 'Привет',
                time: Date.now(),
                isClearable: true,
                requestReplyId: 'reply-123',
                actions: ['Прочитано'],
                totpCode: '',
                iconPath: '',
            });

            const list = hub.GetNotifications();
            expect(list.length).toBe(1);
            expect(list[0].remoteId.unpack()).toBe('hub-1');
            expect(list[0].appName.unpack()).toBe('Telegram');
            expect(list[0].actions.deepUnpack()).toEqual(['Прочитано']);

            expect(hub.ReplyNotification(remotePlugin.device.id, 'reply-123', 'Ок')).toBeTrue();
            expect(remotePlugin.replyNotification).toHaveBeenCalledWith('reply-123', 'Ок', {});

            expect(hub.ActivateAction(remotePlugin.device.id, 'hub-1', 'Прочитано')).toBeTrue();
            expect(remotePlugin.activateNotification).toHaveBeenCalledWith('hub-1', 'Прочитано');

            expect(hub.DismissNotification(remotePlugin.device.id, 'hub-1')).toBeTrue();
            expect(remotePlugin.closeNotification).toHaveBeenCalledWith('hub-1');
            expect(hub.GetNotifications().length).toBe(0);

            hub.addNotification({
                deviceId: remotePlugin.device.id,
                deviceName: remotePlugin.device.name,
                remoteId: 'hub-otp-1',
                appName: 'Т-Банк',
                title: 'Т-Банк',
                text: 'Код подтверждения: 4829',
                time: Date.now(),
                isClearable: true,
                requestReplyId: '',
                actions: [],
                totpCode: '4829',
                iconPath: '',
            });
            expect(hub.CopyTotp(remotePlugin.device.id, 'hub-otp-1', '4829')).toBeTrue();
            expect(remotePlugin.copyText).toHaveBeenCalledWith('hub-otp-1', '4829');
            expect(hub.GetNotifications().length).toBe(0);
        });

        it('supports remote app muting, Hub config options, and safe hub-only fallback', async function () {
            remotePlugin.clearCache();
            remotePlugin.settings.set_boolean('ignore-old-notifications', true);
            remotePlugin.settings.set_boolean('hub-only-notifications', false);
            remotePlugin.settings.set_strv('muted-remote-apps', []);

            const origService = remotePlugin.device._service;
            remotePlugin.device._service = {
                notificationHub: hub,
                send_notification: () => {},
                withdraw_notification: () => {},
            };

            try {
                // Mute noisy Android app
                expect(hub.SetRemoteAppMuted(remotePlugin.device.id, 'Breezy Weather', true)).toBeTrue();
                const cfg = hub.GetHubConfig(remotePlugin.device.id);
                expect(cfg.mutedApps.deepUnpack()).toEqual(['Breezy Weather']);

                const now = Date.now();
                remotePlugin.handlePacket({
                    id: now,
                    type: 'kdeconnect.notification',
                    hasPayload: () => false,
                    body: {
                        appName: 'Breezy Weather',
                        id: 'muted-1',
                        title: 'Rain soon',
                        text: 'In 10 minutes',
                        time: String(now - 500),
                    },
                });
                await Promise.resolve();
                expect(remotePlugin.device.showNotification).not.toHaveBeenCalled();
                expect(hub.GetNotifications().length).toBe(0);

                // Enable hub-only mode WITHOUT a live registered client -> GNOME Shell STILL shows it!
                expect(hub.SetHubOption(
                    remotePlugin.device.id,
                    'hub-only-notifications',
                    new GLib.Variant('b', true)
                )).toBeTrue();

                remotePlugin.handlePacket({
                    id: now + 1000,
                    type: 'kdeconnect.notification',
                    hasPayload: () => false,
                    body: {
                        appName: 'Telegram',
                        id: 'hub-only-fallback-1',
                        title: 'Alice',
                        text: 'Must still show when Hub offline',
                        time: String(now + 500),
                    },
                });
                await Promise.resolve();
                expect(remotePlugin.device.showNotification.calls.count()).toBe(1);
                expect(hub.GetNotifications().length).toBe(1);

                // Register live Hub client -> GNOME Shell banner suppressed, Hub still receives it!
                expect(hub.RegisterClient(':1.999')).toBeTrue();
                remotePlugin.handlePacket({
                    id: now + 2000,
                    type: 'kdeconnect.notification',
                    hasPayload: () => false,
                    body: {
                        appName: 'Telegram',
                        id: 'hub-only-active-1',
                        title: 'Alice',
                        text: 'Only in Hub while connected',
                        time: String(now + 1500),
                    },
                });
                await Promise.resolve();
                expect(remotePlugin.device.showNotification.calls.count()).toBe(1);
                expect(hub.GetNotifications().length).toBe(2);

                // Unregister client -> back to safety fallback
                expect(hub.UnregisterClient(':1.999')).toBeTrue();
                expect(hub.hasClients).toBeFalse();
            } finally {
                remotePlugin.device._service = origService;
                remotePlugin.settings.set_boolean('hub-only-notifications', false);
                remotePlugin.settings.set_strv('muted-remote-apps', []);
                remotePlugin.clearCache();
            }
        });
    });

    describe('ignores notifications', function () {
        beforeEach(function () {
            spyOn(localPlugin.device, 'sendPacket').and.callThrough();
        });

        it('when sending is not allowed', function () {
            localPlugin.settings.set_boolean('send-notifications', false);

            localPlugin._listener.fakeNotification(Notifications.withoutIcon);

            expect(localPlugin.device.sendPacket).not.toHaveBeenCalled();
            localPlugin.settings.set_boolean('send-notifications', true);
        });

        it('when sending in an active session is not allowed', function () {
            localPlugin.settings.set_boolean('send-active', false);

            localPlugin._listener.fakeNotification(Notifications.withoutIcon);

            expect(localPlugin.device.sendPacket).not.toHaveBeenCalled();
            localPlugin.settings.set_boolean('send-active', true);

        });

        it('when sending for the application is not allowed', function () {
            const applications = localPlugin.settings.get_string('applications');
            const disabled = JSON.parse(applications);
            disabled['Application'].enabled = false;
            localPlugin.settings.set_string('applications',
                JSON.stringify(disabled));

            localPlugin._listener.fakeNotification(Notifications.withoutIcon);

            expect(localPlugin.device.sendPacket).not.toHaveBeenCalled();
            localPlugin.settings.set_string('applications', applications);
        });
    });

    it('can handle repliable notifications', async function () {
        // Ensure the packet sends...
        localPlugin._listener.fakeNotification(Notifications.repliable);

        await remotePlugin.awaitPacket('kdeconnect.notification',
            Notifications.repliable);

        expect(remotePlugin.device.showNotification).toHaveBeenCalled();

        // ...then check the notification was properly formed
        const invocation = remotePlugin.device.showNotification.calls.first();
        const notif = invocation.args[0];

        expect(notif.action.name).toBe('replyNotification');
    });

    it('can send replies for repliable notifications', function () {
        spyOn(localPlugin.device, 'sendPacket');

        const uuid = GLib.uuid_string_random();
        const message = 'message';

        localPlugin.replyNotification(uuid, message, {});
        expect(localPlugin.device.sendPacket).toHaveBeenCalled();
    });

    it('can handle notifications with actions', async function () {
        // Ensure the packet sends...
        localPlugin._listener.fakeNotification(Notifications.actionable);

        await remotePlugin.awaitPacket('kdeconnect.notification',
            Notifications.actionable);

        expect(remotePlugin.device.showNotification).toHaveBeenCalled();

        // ...then check the notification was properly formed
        const invocation = remotePlugin.device.showNotification.calls.first();
        const notif = invocation.args[0];

        expect(notif.buttons[0].label).toBe('One');
        expect(notif.buttons[1].label).toBe('Two');
        expect(notif.buttons[2].label).toBe('Three');
    });

    it('can activate actions for notifications', function () {
        spyOn(localPlugin.device, 'sendPacket');

        const id = GLib.uuid_string_random();
        const action = 'Action';

        localPlugin.activateNotification(id, action);
        expect(localPlugin.device.sendPacket).toHaveBeenCalled();
    });

    it('can withdraw local notifications', async function () {
        const id = GLib.uuid_string_random();

        localPlugin.withdrawNotification(id);

        await remotePlugin.awaitPacket('kdeconnect.notification', {
            id: id,
            isCancel: true,
        });

        expect(remotePlugin.device.hideNotification).toHaveBeenCalledWith(id);
    });

    it('can close remote notifications', async function () {
        spyOn(remotePlugin, '_handleNotificationRequest');

        const id = GLib.uuid_string_random();
        localPlugin.closeNotification(id);

        await remotePlugin.awaitPacket('kdeconnect.notification.request', {
            cancel: id,
        });

        expect(remotePlugin._handleNotificationRequest).toHaveBeenCalled();
    });

    it('disables its GActions when disconnected', function () {
        testRig.setConnected(false);

        for (const action in localPlugin._meta.actions)
            expect(localPlugin.device.get_action_enabled(action)).toBeFalse();

        for (const action in remotePlugin._meta.actions)
            expect(remotePlugin.device.get_action_enabled(action)).toBeFalse();
    });
});

