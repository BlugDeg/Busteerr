/* Service Worker für Busteerr Web-Push (📼 Videothekar) */

self.addEventListener('push', (event) => {
    let data = {};
    try { data = event.data.json(); } catch (e) {}
    event.waitUntil(self.registration.showNotification(data.title || 'Busteerr', {
        body: data.body || '',
        icon: '/static/favicon.png',
        badge: '/static/favicon.png',
        data: { url: data.url || '/videothekar' }
    }));
});

self.addEventListener('notificationclick', (event) => {
    event.notification.close();
    const url = (event.notification.data && event.notification.data.url) || '/videothekar';
    event.waitUntil(clients.matchAll({ type: 'window', includeUncontrolled: true }).then((list) => {
        for (const c of list) {
            if (c.url.includes(url) && 'focus' in c) return c.focus();
        }
        return clients.openWindow(url);
    }));
});
