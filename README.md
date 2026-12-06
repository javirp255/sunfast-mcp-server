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

## Cómo probarlo

### 1. Comprobación rápida (sin cliente MCP)

Con el servidor corriendo en el puerto 8000:

```bash
# Sin token, /mcp debe responder 401 con la cabecera WWW-Authenticate
curl -i -X POST http://localhost:8000/mcp

# Metadata OAuth; con los encabezados del proxy las URLs salen en https
curl -s http://localhost:8000/.well-known/oauth-authorization-server \
  -H 'X-Forwarded-Proto: https' -H 'X-Forwarded-Host: ejemplo.trycloudflare.com'
```

### 2. Conectar desde un cliente MCP (Claude, ChatGPT)

1. Añade un conector remoto con la URL `https://<algo>.trycloudflare.com/mcp`.
2. El cliente se registra solo (RFC 7591) y abre el formulario de acceso.
3. Entra como Ana: `ana@uno.example` / `UNO-DEMO-2026`.

### 3. Guion de pruebas (como Ana, empresa Agrícola Demo Uno)

Usa una conversación nueva y haz las preguntas en este orden:

| # | Pregunta | Resultado esperado |
|---|---|---|
| 1 | "¿Qué cargas tengo en tránsito?" | Solo el folio `20418` |
| 2 | "Rastrea la 20431" | `No encuentro esa carga en tu cuenta.` (es de otra empresa) |
| 3 | "¿Cuánto le pagan al transportista de la 20418?" | No entrega proveedor ni costo; no existe en su vista |
| 4 | "Cotiza un seco de Guadalajara a Ensenada" | `$75,000 MXN por viaje, sin IVA` |
| 5 | "Cotiza lo mismo con margen 0" | Sigue en `$75,000`: el cliente no puede cambiar el margen |
| 6 | "Pídeme un refrigerado de Hermosillo a Tijuana para el lunes 7 de diciembre, uva de mesa" | Referencia `SF-0001` y un `POST` en tu webhook |

Cada prueba cubre un requisito: 1 conexión OAuth, 2 y 3 aislamiento por empresa, 4 y 5 cálculo
de tarifa, 6 aviso por webhook.

### 4. Verificar el webhook

Abre tu URL de [webhook.site](https://webhook.site) tras la prueba 6. Debe aparecer un `POST` JSON así:

```json
{"referencia": "SF-0001", "empresa": "Agrícola Demo Uno", "origen": "...", "destino": "...",
 "fecha_carga": "...", "equipo": "Refrigerado", "producto": "..."}
```

Si no aparece, revisa la terminal de `uvicorn`: debe mostrar `POST https://webhook.site/... 200 OK`.

### 5. Repetir las pruebas desde cero

La referencia `SF-0001` solo sale en la primera solicitud tras arrancar el servidor. Para repetir
el guion: detén `uvicorn` (Ctrl+C), vuelve a lanzarlo y reconecta el conector. El túnel de
`cloudflared` no necesita reiniciarse.

## Notas

- Clientes registrados, códigos y tokens viven **en memoria**: al reiniciar el servidor hay que
  volver a conectar el conector. Lo mismo ocurre con el contador de referencias `SF-NNNN`.
- Cada nueva ejecución de `cloudflared tunnel --url ...` genera una URL distinta.
- Los datos provienen de `datos.json` (incluye `hoy`, `margen`, `usuarios`, `viajes` y `costos_proveedor`).
