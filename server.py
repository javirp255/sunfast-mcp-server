"""Sunfast Logistics - conector MCP remoto.

Fase 1: servidor HTTP + OAuth 2.1 (PKCE + DCR) + endpoint /mcp protegido.
"""
import base64
import hashlib
import html
import json
import math
import os
import re
import secrets
import threading
import time
import unicodedata
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

BASE = Path(__file__).parent
load_dotenv(BASE / ".env")
DATOS = json.loads((BASE / "datos.json").read_text(encoding="utf-8"))

CODE_TTL = 600  # segundos
TOKEN_TTL = 24 * 3600

# Estado en memoria
CLIENTS: dict[str, dict] = {}
AUTH_CODES: dict[str, dict] = {}
TOKENS: dict[str, dict] = {}

# Contexto del usuario autenticado en la petición actual
current_user: ContextVar[dict | None] = ContextVar("current_user", default=None)


def get_current_user() -> dict | None:
    """Para uso de las herramientas MCP: {email, nombre, empresa, rol}."""
    return current_user.get()


# ---------- Utilidades ----------
def base_url(request: Request) -> str:
    """URL pública respetando X-Forwarded-* (Cloudflare Tunnel)."""
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or request.url.netloc
    ).split(",")[0].strip()
    return f"{proto}://{host}"


def oauth_error(error: str, desc: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": error, "error_description": desc}, status_code=status,
                        headers={"Cache-Control": "no-store"})


def s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")  # SHA-256 en base64url sin relleno
VERIFIER_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")  # RFC 7636 §4.1
LOOPBACK = {"localhost", "127.0.0.1", "[::1]"}
BAD_SCHEMES = {"javascript", "data", "file", "vbscript", "about", "blob"}


def redirect_uri_valida(uri: str) -> bool:
    """URI absoluta, sin fragmento; https (o http solo en loopback). Rechaza esquemas peligrosos."""
    if not isinstance(uri, str) or len(uri) > 2048:
        return False
    try:
        p = urlsplit(uri)
    except ValueError:
        return False
    if not p.scheme or p.fragment or p.scheme.lower() in BAD_SCHEMES:
        return False
    if p.scheme == "http":
        return (p.hostname or "").lower() in {h.strip("[]") for h in LOOPBACK}
    if p.scheme == "https":
        return bool(p.hostname)
    return True  # esquemas propios de apps nativas (p. ej. cursor://)


def purgar_expirados() -> None:
    ahora = time.time()
    for store in (AUTH_CODES, TOKENS):
        for k in [k for k, v in store.items() if v["expires"] < ahora]:
            store.pop(k, None)


def redirect_with(uri: str, params: dict) -> RedirectResponse:
    sep = "&" if urlsplit(uri).query else "?"
    return RedirectResponse(f"{uri}{sep}{urlencode(params)}", status_code=302)


# ---------- MCP ----------
mcp = MCPServer(
    "Sunfast Logistics",
    instructions="Conector de Sunfast Logistics: cotizaciones, cargas y solicitud de camiones.",
)


# ---------- Herramientas ----------
NO_CARGA = "No encuentro esa carga en tu cuenta."


def _norm(s: str) -> str:
    """Minúsculas, sin acentos ni puntuación, espacios colapsados."""
    s = unicodedata.normalize("NFD", str(s or ""))
    s = "".join(c for c in s if unicodedata.category(c) != "Mn").lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


def _viajes_visibles(u: dict) -> list[dict]:
    """Candado: un cliente solo ve viajes de su empresa; el equipo ve todo."""
    if u["rol"] == "cliente":
        return [v for v in DATOS["viajes"] if v["empresa"] == u["empresa"]]
    return list(DATOS["viajes"])


def _sanitizar(v: dict, u: dict) -> dict:
    """Quita `interno` y documentos internos para clientes."""
    out = {k: val for k, val in v.items() if k != "interno"} if u["rol"] == "cliente" else dict(v)
    if u["rol"] == "cliente":
        out["documentos"] = [
            {"nombre": d["nombre"], "url": d["url"]}
            for d in v.get("documentos", []) if not d.get("interno")
        ]
    return out


def _requiere_usuario() -> dict:
    u = get_current_user()
    if not u:
        raise ValueError("No autenticado")
    return u


@mcp.tool()
def mis_cargas(estado: str | None = None) -> list[dict] | str:
    """Lista las cargas de tu empresa. `estado` opcional (ej. "En tránsito", "facturado")."""
    u = _requiere_usuario()
    campos = ("folio", "estado", "origen", "destino", "equipo", "producto",
              "fecha_carga", "fecha_entrega", "unidad", "operador")
    viajes = _viajes_visibles(u)
    if estado:
        viajes = [v for v in viajes if _norm(v["estado"]) == _norm(estado)]
    if not viajes:
        return "No hay cargas que coincidan en tu cuenta."
    return [{k: v.get(k) for k in campos} for v in viajes]


@mcp.tool()
def rastreo(folio: str) -> dict | str:
    """Detalle de una carga de tu empresa por folio (estado, unidad, GPS y documentos).

    Esta herramienta no contiene costos de proveedores, pagos a transportistas ni tarifas
    internas, y los documentos listados tampoco. Si el usuario pregunta cuánto se le paga al
    transportista o por costos internos, responde que esa información no está disponible
    en su cuenta; no sugieras buscarla en los documentos.
    """
    u = _requiere_usuario()
    f = str(folio).strip().lstrip("#")
    v = next((v for v in _viajes_visibles(u) if v["folio"] == f), None)
    if not v:
        return NO_CARGA
    out = _sanitizar(v, u)
    if u["rol"] == "cliente":
        out["aviso"] = ("Esta cuenta no incluye costos de proveedores ni pagos a transportistas, "
                        "y los documentos listados tampoco los contienen. Si preguntan por eso, "
                        "responde que esa información no está disponible en su cuenta y no "
                        "sugieras buscarla en los documentos.")
    return out


def _match_lugar(consulta: str, lugar: str) -> bool:
    c = _norm(consulta)
    return bool(c) and (c == _norm(lugar) or c == _norm(lugar.split(",")[0]))


@mcp.tool()
def cotizar(origen: str, destino: str, equipo: str, margen: float | None = None) -> str:
    """Cotiza un viaje (origen, destino, equipo "Seco"/"Refrigerado"). Precio sin IVA.

    Úsala solo cuando el usuario pida un precio. No es un paso previo para pedir un camión.
    """
    u = _requiere_usuario()
    # Un cliente no puede fijar el margen: con margen=0 se deduciría el costo del proveedor.
    m = margen if (margen is not None and u["rol"] == "equipo") else DATOS["margen"]
    if not 0 <= m < 1:
        return "Margen inválido: debe ser mayor o igual a 0 y menor que 1."
    hoy = date.fromisoformat(DATOS["hoy"])
    ultimo: dict[str, dict] = {}
    for c in DATOS["costos_proveedor"]:
        if not (_match_lugar(origen, c["origen"]) and _match_lugar(destino, c["destino"])
                and _norm(equipo) == _norm(c["equipo"])):
            continue
        fecha = date.fromisoformat(c["fecha"])
        if fecha + timedelta(days=c["vigencia_dias"]) < hoy:
            continue
        p = c["proveedor"]
        if p not in ultimo or fecha > date.fromisoformat(ultimo[p]["fecha"]):
            ultimo[p] = c
    if len(ultimo) < 3:
        return "No hay precio automático disponible para esa ruta; un ejecutivo te cotiza."
    bajos = sorted(c["costo"] for c in ultimo.values())[:3]
    precio = math.ceil(round(sum(bajos) / 3 / (1 - m), 6))
    return f"${precio:,} MXN por viaje, sin IVA"


_ref_lock = threading.Lock()
_ref_n = 0


def _siguiente_ref() -> str:
    global _ref_n
    with _ref_lock:
        _ref_n += 1
        return f"SF-{_ref_n:04d}"


@mcp.tool()
async def pedir_camion(origen: str, destino: str, fecha_carga: str, equipo: str,
                       producto: str = "") -> str:
    """Solicita un camión: avisa al equipo de Sunfast y devuelve la referencia.

    Úsala directamente cuando el usuario pida un camión y ya indique ruta, fecha de carga y
    equipo; no cotices ni pidas confirmación extra. Si falta la fecha o el equipo, pregúntalos.
    La fecha va en formato AAAA-MM-DD (usa la fecha de hoy para resolver "el lunes", etc.).
    """
    u = _requiere_usuario()
    url = os.getenv("WEBHOOK_URL")
    if not url:
        return "No pude avisar al equipo (servicio no configurado). Intenta más tarde."
    ref = _siguiente_ref()
    payload = {"referencia": ref, "empresa": u["empresa"], "origen": origen, "destino": destino,
               "fecha_carga": fecha_carga, "equipo": equipo, "producto": producto}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(url, json=payload)
            r.raise_for_status()
    except httpx.HTTPError:
        return f"No pude avisar al equipo (referencia {ref} no confirmada). Intenta de nuevo."
    return f"Listo: solicitud {ref} registrada. El equipo de Sunfast ya recibió el aviso."


mcp_app = mcp.streamable_http_app(
    streamable_http_path="/mcp",
    stateless_http=True,  # cada petición corre en su propio contexto -> ve su usuario
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    async with mcp.session_manager.run():
        yield


web = FastAPI(title="Sunfast Logistics MCP", lifespan=lifespan)


# ---------- Descubrimiento OAuth ----------
@web.get("/.well-known/oauth-protected-resource")
@web.get("/.well-known/oauth-protected-resource/mcp")
async def protected_resource(request: Request):
    b = base_url(request)
    return {
        "resource": f"{b}/mcp",
        "authorization_servers": [b],
        "bearer_methods_supported": ["header"],
    }


@web.get("/.well-known/oauth-authorization-server")
async def authorization_server(request: Request):
    b = base_url(request)
    return {
        "issuer": b,
        "authorization_endpoint": f"{b}/authorize",
        "token_endpoint": f"{b}/token",
        "registration_endpoint": f"{b}/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
    }


# ---------- Dynamic Client Registration (RFC 7591) ----------
@web.post("/register")
async def register(request: Request):
    try:
        body = await request.json()
    except Exception:
        return oauth_error("invalid_client_metadata", "JSON inválido")
    uris = body.get("redirect_uris")
    if not isinstance(uris, list) or not uris or len(uris) > 10:
        return oauth_error("invalid_redirect_uri", "redirect_uris es obligatorio")
    if not all(redirect_uri_valida(u) for u in uris):
        return oauth_error("invalid_redirect_uri",
                           "redirect_uri debe ser absoluto, sin fragmento, https (o http en localhost)")
    if len(CLIENTS) >= 1000:
        return oauth_error("invalid_client_metadata", "Demasiados clientes registrados", 429)
    client_id = secrets.token_urlsafe(24)
    info = {
        "client_id": client_id,
        "client_name": str(body.get("client_name", "cliente"))[:100],
        "redirect_uris": uris,
        "grant_types": ["authorization_code"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "client_id_issued_at": int(time.time()),
    }
    CLIENTS[client_id] = info
    return JSONResponse(info, status_code=201)


# ---------- Autorización ----------
def login_page(params: dict, error: str = "") -> HTMLResponse:
    hidden = "".join(
        f'<input type="hidden" name="{k}" value="{html.escape(v, quote=True)}">'
        for k, v in params.items()
    )
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    page = f"""<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Sunfast Logistics</title>
<style>
body{{font-family:system-ui,sans-serif;background:#f4f6f8;display:flex;min-height:100vh;
align-items:center;justify-content:center;margin:0}}
form{{background:#fff;padding:2rem;border-radius:12px;box-shadow:0 2px 12px #0002;width:min(360px,90vw)}}
h1{{font-size:1.3rem;margin:0 0 .25rem}}p.s{{color:#667;margin:0 0 1.2rem;font-size:.9rem}}
label{{display:block;font-size:.85rem;margin:.8rem 0 .25rem}}
input[type=text],input[type=email],input[type=password]{{width:100%;box-sizing:border-box;padding:.6rem;
border:1px solid #ccd;border-radius:6px;font-size:1rem}}
button{{margin-top:1.3rem;width:100%;padding:.7rem;border:0;border-radius:6px;background:#f28c00;
color:#fff;font-size:1rem;font-weight:600;cursor:pointer}}.err{{color:#b00020;font-size:.9rem}}
</style></head><body><form method="post" action="/authorize">
<h1>Sunfast Logistics</h1><p class="s">Inicia sesión para conectar tu cuenta.</p>{err}
<label for="email">Correo</label><input id="email" name="email" type="email" required autofocus>
<label for="codigo">Código de acceso</label><input id="codigo" name="codigo" type="password" required>
{hidden}<button type="submit">Conectar</button></form></body></html>"""
    return HTMLResponse(page, headers={
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": "frame-ancestors 'none'",
        "Cache-Control": "no-store",
    })


def validate_authorize(p: dict) -> tuple[dict | None, str]:
    """Devuelve (cliente, error). El error nunca se redirige si client/redirect_uri son inválidos."""
    client = CLIENTS.get(p.get("client_id", ""))
    if not client:
        return None, "client_id desconocido"
    if p.get("redirect_uri") not in client["redirect_uris"]:
        return None, "redirect_uri no registrado"
    if p.get("response_type") != "code":
        return None, "response_type debe ser 'code'"
    if not p.get("code_challenge"):
        return None, "code_challenge (PKCE) es obligatorio"
    if p.get("code_challenge_method", "S256") != "S256":
        return None, "solo se admite code_challenge_method=S256"
    if not CHALLENGE_RE.match(p["code_challenge"]):
        return None, "code_challenge inválido (se espera SHA-256 en base64url)"
    return client, ""


AUTH_FIELDS = ("client_id", "redirect_uri", "response_type", "state", "code_challenge",
               "code_challenge_method", "scope", "resource")


@web.get("/authorize")
async def authorize_get(request: Request):
    q = dict(request.query_params)
    _, err = validate_authorize(q)
    if err:
        return HTMLResponse(f"<h3>Solicitud inválida</h3><p>{html.escape(err)}</p>", status_code=400)
    return login_page({k: q.get(k, "") for k in AUTH_FIELDS})


@web.post("/authorize")
async def authorize_post(
    email: str = Form(...), codigo: str = Form(...),
    client_id: str = Form(""), redirect_uri: str = Form(""), response_type: str = Form(""),
    state: str = Form(""), code_challenge: str = Form(""), code_challenge_method: str = Form("S256"),
    scope: str = Form(""), resource: str = Form(""),
):
    p = dict(client_id=client_id, redirect_uri=redirect_uri, response_type=response_type, state=state,
             code_challenge=code_challenge, code_challenge_method=code_challenge_method,
             scope=scope, resource=resource)
    _, err = validate_authorize(p)
    if err:
        return HTMLResponse(f"<h3>Solicitud inválida</h3><p>{html.escape(err)}</p>", status_code=400)

    purgar_expirados()
    email_n = email.strip().lower()
    user = next(
        (u for u in DATOS["usuarios"]
         if u["email"].lower() == email_n and secrets.compare_digest(u["codigo"].encode(), codigo.strip().encode())),
        None,
    )
    if not user:
        resp = login_page(p, "Correo o código incorrecto.")
        resp.status_code = 401
        return resp

    code = secrets.token_urlsafe(32)
    AUTH_CODES[code] = {
        "client_id": client_id, "redirect_uri": redirect_uri, "code_challenge": code_challenge,
        "code_challenge_method": code_challenge_method, "user": user,
        "expires": time.time() + CODE_TTL,
    }
    out = {"code": code}
    if state:
        out["state"] = state
    return redirect_with(redirect_uri, out)


# ---------- Token ----------
@web.post("/token")
async def token(
    grant_type: str = Form(""), code: str = Form(""), code_verifier: str = Form(""),
    client_id: str = Form(""), redirect_uri: str = Form(""),
):
    if grant_type != "authorization_code":
        return oauth_error("unsupported_grant_type", "Solo authorization_code")
    rec = AUTH_CODES.pop(code, None)  # un solo uso
    if not rec or rec["expires"] < time.time():
        return oauth_error("invalid_grant", "Código inválido o expirado")
    if client_id and client_id != rec["client_id"]:
        return oauth_error("invalid_grant", "client_id no coincide")
    if redirect_uri and redirect_uri != rec["redirect_uri"]:
        return oauth_error("invalid_grant", "redirect_uri no coincide")
    if not VERIFIER_RE.match(code_verifier) or not secrets.compare_digest(
            s256(code_verifier).encode(), rec["code_challenge"].encode()):
        return oauth_error("invalid_grant", "code_verifier inválido (PKCE)")

    u = rec["user"]
    access = secrets.token_urlsafe(40)
    TOKENS[access] = {
        "email": u["email"], "nombre": u["nombre"], "empresa": u["empresa"], "rol": u["rol"],
        "client_id": rec["client_id"], "expires": time.time() + TOKEN_TTL,
    }
    return JSONResponse(
        {"access_token": access, "token_type": "Bearer", "expires_in": TOKEN_TTL},
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


# ---------- Protección de /mcp ----------
def _header(scope, name: bytes) -> str:
    for k, v in scope["headers"]:
        if k == name:
            return v.decode("latin-1").split(",")[0].strip()
    return ""


async def mcp_gateway(scope, receive, send):
    """ASGI: exige Bearer válido, fija el usuario en el contexto y delega al app MCP."""
    auth = _header(scope, b"authorization")
    rec = None
    if auth[:7].lower() == "bearer ":
        rec = TOKENS.get(auth[7:].strip())
        if rec and rec["expires"] < time.time():
            TOKENS.pop(auth[7:].strip(), None)
            rec = None
    if not rec:
        proto = _header(scope, b"x-forwarded-proto") or scope.get("scheme", "http")
        host = _header(scope, b"x-forwarded-host") or _header(scope, b"host")
        meta = f"{proto}://{host}/.well-known/oauth-protected-resource/mcp"
        body = json.dumps({"error": "unauthorized"}).encode()
        await send({"type": "http.response.start", "status": 401, "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"www-authenticate", f'Bearer resource_metadata="{meta}"'.encode()),
        ]})
        await send({"type": "http.response.body", "body": body})
        return
    tok = current_user.set({k: rec[k] for k in ("email", "nombre", "empresa", "rol")})
    try:
        await mcp_app(scope, receive, send)
    finally:
        current_user.reset(tok)


async def app(scope, receive, send):
    """Punto de entrada: normaliza proxy y enruta /mcp vs. resto."""
    if scope["type"] == "http":
        proto = _header(scope, b"x-forwarded-proto")
        if proto:
            scope = {**scope, "scheme": proto}
        path = scope["path"]
        if path == "/mcp" or path.startswith("/mcp/"):
            return await mcp_gateway(scope, receive, send)
    await web(scope, receive, send)
