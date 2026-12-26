/**
 * The anniversary hub's keyboard and failure manners. The page works without this file: every trophy is a link.
 *
 * - After a selection swaps the display in, focus moves to the chapter heading. The link that was pressed has just
 *   been replaced, and without this a keyboard reader is dropped back at the top of the page.
 * - If a selection fails (the campaign was switched off, the network dropped), follow the link as an ordinary
 *   navigation, so the reader gets a real page rather than a button that does nothing.
 * - A picture that will not load steps aside for the backdrop drawn behind it, leaving its description in its place.
 */
(function () {
    'use strict';

    const STAGE_ID = 'anniversary-stage';
    let selecting = false;

    const isSelection = (event) => event.detail.target && event.detail.target.id === STAGE_ID;

    document.body.addEventListener('htmx:beforeRequest', (event) => {
        if (isSelection(event)) { selecting = true; }
    });

    document.body.addEventListener('htmx:afterSettle', () => {
        if (!selecting) { return; }
        selecting = false;
        const heading = document.querySelector('[data-anniversary-heading]');
        if (!heading) { return; }
        heading.focus({ preventScroll: true });
        const calm = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        heading.scrollIntoView({ block: 'nearest', behavior: calm ? 'auto' : 'smooth' });
    });

    const followTheLink = (event) => {
        if (!isSelection(event)) { return; }
        selecting = false;
        window.location.assign(event.detail.elt.href);
    };
    document.body.addEventListener('htmx:responseError', followTheLink);
    document.body.addEventListener('htmx:sendError', followTheLink);

    const stepAside = (img) => {
        if (!img.alt) { img.hidden = true; return; }
        const words = document.createElement('p');
        words.className = img.closest('.anv-show__scene') ? 'anv-missing' : 'sr-only';
        words.textContent = img.alt;
        img.replaceWith(words);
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
