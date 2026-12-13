"""Minimal WebSocket (RFC 6455) helpers, Python stdlib only.

Shared by the public relay (server side) and the VM agent (client side).
No third-party dependencies: the relay must run on a bare Hugging Face
Space (Docker SDK, python:3.x-slim) and the agent must run in this sandbox.

Scope (deliberately small):
- HTTP Upgrade handshake (client sends, server accepts).
- Binary and text messages, unfragmented or fragmented (accumulated).
- Ping -> Pong, Pong ignored, Close -> orderly shutdown.
- Client frames are masked (required by the spec); server frames are not.
- No extensions (no permessage-deflate), no multi-megabyte messages.
"""
import base64
import hashlib
import os
import socket
import struct

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OP_CONT = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA


class WSClosed(Exception):
    pass


def ws_accept_key(key):
    h = hashlib.sha1((key + WS_GUID).encode()).digest()
    return base64.b64encode(h).decode()


def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise WSClosed("connection closed while reading")
        buf += chunk
    return buf


def recv_message(sock, is_server_side):
    """Read one complete message. Returns (opcode, payload bytes).
    Returns (OP_CLOSE, b"") on a clean close frame or on EOF.
    Raises WSClosed on a transport error / abrupt EOF.
    Server side expects masked frames from clients; client side expects
    unmasked frames from the server. Either side tolerates the other
    (mask bit is honoured when present)."""
    payload = b""
    opcode = None
    while True:
        try:
            head = _recv_exact(sock, 2)
        except WSClosed:
            if opcode is None:
                return OP_CLOSE, b""
            raise
        b1, b2 = head[0], head[1]
        fin = bool(b1 & 0x80)
        op = b1 & 0x0F
        masked = bool(b2 & 0x80)
        ln = b2 & 0x7F
        if ln == 126:
            ln = struct.unpack("!H", _recv_exact(sock, 2))[0]
        elif ln == 127:
            ln = struct.unpack("!Q", _recv_exact(sock, 8))[0]
        mask = _recv_exact(sock, 4) if masked else None
        data = _recv_exact(sock, ln) if ln else b""
        if mask:
            data = bytes(c ^ mask[i % 4] for i, c in enumerate(data))
        if op == OP_PING:
            send_frame(sock, data, OP_PONG, mask=False)
            continue
        if op == OP_PONG:
            continue
        if op == OP_CLOSE:
            return OP_CLOSE, data
        if opcode is None:
            opcode = op
        payload += data
        if fin:
            return opcode, payload


def send_frame(sock, data, opcode=OP_BINARY, mask=None):
    """Send one frame. mask=True masks (client side); mask=False sends
    unmasked (server side). mask=None picks masked for bytes clients."""
    if mask is None:
        mask = False
    header = bytearray()
    header.append(0x80 | opcode)
    ln = len(data)
    mask_bit = 0x80 if mask else 0x00
    if ln < 126:
        header.append(mask_bit | ln)
    elif ln < 65536:
        header.append(mask_bit | 126)
        header += struct.pack("!H", ln)
    else:
        header.append(mask_bit | 127)
        header += struct.pack("!Q", ln)
    if mask:
        m = os.urandom(4)
        header += m
        data = bytes(c ^ m[i % 4] for i, c in enumerate(data))
    sock.sendall(bytes(header) + data)


def send_message(sock, data, opcode=OP_BINARY, mask=False):
    send_frame(sock, data, opcode, mask=mask)


def client_handshake(sock, host, path):
    """Perform the client side of the WS Upgrade. Returns the response
    headers dict. Raises RuntimeError if the server did not answer 101."""
    key = base64.b64encode(os.urandom(16)).decode()
    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        "\r\n"
    )
    sock.sendall(req.encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise RuntimeError("handshake: connection closed")
        buf += chunk
        if len(buf) > 65536:
            raise RuntimeError("handshake: response too large")
    head = buf.split(b"\r\n\r\n", 1)[0].decode("iso-8859-1")
    lines = head.split("\r\n")
    status = lines[0]
    if "101" not in status:
        raise RuntimeError(f"handshake failed: {status}")
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return headers


def read_http_request(sock):
    """Read one HTTP request head from a server-side socket. Returns
    (method, path, headers dict). Raises WSClosed on EOF."""
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise WSClosed("connection closed before request")
        buf += chunk
        if len(buf) > 65536:
            raise WSClosed("request head too large")
    head = buf.split(b"\r\n\r\n", 1)[0].decode("iso-8859-1")
    lines = head.split("\r\n")
    method, path, _version = lines[0].split(" ", 2)
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return method, path, headers


def server_handshake_response(key):
    accept = ws_accept_key(key)
    return (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n"
        "\r\n"
    ).encode()
