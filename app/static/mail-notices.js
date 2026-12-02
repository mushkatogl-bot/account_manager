(() => {
    const modal = document.getElementById('mailNoticeModal');
    const keyField = document.getElementById('mailDeviceKey');
    const status = document.getElementById('mailKeyStatus');
    const headers = {'X-Mail-CSRF': modal.dataset.csrf};
    const buttons = [...document.querySelectorAll('[data-mail-notice]')];
    const keyButtons = [...modal.querySelectorAll('[data-mail-key]')];
    let updating = false;
    let marking = 0;
    let revision = 0;

    async function refresh() {
        if (!buttons.length || updating || marking || document.hidden) return;
        updating = true;
        const startedAt = revision;
        try {
            const response = await fetch('/profile/mail-notices', {redirect: 'error'});
            if (!response.ok) return;
            const rows = await response.json();
            if (marking || revision !== startedAt) return;
            for (const button of buttons) {
                const id = rows[button.dataset.mailNotice];
                button.dataset.latest = id || '';
                button.classList.toggle('d-none', !id);
            }
        } catch { /* Retry on the next refresh. */ }
        finally { updating = false; }
    }

    for (const button of buttons) {
        button.addEventListener('click', async event => {
            event.stopPropagation();
            const {mailNotice, latest} = button.dataset;
            if (!latest || button.disabled) return;
            button.disabled = true;
            marking++;
            revision++;
            try {
                const response = await fetch(`/profile/mail-notices/${mailNotice}/${latest}/seen`, {
                    method: 'POST', headers, redirect: 'error',
                });
                if (!response.ok) throw new Error();
                button.classList.add('d-none');
            } catch {
                alert('Не удалось отметить письмо просмотренным.');
            } finally {
                marking--;
                button.disabled = false;
                refresh();
            }
        });
    }

    for (const button of keyButtons) {
        button.addEventListener('click', async () => {
            const revoke = button.dataset.mailKey === 'revoke';
            if (!confirm(revoke ? 'Отключить отправку уведомлений со всех телефонов?' : 'Создать ключ? Если старый ключ уже был, он перестанет работать.')) return;
            keyButtons.forEach(item => { item.disabled = true; });
            keyField.value = '';
            status.textContent = '';
            try {
                const response = await fetch('/profile/mail-key' + (revoke ? '?revoke=1' : ''), {
                    method: 'POST', headers, redirect: 'error',
                });
                if (!response.ok) throw new Error();
                if (!revoke) {
                    keyField.value = (await response.json()).key;
                    keyField.select();
                }
                status.textContent = revoke ? 'Ключ отозван.' : 'Скопируй ключ в приложение. Не присылай его в чат.';
            } catch {
                status.textContent = 'Не удалось сохранить настройки. Обнови страницу и попробуй снова.';
            } finally {
                keyButtons.forEach(item => { item.disabled = false; });
            }
        });
    }
    modal.addEventListener('hidden.bs.modal', () => { keyField.value = ''; status.textContent = ''; });
    refresh();
    document.addEventListener('visibilitychange', refresh);
    if (buttons.length) setInterval(refresh, 15000);
})();
