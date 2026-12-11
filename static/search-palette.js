// Quick search over every module: Ctrl+K (or Cmd+K) or the header button.
// A window on a desktop, the whole screen on a phone; one list either way.
// Everything from the server goes into the page through textContent only.
(() => {
    if (window.netSanctumSearch) return;

    const DEBOUNCE_MS = 200;
    const MIN_QUERY = 2;
    const ru = document.documentElement.lang === 'ru';
    const TEXT = ru ? {
        placeholder: 'Искать по всем модулям', typeMore: 'Начните вводить запрос', searching: 'Поиск…',
        nothing: 'Ничего не найдено', failed: 'Поиск недоступен', stale: 'Индекс обновлён не полностью',
        hints: '↑↓ выбрать · Enter действие · Ctrl+Enter открыть в модуле', all: 'Все результаты →',
        open: 'Открыть в модуле', close: 'Закрыть', play: '▶ играть',
    } : {
        placeholder: 'Search all modules', typeMore: 'Start typing', searching: 'Searching…',
        nothing: 'Nothing found', failed: 'Search is unavailable', stale: 'The index is not fully up to date',
        hints: '↑↓ select · Enter act · Ctrl+Enter open in module', all: 'All results →',
        open: 'Open in module', close: 'Close', play: '▶ play',
    };

    let root = null;
    let input = null;
    let list = null;
    let status = null;
    let allLink = null;
    let rows = [];
    let selected = 0;
    let timer = null;
    let request = null;
    // Tracks of every module that offers a player catalogue, loaded once per page.
    const catalogs = new Map();
    let opener = null;
    let afterClose = null;

    const watcher = new ResizeObserver(() => liftPlayer(true));

    function make(tag, className, text) {
        const element = document.createElement(tag);
        if (className) element.className = className;
        if (text) element.textContent = text;
        return element;
    }

    // The matched part of a string, marked without ever building HTML.
    function marked(className, value, query) {
        const element = make('div', className);
        const words = query.toLowerCase().split(/\s+/).filter(word => word.length >= MIN_QUERY);
        const lower = value.toLowerCase();
        let from = 0;
        while (from < value.length) {
            let at = -1;
            let length = 0;
            for (const word of words) {
                const found = lower.indexOf(word, from);
                if (found >= 0 && (at < 0 || found < at)) { at = found; length = word.length; }
            }
            if (at < 0) break;
            element.append(value.slice(from, at), make('span', 'text-teal-300', value.slice(at, at + length)));
            from = at + length;
        }
        element.append(value.slice(from));
        return element;
    }

    function build() {
        root = make('div', 'fixed inset-0 z-[60] flex items-stretch justify-center bg-black/80 sm:items-start sm:px-4 sm:pt-20 sm:pb-8 font-mono');
        root.id = 'ns-search';
        const panel = make('div', 'flex h-full w-full flex-col bg-zinc-950 sm:h-auto sm:max-h-full sm:max-w-2xl sm:border sm:border-zinc-700 sm:shadow-2xl');
        panel.setAttribute('role', 'dialog');
        panel.setAttribute('aria-modal', 'true');

        const bar = make('div', 'flex items-center gap-2 border-b border-zinc-800 px-3 py-2');
        const back = make('button', 'px-2 py-1 text-lg text-white sm:hidden', '←');
        back.type = 'button';
        back.setAttribute('aria-label', TEXT.close);
        back.addEventListener('click', () => close());
        input = make('input', 'min-w-0 flex-1 bg-transparent py-2 text-base text-white focus:outline-none');
        input.type = 'search';
        input.placeholder = TEXT.placeholder;
        input.maxLength = 200;
        input.autocomplete = 'off';
        input.setAttribute('aria-label', TEXT.placeholder);
        input.addEventListener('input', onInput);
        const esc = make('button', 'hidden border border-zinc-800 px-2 py-1 text-ui-10 text-zinc-500 sm:block', 'Esc');
        esc.type = 'button';
        esc.addEventListener('click', () => close());
        bar.append(back, input, esc);

        status = make('div', 'px-4 py-2 text-xs text-zinc-500');
        status.setAttribute('aria-live', 'polite');
        list = make('div', 'min-h-0 flex-1 overflow-y-auto pb-2');

        const foot = make('div', 'flex items-center justify-between gap-3 border-t border-zinc-800 px-4 py-2 text-ui-11 text-zinc-500');
        allLink = make('a', 'ml-auto whitespace-nowrap font-bold text-white hover:text-teal-400', TEXT.all);
        allLink.addEventListener('click', event => { event.preventDefault(); leave(allLink.getAttribute('href')); });
        foot.append(make('span', 'hidden sm:inline', TEXT.hints), allLink);

        panel.append(bar, status, list, foot);
        root.append(panel);
        root.addEventListener('click', event => { if (event.target === root) close(); });
        root.addEventListener('keydown', onKey);
    }

    // The music player floats over the bottom edge; keep it above the palette so a
    // track started from here can be paused from here, and end the palette where
    // the player begins so it covers nothing.
    function liftPlayer(up) {
        const player = document.getElementById('global-player');
        if (player) player.style.zIndex = up ? '65' : '';
        const shown = up && player && !player.classList.contains('translate-y-full');
        if (root) root.style.paddingBottom = shown ? `${player.offsetHeight + (parseFloat(getComputedStyle(player).bottom) || 0) + 8}px` : '';
    }

    function open() {
        if (!root) build();
        if (root.isConnected) { input.focus(); return; }
        opener = document.activeElement;
        document.body.append(root);
        document.body.style.overflow = 'hidden';
        // One history entry, so the phone's Back closes the search, not the page.
        history.pushState({netSearch: true}, '');
        liftPlayer(true);
        // Collapsing, expanding or closing the player changes how much room is left.
        const player = document.getElementById('global-player');
        if (player) watcher.observe(player);
        run();
        input.focus();
        input.select();
    }

    function hide() {
        clearTimeout(timer);
        request?.abort();
        watcher.disconnect();
        root.remove();
        document.body.style.overflow = '';
        liftPlayer(false);
        opener?.focus?.({preventScroll: true});
    }

    function close(then) {
        if (!root?.isConnected) return;
        afterClose = then || null;
        history.back();
    }

    // Capture, ahead of htmx's own popstate handler: closing the palette must not
    // make it redraw the page underneath.
    window.addEventListener('popstate', event => {
        if (!root?.isConnected) return;
        event.stopImmediatePropagation();
        hide();
        const then = afterClose;
        afterClose = null;
        then?.();
    }, true);

    // A full load on purpose: a page reads `?item=` and the like from the address,
    // which in-place navigation only updates after the page's scripts have run.
    function leave(path) {
        if (!path || !path.startsWith('/') || path.startsWith('//')) return;
        close(() => window.location.assign(path));
    }

    function onInput() {
        clearTimeout(timer);
        timer = setTimeout(run, DEBOUNCE_MS);
    }

    function clear(message) {
        rows = [];
        list.replaceChildren();
        status.textContent = message;
        status.hidden = !message;
    }

    async function run() {
        clearTimeout(timer);
        request?.abort();
        const query = input.value.trim();
        allLink.setAttribute('href', query ? `/search?q=${encodeURIComponent(query)}` : '/search');
        if (query.length < MIN_QUERY) { clear(TEXT.typeMore); return; }
        status.textContent = TEXT.searching;
        status.hidden = false;
        const current = request = new AbortController();
        try {
            const response = await fetch(`/api/search?q=${encodeURIComponent(query)}`, {
                credentials: 'same-origin', cache: 'no-store', signal: current.signal,
            });
            if (!response.ok) throw new Error(String(response.status));
            const payload = await response.json();
            // Loaded before the rows are shown: a browser only lets audio start
            // from the tap itself, with no request in between.
            if (window.musicPlayer) await loadCatalogs(payload, current.signal);
            if (current !== request) return;
            render(payload, query);
        } catch (error) {
            if (error.name !== 'AbortError') clear(TEXT.failed);
        }
    }

    async function loadCatalogs(payload, signal) {
        for (const moduleId of new Set(payload.items.map(item => item.source_module_id))) {
            const url = payload.modules[moduleId]?.player_catalog;
            if (!url || catalogs.has(moduleId)) continue;
            try {
                const response = await fetch(url, {credentials: 'same-origin', signal});
                if (response.ok) catalogs.set(moduleId, new Map((await response.json()).map(song => [String(song.id), song])));
            } catch (error) {
                if (error.name === 'AbortError') throw error;
            }
        }
    }

    function playerSong(song) {
        return {
            id: String(song.id), title: song.title, artist: song.author || '',
            original: song.original_artist || '', audio_url: song.audio_url,
            cover_url: song.cover_url || '', playlist_name: '',
        };
    }

    function play(id) {
        const player = window.musicPlayer;
        // The tracks on screen become the queue, so Next stays within the results.
        const queue = rows.filter(row => row.song).map(row => playerSong(row.song));
        player.currentQueue = queue;
        player.currentIndex = queue.findIndex(song => song.id === id);
        const cover = document.getElementById('gp-cover');
        if (cover) cover.style.display = '';
        player.play(queue[player.currentIndex], true);
        liftPlayer(true);
    }

    function activate(index, inModule) {
        const row = rows[index];
        if (!row) return;
        select(index);
        if (row.song && !inModule) play(String(row.song.id));
        else leave(row.item.open_path);
    }

    function select(index) {
        if (!rows.length) return;
        selected = (index + rows.length) % rows.length;
        rows.forEach((row, at) => {
            row.element.classList.toggle('bg-zinc-900', at === selected);
            row.element.classList.toggle('border-teal-400', at === selected);
            row.element.classList.toggle('border-transparent', at !== selected);
        });
        rows[selected].element.scrollIntoView({block: 'nearest'});
    }

    function render(payload, query) {
        clear(payload.items.length ? (payload.stale ? TEXT.stale : '') : TEXT.nothing);
        // Grouped by module; groups keep the order of their best hit.
        const groups = new Map();
        for (const item of payload.items) {
            if (!groups.has(item.source_module_id)) groups.set(item.source_module_id, []);
            groups.get(item.source_module_id).push(item);
        }
        for (const [moduleId, items] of groups) {
            const title = payload.modules[moduleId];
            list.append(make('div', 'px-4 pb-1 pt-3 text-ui-9 font-bold uppercase tracking-widest text-teal-400',
                title ? title[ru ? 'ru' : 'en'] : moduleId));
            for (const item of items) {
                const index = rows.length;
                const song = catalogs.get(moduleId)?.get(item.document_id) || null;
                const element = make('div', 'flex items-center gap-2 border-l-4 border-transparent pr-2 hover:bg-zinc-900');
                const main = make('button', 'flex min-w-0 flex-1 items-center gap-3 px-3 py-2 text-left');
                main.type = 'button';
                main.addEventListener('click', () => activate(index, false));
                const text = make('div', 'min-w-0 flex-1');
                text.append(marked('truncate text-sm font-bold text-white', item.title, query));
                const detail = item.matched_snippet && item.matched_snippet !== item.title ? item.matched_snippet : item.subtitle;
                if (detail) text.append(marked('truncate text-ui-11 text-zinc-500', detail, query));
                main.append(make('span', 'flex h-9 w-9 shrink-0 items-center justify-center bg-zinc-800 text-zinc-300', title?.icon || '•'), text);
                element.append(main);
                if (song) {
                    element.append(make('span', 'hidden whitespace-nowrap text-ui-11 text-zinc-500 sm:inline', TEXT.play));
                    const goto = make('button', 'shrink-0 px-3 py-2 text-zinc-500 hover:text-teal-400', '↗');
                    goto.type = 'button';
                    goto.title = TEXT.open;
                    goto.setAttribute('aria-label', TEXT.open);
                    goto.addEventListener('click', () => activate(index, true));
                    element.append(goto);
                }
                rows.push({element, item, song});
                list.append(element);
            }
        }
        liftPlayer(true);
        select(0);
    }

    function onKey(event) {
        // Page shortcuts underneath must not react to what is typed here.
        event.stopPropagation();
        if (event.key === 'Escape') { event.preventDefault(); close(); }
        else if (event.key === 'ArrowDown') { event.preventDefault(); select(selected + 1); }
        else if (event.key === 'ArrowUp') { event.preventDefault(); select(selected - 1); }
        else if (event.key === 'Enter' && event.target === input) {
            event.preventDefault();
            activate(selected, event.ctrlKey || event.metaKey);
        }
    }

    // By physical key, so it works with a Russian layout too.
    document.addEventListener('keydown', event => {
        if (event.code === 'KeyK' && (event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey) {
            event.preventDefault();
            event.stopPropagation();
            if (root?.isConnected) close();
            else open();
        }
    }, true);

    // The layout registers the header button's action and reaches in here.
    window.netSanctumSearch = {open};
})();
