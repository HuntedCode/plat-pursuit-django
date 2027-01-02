/**
 * The guestbook's small comforts: a character count, where the keyboard lands after a press, and something to read when a
 * press fails. Everything works without this file.
 *
 * It arrives with each chapter that has a guestbook, so it runs again on every selection: one set of listeners, on the
 * document, is enough for all of them.
 */
(function () {
    'use strict';

    const root = document.documentElement;
    if (root.dataset.guestbookReady) { return; }
    root.dataset.guestbookReady = 'yes';

    const boxOf = (event) => (event.target instanceof Element ? event.target.closest('[data-guestbook]') : null);

    // ── The count. By code point and with the spaces tidied, as the server counts (guestbook/text.py). ──

    const count = (field) => {
        const limit = Number(field.dataset.limit);
        const used = [...field.value.normalize('NFC').trim().replace(/\s+/g, ' ')].length;
        const form = field.closest('form');
        const shown = form.querySelector('[data-guestbook-count]');
        shown.textContent = `${used} / ${limit}`;
        shown.classList.toggle('is-over', used > limit);
        const words = used > limit ? 'Too long' : '';
        const spoken = form.querySelector('[data-guestbook-over]');
        if (spoken.textContent !== words) { spoken.textContent = words; }      // said once, not on every key
    };
    const countAll = () => document.querySelectorAll('[data-guestbook-text]').forEach(count);

    document.addEventListener('input', (event) => {
        if (event.target.matches('[data-guestbook-text]')) { count(event.target); }
    });

    // ── "Answer in the guestbook". Scrolled to, not followed: following it adds a step to the browser's history, and Back from
    // there makes htmx load the chapter again, without whatever had been typed. ──

    const calm = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    document.addEventListener('click', (event) => {
        const link = event.target instanceof Element && event.target.closest('a[href="#guestbook"]');
        const book = link && document.getElementById('guestbook');
        if (!book || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) { return; }
        event.preventDefault();
        book.focus({ preventScroll: true });
        book.scrollIntoView({ block: 'start', behavior: calm() ? 'auto' : 'smooth' });
    });

    // ── After a press ──

    document.addEventListener('htmx:afterSettle', (event) => {
        const box = boxOf(event);
        if (!box) { return; }
        countAll();
        const next = box.querySelector('[data-guestbook-focus]');
        if (!next) { return; }
        next.removeAttribute('data-guestbook-focus');      // this settles once for every new element, and "Show more" adds to the same box
        next.focus({ preventScroll: true });
        next.scrollIntoView({ block: 'nearest', behavior: calm() ? 'auto' : 'smooth' });
    });

    const sayItFailed = (event) => {
        const box = boxOf(event);
        if (!box || event.target === box) { return; }      // the first load: its link is still there to follow
        box.querySelector('[data-guestbook-failed]')?.remove();
        const words = document.createElement('p');
        words.className = 'gbk-notice';
        words.setAttribute('role', 'alert');
        words.dataset.guestbookFailed = '';
        words.textContent = event.detail.xhr?.status === 429
            ? 'Too many tries. Wait a minute, then try again.'
            : 'That did not go through. Try again, or reload the page.';
        (event.target.closest('form, li') || box).append(words);
    };
    document.addEventListener('htmx:responseError', sayItFailed);
    document.addEventListener('htmx:sendError', sayItFailed);

    countAll();
})();
