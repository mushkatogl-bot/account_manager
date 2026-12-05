(() => {
    const timers = [...document.querySelectorAll('[data-review-seconds]')].map(element => ({
        element,
        deadline: Date.now() + Number(element.dataset.reviewSeconds) * 1000,
    }));
    if (!timers.length) return;

    function update() {
        let finished = false;
        for (const timer of timers) {
            const seconds = Math.max(0, Math.ceil((timer.deadline - Date.now()) / 1000));
            if (seconds === 0) {
                finished = true;
                continue;
            }
            const totalMinutes = Math.ceil(seconds / 60);
            const hours = Math.floor(totalMinutes / 60);
            const minutes = totalMinutes % 60;
            timer.element.querySelector('[data-review-countdown]').textContent = hours
                ? `${hours} ч ${String(minutes).padStart(2, '0')} мин`
                : `${minutes} мин`;
        }
        if (finished) window.location.reload();
    }
    update();
    setInterval(update, 1000);
})();
