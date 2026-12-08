(() => {
    for (const input of document.querySelectorAll('.am-shop-price')) {
        input.addEventListener('click', event => event.stopPropagation());
        input.addEventListener('change', async () => {
            const value = input.value.trim();
            const previous = input.dataset.currentValue;
            input.disabled = true;
            try {
                const response = await fetch(input.dataset.priceUrl, {
                    method: 'POST',
                    headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                    body: new URLSearchParams({price: value}),
                    redirect: 'error',
                });
                if (!response.ok) throw new Error();
                input.dataset.currentValue = value;
                input.closest('td').classList.add('am-shop-saved');
                setTimeout(() => input.closest('td').classList.remove('am-shop-saved'), 900);
            } catch {
                input.value = previous;
                alert('Не удалось сохранить цену. Обнови страницу и попробуй снова.');
            } finally {
                input.disabled = false;
            }
        });
    }
})();
