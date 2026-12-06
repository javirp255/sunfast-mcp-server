# Sunfast Logistics — Conector MCP remoto

Servidor [MCP](https://modelcontextprotocol.io) remoto que permite a clientes de Sunfast Logistics
(desde Claude, ChatGPT u otro cliente compatible) consultar sus cargas, rastrearlas, cotizar viajes
y solicitar camiones, con aislamiento estricto de datos por empresa.

## Arquitectura

Un solo proceso FastAPI/Starlette (`server.py`) que expone:

| Ruta | Función |
|---|---|
| `/mcp` | Endpoint MCP (Streamable HTTP). Exige `Authorization: Bearer <token>`; sin token responde `401` con `WWW-Authenticate` apuntando al metadata OAuth. |
| `/.well-known/oauth-protected-resource` (y `/mcp`) | Metadata del recurso protegido. |
| `/.well-known/oauth-authorization-server` | Metadata del servidor de autorización. |
| `POST /register` | Dynamic Client Registration (RFC 7591). |
| `GET/POST /authorize` | Formulario de acceso (correo + código) y emisión del `code`. |
| `POST /token` | Intercambio del `code` por `access_token`, validando PKCE (S256). |

**Autenticación:** OAuth 2.1 con PKCE (solo `S256`) y registro dinámico de clientes. Los usuarios
se validan contra `usuarios` en `datos.json`; el token queda ligado en memoria al usuario, su
`empresa` y su `rol`.

**Detrás de un proxy:** se respetan `X-Forwarded-Proto` y `X-Forwarded-Host`, por lo que las URLs de
descubrimiento salen con `https://` al usar Cloudflare Tunnel.

### Herramientas MCP

| Herramienta | Descripción |
|---|---|
| `mis_cargas(estado=None)` | Cargas de tu empresa; filtro opcional por estado (sin distinguir acentos ni mayúsculas). |
| `rastreo(folio)` | Detalle de una carga de tu empresa. Si no existe o es de otra empresa: `No encuentro esa carga en tu cuenta.` |
| `cotizar(origen, destino, equipo, margen=None)` | Precio sin IVA según la regla de tarifa (abajo). Nunca expone costos ni proveedores. |
| `pedir_camion(origen, destino, fecha_carga, equipo, producto="")` | Genera una referencia `SF-0001`, `SF-0002`… y avisa al equipo por webhook. |

### Regla de tarifa (`cotizar`)

1. Se filtran los `costos_proveedor` por ruta y equipo (con coincidencia flexible: `Guadalajara` → `Guadalajara, Jal.`, `seco` → `Seco`).
2. Vigencia: `fecha + vigencia_dias >= hoy` (`hoy` viene de `datos.json`).
3. De cada proveedor vigente se toma solo su registro con `fecha` más reciente.
4. Si hay menos de 3 proveedores vigentes distintos: no hay precio automático.
5. Precio = `ceil(promedio(3 costos más bajos) / (1 - margen))`, redondeado hacia arriba, sin IVA.
   Ejemplo: Guadalajara → Ensenada, seco = `$75,000 MXN por viaje, sin IVA`.

`margen` es parámetro (por defecto `0.12`, el de `datos.json`), pero **solo el rol `equipo` puede
cambiarlo**. Para `cliente` se ignora: con `margen=0` se podría deducir el costo del proveedor.

### Aislamiento por empresa

El filtro vive en el servidor, no en el cliente: con `rol == "cliente"` solo se consultan viajes
con `viaje["empresa"] == usuario["empresa"]`, se elimina el objeto `interno` (proveedor y costo) y
se descartan los documentos marcados `interno: true`. El rol `equipo` ve todo.

## Requisitos

- Python 3.11 o superior (probado con 3.14)
- [`cloudflared`](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) para exponer el servidor (p. ej. `brew install cloudflared`)

## Instalación

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

## Configuración

```bash
cp .env.example .env
```

Edita `.env`:

| Variable | Descripción |
|---|---|
| `WEBHOOK_URL` | URL que recibe el `POST` JSON de cada `pedir_camion` (p. ej. una URL de [webhook.site](https://webhook.site)). |

`.env` está en `.gitignore`; no lo subas al repositorio.

## Ejecución

1. Arranca el servidor:

   ```bash
   uvicorn server:app --host 0.0.0.0 --port 8000
   ```

2. En otra terminal, exponlo con Cloudflare Tunnel:

   ```bash
   cloudflared tunnel --url http://localhost:8000
   ```

3. Cloudflare imprime una URL `https://<algo>.trycloudflare.com`. Registra
   `https://<algo>.trycloudflare.com/mcp` como conector remoto en tu cliente MCP. El cliente se
   registra solo (DCR) y te lleva al formulario de acceso.

### Usuarios de demostración

Definidos en `datos.json` (correo / código):

| Rol | Correo | Código |
|---|---|---|
| cliente (Agrícola Demo Uno) | `ana@uno.example` | `UNO-DEMO-2026` |
| cliente (Empaques Demo Dos) | `beto@dos.example` | `DOS-DEMO-2026` |
| equipo | `ops@equipo.example` | `EQUIPO-DEMO-2026` |

## Notas

- Clientes registrados, códigos y tokens viven **en memoria**: al reiniciar el servidor hay que
  volver a conectar el conector. Lo mismo ocurre con el contador de referencias `SF-NNNN`.
- Cada nueva ejecución de `cloudflared tunnel --url ...` genera una URL distinta.
- Los datos provienen de `datos.json` (incluye `hoy`, `margen`, `usuarios`, `viajes` y `costos_proveedor`).
