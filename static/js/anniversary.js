/**
 * The anniversary's keyboard and failure manners, and the enlarged picture. The pages work without this file: every
 * trophy, chapter and view is a link, and so is the picture.
 *
 * - After a selection swaps the display in, focus moves to the page's heading. The link that was pressed has just
 *   been replaced, and without this a keyboard reader is dropped back at the top of the page.
 * - Ctrl, Cmd, Shift or Alt with a press belongs to the browser: a new tab, a new window, a download. htmx takes those
 *   presses for itself on any link that is not boosted, so they are kept from it.
 * - If a selection fails (the campaign was switched off, the network dropped), follow the link as an ordinary
 *   navigation, so the reader gets a real page rather than a button that does nothing.
 * - The picture opens over the page instead of leaving it, whole, with a button to zoom. Nothing is fetched until it is
 *   pressed, and then only if the screen can use a larger copy than the one it already has.
 * - A picture that will not load leaves its description in its place.
 */
(function () {
    'use strict';

    const STAGE_ID = 'anniversary-stage';
    let selecting = false;

    const isSelection = (event) => event.detail.target && event.detail.target.id === STAGE_ID;

    document.body.addEventListener('htmx:beforeRequest', (event) => {
        if (isSelection(event)) { selecting = true; }
    });

    document.body.addEventListener('htmx:afterSettle', (event) => {
        if (!selecting || event.target.closest('[data-guestbook]')) { return; }      // the guestbook loads inside the stage by itself
        selecting = false;
        const heading = document.querySelector('[data-anniversary-heading]');
        if (!heading) { return; }
        heading.focus({ preventScroll: true });
        const calm = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        heading.scrollIntoView({ block: 'nearest', behavior: calm ? 'auto' : 'smooth' });
    });

    const isTheBrowsers = (event) => event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey;

    // Capture, and on the document: it has to be stopped before it reaches the link htmx is listening on.
    document.addEventListener('click', (event) => {
        if (isTheBrowsers(event) && event.target.closest(`#${STAGE_ID} a[hx-get]`)) { event.stopPropagation(); }
    }, true);

    const followTheLink = (event) => {
        if (!isSelection(event)) { return; }
        selecting = false;
        window.location.assign(event.detail.elt.href);
    };
    document.body.addEventListener('htmx:responseError', followTheLink);
    document.body.addEventListener('htmx:sendError', followTheLink);

    // ── The enlarged picture ──

    const enlarge = (link, picture) => {
        const dialog = document.createElement('dialog');
        dialog.className = 'anv-light';
        dialog.setAttribute('aria-label', 'Artwork');

        const bar = document.createElement('div');
        bar.className = 'anv-light__bar';
        const [zoom, close] = ['Zoom in', 'Close'].map((words) => {
            const button = document.createElement('button');
            button.type = 'button';
            button.textContent = words;
            return button;
        });
        bar.append(zoom, close);

        const view = document.createElement('div');
        view.className = 'anv-light__view';
        view.tabIndex = 0;      // it scrolls when zoomed, so the keyboard must be able to reach it
        view.setAttribute('role', 'group');
        view.setAttribute('aria-label', 'Enlarged picture');
        const copy = new Image(picture.width, picture.height);
        copy.alt = picture.alt;
        copy.sizes = `${window.innerWidth}px`;
        copy.srcset = picture.srcset;
        copy.src = picture.src;
        copy.addEventListener('error', () => {
            if (!copy.srcset) { dialog.close(); return; }
            copy.removeAttribute('srcset');      // the larger copy would not come, so keep the one the page has
            copy.src = picture.currentSrc;
        });
        view.append(copy);

        const hint = document.createElement('p');
        hint.className = 'anv-light__hint';
        hint.setAttribute('role', 'status');

        // `across` and `down` are the point of the picture to keep in the middle, as fractions of it.
        const setZoom = (on, across = 0.5, down = 0.5) => {
            dialog.classList.toggle('is-zoomed', on);
            zoom.textContent = on ? 'Whole picture' : 'Zoom in';
            hint.textContent = on ? 'Swipe, scroll or use the arrow keys to look around.' : '';
            if (!on) { return; }
            copy.sizes = `${Math.ceil(copy.getBoundingClientRect().width)}px`;
            view.scrollLeft = across * view.scrollWidth - view.clientWidth / 2;
            view.scrollTop = down * view.scrollHeight - view.clientHeight / 2;
            view.focus({ preventScroll: true });      // so the arrow keys work at once
        };
        const isZoomed = () => dialog.classList.contains('is-zoomed');

        dialog.append(bar, view, hint);
        zoom.addEventListener('click', () => setZoom(!isZoomed()));
        close.addEventListener('click', () => dialog.close());
        view.addEventListener('click', (event) => {      // the picture zooms where it is pressed; beside it closes
            if (event.target !== copy) { dialog.close(); return; }
            const box = copy.getBoundingClientRect();
            setZoom(!isZoomed(), (event.clientX - box.left) / box.width, (event.clientY - box.top) / box.height);
        });
        dialog.addEventListener('close', () => {      // Escape lands here too
            dialog.remove();
            link.focus({ preventScroll: true });
        });
        document.body.append(dialog);
        dialog.showModal();
    };

    document.addEventListener('click', (event) => {
        const link = event.target.closest('[data-anniversary-enlarge]');
        if (!link || isTheBrowsers(event)) { return; }
        const picture = link.querySelector('img');
        if (!picture || !window.HTMLDialogElement) { return; }
        event.preventDefault();
        enlarge(link, picture);
    });

    // ── A picture that will not load ──

    const stepAside = (img) => {
        if (!img.alt) { img.hidden = true; return; }
        const scene = img.closest('.anv-scene__frame');
        const words = document.createElement('p');
        words.className = scene ? 'anv-missing' : 'sr-only';
        words.textContent = img.alt;
        if (!scene) { img.replaceWith(words); return; }
        // There is nothing to enlarge, so the frame stops being a link.
        const frame = document.createElement('div');
        frame.className = scene.className;
        frame.append(words);
        scene.replaceWith(frame);
    };
    // Capture: an image's error does not bubble.
    document.addEventListener('error', (event) => {
        if (event.target instanceof HTMLImageElement && event.target.closest(`#${STAGE_ID}`)) { stepAside(event.target); }
    }, true);
    // And one that failed before this file ran.
    document.querySelectorAll(`#${STAGE_ID} img`).forEach((img) => {
        if (img.complete && img.naturalWidth === 0) { stepAside(img); }
    });
})();
