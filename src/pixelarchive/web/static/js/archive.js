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
                location.href = viewer.dataset.viewerBack || '/photos';
            }
        });
    }
})();

/* ---- Confirm dialog: <button data-confirm="Question" data-confirm-ok="Delete"> inside a form ----
   Uses the CTP dialog markup; the form submits with the same button only after "OK". */
(function () {
    var confirmed = null;
    document.addEventListener('click', function (ev) {
        var btn = ev.target.closest('[data-confirm]');
        if (!btn || btn === confirmed) return;
        ev.preventDefault();
        var dlg = document.createElement('dialog');
        dlg.className = 'dialog';
        dlg.setAttribute('aria-labelledby', 'confirm-text');
        dlg.innerHTML = '<div class="dialog-body"><p class="dialog-text" id="confirm-text"></p>'
            + '<div class="dialog-actions"><button class="btn btn-outline" type="button" data-cancel></button>'
            + '<button class="btn btn-primary" type="button" data-ok></button></div></div>';
        dlg.querySelector('#confirm-text').textContent = btn.dataset.confirm;
        dlg.querySelector('[data-cancel]').textContent = btn.dataset.confirmCancel || 'Cancel';
        dlg.querySelector('[data-ok]').textContent = btn.dataset.confirmOk || 'OK';
        dlg.querySelector('[data-cancel]').addEventListener('click', function () { dlg.close(); });
        dlg.querySelector('[data-ok]').addEventListener('click', function () {
            dlg.close();
            confirmed = btn;
            btn.click();
            confirmed = null;
        });
        dlg.addEventListener('close', function () { dlg.remove(); btn.focus(); });
        document.body.appendChild(dlg);
        dlg.showModal();
        dlg.querySelector('[data-cancel]').focus();
    }, true);
})();

/* ---- Filter panel: the toolbar button shows or hides it; remembered per browser ---- */
(function () {
    var btn = document.querySelector('[data-filter-toggle]');
    var panel = document.getElementById('filters');
    if (!btn || !panel) return;
    var set = function (open) {
        panel.hidden = !open;
        btn.setAttribute('aria-expanded', String(open));
    };
    var saved = null;
    try { saved = localStorage.getItem('filters'); } catch (e) {}
    // Open when filters are active (no data-filter-panel), otherwise as last left.
    set(!panel.hasAttribute('data-filter-panel') || saved === 'open');
    btn.addEventListener('click', function () {
        var open = panel.hidden;
        set(open);
        try { localStorage.setItem('filters', open ? 'open' : 'closed'); } catch (e) {}
    });
})();

/* ---- Map: Leaflet + clustered circle markers, colours from tokens ---- */
(function () {
    var el = document.querySelector('[data-map]');
    if (!el) return;
    var start = function () {
        if (!window.L || !L.markerClusterGroup) return setTimeout(start, 50);
        var css = getComputedStyle(document.documentElement);
        var primary = css.getPropertyValue('--primary').trim();
        var map = L.map(el, { worldCopyJump: true, maxZoom: Number(el.dataset.maxZoom) || 19 });
        if (el.dataset.tiles) {
            L.tileLayer(el.dataset.tiles, {
                maxZoom: Number(el.dataset.maxZoom) || 19,
                attribution: el.dataset.attribution,
                className: 'pa-map-tiles',
                // The page sends no Referer (Referrer-Policy: same-origin), but tile servers such
                // as OpenStreetMap require one. Send only the origin, never the page path.
                referrerPolicy: 'strict-origin',
            }).addTo(map);
        }
        var cluster = L.markerClusterGroup({
            showCoverageOnHover: false,
            iconCreateFunction: function (c) {
                var n = c.getChildCount();
                return L.divIcon({
                    html: '<span>' + n + '</span>',
                    className: 'pa-cluster',
                    iconSize: L.point(36, 36),
                });
            },
        });
        fetch(el.dataset.points, { credentials: 'same-origin' })
            .then(function (r) { return r.json(); })
            .then(function (data) {
                var bounds = [];
                data.points.forEach(function (p) {
                    var id = p[0];
                    var m = L.circleMarker([p[1], p[2]], {
                        radius: 7, color: '#000', weight: 1, fillColor: primary, fillOpacity: 0.9,
                    });
                    var link = document.createElement('a');
                    link.href = '/photos/' + id + el.dataset.filters;
                    link.className = 'pa-map-popup';
                    link.innerHTML = '<img alt="" width="160" loading="lazy"><span></span>';
                    link.querySelector('img').src = '/media/' + id + '/thumb_s';
                    link.querySelector('span').textContent = el.dataset.openLabel;
                    m.bindPopup(link);
                    cluster.addLayer(m);
                    bounds.push([p[1], p[2]]);
                });
                map.addLayer(cluster);
                if (bounds.length) map.fitBounds(bounds, { padding: [40, 40], maxZoom: 14 });
                else map.setView([0, 0], 2);
                var area = document.querySelector('[data-map-area]');
                if (area) area.disabled = false;
            })
            .catch(function () { window.toast('Could not load map points', 'error'); });
        var area = document.querySelector('[data-map-area]');
        if (area) {
            area.addEventListener('click', function () {
                var b = map.getBounds();
                var clamp = function (v, lo, hi) { return Math.max(lo, Math.min(hi, v)); };
                var bbox = [clamp(b.getSouth(), -90, 90), clamp(b.getWest(), -180, 180),
                            clamp(b.getNorth(), -90, 90), clamp(b.getEast(), -180, 180)]
                    .map(function (v) { return v.toFixed(5); }).join(',');
                var qs = el.dataset.filters ? el.dataset.filters + '&' : '?';
                location.href = '/photos' + qs + 'bbox=' + encodeURIComponent(bbox);
            });
        }
    };
    start();
})();
