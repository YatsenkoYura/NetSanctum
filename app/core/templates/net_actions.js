    // Delegated actions.
    //
    // An inline `onclick="fn()"` is a Content-Security-Policy hole with a
    // convenient syntax: it runs script the policy never saw. So a call lives in
    // attributes the policy cannot execute — a name in `data-net-action` and a
    // JSON argument list in `data-net-args` — and this dispatches it.
    //
    // It lives in the layout rather than in a page because the layout has handlers
    // too: the player and the two selects are on every page, and a policy that
    // covers a page covers everything that page includes.
    //
    // Two deliberate properties. The arguments are data and never evaluated, so
    // an argument can be a string a user typed rather than code. And `$el`,
    // `$el.value` and `$event` stand in for `this` and `event`, so no existing
    // function had to change its signature — the migration is the attribute, not
    // the callee.
    //
    // The name is looked up in a registry, never on `window`: a name nobody
    // registered does nothing at all rather than running something.
    window.netSanctumActions = window.netSanctumActions || {};

    // Register by name, resolved when the action runs.
    //
    // A page's script is several blocks, and a function declared in a later one
    // does not exist yet while an earlier block is still executing. Passing the
    // function itself would capture `undefined` and register a button that fails
    // on click with no error at registration to explain it. An inline attribute
    // never had this problem: it was resolved at click time. This puts it back.
    function netLazy(name) {
      return function () { return window[name].apply(this, arguments); };
    }

    function netArg(spec, el, event) {
      if (spec === '$el') return el;
      if (spec === '$event') return event;
      // A page-level value the attribute cannot spell, read at dispatch time so a
      // click sees the state the user is actually in rather than the state the
      // page was rendered in.
      if (spec === '$currentCollection') return window.currentCollectionId;
      if (typeof spec === 'string' && spec.startsWith('$el.')) {
        return spec.slice(4).split('.').reduce(
          (value, key) => (value == null ? value : value[key]), el);
      }
      return spec;
    }

    function netRunAction(name, el, event) {
      const action = window.netSanctumActions[name];
      if (!action) return;
      let args;
      try {
        args = JSON.parse(el.dataset.netArgs || '[]').map(spec => netArg(spec, el, event));
      } catch (e) {
        // Malformed arguments must not take the page down: a button that quietly
        // does nothing is better than a dashboard that stops responding at all.
        return;
      }
      // The event of the dispatch in flight, for an action that has to reach past
      // its own element — to stop propagation, say. Not an argument, because that
      // would change every other action's signature.
      window.netSanctumEvent = event;
      try {
        action.apply(el, args);
      } finally {
        window.netSanctumEvent = null;
      }
    }

    // Capture phase, not bubble: an inline handler ran before the event reached an
    // ancestor with a handler of its own, and a link that stops propagation to keep
    // its parent from opening still has to be able to. At document, in the bubble
    // phase, stopping propagation would be too late to stop anything.
    // Which of those events an element's action answers. An inline attribute
    // named its event (`onclick`, `oninput`, `onchange`...); a `data-net-action`
    // does not, and running it on every one of them ran a button twice — once
    // on the focus a mouse press gives it, once on the click — which is how a
    // dropdown opened and shut in the same press, a pin flipped back and a
    // create button made two spaces. So the element's kind decides, the way the
    // attribute it replaced did, and `data-net-on="input change"` overrides.
    function netEventFits(el, type) {
      const declared = el.dataset && el.dataset.netOn;
      if (declared) return declared.split(/[\s,]+/).includes(type);
      const tag = String(el.tagName || '').toUpperCase();
      if (tag === 'FORM') return type === 'submit';
      if (tag === 'SELECT') return type === 'change';
      if (tag === 'TEXTAREA' || el.isContentEditable) return type === 'input' || type === 'keydown';
      if (tag === 'INPUT') {
        const kind = String(el.type || 'text').toLowerCase();
        if (kind === 'checkbox' || kind === 'radio' || kind === 'file') return type === 'change';
        if (kind === 'button' || kind === 'submit' || kind === 'reset' || kind === 'image') return type === 'click';
        // Text-like fields: what is typed, and the key that typed it (the
        // Enter-to-submit actions read `key` off the event).
        return type === 'input' || type === 'keydown';
      }
      return type === 'click';
    }

    for (const type of ['click', 'input', 'change', 'keydown', 'submit', 'focus']) {
      document.addEventListener(type, event => {
        const el = event.target.closest('[data-net-action]');
        // A page may claim a click for itself (the Vault grid does while cards
        // are being selected: a tap then selects, it never opens). The claim is
        // made here because this listener runs first, in the capture phase.
        if (el && type === 'click' && typeof window.netSanctumClickGuard === 'function' && window.netSanctumClickGuard(event, el)) return;
        if (el && netEventFits(el, type)) netRunAction(el.dataset.netAction, el, event);
      }, true);
    }

    // A broken picture hides itself. `error` does not bubble, so this listens in
    // the capture phase; it replaced `onerror="this.style.display='none'"`.
    document.addEventListener('error', event => {
      const target = event.target;
      if (target && target.tagName === 'IMG') target.style.display = 'none';
    }, true);
