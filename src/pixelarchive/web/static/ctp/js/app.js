/*
  Small, dependency-free behaviour for the template (Chart.js is loaded only on pages with charts).

  theme + accent · sidebar · dropdowns · dialogs · toasts + flash messages · tabs
  csrfToken() for fetch · full screen · command palette (Ctrl K) · notifications · photo preview · file drop zone · sortable tables · charts
*/
(function () {
    var root = document.documentElement;
    var store = {
        get: function (k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
        set: function (k, v) { try { localStorage.setItem(k, v); } catch (e) {} },
    };
    /* CSRF token for fetch():  fetch(url, { method: 'POST', headers: { 'X-CSRF-Token': csrfToken() }, … }) */
    window.csrfToken = function () {
        var meta = document.querySelector('meta[name="csrf-token"]');
        return meta ? meta.content : '';
    };
    function on(type, selector, handler) {
        document.addEventListener(type, function (ev) {
            var el = ev.target.closest && ev.target.closest(selector);
            if (el) handler(ev, el);
        });
    }

    /* ---- Theme ---- */
    function applyTheme(choice) {
        var theme = choice === 'system'
            ? (matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark')
            : choice;
        root.dataset.theme = theme;
        document.querySelectorAll('[data-set-theme]').forEach(function (el) {
            el.setAttribute('aria-checked', String(el.dataset.setTheme === choice));
        });
    }
    function setTheme(choice) {
        store.set('theme', choice);
        applyTheme(choice);
    }
    applyTheme(store.get('theme') || 'dark');
    on('click', '[data-set-theme]', function (ev, btn) { setTheme(btn.dataset.setTheme); });
    matchMedia('(prefers-color-scheme: light)').addEventListener('change', function () {
        if (store.get('theme') === 'system') applyTheme('system');
    });

    /* ---- Accent colour (green, teal, blue…; see tokens.css) ---- */
    function applyAccent(accent) {
        if (accent) root.dataset.accent = accent;
        document.querySelectorAll('[data-set-accent]').forEach(function (el) {
            el.setAttribute('aria-checked', String(el.dataset.setAccent === root.dataset.accent));
        });
    }
    applyAccent(document.querySelector('[data-set-accent]') ? store.get('accent') : null);
    on('click', '[data-set-accent]', function (ev, btn) {
        store.set('accent', btn.dataset.setAccent);
        applyAccent(btn.dataset.setAccent);
    });

    /* ---- Sidebar: collapse to icons on desktop, drawer below 1024px ---- */
    var desktop = matchMedia('(min-width: 1024px)');
    on('click', '[data-sidebar-toggle]', function () {
        if (desktop.matches) {
            var collapsed = root.classList.toggle('sidebar-collapsed');
            store.set('sidebar', collapsed ? 'collapsed' : 'open');
        } else {
            root.classList.toggle('sidebar-open');
        }
    });
    on('click', '[data-sidebar-close]', function () { root.classList.remove('sidebar-open'); });

    /* ---- Dropdowns: <button data-dropdown> followed by <div class="menu" hidden> ---- */
    function closeMenus(except) {
        document.querySelectorAll('[data-dropdown][aria-expanded="true"]').forEach(function (btn) {
            if (btn === except) return;
            btn.setAttribute('aria-expanded', 'false');
            btn.nextElementSibling.hidden = true;
        });
    }
    document.addEventListener('click', function (ev) {
        var btn = ev.target.closest('[data-dropdown]');
        if (btn) {
            var menu = btn.nextElementSibling;
            var open = menu.hidden;
            closeMenus(btn);
            menu.hidden = !open;
            btn.setAttribute('aria-expanded', String(open));
            if (open) {
                var first = menu.querySelector('.menu-item');
                if (first) first.focus();
            }
            return;
        }
        if (!ev.target.closest('.menu') || ev.target.closest('.menu-item')) closeMenus();
    });
    document.addEventListener('keydown', function (ev) {
        if (ev.key === 'Escape') {
            var open = document.querySelector('[data-dropdown][aria-expanded="true"]');
            closeMenus();
            if (open) open.focus();
            root.classList.remove('sidebar-open');
        }
        var menu = document.activeElement && document.activeElement.closest('.menu');
        if (menu && (ev.key === 'ArrowDown' || ev.key === 'ArrowUp')) {
            ev.preventDefault();
            var items = Array.prototype.slice.call(menu.querySelectorAll('.menu-item'));
            var i = items.indexOf(document.activeElement);
            var next = ev.key === 'ArrowDown' ? (i + 1) % items.length : (i - 1 + items.length) % items.length;
            items[next].focus();
        }
    });

    /* ---- Dialogs: <button data-dialog-open="id"> + <dialog id="id"> ---- */
    on('click', '[data-dialog-open]', function (ev, opener) {
        document.getElementById(opener.dataset.dialogOpen).showModal();
    });
    on('click', '[data-dialog-close]', function (ev, closer) { closer.closest('dialog').close(); });
    document.addEventListener('click', function (ev) {
        if (ev.target.tagName === 'DIALOG') ev.target.close(); // click on the backdrop
    });

    /* ---- Toasts and flash messages ----
       JS:   toast('Saved')  ·  toast('Could not save', 'error')     types: success | error | warning | info
       HTML: <button data-toast="Saved" data-toast-type="info">
       PHP:  flash('Saved') before redirect() → shown on the next page                          */
    var toastIcons = {
        success: '<path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><path d="m9 11 3 3L22 4"/>',
        error: '<circle cx="12" cy="12" r="10"/><path d="m15 9-6 6"/><path d="m9 9 6 6"/>',
        warning: '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"/><path d="M12 9v4"/><path d="M12 17h.01"/>',
        info: '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/>',
    };
    var svg = function (paths, cls) {
        return '<svg class="' + (cls || 'icon') + '" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + paths + '</svg>';
    };
    window.toast = function (message, type) {
        type = toastIcons[type] ? type : 'success';
        var box = document.querySelector('.toasts');
        if (!box) return;
        var el = document.createElement('div');
        el.className = 'toast toast-' + type;
        el.innerHTML = svg(toastIcons[type]) + '<span class="toast-text"></span>'
            + '<button class="toast-close" type="button" aria-label="Close">' + svg('<path d="M18 6 6 18"/><path d="m6 6 12 12"/>') + '</button>';
        el.querySelector('.toast-text').textContent = message;
        var remove = function () { el.classList.add('is-leaving'); setTimeout(function () { el.remove(); }, 180); };
        var ms = type === 'error' || type === 'warning' ? 7000 : 4000;
        var timer = setTimeout(remove, ms);
        el.addEventListener('mouseenter', function () { clearTimeout(timer); });
        el.addEventListener('mouseleave', function () { timer = setTimeout(remove, 2000); });
        el.querySelector('.toast-close').addEventListener('click', remove);
        box.appendChild(el);
    };
    on('click', '[data-toast]', function (ev, btn) { window.toast(btn.dataset.toast, btn.dataset.toastType); });
    var flashBox = document.querySelector('.toasts[data-flash]');
    if (flashBox) {
        try {
            JSON.parse(flashBox.dataset.flash || '[]').forEach(function (f) { window.toast(f.message, f.type); });
        } catch (e) {}
    }

    /* ---- Tabs: .tabs > button.tab[aria-controls] (link tabs just navigate) ---- */
    on('click', 'button.tab', function (ev, tab) {
        tab.parentElement.querySelectorAll('.tab').forEach(function (t) {
            var selected = t === tab;
            t.setAttribute('aria-selected', String(selected));
            var panel = t.getAttribute('aria-controls') && document.getElementById(t.getAttribute('aria-controls'));
            if (panel) panel.hidden = !selected;
        });
    });

    /* ---- Full screen: <button data-fullscreen> (hidden where the browser can't do it) ---- */
    var fsEnabled = document.fullscreenEnabled || document.webkitFullscreenEnabled;
    var fsElement = function () { return document.fullscreenElement || document.webkitFullscreenElement; };
    function toggleFullscreen() {
        if (!fsEnabled) return;
        if (fsElement()) {
            (document.exitFullscreen || document.webkitExitFullscreen).call(document);
        } else {
            var req = root.requestFullscreen || root.webkitRequestFullscreen;
            var p = req.call(root);
            if (p && p.catch) p.catch(function () {});
        }
    }
    function syncFullscreen() {
        document.querySelectorAll('[data-fullscreen]').forEach(function (btn) {
            btn.setAttribute('aria-pressed', String(!!fsElement()));
        });
    }
    if (fsEnabled) {
        document.querySelectorAll('[data-fullscreen]').forEach(function (btn) { btn.hidden = false; });
        on('click', '[data-fullscreen]', toggleFullscreen);
        // Also fires when the user leaves with Esc or F11.
        document.addEventListener('fullscreenchange', syncFullscreen);
        document.addEventListener('webkitfullscreenchange', syncFullscreen);
    }

    /* ---- Command palette: Ctrl K / ⌘ K, items from #command-data ---- */
    var palette = document.getElementById('command');
    if (palette) {
        var input = palette.querySelector('.command-input');
        var list = palette.querySelector('.command-list');
        var empty = palette.querySelector('.command-empty');
        var commands = JSON.parse(document.getElementById('command-data').textContent)
            .filter(function (c) { return c.action !== 'fullscreen' || fsEnabled; });
        var active = 0;
        var shown = [];
        var render = function () {
            var q = input.value.trim().toLowerCase();
            shown = commands.filter(function (c) { return c.label.toLowerCase().indexOf(q) !== -1; });
            active = Math.min(active, Math.max(shown.length - 1, 0));
            list.innerHTML = '';
            var lastGroup = null;
            shown.forEach(function (c, i) {
                if (c.group !== lastGroup) {
                    var head = document.createElement('li');
                    head.className = 'command-group';
                    head.setAttribute('role', 'presentation');
                    head.textContent = c.group;
                    list.appendChild(head);
                    lastGroup = c.group;
                }
                var li = document.createElement('li');
                li.className = 'command-item';
                li.id = 'cmd-' + i;
                li.setAttribute('role', 'option');
                li.setAttribute('aria-selected', String(i === active));
                li.innerHTML = c.icon + '<span></span>';
                li.querySelector('span').textContent = c.label;
                li.addEventListener('click', function () { run(c); });
                li.addEventListener('mousemove', function () { if (active !== i) { active = i; mark(); } });
                list.appendChild(li);
            });
            empty.hidden = shown.length > 0;
            input.setAttribute('aria-activedescendant', shown.length ? 'cmd-' + active : '');
        };
        var mark = function () {
            list.querySelectorAll('.command-item').forEach(function (li, i) {
                li.setAttribute('aria-selected', String(i === active));
                if (i === active) li.scrollIntoView({ block: 'nearest' });
            });
            input.setAttribute('aria-activedescendant', 'cmd-' + active);
        };
        var run = function (c) {
            palette.close();
            if (c.href) location.href = c.href;
            else if (c.action && c.action.indexOf('theme:') === 0) setTheme(c.action.slice(6));
            else if (c.action === 'logout') document.getElementById('logout-form').requestSubmit();
            else if (c.action === 'fullscreen') toggleFullscreen();
        };
        var openPalette = function () {
            input.value = '';
            active = 0;
            render();
            palette.showModal();
            input.focus();
        };
        input.addEventListener('input', function () { active = 0; render(); });
        input.addEventListener('keydown', function (ev) {
            if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
                ev.preventDefault();
                if (!shown.length) return;
                active = (active + (ev.key === 'ArrowDown' ? 1 : shown.length - 1)) % shown.length;
                mark();
            } else if (ev.key === 'Enter' && shown[active]) {
                ev.preventDefault();
                run(shown[active]);
            }
        });
        on('click', '[data-command-open]', openPalette);
        document.addEventListener('keydown', function (ev) {
            if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'k') {
                ev.preventDefault();
                palette.open ? palette.close() : openPalette();
            }
        });
    }

    /* ---- Notifications: "Mark all as read" ---- */
    on('click', '[data-mark-read]', function (ev, btn) {
        ev.stopPropagation();
        btn.closest('.menu').querySelectorAll('.is-unread').forEach(function (el) { el.classList.remove('is-unread'); });
        var dot = document.querySelector('[data-notify-dot]');
        if (dot) dot.remove();
        var bell = btn.closest('.dropdown').querySelector('[data-dropdown]');
        bell.setAttribute('aria-label', bell.getAttribute('aria-label').replace(/\s*\(.*\)$/, ''));
    });

    /* ---- Photo preview: <input type="file" data-photo-input> + [data-photo-preview] ---- */
    on('change', '[data-photo-input]', function (ev, input) {
        var file = input.files && input.files[0];
        var preview = document.querySelector('[data-photo-preview]');
        if (!file || !preview || !/^image\//.test(file.type)) return;
        var url = URL.createObjectURL(file);
        preview.innerHTML = '';
        var img = document.createElement('img');
        img.src = url;
        img.alt = '';
        preview.appendChild(img);
    });

    /* ---- File drop zone: <label class="dropzone" data-dropzone><input type="file"> … ---- */
    document.querySelectorAll('[data-dropzone]').forEach(function (zone) {
        var input = zone.querySelector('input[type="file"]');
        var out = zone.querySelector('[data-dropzone-files]');
        var show = function () {
            out.innerHTML = '';
            Array.prototype.forEach.call(input.files, function (f) {
                var li = document.createElement('li');
                li.innerHTML = svg('<path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z"/><path d="M14 2v4a2 2 0 0 0 2 2h4"/>') + '<span></span><span class="muted"></span>';
                li.children[1].textContent = f.name;
                li.children[2].textContent = (f.size / 1024 < 1024 ? Math.round(f.size / 1024) + ' KB' : (f.size / 1048576).toFixed(1) + ' MB');
                out.appendChild(li);
            });
        };
        input.addEventListener('change', show);
        ['dragenter', 'dragover'].forEach(function (t) {
            zone.addEventListener(t, function (ev) { ev.preventDefault(); zone.classList.add('is-over'); });
        });
        ['dragleave', 'drop'].forEach(function (t) {
            zone.addEventListener(t, function () { zone.classList.remove('is-over'); });
        });
        zone.addEventListener('drop', function (ev) {
            ev.preventDefault();
            if (ev.dataTransfer && ev.dataTransfer.files.length) {
                input.files = ev.dataTransfer.files;
                show();
            }
        });
    });

    /* ---- Sortable tables: <table data-sortable>, <th aria-sort="none"><button class="sort-btn">, <td data-sort> ---- */
    on('click', '[data-sortable] .sort-btn', function (ev, btn) {
        var th = btn.closest('th');
        var table = btn.closest('table');
        var index = Array.prototype.indexOf.call(th.parentElement.children, th);
        var dir = th.getAttribute('aria-sort') === 'ascending' ? 'descending' : 'ascending';
        table.querySelectorAll('thead th').forEach(function (h) { if (h.hasAttribute('aria-sort')) h.setAttribute('aria-sort', 'none'); });
        th.setAttribute('aria-sort', dir);
        var body = table.tBodies[0];
        var value = function (row) {
            var cell = row.children[index];
            return cell.dataset.sort !== undefined ? cell.dataset.sort : cell.textContent.trim();
        };
        Array.prototype.slice.call(body.rows).sort(function (a, b) {
            var x = value(a), y = value(b);
            var nx = parseFloat(x), ny = parseFloat(y);
            var cmp = !isNaN(nx) && !isNaN(ny) && String(nx) === x && String(ny) === y
                ? nx - ny
                : x.localeCompare(y, undefined, { numeric: true, sensitivity: 'base' });
            return dir === 'ascending' ? cmp : -cmp;
        }).forEach(function (row) { body.appendChild(row); });
    });

    /* ---- Charts: <canvas data-chart='{"type":"bar","unit":"RM k","views":{"year":{"labels":[…],"series":[{"label","color","data"}]}}}'>
       Colours come from tokens (primary, chart-1…5) and update when the theme or accent changes.
       Switch views with <button data-chart-view="canvasId:viewName">.                          */
    if (window.Chart) {
        var charts = {};
        var css = function (name) { return getComputedStyle(root).getPropertyValue('--' + name).trim(); };
        var build = function (canvas) {
            var spec = JSON.parse(canvas.dataset.chart);
            var viewName = canvas.dataset.view || Object.keys(spec.views)[0];
            var view = spec.views[viewName];
            var type = spec.type || 'bar';
            var surface = css('card');
            var config = {
                type: type,
                data: {
                    labels: view.labels,
                    datasets: view.series.map(function (s) {
                        var color = css(s.color || 'primary');
                        return type === 'bar' ? {
                            label: s.label, data: s.data, backgroundColor: color, hoverBackgroundColor: css('primary-hover') || color,
                            borderRadius: { topLeft: 4, topRight: 4 }, borderSkipped: 'bottom', maxBarThickness: 32, categoryPercentage: 0.7,
                        } : {
                            label: s.label, data: s.data, borderColor: color, backgroundColor: color, borderWidth: 2, tension: 0.3,
                            pointRadius: 4, pointHoverRadius: 6, pointBorderColor: surface, pointBorderWidth: 2,
                        };
                    }),
                },
                options: {
                    responsive: true, maintainAspectRatio: false, animation: matchMedia('(prefers-reduced-motion: reduce)').matches ? false : { duration: 300 },
                    interaction: { mode: 'index', intersect: false },
                    plugins: {
                        legend: { display: view.series.length > 1, position: 'top', align: 'end', labels: { color: css('muted-foreground'), usePointStyle: true, pointStyle: 'circle', boxWidth: 8, boxHeight: 8, padding: 16, font: { family: css('font-sans'), size: 12 } } },
                        tooltip: {
                            backgroundColor: css('card'), titleColor: css('foreground'), bodyColor: css('muted-foreground'), borderColor: css('line-strong'), borderWidth: 1,
                            padding: 10, cornerRadius: 8, boxPadding: 4, usePointStyle: true, titleFont: { family: css('font-sans'), weight: 600 }, bodyFont: { family: css('font-sans') },
                            callbacks: spec.unit ? { label: function (c) { return ' ' + c.dataset.label + ': ' + c.formattedValue + ' ' + spec.unit; } } : {},
                        },
                    },
                    scales: {
                        x: { grid: { display: false }, border: { color: css('border') }, ticks: { color: css('muted-foreground'), font: { family: css('font-sans'), size: 12 } } },
                        y: { beginAtZero: true, grid: { color: css('border') }, border: { display: false }, ticks: { color: css('muted-foreground'), font: { family: css('font-sans'), size: 12 }, maxTicksLimit: 5, precision: 0 } },
                    },
                },
            };
            if (charts[canvas.id]) charts[canvas.id].destroy();
            charts[canvas.id] = new Chart(canvas, config);
            // Keep the "Show as table" view in step with the chart.
            var table = document.querySelector('[data-chart-table="' + canvas.id + '"] tbody');
            if (table) {
                table.innerHTML = '';
                view.labels.forEach(function (label, i) {
                    var tr = document.createElement('tr');
                    var th = document.createElement('th');
                    th.scope = 'row';
                    th.textContent = label;
                    tr.appendChild(th);
                    view.series.forEach(function (s) {
                        var td = document.createElement('td');
                        td.className = 'num';
                        td.textContent = s.data[i];
                        tr.appendChild(td);
                    });
                    table.appendChild(tr);
                });
            }
        };
        var all = function () { document.querySelectorAll('canvas[data-chart]').forEach(build); };
        all();
        new MutationObserver(all).observe(root, { attributes: true, attributeFilter: ['data-theme', 'data-accent'] });
        on('click', '[data-chart-view]', function (ev, btn) {
            var parts = btn.dataset.chartView.split(':');
            var canvas = document.getElementById(parts[0]);
            canvas.dataset.view = parts[1];
            build(canvas);
        });
    }
})();
