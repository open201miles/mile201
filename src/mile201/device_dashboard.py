"""Host-owned enrollment page for the shared GUI."""

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, Response

_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; connect-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
_HEADERS = {"Cache-Control": "no-store", "Content-Security-Policy": _CSP, "Referrer-Policy": "no-referrer"}

_PAGE = """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Gerätezugang · mile201</title>
<style>
:root {
    color-scheme: light dark;
    --canvas:#edf3f7; --paper:#fff; --ink:#10263b; --muted:#415a70; --line:#cbd9e4;
    --edge:#708599; --action:#125471; --on-action:#fff; --focus:#08678c; --error:#a02532;
}
@media (prefers-color-scheme:dark) {
    :root {
        --canvas:#0a1019; --paper:#102537; --ink:#eaf4fb; --muted:#b8cddd; --line:#365167;
        --edge:#789cb5; --action:#9addfc; --on-action:#0b283c; --focus:#91dbff; --error:#ffb5af;
    }
}
* { box-sizing:border-box; }
[hidden] { display:none !important; }
body {
    display:flex; min-height:100vh; min-height:100dvh; margin:0; padding:1rem;
    color:var(--ink); background:var(--canvas); font:1rem/1.5 system-ui,sans-serif;
}
main {
    width:min(100%,29rem); min-width:0; margin:auto; padding:clamp(1.2rem,4vw,2.25rem);
    background:var(--paper); border:1px solid var(--line); border-radius:1rem; overflow-wrap:anywhere;
}
.brand { display:flex; gap:.55rem; align-items:center; font-weight:700; font-size:1.125rem; }
svg { flex:none; color:var(--action); }
h1 { margin:1.5rem 0 .45rem; line-height:1.15; font-size:clamp(1.55rem,4.8vw,2rem); letter-spacing:-.025em; }
p { color:var(--muted); margin:0; }
#status { margin-bottom:1.25rem; }
#status[data-error] { color:var(--error); font-weight:600; }
label, input { display:block; width:100%; }
label, button, a { font-weight:600; }
input, button, a {
    padding:.7rem .85rem; border:1px solid var(--edge); border-radius:.5rem;
    font:inherit; background:var(--paper); color:inherit;
}
input { margin:.3rem 0 1rem; }
input::placeholder { color:var(--muted); opacity:1; }
input[aria-invalid] { border-color:var(--error); }
button, a {
    display:block; width:100%; cursor:pointer; font-weight:600; text-align:center;
    text-decoration:none; background:var(--action); color:var(--on-action); border-color:var(--action);
}
button:disabled { cursor:wait; }
button:enabled:hover, a:hover, summary:hover { text-decoration:underline; text-underline-offset:.18em; }
#logout { background:var(--paper); color:var(--ink); border-color:var(--edge); margin-top:.75rem; }
#code { margin-bottom:.45rem; }
#code-hint, details { font-size:.915rem; }
#enroll { margin-top:1.3rem; }
details { border-top:1px solid var(--line); margin-top:1.4rem; padding-top:.55rem; }
summary { color:var(--action); font-weight:600; cursor:pointer; padding:.62rem 0; }
code { color:var(--ink); user-select:all; }
:focus-visible { outline:3px solid var(--focus); outline-offset:3px; }
@media (forced-colors:active) { button, a, input { border:1px solid ButtonText; } }
</style>
<script src="/token-dashboard.js" defer></script>
</head>
<body><main>
<div class="brand">
  <svg width="30" height="30" viewBox="0 0 30 30" fill="none" stroke="currentColor"
       stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M5 18h20l-3 5H8zM9 18l3-10h6l3 10M12 13h6M15 8V5"/>
    <path d="M3 25q3-2 6 0t6 0t6 0t6 0"/>
    <circle cx="15" cy="4" r="2.7" fill="#ed7225" stroke="none"/>
  </svg>
  mile201
</div>
<h1 id="heading">Gerätezugang</h1>
<p id="status" role="status" aria-atomic="true">Gerätezugang wird geprüft …</p>
<form id="pairing" autocomplete="off" hidden>
  <label for="label">Gerätename</label>
  <input id="label" placeholder="z. B. Laptop" maxlength="80" required>
  <label for="code">Einmalcode</label>
  <input id="code" type="password" maxlength="49" required autocapitalize="off" spellcheck="false"
         aria-describedby="code-hint">
  <p id="code-hint">Der Code gilt zehn Minuten und kann nur einmal verwendet werden.</p>
  <button id="enroll" type="submit">Gerät anmelden</button>
  <details>
    <summary>Wo finde ich den Code?</summary>
    <p>Zeigt dein Startfenster einen Code an, kopiere ihn von dort. Sonst kannst du im Terminal
    mit <code>mile201 devices pair</code> einen Code für denselben Arbeitsbereich erzeugen.</p>
  </details>
</form>
<a id="home" href="/" hidden>Zur Startseite</a>
<button id="logout" type="button" hidden>Gerät abmelden</button>
<button id="retry" type="button" hidden>Erneut prüfen</button>
<noscript>Für die Geräteanmeldung muss JavaScript aktiviert sein.</noscript>
</main></body></html>"""

_SCRIPT = """'use strict';
const key = 'bach_device_token';
const element = id => document.getElementById(id);
const form = element('pairing');
const status = element('status');
const heading = element('heading');
const home = element('home');
const label = element('label');
const code = element('code');
const enroll = element('enroll');
const logout = element('logout');
const retry = element('retry');
let version = 0;
let shown = null;

function message(text, error = false) {
    status.textContent = text;
    if (error) status.setAttribute('data-error', '');
    else status.removeAttribute('data-error');
}

function unavailable(focus, text) {
    shown = null;
    form.hidden = home.hidden = logout.hidden = true;
    retry.hidden = false;
    heading.textContent = 'Gerätezugang';
    message(text || 'Prüfe die Verbindung und erlaube dem Browser, lokale Daten zu speichern.', true);
    if (focus) retry.focus();
}

// A request can finish after a second tab has replaced the displayed device.
// Check both the view and storage before acting, even before a storage event arrives.
function current(view, token) {
    if (view !== version) return false;
    if ((localStorage.getItem(key) || null) === token) return true;
    void showDevice();
    return false;
}

// Every dashboard writer holds this same origin-wide lock for the comparison
// and the edit. Do not hold it across an HTTP request.
function updateDevice(view, expected, next = null) {
    return navigator.locks.request('mile201-device-access', {mode:'exclusive'}, () => {
        if (view !== version || (localStorage.getItem(key) || null) !== expected) return false;
        if (next === null) localStorage.removeItem(key);
        else localStorage.setItem(key, next);
        return true;
    });
}

function headers(token) {
    return {Authorization: 'Bearer ' + token};
}

async function showDevice(focus = false, hint = '') {
    const view = ++version;
    shown = null;
    form.hidden = home.hidden = logout.hidden = retry.hidden = true;
    form.reset();
    enroll.disabled = logout.disabled = label.disabled = code.disabled = false;
    label.removeAttribute('aria-invalid');
    code.removeAttribute('aria-invalid');
    heading.textContent = 'Gerätezugang';
    message('Gerätezugang wird geprüft …');
    try {
        if (typeof navigator.locks?.request !== 'function') {
            unavailable(focus, 'Verwende einen aktuellen Browser und öffne die lokale Adresse über 127.0.0.1.');
            return;
        }
        const token = localStorage.getItem(key);
        if (token) {
            const response = await fetch('/api/device-auth/me', {headers: headers(token), redirect:'error'});
            const device = response.ok ? await response.json() : null;
            if (!current(view, token)) return;
            if (response.ok && typeof device?.label === 'string') {
                shown = token;
                heading.textContent = 'Gerät verbunden';
                message('Angemeldet als „' + device.label + '“.');
                home.hidden = logout.hidden = false;
                if (focus) home.focus();
                return;
            }
            if (response.status !== 401) throw new Error('device_status');
            if (!await updateDevice(view, token)) {
                if (view === version) void showDevice();
                return;
            }
            if (!current(view, null)) return;
            hint = 'Die Anmeldung ist abgelaufen. Melde das Gerät mit einem neuen Code an.';
        }
        message(hint || 'Gib diesem Browser einen Namen und füge den Code aus dem Startfenster oder Terminal ein.');
        form.hidden = false;
        if (focus) label.focus();
    } catch {
        if (view === version) unavailable(focus);
    }
}

function revoke(token) {
    return fetch('/api/device-auth/logout', {method:'POST', headers:headers(token), redirect:'error'});
}

form.addEventListener('submit', async event => {
    event.preventDefault();
    if (form.hidden || enroll.disabled) return;
    const view = version;
    const name = label.value.trim();
    label.removeAttribute('aria-invalid');
    code.removeAttribute('aria-invalid');
    if (!name || !code.value.trim()) {
        const field = name ? code : label;
        field.setAttribute('aria-invalid', 'true');
        message(name ? 'Füge den Einmalcode ein.' : 'Gib einen Gerätenamen ein.', true);
        field.focus();
        return;
    }
    try {
        if (!current(view, null)) return;
        enroll.disabled = label.disabled = code.disabled = true;
        message('Gerät wird angemeldet …');
        const body = JSON.stringify({code:code.value.trim(), label:name});
        code.value = '';
        const response = await fetch('/api/device-auth/enroll', {
            method:'POST', redirect:'error', headers:{'Content-Type':'application/json'}, body,
        });
        if (!response.ok) {
            if (!current(view, null)) return;
            label.disabled = code.disabled = false;
            if (response.status === 403) {
                code.setAttribute('aria-invalid', 'true');
                message('Der Code ist ungültig, abgelaufen oder bereits verwendet. Verwende einen neuen Code.', true);
            } else if (response.status >= 500) {
                message('Die Anmeldung ist gerade nicht verfügbar. Versuche es in Kürze erneut.', true);
            } else {
                message('Prüfe den Gerätenamen und den Einmalcode und versuche es erneut.', true);
            }
            code.focus();
            return;
        }
        const device = await response.json();
        if (!device?.token || typeof device.token !== 'string') throw new Error('device_enrollment');
        let saved = false;
        try {
            if (!current(view, null)) return;
            saved = await updateDevice(view, null, device.token);
            if (!saved) {
                if (view === version) void showDevice();
                return;
            }
        } finally {
            // Discard only the unused credential just issued to this request.
            if (!saved) void revoke(device.token).catch(() => {});
        }
        if (view === version) await showDevice(true);
    } catch {
        if (view === version) unavailable(true);
    } finally {
        if (view === version) enroll.disabled = label.disabled = code.disabled = false;
    }
});

logout.addEventListener('click', async () => {
    const view = version;
    const token = shown;
    if (!token || logout.disabled) return;
    try {
        if (!current(view, token)) return;
        logout.disabled = true;
        const response = await revoke(token);
        if (!current(view, token)) return;
        if (!response.ok && response.status !== 401) throw new Error('logout');
        const removed = await updateDevice(view, token);
        if (view === version) await showDevice(true, removed ? 'Dieses Gerät wurde abgemeldet.' : '');
    } catch {
        if (view === version) message('Die Abmeldung konnte nicht bestätigt werden. Versuche es erneut.', true);
    } finally {
        if (view === version) logout.disabled = false;
    }
});

retry.addEventListener('click', () => showDevice(true));
window.addEventListener('storage', event => {
    if (event.storageArea === localStorage && (event.key === key || event.key === null)) void showDevice();
});
window.addEventListener('pageshow', event => {
    if (event.persisted) void showDevice();
});
void showDevice();"""


def build_device_dashboard_router() -> APIRouter:
    router = APIRouter(include_in_schema=False)

    @router.get("/token-dashboard", response_class=HTMLResponse)
    def dashboard() -> HTMLResponse:
        return HTMLResponse(_PAGE, headers=_HEADERS)

    @router.get("/token-dashboard.js")
    def dashboard_script() -> Response:
        return Response(_SCRIPT, media_type="text/javascript", headers=_HEADERS)

    return router
