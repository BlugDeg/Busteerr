/* Push-Verwaltung (📼 Videothekar) — eingebunden auf der Einstellungen-Seite.
   Erwartet ein Element #push-setup mit data-vapid="<public key>". */
(function () {
    const wrap = document.getElementById('push-setup');
    if (!wrap) return;
    const VAPID_PUBLIC = wrap.dataset.vapid;

    function urlBase64ToUint8Array(base64String) {
        const padding = '='.repeat((4 - base64String.length % 4) % 4);
        const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
        const raw = window.atob(base64);
        return Uint8Array.from([...raw].map(c => c.charCodeAt(0)));
    }

    async function pushStatusAnzeigen() {
        const el = document.getElementById('push-status');
        const btn = document.getElementById('push-btn');
        if (!el) return;
        if (!('serviceWorker' in navigator) || !('PushManager' in window)) {
            el.textContent = 'nicht unterstützt'; el.className = 'badge bg-danger';
            if (btn) btn.disabled = true;
            return;
        }
        const reg = await navigator.serviceWorker.getRegistration('/');
        const sub = reg ? await reg.pushManager.getSubscription() : null;
        if (sub && Notification.permission === 'granted') {
            el.textContent = 'aktiv auf diesem Gerät'; el.className = 'badge bg-success';
            if (btn) btn.innerHTML = '<i class="bi bi-bell-fill me-1"></i>Erneut verbinden';
        } else {
            el.textContent = 'inaktiv auf diesem Gerät'; el.className = 'badge bg-secondary';
        }
    }

    window.aktivierePush = async function () {
        try {
            if (!('serviceWorker' in navigator) || !('PushManager' in window)) {
                alert('Dieser Browser unterstützt keine Web-Pushes. (iPhone: Busteerr zuerst zum Home-Bildschirm hinzufügen und von dort öffnen.)');
                return;
            }
            const perm = await Notification.requestPermission();
            if (perm !== 'granted') { alert('Benachrichtigungen wurden nicht erlaubt.'); return; }
            const reg = await navigator.serviceWorker.register('/sw.js');
            await new Promise((resolve, reject) => {
                if (reg.active) return resolve();
                const sw = reg.installing || reg.waiting;
                if (!sw) return reject(new Error('Service Worker konnte nicht gestartet werden.'));
                const timeout = setTimeout(() => reject(new Error('Service Worker Timeout.')), 15000);
                sw.addEventListener('statechange', () => {
                    if (sw.state === 'activated') { clearTimeout(timeout); resolve(); }
                    if (sw.state === 'redundant') { clearTimeout(timeout); reject(new Error('Service Worker wurde verworfen.')); }
                });
            });
            let sub = await reg.pushManager.getSubscription();
            if (!sub) {
                sub = await reg.pushManager.subscribe({
                    userVisibleOnly: true,
                    applicationServerKey: urlBase64ToUint8Array(VAPID_PUBLIC)
                });
            }
            const res = await fetch('/push/subscribe', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(sub)
            });
            if (!res.ok) throw new Error('Server hat die Registrierung abgelehnt.');
            alert('📼 Push aktiviert! Teste es gleich mit dem Test-Push-Button.');
            location.reload();
        } catch (e) {
            console.error(e);
            let msg = 'Push-Aktivierung fehlgeschlagen: ' + (e.message || e);
            if (!window.isSecureContext) {
                msg = 'Diese Seite läuft nicht über HTTPS — bitte https://busteerr.it-en.ch verwenden.';
            } else if (e.name === 'AbortError' || /push service|registration failed/i.test(e.message || '')) {
                msg += '\n\n💡 Brave-Nutzer: brave://settings/privacy öffnen → „Google-Dienste für Push-Benachrichtigungen verwenden" aktivieren → Brave neu starten → hier erneut aktivieren.';
            }
            alert(msg);
        }
    };

    pushStatusAnzeigen();
})();
