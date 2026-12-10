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
body { background:#f6f7fa; color:#15253d; font:1rem/1.5 system-ui,sans-serif; margin:0; }
main { max-width:32rem; margin:4rem auto; padding:2rem; background:#fff; border:1px solid #d5dce7; border-radius:1rem; }
h1 { line-height:1.15; } label,input { display:block; } input { box-sizing:border-box; width:100%; margin:.25rem 0 1rem; }
input,button { padding:.65rem; font:inherit; border:1px solid #758198; border-radius:.35rem; }
button { background:#173760; color:white; cursor:pointer; } a { color:#173760; }
[hidden] { display:none !important; }
@media (max-width:38rem) { main { margin:1rem; padding:1.25rem; } }
</style>
<script src="/token-dashboard.js" defer></script>
</head>
<body><main>
<a href="/">Zur Startseite</a>
<h1>Gerätezugang</h1>
<p id="status" role="status">Gerätezugang wird geprüft …</p>
<form id="pairing" autocomplete="off" hidden>
  <p>Erzeuge im selben Workspace am Terminal einen Einmalcode mit <code>mile201 devices pair</code>.</p>
  <label for="label">Gerätename</label>
  <input id="label" maxlength="80" required>
  <label for="code">Einmalcode</label>
  <input id="code" type="password" maxlength="49" required autocapitalize="off" spellcheck="false">
  <button id="enroll" type="submit">Gerät anmelden</button>
</form>
<button id="logout" type="button" hidden>Gerät abmelden</button>
<noscript>Für die Geräteanmeldung muss JavaScript aktiviert sein.</noscript>
</main></body></html>"""

_SCRIPT = """'use strict';
const key = 'bach_device_token';
const status = document.getElementById('status');
const form = document.getElementById('pairing');
const logout = document.getElementById('logout');
const enroll = document.getElementById('enroll');
const code = document.getElementById('code');

function headers(token) {
    return { Authorization: 'Bearer ' + token };
}

async function showDevice() {
    form.hidden = true;
    logout.hidden = true;
    try {
        const token = localStorage.getItem(key);
        if (token) {
            const response = await fetch('/api/device-auth/me', { headers: headers(token) });
            if (response.ok) {
                const device = await response.json();
                status.textContent = 'Angemeldet als „' + device.label + '“.';
                logout.hidden = false;
                return;
            }
            if (response.status !== 401) throw new Error('device_status');
            localStorage.removeItem(key);
        }
        status.textContent = 'Dieses Gerät ist noch nicht angemeldet.';
        form.hidden = false;
    } catch {
        status.textContent = 'Der Gerätezugang ist derzeit nicht verfügbar.';
    }
}

form.addEventListener('submit', async event => {
    event.preventDefault();
    enroll.disabled = true;
    try {
        const response = await fetch('/api/device-auth/enroll', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ code: code.value.trim(), label: document.getElementById('label').value })
        });
        if (!response.ok) {
            status.textContent = response.status === 403
                ? 'Der Einmalcode ist ungültig, abgelaufen oder bereits verwendet.'
                : 'Das Gerät konnte nicht angemeldet werden.';
            return;
        }
        const device = await response.json();
        localStorage.setItem(key, device.token);
        form.reset();
        await showDevice();
    } catch {
        status.textContent = 'Der Gerätezugang konnte nicht gespeichert werden.';
    } finally {
        code.value = '';
        enroll.disabled = false;
    }
});

logout.addEventListener('click', async () => {
    logout.disabled = true;
    try {
        const response = await fetch('/api/device-auth/logout', {
            method: 'POST', headers: headers(localStorage.getItem(key))
        });
        if (!response.ok && response.status !== 401) throw new Error('logout');
        localStorage.removeItem(key);
        await showDevice();
        status.textContent = 'Dieses Gerät wurde abgemeldet.';
    } catch {
        status.textContent = 'Die Abmeldung konnte nicht bestätigt werden. Versuche es erneut.';
    } finally {
        logout.disabled = false;
    }
});

showDevice();"""


def build_device_dashboard_router() -> APIRouter:
    router = APIRouter(include_in_schema=False)

    @router.get("/token-dashboard", response_class=HTMLResponse)
    def dashboard() -> HTMLResponse:
        return HTMLResponse(_PAGE, headers=_HEADERS)

    @router.get("/token-dashboard.js")
    def dashboard_script() -> Response:
        return Response(_SCRIPT, media_type="text/javascript", headers=_HEADERS)

    return router
