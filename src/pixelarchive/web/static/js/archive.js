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

/* ---- Photo filters: choosing with the mouse or a finger applies at once. With the keyboard
   an "Apply" button appears instead, as arrow keys change a closed select step by step. ---- */
document.querySelectorAll('[data-filters]').forEach(function (form) {
    var toggle = function (btn, show) {
        if (!btn) return;
        btn.addEventListener('click', function () {
            var open = btn.getAttribute('aria-expanded') !== 'true';
            btn.setAttribute('aria-expanded', String(open));
            show(open);
        });
    };
    var more = form.querySelector('#filter-more');
    toggle(form.querySelector('[data-filter-more]'), function (open) { more.hidden = !open; });
    toggle(form.querySelector('[data-filter-phone]'), function (open) {
        form.classList.toggle('is-open', open);
        more.hidden = !open;
    });

    var keyboard = false;
    form.addEventListener('keydown', function () { keyboard = true; });
    form.addEventListener('pointerdown', function () { keyboard = false; });
    form.addEventListener('change', function (ev) {
        var month = form.querySelector('[name="month"]');
        if (ev.target.name === 'year' && month) month.disabled = true; // a month of another year
        if (!ev.target.matches('[data-filter-auto]')) return;
        // On phones every filter is open at once: let people choose several, then apply.
        if (keyboard || form.classList.contains('is-open')) {
            form.querySelector('[data-filter-apply]').hidden = false;
            return;
        }
        form.requestSubmit();
    });
    // Keep unused filters out of the address.
    var unused = [];
    form.addEventListener('submit', function () {
        unused = Array.prototype.filter.call(form.elements, function (el) { return el.name && !el.value && !el.disabled; });
        unused.forEach(function (el) { el.disabled = true; });
    });
    window.addEventListener('pageshow', function () { unused.forEach(function (el) { el.disabled = false; }); });
});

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

/* ---- Grid selection: tick boxes, Space on a focused tile, Shift+click for a range.
   While anything is selected, a plain click on a tile toggles it instead of opening it. ---- */
(function () {
    var form = document.querySelector('[data-bulk]');
    if (!form) return;
    var grid = document.querySelector('[data-photo-grid]');
    var countEl = form.querySelector('[data-bulk-count]');
    var albumSel = form.querySelector('[data-bulk-album]');
    var newName = form.querySelector('[data-bulk-new]');
    var anchor = null;

    var boxes = function () {
        return Array.prototype.slice.call(document.querySelectorAll('[data-select]'));
    };
    var checked = function () { return boxes().filter(function (b) { return b.checked; }); };
    var update = function () {
        var n = checked().length;
        form.hidden = n === 0;
        grid.classList.toggle('is-selecting', n > 0);
        countEl.textContent = n === 1 ? countEl.dataset.one : countEl.dataset.many.replace('{n}', n);
        if (compareBtn) compareBtn.hidden = n < 2 || n > 4;
    };
    // Compare is a plain GET link built from the ticked photos (no form fields in the URL).
    var compareBtn = form.querySelector('[data-bulk-compare]');
    if (compareBtn) {
        compareBtn.addEventListener('click', function () {
            var qs = checked().map(function (b) { return 'ids=' + encodeURIComponent(b.value); });
            window.location.href = '/compare?' + qs.join('&');
        });
    }
    var boxOf = function (tile) {
        var cell = tile.closest('.pa-cell');
        return cell && cell.querySelector('[data-select]');
    };
    var range = function (to, value) {
        var all = boxes();
        var a = all.indexOf(anchor), b = all.indexOf(to);
        if (a < 0) { to.checked = value; return; }
        all.slice(Math.min(a, b), Math.max(a, b) + 1).forEach(function (x) { x.checked = value; });
    };

    document.addEventListener('change', function (ev) {
        if (!ev.target.matches('[data-select]')) return;
        anchor = ev.target;
        update();
    });
    document.addEventListener('click', function (ev) {
        var box = ev.target.closest('[data-select]');
        if (box && ev.shiftKey && anchor && anchor !== box) {
            range(box, box.checked);  // the click already flipped this box
            update();
            return;
        }
        var tile = ev.target.closest('[data-tile]');
        if (!tile || ev.ctrlKey || ev.metaKey || ev.altKey) return;
        var tbox = boxOf(tile);
        if (!tbox || (!ev.shiftKey && checked().length === 0)) return;
        ev.preventDefault();
        if (ev.shiftKey && anchor) { range(tbox, true); } else { tbox.checked = !tbox.checked; }
        anchor = tbox;
        update();
    });
    document.addEventListener('keydown', function (ev) {
        if (ev.key !== ' ' || ev.ctrlKey || ev.metaKey || ev.altKey) return;
        var tile = document.activeElement && document.activeElement.closest('[data-tile]');
        var tbox = tile && boxOf(tile);
        if (!tbox) return;
        ev.preventDefault();
        if (ev.shiftKey && anchor) { range(tbox, true); } else { tbox.checked = !tbox.checked; }
        anchor = tbox;
        update();
    });
    form.querySelector('[data-bulk-clear]').addEventListener('click', function () {
        boxes().forEach(function (b) { b.checked = false; });
        anchor = null;
        update();
    });
    albumSel.addEventListener('change', function () {
        var isNew = albumSel.value === 'new';
        newName.hidden = !isNew;
        newName.required = isNew;
        if (isNew) newName.focus(); else newName.value = '';
    });
    form.addEventListener('submit', function (ev) {
        // "Add to album" needs a target; the other buttons (remove, trash) do not.
        var adding = !ev.submitter || !ev.submitter.hasAttribute('formaction');
        if (adding && !albumSel.value) { ev.preventDefault(); albumSel.focus(); }
        if (albumSel.value === 'new') albumSel.value = '';
        if (!adding) newName.required = false;
    });
    document.addEventListener('keydown', function (ev) {
        if (ev.key === 'Escape' && checked().length && !document.querySelector('dialog[open]')) {
            form.querySelector('[data-bulk-clear]').click();
        }
    });
    update();  // the browser may restore ticked boxes on back navigation
})();

/* ---- Viewer zoom: wheel (at the cursor), pinch, drag to pan, double-click, +/−/0 keys;
   F or the button for full screen. Zoom is a CSS transform on the viewing copy. ---- */
(function () {
    var img = document.querySelector('[data-zoom-img]');
    if (!img) return;
    var stage = img.closest('.pa-stage');
    var bar = stage.querySelector('[data-zoom]');
    var levelEl = bar.querySelector('[data-zoom-level]');
    var fsBtn = bar.querySelector('[data-fullscreen]');
    var MIN = 1, MAX = 8;
    var z = 1, x = 0, y = 0;
    var pointers = new Map();
    var pinch = null, drag = null;

    var clamp = function () {
        z = Math.min(MAX, Math.max(MIN, z));
        // Keep the photo covering the stage: no panning past its edges.
        var maxX = (img.offsetWidth * (z - 1)) / 2;
        var maxY = (img.offsetHeight * (z - 1)) / 2;
        x = Math.min(maxX, Math.max(-maxX, x));
        y = Math.min(maxY, Math.max(-maxY, y));
    };
    var apply = function () {
        clamp();
        img.style.transform = z === 1 ? '' : 'translate(' + x + 'px,' + y + 'px) scale(' + z + ')';
        stage.classList.toggle('is-zoomed', z > 1);
        levelEl.textContent = Math.round(z * 100) + '%';
    };
    // Zoom by `factor` keeping the point (cx, cy), relative to the image centre, still.
    var zoomAt = function (factor, cx, cy) {
        var nz = Math.min(MAX, Math.max(MIN, z * factor));
        var k = nz / z;
        x = cx - (cx - x) * k;
        y = cy - (cy - y) * k;
        z = nz;
        apply();
    };
    var centreOffset = function (clientX, clientY) {
        var r = stage.getBoundingClientRect();
        return [clientX - (r.left + r.width / 2), clientY - (r.top + r.height / 2)];
    };
    var reset = function () { z = 1; x = 0; y = 0; apply(); };

    stage.addEventListener('wheel', function (ev) {
        ev.preventDefault();
        var c = centreOffset(ev.clientX, ev.clientY);
        zoomAt(Math.exp(-ev.deltaY * 0.002), c[0], c[1]);
    }, { passive: false });
    img.addEventListener('dblclick', function (ev) {
        if (z > 1) { reset(); return; }
        var c = centreOffset(ev.clientX, ev.clientY);
        zoomAt(2.5, c[0], c[1]);
    });
    img.addEventListener('pointerdown', function (ev) {
        pointers.set(ev.pointerId, [ev.clientX, ev.clientY]);
        img.setPointerCapture(ev.pointerId);
        if (pointers.size === 2) {
            var p = Array.from(pointers.values());
            pinch = { d: Math.hypot(p[0][0] - p[1][0], p[0][1] - p[1][1]), z: z };
            drag = null;
        } else if (z > 1) {
            drag = { sx: ev.clientX, sy: ev.clientY, x: x, y: y };
        }
    });
    img.addEventListener('pointermove', function (ev) {
        if (!pointers.has(ev.pointerId)) return;
        pointers.set(ev.pointerId, [ev.clientX, ev.clientY]);
        if (pinch && pointers.size === 2) {
            var p = Array.from(pointers.values());
            var d = Math.hypot(p[0][0] - p[1][0], p[0][1] - p[1][1]);
            var c = centreOffset((p[0][0] + p[1][0]) / 2, (p[0][1] + p[1][1]) / 2);
            zoomAt((pinch.z * d) / pinch.d / z, c[0], c[1]);
        } else if (drag) {
            x = drag.x + ev.clientX - drag.sx;
            y = drag.y + ev.clientY - drag.sy;
            apply();
        }
    });
    var up = function (ev) {
        pointers.delete(ev.pointerId);
        if (pointers.size < 2) pinch = null;
        if (pointers.size === 0) drag = null;
    };
    img.addEventListener('pointerup', up);
    img.addEventListener('pointercancel', up);

    bar.querySelector('[data-zoom-in]').addEventListener('click', function () { zoomAt(1.5, 0, 0); });
    bar.querySelector('[data-zoom-out]').addEventListener('click', function () { zoomAt(1 / 1.5, 0, 0); });
    bar.querySelector('[data-zoom-reset]').addEventListener('click', reset);

    var toggleFullscreen = function () {
        if (document.fullscreenElement) { document.exitFullscreen(); return; }
        if (stage.requestFullscreen) stage.requestFullscreen();
    };
    if (!stage.requestFullscreen) fsBtn.hidden = true;
    fsBtn.addEventListener('click', toggleFullscreen);
    document.addEventListener('fullscreenchange', function () {
        fsBtn.setAttribute('aria-pressed', String(document.fullscreenElement === stage));
        reset();
    });

    document.addEventListener('keydown', function (ev) {
        if (ev.altKey || ev.ctrlKey || ev.metaKey || document.querySelector('dialog[open]')) return;
        if (ev.target.closest('input, textarea, select, [contenteditable]')) return;
        if (ev.key === '+' || ev.key === '=') { ev.preventDefault(); zoomAt(1.5, 0, 0); }
        else if (ev.key === '-' || ev.key === '_') { ev.preventDefault(); zoomAt(1 / 1.5, 0, 0); }
        else if (ev.key === '0') { ev.preventDefault(); reset(); }
        else if (ev.key === 'f' || ev.key === 'F') { ev.preventDefault(); toggleFullscreen(); }
    });
    // Esc leaves full screen (browser) or resets zoom before it goes back to the grid.
    document.addEventListener('keydown', function (ev) {
        if (ev.key === 'Escape' && z > 1 && !document.fullscreenElement) {
            ev.stopImmediatePropagation();
            reset();
        }
    }, true);
    window.addEventListener('resize', apply);
})();

/* ---- Viewer objects: boxes over the photo, placed in fractions of the image so they fit
   whatever size it is shown at. Hidden while zoomed (CSS); O or the button toggles them. ---- */
(function () {
    // Each layer has a toggle with the same name: data-boxes="objects" and
    // data-boxes-toggle="objects" (key O), data-boxes="text" (key T).
    var img = document.querySelector('[data-zoom-img]');
    if (!img) return;
    var keys = { objects: 'o', text: 't', faces: 'p' };
    var layers = {};
    document.querySelectorAll('[data-boxes]').forEach(function (layer) {
        var name = layer.dataset.boxes || 'objects';
        var btns = document.querySelectorAll('[data-boxes-toggle="' + name + '"]');
        if (btns.length) layers[name] = { layer: layer, btns: btns };
    });
    var place = function (layer) {
        // offset* ignore the zoom transform, so this is the photo at fit size.
        layer.style.left = img.offsetLeft + 'px';
        layer.style.top = img.offsetTop + 'px';
        layer.style.width = img.offsetWidth + 'px';
        layer.style.height = img.offsetHeight + 'px';
    };
    var toggle = function (name) {
        var it = layers[name];
        if (!it) return;
        var show = it.layer.hidden;
        if (show) {
            var reset = document.querySelector('[data-zoom-reset]');
            if (reset) reset.click();
            place(it.layer);
        }
        it.layer.hidden = !show;
        it.btns.forEach(function (b) { b.setAttribute('aria-pressed', String(show)); });
    };
    Object.keys(layers).forEach(function (name) {
        layers[name].btns.forEach(function (b) {
            b.addEventListener('click', function () { toggle(name); });
        });
    });
    var refresh = function () {
        Object.keys(layers).forEach(function (n) { if (!layers[n].layer.hidden) place(layers[n].layer); });
    };
    img.addEventListener('load', refresh);
    window.addEventListener('resize', refresh);
    document.addEventListener('keydown', function (ev) {
        if (ev.altKey || ev.ctrlKey || ev.metaKey || document.querySelector('dialog[open]')) return;
        if (ev.target.closest('input, textarea, select, [contenteditable]')) return;
        Object.keys(keys).forEach(function (name) {
            if (ev.key.toLowerCase() === keys[name] && layers[name]) { ev.preventDefault(); toggle(name); }
        });
    });
})();

/* ---- Ask the archive: the model can take a few seconds; say so and block double sends ---- */
(function () {
    var form = document.querySelector('[data-chat-form]');
    if (!form) return;
    var btn = form.querySelector('[data-chat-send]');
    form.addEventListener('submit', function (ev) {
        if (ev.submitter && ev.submitter !== btn) return;
        btn.disabled = true;
        btn.setAttribute('aria-busy', 'true');
        btn.lastChild.textContent = ' ' + btn.dataset.busyText;
    });
})();

/* ---- Upload from a phone: the camera button fills a second file input ---- */
(function () {
    var form = document.querySelector('[data-upload-form]');
    if (!form) return;
    var cam = form.querySelector('[data-camera-input]');
    var text = form.querySelector('[data-camera-text]');
    var empty = form.querySelector('[data-upload-empty]');
    var original = text ? text.textContent : '';
    // Say what the chosen collection does to the photos (mode, size limit, originals).
    var col = form.querySelector('select[name="collection"]');
    var policy = form.querySelector('[data-upload-policy]');
    var showPolicy = function () {
        if (!col || !policy) return;
        var opt = col.options[col.selectedIndex];
        var text = opt && opt.dataset.policy;
        policy.hidden = !text;
        policy.querySelector('[data-upload-policy-text]').textContent = text || '';
    };
    if (col) col.addEventListener('change', showPolicy);
    form.addEventListener('reset', function () { setTimeout(showPolicy, 0); });
    showPolicy();
    if (cam) cam.addEventListener('change', function () {
        text.textContent = cam.files.length
            ? text.dataset.taken.replace('{name}', cam.files[0].name) : original;
        empty.hidden = true;
    });
    var hasFiles = function () {
        return Array.prototype.some.call(form.querySelectorAll('input[type=file]'), function (i) {
            return i.files && i.files.length > 0;
        });
    };
    // Album: "New album…" shows a name field. The picker is swapped in again after each upload
    // (with the album chosen), so look it up each time instead of keeping a reference.
    var albumParts = function () {
        return {
            sel: form.querySelector('[data-upload-album]'),
            name: form.querySelector('[data-upload-new]'),
            error: form.querySelector('[data-upload-album-empty]')
        };
    };
    var syncAlbum = function () {
        var p = albumParts();
        if (!p.sel) return;
        var isNew = p.sel.value === 'new';
        p.name.hidden = !isNew;
        p.name.required = isNew;
        if (!isNew) { p.name.value = ''; p.error.hidden = true; }
        return isNew;
    };
    form.addEventListener('change', function (ev) {
        if (ev.target.matches('[data-upload-album]') && syncAlbum()) albumParts().name.focus();
    });
    form.addEventListener('input', function (ev) {
        if (ev.target.matches('[data-upload-new]')) albumParts().error.hidden = true;
    });
    // htmx:confirm runs before htmx sends the form; stop it when nothing was chosen.
    form.addEventListener('htmx:confirm', function (ev) {
        var p = albumParts();
        if (p.sel && p.sel.value === 'new' && !p.name.value.trim()) {
            ev.preventDefault();
            p.error.hidden = false;
            p.name.focus();
            return;
        }
        if (hasFiles()) { empty.hidden = true; return; }
        ev.preventDefault();
        empty.hidden = false;
    });
    form.addEventListener('reset', function () { setTimeout(syncAlbum, 0); });
    form.addEventListener('htmx:afterRequest', function () { if (text) text.textContent = original; });
})();

/* ---- Fields that hold a one-time secret: select it all on focus so it is easy to copy ---- */
(function () {
    'use strict';
    document.addEventListener('focusin', function (ev) {
        if (ev.target.matches && ev.target.matches('[data-select-all]')) ev.target.select();
    });
})();

/* ---- Range inputs with a live value: <input type="range" data-threshold-out="output-id"> ---- */
(function () {
    'use strict';
    document.addEventListener('input', function (ev) {
        var el = ev.target;
        if (!el.dataset || !el.dataset.thresholdOut) return;
        var out = document.getElementById(el.dataset.thresholdOut);
        if (out) out.textContent = Math.round(parseFloat(el.value) * 100) + '%';
    });
})();

/* ---- Compare (ADR 0017): a before/after slider over two photos, or side by side. Zoom and
   pan are one shared state applied to every photo, so the same detail stays in view. Keys:
   + − 0 zoom, 1 and 2 show only the left or right photo, X flickers between them. ---- */
(function () {
    var root = document.querySelector('[data-compare]');
    if (!root) return;
    var photos = JSON.parse(root.querySelector('[data-cmp-photos]').textContent);
    var slider = root.querySelector('[data-cmp-view="slider"]');
    var side = root.querySelector('[data-cmp-view="side"]');
    var layerB = slider.querySelector('[data-cmp-layer="b"]');
    var divider = slider.querySelector('[data-cmp-divider]');
    var handle = slider.querySelector('[data-cmp-handle]');
    var levelEl = root.querySelector('[data-zoom-level]');
    var flickerBtn = root.querySelector('[data-cmp-flicker]');
    var fullBtn = root.querySelector('[data-cmp-full]');
    var MIN = 1, MAX = 8;
    var z = 1, x = 0, y = 0, pos = 50, full = false, flicker = null;
    var pointers = new Map();
    var pinch = null, drag = null, sweeping = false;

    var view = function () { return root.dataset.mode === 'slider' ? slider : side; };
    var images = function () { return view().querySelectorAll('[data-cmp-img]'); };

    /* Zoom and pan */
    var apply = function () {
        var first = images()[0];
        z = Math.min(MAX, Math.max(MIN, z));
        var maxX = first ? (first.offsetWidth * (z - 1)) / 2 : 0;
        var maxY = first ? (first.offsetHeight * (z - 1)) / 2 : 0;
        x = Math.min(maxX, Math.max(-maxX, x));
        y = Math.min(maxY, Math.max(-maxY, y));
        var t = z === 1 ? '' : 'translate(' + x + 'px,' + y + 'px) scale(' + z + ')';
        images().forEach(function (img) { img.style.transform = t; });
        root.classList.toggle('is-zoomed', z > 1);
        levelEl.textContent = Math.round(z * 100) + '%';
    };
    var zoomAt = function (factor, cx, cy) {
        var nz = Math.min(MAX, Math.max(MIN, z * factor));
        var k = nz / z;
        x = cx - (cx - x) * k;
        y = cy - (cy - y) * k;
        z = nz;
        apply();
    };
    var reset = function () { z = 1; x = 0; y = 0; apply(); };
    var centreOffset = function (box, clientX, clientY) {
        var r = box.getBoundingClientRect();
        return [clientX - (r.left + r.width / 2), clientY - (r.top + r.height / 2)];
    };

    /* Divider */
    var setPos = function (p) {
        pos = Math.min(100, Math.max(0, p));
        layerB.style.clipPath = 'inset(0 0 0 ' + pos + '%)';
        divider.style.left = pos + '%';
        handle.setAttribute('aria-valuenow', String(Math.round(pos)));
        handle.setAttribute('aria-valuetext', handle.dataset.valuetext.replace('{n}', String(Math.round(pos))));
    };
    var posFrom = function (clientX) {
        var r = slider.getBoundingClientRect();
        setPos(((clientX - r.left) / r.width) * 100);
    };
    var stopFlicker = function () {
        if (!flicker) return;
        clearInterval(flicker.timer);
        setPos(flicker.pos);
        flicker = null;
        if (flickerBtn) flickerBtn.setAttribute('aria-pressed', 'false');
    };
    var toggleFlicker = function () {
        if (flicker) { stopFlicker(); return; }
        flicker = { pos: pos, on: false, timer: 0 };
        flicker.timer = setInterval(function () { flicker.on = !flicker.on; setPos(flicker.on ? 0 : 100); }, 700);
        setPos(100);
        if (flickerBtn) flickerBtn.setAttribute('aria-pressed', 'true');
    };

    /* Pointer: on the slider at fit size, dragging sweeps the divider; zoomed, it pans. */
    var bind = function (box) {
        box.addEventListener('wheel', function (ev) {
            ev.preventDefault();
            var c = centreOffset(box, ev.clientX, ev.clientY);
            zoomAt(Math.exp(-ev.deltaY * 0.002), c[0], c[1]);
        }, { passive: false });
        box.addEventListener('dblclick', function (ev) {
            if (z > 1) { reset(); return; }
            var c = centreOffset(box, ev.clientX, ev.clientY);
            zoomAt(2.5, c[0], c[1]);
        });
        box.addEventListener('pointerdown', function (ev) {
            stopFlicker();
            pointers.set(ev.pointerId, [ev.clientX, ev.clientY]);
            box.setPointerCapture(ev.pointerId);
            if (pointers.size === 2) {
                var p = Array.from(pointers.values());
                pinch = { d: Math.hypot(p[0][0] - p[1][0], p[0][1] - p[1][1]), z: z };
                drag = null;
                sweeping = false;
            } else if (box === slider && (z === 1 || ev.target.closest('[data-cmp-handle]'))) {
                sweeping = true;
                posFrom(ev.clientX);
            } else if (z > 1) {
                drag = { sx: ev.clientX, sy: ev.clientY, x: x, y: y };
            }
        });
        box.addEventListener('pointermove', function (ev) {
            if (!pointers.has(ev.pointerId)) return;
            pointers.set(ev.pointerId, [ev.clientX, ev.clientY]);
            if (pinch && pointers.size === 2) {
                var p = Array.from(pointers.values());
                var d = Math.hypot(p[0][0] - p[1][0], p[0][1] - p[1][1]);
                var c = centreOffset(box, (p[0][0] + p[1][0]) / 2, (p[0][1] + p[1][1]) / 2);
                zoomAt((pinch.z * d) / pinch.d / z, c[0], c[1]);
            } else if (sweeping) {
                posFrom(ev.clientX);
            } else if (drag) {
                x = drag.x + ev.clientX - drag.sx;
                y = drag.y + ev.clientY - drag.sy;
                apply();
            }
        });
        var up = function (ev) {
            pointers.delete(ev.pointerId);
            if (pointers.size < 2) pinch = null;
            if (pointers.size === 0) { drag = null; sweeping = false; }
        };
        box.addEventListener('pointerup', up);
        box.addEventListener('pointercancel', up);
    };
    bind(slider);
    side.querySelectorAll('.pa-cmp-pane-stage').forEach(bind);

    handle.addEventListener('keydown', function (ev) {
        var step = ev.shiftKey ? 10 : 2;
        var keys = { ArrowLeft: pos - step, ArrowRight: pos + step, Home: 0, End: 100, PageDown: pos - 10, PageUp: pos + 10 };
        if (!(ev.key in keys)) return;
        ev.preventDefault();
        stopFlicker();
        setPos(keys[ev.key]);
    });

    /* Mode, picks, full size */
    root.querySelectorAll('[data-cmp-mode]').forEach(function (btn) {
        btn.addEventListener('click', function () {
            stopFlicker();
            root.dataset.mode = btn.dataset.cmpMode;
            root.querySelectorAll('[data-cmp-mode]').forEach(function (b) { b.setAttribute('aria-pressed', String(b === btn)); });
            slider.hidden = root.dataset.mode !== 'slider';
            side.hidden = root.dataset.mode !== 'side';
            reset();
        });
    });
    var srcOf = function (i) { return (full && photos[i].full) || photos[i].access; };
    root.querySelectorAll('[data-cmp-pick]').forEach(function (sel) {
        sel.addEventListener('change', function () {
            var which = sel.dataset.cmpPick;
            var img = slider.querySelector('[data-cmp-layer="' + which + '"] img');
            var i = Number(sel.value);
            var label = sel.options[sel.selectedIndex].textContent;
            img.dataset.index = String(i);
            img.src = srcOf(i);
            img.alt = label;
            slider.querySelector('[data-cmp-tag="' + which + '"]').textContent = 'ABCD'.charAt(i);
        });
    });
    if (fullBtn) {
        fullBtn.addEventListener('click', function () {
            full = !full;
            fullBtn.setAttribute('aria-pressed', String(full));
            root.querySelectorAll('[data-cmp-img]').forEach(function (img) { img.src = srcOf(Number(img.dataset.index)); });
        });
    }
    if (flickerBtn) flickerBtn.addEventListener('click', toggleFlicker);
    root.querySelector('[data-zoom-in]').addEventListener('click', function () { zoomAt(1.5, 0, 0); });
    root.querySelector('[data-zoom-out]').addEventListener('click', function () { zoomAt(1 / 1.5, 0, 0); });
    root.querySelector('[data-zoom-reset]').addEventListener('click', reset);

    document.addEventListener('keydown', function (ev) {
        if (ev.altKey || ev.ctrlKey || ev.metaKey || document.querySelector('dialog[open]')) return;
        if (ev.target.closest('input, textarea, select, [contenteditable]')) return;
        var onSlider = root.dataset.mode === 'slider';
        if (ev.key === '+' || ev.key === '=') { ev.preventDefault(); zoomAt(1.5, 0, 0); }
        else if (ev.key === '-' || ev.key === '_') { ev.preventDefault(); zoomAt(1 / 1.5, 0, 0); }
        else if (ev.key === '0') { ev.preventDefault(); reset(); }
        else if (onSlider && ev.key === '1') { ev.preventDefault(); stopFlicker(); setPos(100); }
        else if (onSlider && ev.key === '2') { ev.preventDefault(); stopFlicker(); setPos(0); }
        else if (onSlider && (ev.key === 'x' || ev.key === 'X')) { ev.preventDefault(); toggleFlicker(); }
    });
    window.addEventListener('resize', apply);
    setPos(50);
})();

/* ---- Collection policy (policy page and New collection form): the size limit only applies
   to lossy modes, so it is off in archival with a line saying why; "Preview on sample
   photos" opens the compare view with the values in the form, saved or not (ADR 0018). ---- */
document.querySelectorAll('[data-policy-form]').forEach(function (form) {
    var edge = form.querySelector('[name="max_edge"]');
    var off = form.querySelector('[data-size-off]');
    var preview = form.querySelector('[data-policy-preview]');
    var mode = function () {
        var field = form.querySelector('[name="mode"]:checked') || form.querySelector('select[name="mode"]');
        return field ? field.value : 'archival';
    };
    var sync = function () {
        var archival = mode() === 'archival';
        if (edge) edge.disabled = archival;
        if (off) off.hidden = !archival;
    };
    form.addEventListener('change', function (ev) { if (ev.target.name === 'mode') sync(); });
    sync();
    if (!preview) return;
    preview.hidden = false;
    preview.addEventListener('click', function () {
        var q = form.querySelector('[name="quality_threshold"]');
        var params = new URLSearchParams({
            mode: mode(),
            max_edge: edge && !edge.disabled ? edge.value : '',
            quality_threshold: q ? q.value : ''
        });
        window.open(preview.dataset.url + '?' + params.toString(), '_blank', 'noopener');
    });
});

/* ---- Copy buttons: <button data-copy="text" data-copied="Copied">. Falls back to selecting
   the nearby read-only field when the clipboard is not available (plain http). ---- */
document.addEventListener('click', function (ev) {
    var btn = ev.target.closest && ev.target.closest('[data-copy]');
    if (!btn) return;
    var text = btn.dataset.copy;
    var done = function () { if (window.toast) window.toast(btn.dataset.copied || 'Copied'); };
    if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text).then(done, function () {});
        return;
    }
    var field = document.createElement('textarea');
    field.value = text;
    field.setAttribute('readonly', '');
    field.style.position = 'fixed';
    field.style.opacity = '0';
    document.body.appendChild(field);
    field.select();
    try { if (document.execCommand('copy')) done(); } catch (e) { /* nothing more to try */ }
    field.remove();
});

/* ---- Share link gallery (public page, ADR 0019): a simple viewer in a <dialog>, arrow keys
   to move, Escape to close. Without JS each tile opens the photo itself. ---- */
document.querySelectorAll('[data-share-gallery]').forEach(function (grid) {
    var dialog = document.querySelector('[data-share-viewer]');
    if (!dialog || typeof dialog.showModal !== 'function') return;
    var tiles = Array.prototype.slice.call(grid.querySelectorAll('[data-share-photo]'));
    var img = dialog.querySelector('[data-share-image]');
    var caption = dialog.querySelector('[data-share-caption]');
    var download = dialog.querySelector('[data-share-download]');
    var current = 0;
    var show = function (i) {
        current = (i + tiles.length) % tiles.length;
        var tile = tiles[current];
        img.src = tile.getAttribute('href');
        img.alt = tile.dataset.caption;
        caption.textContent = tile.dataset.caption;
        if (tile.dataset.download) {
            download.href = tile.dataset.download;
            download.hidden = false;
        } else {
            download.hidden = true;
        }
    };
    tiles.forEach(function (tile, i) {
        tile.addEventListener('click', function (ev) {
            if (ev.metaKey || ev.ctrlKey || ev.shiftKey) return;
            ev.preventDefault();
            show(i);
            dialog.showModal();
        });
    });
    dialog.querySelector('[data-share-prev]').addEventListener('click', function () { show(current - 1); });
    dialog.querySelector('[data-share-next]').addEventListener('click', function () { show(current + 1); });
    dialog.querySelector('[data-share-close]').addEventListener('click', function () { dialog.close(); });
    dialog.addEventListener('keydown', function (ev) {
        if (ev.key === 'ArrowLeft') { ev.preventDefault(); show(current - 1); }
        if (ev.key === 'ArrowRight') { ev.preventDefault(); show(current + 1); }
    });
    dialog.addEventListener('close', function () { tiles[current].focus(); });
});
