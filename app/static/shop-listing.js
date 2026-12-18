(() => {
    const table = document.querySelector('[data-status-csrf]');
    if (!table) return;
    const csrf = {'X-Status-CSRF': table.dataset.statusCsrf};

    async function post(url, data) {
        const response = await fetch(url, {
            method: 'POST',
            headers: {...csrf, 'Content-Type': 'application/x-www-form-urlencoded'},
            body: new URLSearchParams(data),
            redirect: 'error',
        });
        let payload = {};
        try { payload = await response.json(); } catch (e) { payload = {}; }
        if (!response.ok) {
            throw new Error(payload.error || `HTTP ${response.status}`);
        }
        return payload;
    }

    // Чекбокс «показывать в боте» — отдельный признак, статус не трогает.
    for (const box of table.querySelectorAll('.am-listing-flag')) {
        box.addEventListener('click', event => event.stopPropagation());
        box.addEventListener('change', async () => {
            const checked = box.checked;
            box.disabled = true;
            try {
                await post(box.dataset.listingUrl, {enabled: checked ? '1' : '0'});
            } catch (error) {
                box.checked = !checked;
                alert(error.message || 'Не удалось обновить витрину. Обнови страницу и попробуй снова.');
            } finally {
                box.disabled = false;
            }
        });
    }

    // Кнопка «Продан» для ручной продажи (например, в личке).
    for (const button of table.querySelectorAll('.am-sold-btn')) {
        button.addEventListener('click', async event => {
            event.stopPropagation();
            const price = prompt('Цена продажи в $ (пусто = оставить текущую)', button.dataset.price);
            if (price === null) return;
            button.disabled = true;
            try {
                await post(button.dataset.soldUrl, {price: price.trim()});
                window.location.reload();
            } catch (error) {
                button.disabled = false;
                alert(error.message || 'Не удалось отметить продажу. Обнови страницу и попробуй снова.');
            }
        });
    }
})();
