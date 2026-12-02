(() => {
    const table = document.querySelector('[data-status-csrf]');
    if (!table) return;

    for (const select of table.querySelectorAll('[data-status-url]')) {
        select.closest('.am-quick-status').addEventListener('click', event => event.stopPropagation());
        select.addEventListener('change', async () => {
            const previous = select.dataset.currentStatus;
            const status = select.value;
            if (previous === status) return;
            if ((status === 'SALE' || previous === 'SALE') && !confirm(
                status === 'SALE' ? 'Отметить аккаунт как проданный? Цена продажи не изменится.' : 'Снять отметку о продаже?'
            )) {
                select.value = previous;
                return;
            }
            select.disabled = true;
            try {
                const response = await fetch(select.dataset.statusUrl, {
                    method: 'POST',
                    headers: {'X-Status-CSRF': table.dataset.statusCsrf},
                    body: new URLSearchParams({status}),
                    redirect: 'error',
                });
                if (response.status !== 204) throw new Error();
                window.location.reload();
            } catch {
                select.value = previous;
                select.disabled = false;
                alert('Не удалось изменить статус. Обнови страницу и попробуй снова.');
            }
        });
    }
})();
