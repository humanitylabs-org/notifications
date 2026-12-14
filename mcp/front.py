"""Wizard MCP front: serves this app's MCP tools at /mcp and passes every other request,
byte for byte, to the app behind it (HTTP, streaming and WebSockets alike).
Stdlib only, so it runs on a stock python image with no build step.
Runs from the app's source files (mcp/run.py joins front, tools, assets, relay, phone and readable)."""
import asyncio
import contextvars
import base64
import calendar
import json
import os
import socket
import struct
import time
import urllib.parse
import urllib.request
import uuid

APP = os.environ.get("WIZARD_APP", "app")
VERSION = os.environ.get("APP_VERSION", "0")
PORT = int(os.environ.get("FRONT_PORT", "8080"))
UP_HOST = os.environ.get("UPSTREAM_HOST", "")
UP_PORT = int(os.environ.get("UPSTREAM_PORT", str(PORT)))
MCP_PATH = "/mcp"
MCP_TOKEN = os.environ.get("MCP_TOKEN", "")  # when set, /mcp needs Authorization: Bearer <token>
MAX_HEAD = 65536
MAX_BODY = 1 << 20
TOOLS = {}
ROUTES = {}  # path prefix -> fn(method, path, query, headers, body) -> (status, content_type, bytes); app pages and APIs
PUBLISH = []  # fn(method, path) -> route fn or None: a part may take over ntfy publishing (readable inbox, issue 45)
STREAMS = {}  # exact path -> async fn(reader, writer, method, target, rest): a response that stays open (event streams)
REQUEST = contextvars.ContextVar("request", default={})  # headers of the current /mcp call


def tool(name, description, props=None, required=()):
    def deco(fn):
        schema = {"type": "object", "properties": props or {}, "required": list(required)}
        TOOLS[name] = ({"name": name, "description": description, "inputSchema": schema}, fn)
        return fn
    return deco


def route(prefix):
    def deco(fn):
        ROUTES[prefix] = fn
        return fn
    return deco


def stream(path):
    def deco(fn):
        STREAMS[path] = fn
        return fn
    return deco


async def serve_route(reader, writer, fn, method, target, rest):
    headers = {}
    for line in rest.decode("latin-1").split("\r\n"):
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    # The caller's address, under a key no request header can produce (header names never start with ':').
    headers[":peer"] = (writer.get_extra_info("peername") or ("",))[0]
    n = int(headers.get("content-length") or 0)
    if n > MAX_BODY:
        return await respond(writer, 413, {"error": "request too large"})
    body = await reader.readexactly(n) if n else b""
    path, _, query = target.partition("?")
    try:
        code, ctype, data = await asyncio.to_thread(fn, method, path, query, headers, body)
    except Exception as e:  # an app route error is a 500 for that request only
        code, ctype, data = 500, "application/json", json.dumps({"error": "%s: %s" % (type(e).__name__, e)}).encode()
    head = "HTTP/1.1 %d %s\r\nContent-Type: %s\r\nContent-Length: %d\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\nConnection: close\r\n\r\n" % (
        code, REASONS.get(code, "OK"), ctype, len(data))
    writer.write(head.encode() + data)
    try:
        await writer.drain()
    finally:
        writer.close()


def up_addr():
    try:
        return socket.gethostbyname(UP_HOST)
    except OSError:
        return UP_HOST


UPSTREAM_PASSWORD_FILE = os.environ.get("UPSTREAM_PASSWORD_FILE", "")   # an engine locked to one publishing user
UPSTREAM_USER = os.environ.get("UPSTREAM_USER", "") or "readable"


def http(method, path, body=None, headers=None, timeout=60):
    url = "http://%s:%d%s" % (up_addr(), UP_PORT, path)
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    if method in ("POST", "PUT") and UPSTREAM_PASSWORD_FILE:
        # Only when set (issue 52): the shipped engine has no logins and needs none; a box that locks it names the file.
        try:
            with open(UPSTREAM_PASSWORD_FILE) as f:
                secret = f.read().strip()
        except OSError as e:
            raise OSError("cannot read UPSTREAM_PASSWORD_FILE %s: %s" % (UPSTREAM_PASSWORD_FILE, e.strerror)) from None
        req.add_header("Authorization", "Basic " + base64.b64encode(("%s:%s" % (UPSTREAM_USER, secret)).encode()).decode())
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read()


def err(i, code, message):
    return {"jsonrpc": "2.0", "id": i, "error": {"code": code, "message": message}}


def rpc(msg):
    m, i, p = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if m == "initialize":
        r = {"protocolVersion": p.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
             "serverInfo": {"name": APP, "version": VERSION}}
    elif m == "tools/list":
        r = {"tools": [t[0] for t in TOOLS.values()]}
    elif m == "tools/call":
        name, args = p.get("name"), p.get("arguments") or {}
        if name not in TOOLS:
            return err(i, -32602, "unknown tool %s" % name)
        try:
            out = TOOLS[name][1](**args)
            if isinstance(out, dict) and "_content" in out:
                r = {"content": out["_content"]}
            else:
                text = out if isinstance(out, str) else json.dumps(out, indent=2)
                r = {"content": [{"type": "text", "text": text[:200000]}]}
        except Exception as e:  # tool errors go back to the agent, not the transport
            r = {"content": [{"type": "text", "text": "%s: %s" % (type(e).__name__, e)}], "isError": True}
    elif m == "ping":
        r = {}
    elif i is None:
        return None  # notification
    else:
        return err(i, -32601, "unknown method %s" % m)
    return {"jsonrpc": "2.0", "id": i, "result": r}


REASONS = {200: "OK", 202: "Accepted", 400: "Bad Request", 404: "Not Found", 405: "Method Not Allowed",
           401: "Unauthorized", 403: "Forbidden", 415: "Unsupported Media Type", 500: "Internal Server Error", 413: "Payload Too Large", 502: "Bad Gateway"}


async def respond(writer, code, obj=None, extra=""):
    body = b"" if obj is None else json.dumps(obj).encode()
    head = "HTTP/1.1 %d %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n%s\r\n" % (
        code, REASONS.get(code, "OK"), len(body), extra)
    writer.write(head.encode() + body)
    try:
        await writer.drain()
    finally:
        writer.close()


def parse_headers(rest):
    headers = {}
    for line in rest.decode("latin-1").split("\r\n"):
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return headers


def networked(headers):
    """The request came through Tailscale Serve, a tunnel or a proxy (not from an app on this box)."""
    return any(k.startswith(("tailscale-", "x-forwarded-", "cf-")) or k in ("forwarded", "x-real-ip") for k in headers)


GET_PUBLISH = ("/publish", "/send", "/trigger")  # ntfy also publishes on GET /<topic>/publish?message=...


def cross_site(method, path, headers):
    """A browser request made by a page on another origin: another website, or another app's port on this box.
    ntfy answers every request with Access-Control-Allow-Origin: * (its built-in default, not configurable in
    v2.29) and has no login here, so such a page could read and publish the owner's notifications. The ntfy web
    app (same origin) and the ntfy phone apps (no browser headers) are unaffected; a link that opens the web app
    in a tab is a top-level visit and still works."""
    host = headers.get("host", "").lower()
    origin = headers.get("origin")
    if origin is not None and (origin == "null" or urllib.parse.urlsplit(origin).netloc.lower() != host):
        return True
    publish = method in ("GET", "HEAD") and path.rstrip("/").endswith(GET_PUBLISH) and path.rstrip("/").count("/") == 2
    if headers.get("sec-fetch-site", "") in ("cross-site", "same-site"):
        visit = (method in ("GET", "HEAD") and headers.get("sec-fetch-mode") == "navigate"
                 and headers.get("sec-fetch-dest") == "document")
        if not visit or publish:
            return True
    # Browsers without Fetch Metadata still send the linking page as Referer on an <img>/<script> GET.
    ref = headers.get("referer")
    return bool(publish and ref and urllib.parse.urlsplit(ref).netloc.lower() != host)


async def mcp(reader, writer, method, rest):
    headers = parse_headers(rest)
    if MCP_TOKEN:
        import hmac
        if not hmac.compare_digest(headers.get("authorization", "").encode(), ("Bearer " + MCP_TOKEN).encode()):
            return await respond(writer, 401, {"error": "this MCP needs Authorization: Bearer <token>"}, 'WWW-Authenticate: Bearer\r\n')
    elif networked(headers):
        # Without a token the MCP is for apps on this box only, the handshake (initialize, tools/list) included,
        # like every tool already is (_box_only).
        return await respond(writer, 403, {"error": "this MCP is only for apps on this box"})
    if method != "POST":
        return await respond(writer, 405, {"error": "use POST %s" % MCP_PATH}, "Allow: POST\r\n")
    n = int(headers.get("content-length") or 0)
    if n > MAX_BODY:
        return await respond(writer, 413, {"error": "request too large"})
    body = await reader.readexactly(n) if n else b""
    try:
        msg = json.loads(body or b"{}")
    except ValueError:
        return await respond(writer, 400, err(None, -32700, "parse error"))
    REQUEST.set(headers)
    batch = msg if isinstance(msg, list) else [msg]
    results = await asyncio.gather(*(asyncio.to_thread(rpc, x) for x in batch if isinstance(x, dict)))
    out = [x for x in results if x]
    if not out:
        return await respond(writer, 202)
    await respond(writer, 200, out if isinstance(msg, list) else out[0])


async def pipe(r, w):
    try:
        while True:
            data = await r.read(65536)
            if not data:
                break
            w.write(data)
            await w.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        try:
            w.close()
        except Exception:
            pass


async def handle(reader, writer):
    try:
        head = await reader.readuntil(b"\r\n\r\n")
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
        writer.close()
        return
    line, _, rest = head.partition(b"\r\n")
    parts = line.decode("latin-1").split(" ")
    path = parts[1].split("?", 1)[0] if len(parts) >= 3 else ""
    if path in STREAMS:
        return await STREAMS[path](reader, writer, parts[0], parts[1], rest)
    for prefix, fn in sorted(ROUTES.items(), key=lambda r: -len(r[0])):   # the most specific prefix wins
        if path == prefix.rstrip("/") or path.startswith(prefix):
            return await serve_route(reader, writer, fn, parts[0], parts[1], rest)
    if cross_site(parts[0], path, parse_headers(rest)):
        # No Access-Control-* header: the page that sent it can neither read the answer nor pass a preflight.
        return await respond(writer, 403, {"error": "cross-site requests are refused"})
    if path == MCP_PATH:
        return await mcp(reader, writer, parts[0], rest)
    for hook in PUBLISH:
        fn = hook(parts[0], path)
        if fn:
            return await serve_route(reader, writer, fn, parts[0], parts[1], rest)
    if not UP_HOST:
        return await respond(writer, 404, {"error": "not found"})
    try:
        ur, uw = await asyncio.open_connection(UP_HOST, UP_PORT)
    except OSError:
        return await respond(writer, 502, {"error": "%s is starting or not reachable" % APP})
    # One request per proxied connection (unless it is an upgrade such as a WebSocket), so a
    # later /mcp request can never ride an upstream keep-alive connection.
    lines = head.decode("latin-1").split("\r\n")
    if not any(l.lower().startswith("upgrade:") for l in lines):
        lines = [l for l in lines if l and not l.lower().startswith(("connection:", "keep-alive:"))]
        head = ("\r\n".join(lines) + "\r\nConnection: close\r\n\r\n").encode("latin-1")
    uw.write(head)
    await uw.drain()
    await asyncio.gather(pipe(reader, uw), pipe(ur, writer))


async def main():
    srv = await asyncio.start_server(handle, "0.0.0.0", PORT, limit=MAX_HEAD)
    async with srv:
        await srv.serve_forever()
