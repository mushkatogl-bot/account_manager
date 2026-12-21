(() => {
    const timers = [...document.querySelectorAll('[data-second-link-seconds]')].map(element => {
        const seconds = Number(element.dataset.secondLinkSeconds) || 0;
        return {
            element,
            deadline: Date.now() + seconds * 1000,
            expired: false,
        };
    });
    if (!timers.length) return;

    function render(seconds) {
        const totalMinutes = Math.ceil(Math.max(0, seconds) / 60);
        const hours = Math.floor(totalMinutes / 60);
        const minutes = totalMinutes % 60;
        return hours ? `${hours} ч ${String(minutes).padStart(2, '0')} мин` : `${minutes} мин`;
    }

    let reloading = false;
    function update() {
        for (const timer of timers) {
            if (timer.expired) continue;
            const seconds = Math.max(0, Math.ceil((timer.deadline - Date.now()) / 1000));
            const label = timer.element.querySelector('[data-second-link-left]');
            if (label) label.textContent = render(seconds);
            if (seconds === 0) {
                timer.expired = true;
                timer.element.classList.remove('am-second-link-badge');
                timer.element.textContent = '⏰ 2-я ссылка · срок истёк';
                if (!reloading) {
                    reloading = true;
                    setTimeout(() => window.location.reload(), 800);
                }
            }
        }
    }
    update();
    setInterval(update, 1000);
})();
