// Background notices (planner reminders) for whichever page is open.
// Polls /api/notifications; each notice shows as a toast in the corner until it
// is clicked or its time runs out. Text goes in through textContent only.
(() => {
    if (window.netSanctumNotices) return;
    window.netSanctumNotices = true;

    const POLL_MS = 30000;
    const FIRST_POLL_MS = 5000;
    const VISIBLE_MS = 20000;
    let timer = null;

    function stack() {
        let element = document.getElementById('ns-notices');
        if (!element) {
            element = document.createElement('div');
            element.id = 'ns-notices';
            element.setAttribute('aria-live', 'polite');
            element.className = 'fixed right-3 top-16 z-[70] flex w-80 max-w-[calc(100vw-1.5rem)] flex-col gap-2';
            document.body.append(element);
        }
        return element;
    }

    function show(item) {
        const notice = document.createElement('button');
        notice.type = 'button';
        notice.className = 'border border-teal-500/60 bg-zinc-950/95 px-3 py-2 text-left font-mono text-xs text-zinc-100 shadow-xl hover:border-teal-400';
        const label = document.createElement('div');
        label.className = 'mb-1 text-[9px] font-bold uppercase tracking-widest text-teal-400';
        label.textContent = item.kind === 'reminder' ? 'Reminder' : 'Notice';
        const text = document.createElement('div');
        text.className = 'break-words';
        text.textContent = item.text;
        notice.append(label, text);
        const close = () => notice.remove();
        notice.addEventListener('click', close);
        window.setTimeout(close, VISIBLE_MS);
        stack().append(notice);
    }

    async function poll() {
        timer = null;
        if (document.hidden) return; // resumes on visibilitychange
        try {
            const response = await fetch('/api/notifications', {cache: 'no-store', credentials: 'same-origin'});
            if (response.ok) {
                const payload = await response.json();
                for (const item of payload.items || []) {
                    if (item && item.text) show(item);
                }
            }
        } catch (_error) {
            // Best effort: the next poll retries.
        } finally {
            schedule(POLL_MS);
        }
    }

    function schedule(delay) {
        if (timer === null && !document.hidden) timer = window.setTimeout(poll, delay);
    }

    document.addEventListener('visibilitychange', () => {
        if (!document.hidden) schedule(1000);
    });
    schedule(FIRST_POLL_MS);
})();
