/*
  PixelArchive behaviour on top of CTP app.js (loaded before this file).
  htmx CSRF header · upload progress · grid keyboard · viewer keyboard.
*/
(function () {
    /* ---- htmx sends the CSRF token on every request (checked by web/auth.py) ---- */
    document.addEventListener('htmx:configRequest', function (ev) {
        ev.detail.headers['X-CSRF-Token'] = window.csrfToken();
    });
    document.addEventListener('htmx:responseError', function (ev) {
        var xhr = ev.detail.xhr;
        var msg = 'Request failed (' + xhr.status + ')';
        try { msg = JSON.parse(xhr.responseText).detail || msg; } catch (e) {}
        window.toast(msg, 'error');
    });

    /* ---- Upload: progress bar while htmx sends the form ---- */
    document.addEventListener('htmx:xhr:progress', function (ev) {
        var form = ev.target.closest('[data-upload-form]');
        if (!form || !ev.detail.lengthComputable) return;
        var bar = form.querySelector('[data-upload-progress]');
        var pct = Math.round(100 * ev.detail.loaded / ev.detail.total);
        bar.hidden = false;
        bar.setAttribute('aria-valuenow', String(pct));
        bar.firstElementChild.style.width = pct + '%';
    });
    document.addEventListener('htmx:afterRequest', function (ev) {
        var form = ev.target.closest && ev.target.closest('[data-upload-form]');
        if (!form || !ev.detail.successful) return;
        form.reset();
        var list = form.querySelector('[data-dropzone-files]');
        if (list) list.innerHTML = '';
        form.querySelector('[data-upload-progress]').hidden = true;
    });

    /* ---- Grid keyboard: arrows move between tiles, Enter opens (native link) ---- */
    document.addEventListener('keydown', function (ev) {
        var tile = document.activeElement && document.activeElement.closest('[data-tile]');
        if (!tile || ev.altKey || ev.ctrlKey || ev.metaKey) return;
        var keys = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: 'up', ArrowDown: 'down' };
        var dir = keys[ev.key];
        if (dir === undefined) return;
        var tiles = Array.prototype.slice.call(document.querySelectorAll('[data-tile]'));
        var i = tiles.indexOf(tile);
        var next = null;
        if (typeof dir === 'number') {
            next = tiles[i + dir];
        } else {
            // Nearest tile in the row above or below, by horizontal centre.
            var r = tile.getBoundingClientRect();
            var cx = r.left + r.width / 2;
            var best = Infinity;
            tiles.forEach(function (t) {
                var b = t.getBoundingClientRect();
                var below = dir === 'down' ? b.top > r.bottom - 2 : b.bottom < r.top + 2;
                if (!below) return;
                var dy = Math.abs((dir === 'down' ? b.top - r.bottom : r.top - b.bottom));
                var score = dy * 10 + Math.abs(b.left + b.width / 2 - cx);
                if (score < best) { best = score; next = t; }
            });
        }
        if (next) {
            ev.preventDefault();
            next.focus();
            next.scrollIntoView({ block: 'nearest' });
        }
    });

    /* ---- Viewer: ←/→ newer/older, I toggles the info panel, Esc back to the grid ---- */
    var viewer = document.querySelector('[data-viewer]');
    if (viewer) {
        try {
            if (localStorage.getItem('viewer-info') === 'hidden') viewer.classList.add('is-info-hidden');
        } catch (e) {}
        document.addEventListener('keydown', function (ev) {
            var t = ev.target;
            if (ev.altKey || ev.ctrlKey || ev.metaKey || document.querySelector('dialog[open]')) return;
            if (t.closest('input, textarea, select, [contenteditable]')) return;
            var link = null;
            if (ev.key === 'ArrowLeft') link = viewer.querySelector('[data-viewer-prev]');
            if (ev.key === 'ArrowRight') link = viewer.querySelector('[data-viewer-next]');
            if (link) { ev.preventDefault(); location.href = link.href; return; }
            if (ev.key === 'i' || ev.key === 'I') {
                var hidden = viewer.classList.toggle('is-info-hidden');
                try { localStorage.setItem('viewer-info', hidden ? 'hidden' : 'shown'); } catch (e) {}
            }
            if (ev.key === 'Escape' && !document.querySelector('[data-dropdown][aria-expanded="true"]')) {
                location.href = '/photos';
            }
        });
    }
})();
