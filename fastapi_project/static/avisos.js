/*
 * Campana de avisos (tareas y mensajes internos).
 * Se incluye en todas las pantallas con: <script src="/static/avisos.js" defer></script>
 * No depende de Vue, Tailwind ni Font Awesome.
 */
(function () {
    'use strict';
    if (window.__avisosHD) return;
    window.__avisosHD = true;

    var INTERVALO_MS = 30000;
    var token = function () { return localStorage.getItem('token'); };
    if (!token() || /login/i.test(location.pathname)) return;

    var css = '' +
        '#hd-avisos-btn{position:fixed;right:20px;bottom:20px;z-index:9998;width:54px;height:54px;border-radius:50%;border:none;cursor:pointer;' +
        'background:#4f46e5;color:#fff;box-shadow:0 8px 20px rgba(79,70,229,.35);display:flex;align-items:center;justify-content:center;transition:transform .15s}' +
        '#hd-avisos-btn:hover{transform:scale(1.06)}' +
        // Con avisos sin leer: campana roja, con un pulso suave continuo
        '#hd-avisos-btn.hd-pendiente{background:#dc2626;box-shadow:0 8px 20px rgba(220,38,38,.45);animation:hdLatido 2s ease-in-out infinite}' +
        '#hd-avisos-btn.hd-pendiente #hd-avisos-badge{background:#fff;color:#dc2626;border-color:#dc2626}' +
        '@keyframes hdLatido{0%,100%{box-shadow:0 8px 20px rgba(220,38,38,.45)}50%{box-shadow:0 0 0 10px rgba(220,38,38,.18)}}' +
        '#hd-avisos-btn.hd-alerta{animation:hdPulso 1.2s ease-in-out 3}' +
        '@keyframes hdPulso{0%,100%{box-shadow:0 8px 20px rgba(79,70,229,.35)}50%{box-shadow:0 0 0 12px rgba(239,68,68,.25)}}' +
        '#hd-avisos-badge{position:absolute;top:-4px;right:-4px;min-width:22px;height:22px;padding:0 6px;border-radius:11px;background:#ef4444;color:#fff;' +
        'font:700 12px/22px Inter,system-ui,sans-serif;text-align:center;border:2px solid #fff;display:none}' +
        '#hd-avisos-panel{position:fixed;right:20px;bottom:86px;z-index:9999;width:360px;max-width:calc(100vw - 40px);max-height:70vh;display:none;flex-direction:column;' +
        'background:#fff;border:1px solid #e2e8f0;border-radius:16px;box-shadow:0 20px 40px rgba(15,23,42,.18);font-family:Inter,system-ui,sans-serif;color:#0f172a;overflow:hidden}' +
        '#hd-avisos-panel.hd-abierto{display:flex}' +
        '.hd-av-head{padding:12px 14px;border-bottom:1px solid #e2e8f0;display:flex;align-items:center;justify-content:space-between}' +
        '.hd-av-head b{font-size:14px}' +
        '.hd-av-link{font-size:12px;color:#4f46e5;cursor:pointer;background:none;border:none;font-weight:600;padding:0}' +
        '.hd-av-stats{display:flex;gap:8px;padding:10px 14px;background:#f8fafc;border-bottom:1px solid #e2e8f0}' +
        '.hd-av-stat{flex:1;border-radius:10px;padding:6px 8px;background:#fff;border:1px solid #e2e8f0;cursor:pointer;text-align:center}' +
        '.hd-av-stat b{display:block;font-size:17px}.hd-av-stat span{font-size:11px;color:#64748b}' +
        '.hd-av-lista{overflow-y:auto;flex:1}' +
        '.hd-av-item{padding:10px 14px;border-bottom:1px solid #f1f5f9;cursor:pointer;display:flex;gap:10px}' +
        '.hd-av-item:hover{background:#f8fafc}.hd-av-item.hd-nl{background:#eef2ff}' +
        '.hd-av-ico{flex:none;width:30px;height:30px;border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:14px}' +
        '.hd-av-tit{font-size:13px;font-weight:600;line-height:1.3}.hd-av-txt{font-size:12px;color:#475569;margin-top:2px;line-height:1.35;word-break:break-word}' +
        '.hd-av-fec{font-size:11px;color:#94a3b8;margin-top:3px}' +
        '.hd-av-vacio{padding:28px 14px;text-align:center;color:#94a3b8;font-size:13px}' +
        '.hd-av-pie{display:flex;gap:8px;padding:10px 14px;border-top:1px solid #e2e8f0}' +
        '.hd-av-bt{flex:1;padding:8px 6px;border-radius:9px;font:600 12px Inter,system-ui,sans-serif;cursor:pointer;border:1px solid #cbd5e1;background:#f1f5f9;color:#334155;text-align:center;text-decoration:none}' +
        '.hd-av-bt.hd-prim{background:#4f46e5;border-color:#4f46e5;color:#fff}' +
        '.hd-av-permiso{font-size:11.5px;padding:8px 14px;background:#fffbeb;color:#92400e;border-bottom:1px solid #fde68a;cursor:pointer}' +
        '#hd-avisos-toasts{position:fixed;right:20px;bottom:86px;z-index:10000;display:flex;flex-direction:column;gap:10px;width:340px;max-width:calc(100vw - 40px);pointer-events:none}' +
        '.hd-toast{pointer-events:auto;background:#fff;border-radius:14px;border:1px solid #e2e8f0;border-left:5px solid #4f46e5;box-shadow:0 14px 30px rgba(15,23,42,.2);' +
        'padding:12px 14px;font-family:Inter,system-ui,sans-serif;cursor:pointer;animation:hdEntra .25s ease-out;position:relative}' +
        '.hd-toast.hd-urg{border-left-color:#ef4444}.hd-toast.hd-msg{border-left-color:#0ea5e9}' +
        '.hd-toast .hd-av-tit{padding-right:18px}' +
        '.hd-toast-x{position:absolute;top:6px;right:8px;border:none;background:none;color:#94a3b8;font-size:16px;cursor:pointer}' +
        '@keyframes hdEntra{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}' +
        '@media print{#hd-avisos-btn,#hd-avisos-panel,#hd-avisos-toasts{display:none!important}}';

    var ICONOS = {
        TAREA_NUEVA: ['📋', '#eef2ff'], TAREA_COMENTARIO: ['💬', '#f0f9ff'], TAREA_ESTADO: ['🔄', '#f0fdf4'],
        TAREA_RECORDATORIO: ['⏰', '#fffbeb'], TAREA_VENCIDA: ['🔴', '#fef2f2'], MENSAJE: ['✉️', '#f0f9ff']
    };

    function el(tag, attrs, html) {
        var e = document.createElement(tag);
        for (var k in (attrs || {})) e.setAttribute(k, attrs[k]);
        if (html !== undefined) e.innerHTML = html;
        return e;
    }
    function esc(s) {
        return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
        });
    }
    function hace(iso) {
        if (!iso) return '';
        var d = new Date(iso), s = (Date.now() - d.getTime()) / 1000;
        if (s < 60) return 'hace un momento';
        if (s < 3600) return 'hace ' + Math.floor(s / 60) + ' min';
        if (s < 86400) return 'hace ' + Math.floor(s / 3600) + ' h';
        return d.toLocaleDateString('es-EC', { day: '2-digit', month: '2-digit' }) + ' ' +
            d.toLocaleTimeString('es-EC', { hour: '2-digit', minute: '2-digit' });
    }
    function destino(n) {
        if (n.tarea_id) return '/tareas?tarea=' + n.tarea_id;
        if (n.tipo === 'MENSAJE' && n.de_usuario_id) return '/tareas?chat=' + n.de_usuario_id;
        return '/tareas';
    }

    var estado = { datos: null, tituloOriginal: document.title, detenido: false };
    var btn, badge, panel, toasts;

    function montar() {
        document.head.appendChild(el('style', {}, css));
        btn = el('button', { id: 'hd-avisos-btn', title: 'Tareas y mensajes', type: 'button' },
            '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' +
            '<path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/></svg>');
        badge = el('span', { id: 'hd-avisos-badge' });
        btn.appendChild(badge);
        panel = el('div', { id: 'hd-avisos-panel' });
        toasts = el('div', { id: 'hd-avisos-toasts' });
        document.body.appendChild(toasts);
        document.body.appendChild(panel);
        document.body.appendChild(btn);

        btn.addEventListener('click', function (e) {
            e.stopPropagation();
            var abrir = !panel.classList.contains('hd-abierto');
            panel.classList.toggle('hd-abierto', abrir);
            if (abrir) { toasts.innerHTML = ''; pintarPanel(); }
        });
        document.addEventListener('click', function (e) {
            if (panel.classList.contains('hd-abierto') && !panel.contains(e.target) && e.target !== btn) {
                panel.classList.remove('hd-abierto');
            }
        });
    }

    function api(metodo, url, cuerpo) {
        return fetch(url, {
            method: metodo,
            headers: Object.assign({ 'Authorization': 'Bearer ' + token() }, cuerpo ? { 'Content-Type': 'application/json' } : {}),
            body: cuerpo ? JSON.stringify(cuerpo) : undefined,
            credentials: 'same-origin'
        }).then(function (r) {
            if (r.status === 401) { estado.detenido = true; throw new Error('401'); }
            if (!r.ok) throw new Error('HTTP ' + r.status);
            return r.json();
        });
    }

    function pintarBadge() {
        var d = estado.datos || {};
        var n = d.no_leidas || 0;
        badge.style.display = n ? 'block' : 'none';
        btn.classList.toggle('hd-pendiente', n > 0);
        btn.title = n ? 'Tienes ' + n + ' aviso(s) sin leer' : 'Tareas y mensajes';
        badge.textContent = n > 99 ? '99+' : n;
        document.title = (n ? '(' + n + ') ' : '') + estado.tituloOriginal;
    }

    function pintarPanel() {
        var d = estado.datos || { items: [] };
        var permiso = ('Notification' in window && Notification.permission === 'default')
            ? '<div class="hd-av-permiso" id="hd-av-permiso">🔔 Activar avisos de Windows (aunque la pestaña esté minimizada)</div>' : '';
        var items = (d.items || []).map(function (n) {
            var ic = ICONOS[n.tipo] || ['🔔', '#f1f5f9'];
            return '<div class="hd-av-item' + (n.leida ? '' : ' hd-nl') + '" data-id="' + n.id + '" data-url="' + esc(destino(n)) + '">' +
                '<div class="hd-av-ico" style="background:' + ic[1] + '">' + ic[0] + '</div><div style="min-width:0">' +
                '<div class="hd-av-tit">' + esc(n.titulo) + '</div>' +
                (n.texto ? '<div class="hd-av-txt">' + esc(n.texto) + '</div>' : '') +
                '<div class="hd-av-fec">' + hace(n.creado_en) + '</div></div></div>';
        }).join('');
        panel.innerHTML =
            '<div class="hd-av-head"><b>Avisos</b>' +
            ((d.no_leidas || 0) ? '<button class="hd-av-link" id="hd-av-leer">Marcar todo como leído</button>' : '') + '</div>' +
            permiso +
            '<div class="hd-av-stats">' +
            '<div class="hd-av-stat" data-url="/tareas"><b>' + (d.tareas_pendientes || 0) + '</b><span>Tareas pendientes</span></div>' +
            '<div class="hd-av-stat" data-url="/tareas?vista=mensajes"><b>' + (d.mensajes_no_leidos || 0) + '</b><span>Mensajes sin leer</span></div></div>' +
            '<div class="hd-av-lista">' + (items || '<div class="hd-av-vacio">No tienes avisos.</div>') + '</div>' +
            '<div class="hd-av-pie"><a class="hd-av-bt" href="/tareas">Mis tareas</a>' +
            '<a class="hd-av-bt" href="/tareas?vista=mensajes">Mensajes</a>' +
            '<a class="hd-av-bt hd-prim" href="/tareas?nueva=1">+ Nueva tarea</a></div>';

        panel.querySelectorAll('[data-url]').forEach(function (x) {
            x.addEventListener('click', function () {
                var id = x.getAttribute('data-id');
                var url = x.getAttribute('data-url');
                var ir = function () { location.href = url; };
                if (id) api('POST', '/api/avisos/leer', { ids: [parseInt(id, 10)] }).then(ir, ir); else ir();
            });
        });
        var leer = document.getElementById('hd-av-leer');
        if (leer) leer.addEventListener('click', function (e) {
            e.stopPropagation();
            api('POST', '/api/avisos/leer', { todas: true }).then(consultar);
        });
        var perm = document.getElementById('hd-av-permiso');
        if (perm) perm.addEventListener('click', function (e) {
            e.stopPropagation();
            Notification.requestPermission().then(pintarPanel);
        });
    }

    function sonido() {
        try {
            var C = window.AudioContext || window.webkitAudioContext;
            if (!C) return;
            var ctx = new C(), t = ctx.currentTime;
            [880, 1175].forEach(function (f, i) {
                var o = ctx.createOscillator(), g = ctx.createGain();
                o.type = 'sine'; o.frequency.value = f;
                g.gain.setValueAtTime(0.0001, t + i * 0.16);
                g.gain.exponentialRampToValueAtTime(0.18, t + i * 0.16 + 0.02);
                g.gain.exponentialRampToValueAtTime(0.0001, t + i * 0.16 + 0.15);
                o.connect(g); g.connect(ctx.destination);
                o.start(t + i * 0.16); o.stop(t + i * 0.16 + 0.16);
            });
            setTimeout(function () { ctx.close(); }, 600);
        } catch (e) { /* sin sonido */ }
    }

    function mostrarToast(n) {
        var urg = n.tipo === 'TAREA_VENCIDA' || n.tipo === 'TAREA_RECORDATORIO';
        var t = el('div', { 'class': 'hd-toast' + (urg ? ' hd-urg' : n.tipo === 'MENSAJE' ? ' hd-msg' : '') },
            '<button class="hd-toast-x" title="Cerrar">×</button>' +
            '<div class="hd-av-tit">' + (ICONOS[n.tipo] || ['🔔'])[0] + ' ' + esc(n.titulo) + '</div>' +
            (n.texto ? '<div class="hd-av-txt">' + esc(n.texto) + '</div>' : '') +
            '<div class="hd-av-fec">Clic para abrir</div>');
        t.querySelector('.hd-toast-x').addEventListener('click', function (e) { e.stopPropagation(); t.remove(); });
        t.addEventListener('click', function () {
            var ir = function () { location.href = destino(n); };
            api('POST', '/api/avisos/leer', { ids: [n.id] }).then(ir, ir);
        });
        toasts.appendChild(t);
        while (toasts.children.length > 4) toasts.removeChild(toasts.firstChild);
        if (!urg) setTimeout(function () { if (t.parentNode) t.remove(); }, 15000);

        if (document.hidden && 'Notification' in window && Notification.permission === 'granted') {
            try {
                var dn = new Notification(n.titulo, { body: n.texto || '', tag: 'hd-aviso-' + n.id, icon: '/static/favicon.png' });
                dn.onclick = function () { window.focus(); location.href = destino(n); };
            } catch (e) { /* navegador sin soporte */ }
        }
    }

    function consultar() {
        if (estado.detenido || !token()) return Promise.resolve();
        return api('GET', '/api/avisos').then(function (d) {
            estado.datos = d;
            pintarBadge();
            if (panel.classList.contains('hd-abierto')) pintarPanel();
            if (d.nuevas && d.nuevas.length) {
                if (!panel.classList.contains('hd-abierto')) d.nuevas.forEach(mostrarToast);
                sonido();
                if (!btn.classList.contains('hd-pendiente')) { btn.classList.remove('hd-alerta'); void btn.offsetWidth; btn.classList.add('hd-alerta'); }
                window.dispatchEvent(new CustomEvent('avisos:nuevas', { detail: d.nuevas }));
            }
        }).catch(function () { /* reintenta en el próximo ciclo */ });
    }

    function iniciar() {
        montar();
        consultar();
        setInterval(function () { if (!document.hidden || 'Notification' in window) consultar(); }, INTERVALO_MS);
        document.addEventListener('visibilitychange', function () { if (!document.hidden) consultar(); });
        window.avisosHD = { refrescar: consultar };
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', iniciar);
    else iniciar();
})();
