#!/usr/bin/env python3
"""VLESS-terminating relay with direct egress (public host as the exit).

A phone client (Shadowrocket, VLESS over wss://) connects to /vless.
This relay speaks VLESS itself: it checks the UUID, parses the target
address, dials it directly from this host's own network, and splices
bytes. No agent, no sing-box, no VM behind it. The phone's TLS to the
destination is end-to-end, so the destination's real certificate is
what the phone sees.

Endpoints (all on $PORT, default 7860):
  GET /health  -> 200 "ok" (platform health checks)
  GET /        -> 200 short text
  GET /vless   -> WebSocket; VLESS over WS, TCP (cmd 1) and UDP (cmd 2).

Config (environment):
  VLESS_UUID      required; the only credential. Connections with any
                  other UUID are closed without a response.
  PORT            listen port (default 7860; Render/HF set this).
  ALLOW_LOOPBACK  "1" to allow loopback targets (local testing only).
                  Default: loopback/private/link-local targets refused.

Safety: target ports 25 (SMTP) refused; private/loopback/link-local/
reserved/multicast addresses refused after DNS resolution. No logs of
traffic content; only connection open/close and target host:port.
Pure Python stdlib, no dependencies.
"""
import ipaddress
import os
import socket
import socketserver
import struct
import sys
import threading
import time
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from wsframing import (  # noqa: E402
    OP_BINARY, OP_CLOSE, OP_TEXT, WSClosed,
    read_http_request, recv_message, send_message,
    server_handshake_response,
)

PORT = int(os.environ.get("PORT", "7860"))
VLESS_UUID = os.environ.get("VLESS_UUID", "").strip().lower()
ALLOW_LOOPBACK = os.environ.get("ALLOW_LOOPBACK", "") == "1"

CMD_TCP = 0x01
CMD_UDP = 0x02


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def parse_uuid(s):
    try:
        b = bytes.fromhex(s.replace("-", ""))
    except ValueError:
        return None
    return b if len(b) == 16 else None


EXPECTED_UUID = parse_uuid(VLESS_UUID) if VLESS_UUID else None


def target_allowed(host, port):
    """Refuse obviously unsafe targets. Domain names are resolved and
    every resolved address must be a public unicast IP."""
    if port == 25:
        return False
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return False
    if not infos:
        return False
    for _fam, _typ, _proto, _canon, sockaddr in infos:
        ip = sockaddr[0]
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        if addr.is_multicast or addr.is_reserved or addr.is_unspecified:
            return False
        if not ALLOW_LOOPBACK:
            if (addr.is_private or addr.is_loopback or addr.is_link_local):
                return False
    return True


def parse_vless_header(buf):
    """Parse a VLESS request header from the front of buf.

    Returns (consumed_len, version, cmd, host, port, rest) or None if
    more bytes are needed. Raises ValueError on a malformed header."""
    if len(buf) < 1 + 16 + 1 + 1 + 2 + 1:
        return None
    ver = buf[0]
    uuid = bytes(buf[1:17])
    addon_len = buf[17]
    pos = 18 + addon_len
    if len(buf) < pos + 1 + 2 + 1:
        return None
    cmd = buf[pos]
    port = struct.unpack("!H", buf[pos + 1:pos + 3])[0]
    atyp = buf[pos + 3]
    pos += 4
    if atyp == 0x01:  # IPv4
        if len(buf) < pos + 4:
            return None
        host = socket.inet_ntoa(buf[pos:pos + 4])
        pos += 4
    elif atyp == 0x02:  # domain
        if len(buf) < pos + 1:
            return None
        ln = buf[pos]
        if len(buf) < pos + 1 + ln:
            return None
        host = buf[pos + 1:pos + 1 + ln].decode("utf-8", "replace")
        pos += 1 + ln
    elif atyp == 0x03:  # IPv6
        if len(buf) < pos + 16:
            return None
        host = socket.inet_ntop(socket.AF_INET6, buf[pos:pos + 16])
        pos += 16
    else:
        raise ValueError(f"bad address type {atyp}")
    return pos, ver, uuid, cmd, host, port, buf[pos:]


def ws_to_tcp(ws_sock, tcp_sock, label):
    try:
        while True:
            op, data = recv_message(ws_sock, is_server_side=True)
            if op == OP_CLOSE:
                break
            if data:
                tcp_sock.sendall(data)
    except (OSError, WSClosed):
        pass
    finally:
        for s in (ws_sock, tcp_sock):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass
    log(f"{label} ws->tcp closed")


def tcp_to_ws(tcp_sock, ws_sock, label, done):
    try:
        while True:
            data = tcp_sock.recv(65536)
            if not data:
                break
            send_message(ws_sock, data, OP_BINARY, mask=False)
    except (OSError, WSClosed):
        pass
    finally:
        try:
            send_message(ws_sock, b"", OP_CLOSE, mask=False)
        except (OSError, WSClosed):
            pass
        for s in (tcp_sock, ws_sock):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass
        done.set()
    log(f"{label} tcp->ws closed")


def handle_tcp(ws_sock, host, port, first_payload, label):
    try:
        tcp_sock = socket.create_connection((host, port), timeout=15)
    except OSError as e:
        log(f"{label}: dial {host}:{port} failed ({e})")
        try:
            send_message(ws_sock, b"", OP_CLOSE, mask=False)
        except (OSError, WSClosed):
            pass
        try:
            ws_sock.close()
        except OSError:
            pass
        return
    tcp_sock.settimeout(300)
    if first_payload:
        try:
            tcp_sock.sendall(first_payload)
        except OSError:
            pass
    done = threading.Event()
    t = threading.Thread(target=tcp_to_ws,
                         args=(tcp_sock, ws_sock, label, done), daemon=True)
    t.start()
    ws_to_tcp(ws_sock, tcp_sock, label)
    done.wait(timeout=5)
    log(f"{label}: tcp {host}:{port} done")


def handle_udp(ws_sock, host, port, first_payload, label):
    """VLESS UDP: client stream is (2-byte len + datagram)*. Each
    datagram is sent to host:port over one UDP socket; replies come
    back length-prefixed. One socket per (host, port) per session."""
    sockets = {}

    def get_sock(h, p):
        key = (h, p)
        s = sockets.get(key)
        if s is None:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(30)
            try:
                s.connect((h, p))
            except OSError:
                s.close()
                return None
            sockets[key] = s
            threading.Thread(target=udp_reader, args=(s, label),
                             daemon=True).start()
        return s

    def udp_reader(s, label):
        try:
            while True:
                data, _ = s.recvfrom(65535)
                if not data:
                    break
                send_message(ws_sock, struct.pack("!H", len(data)) + data,
                             OP_BINARY, mask=False)
        except (OSError, WSClosed):
            pass
        log(f"{label} udp reader closed")

    buf = bytearray(first_payload or b"")

    def feed(data):
        buf.extend(data)
        while len(buf) >= 2:
            ln = struct.unpack("!H", buf[:2])[0]
            if len(buf) < 2 + ln:
                return
            dgram = bytes(buf[2:2 + ln])
            del buf[:2 + ln]
            if dgram:
                s = get_sock(host, port)
                if s is not None:
                    try:
                        s.send(dgram)
                    except OSError:
                        pass

    try:
        feed(b"")
        while True:
            op, data = recv_message(ws_sock, is_server_side=True)
            if op == OP_CLOSE:
                break
            if data:
                feed(data)
    except (OSError, WSClosed):
        pass
    finally:
        for s in sockets.values():
            try:
                s.close()
            except OSError:
                pass
        try:
            ws_sock.close()
        except OSError:
            pass
    log(f"{label}: udp {host}:{port} done")


def handle_vless(ws_sock, label):
    if EXPECTED_UUID is None:
        log(f"{label}: VLESS_UUID not configured, refusing")
        try:
            ws_sock.close()
        except OSError:
            pass
        return
    buf = bytearray()
    try:
        while True:
            op, data = recv_message(ws_sock, is_server_side=True)
            if op == OP_CLOSE:
                return
            if not data:
                continue
            buf.extend(data)
            try:
                parsed = parse_vless_header(bytes(buf))
            except ValueError as e:
                log(f"{label}: bad vless header ({e})")
                return
            if parsed is None:
                if len(buf) > 65536:
                    log(f"{label}: header too large")
                    return
                continue
            consumed, ver, uuid, cmd, host, port, rest = parsed
            break
    except (OSError, WSClosed):
        return
    if uuid != EXPECTED_UUID:
        log(f"{label}: uuid mismatch")
        try:
            ws_sock.close()
        except OSError:
            pass
        return
    if cmd not in (CMD_TCP, CMD_UDP):
        log(f"{label}: unsupported cmd {cmd}")
        try:
            ws_sock.close()
        except OSError:
            pass
        return
    if not host or not target_allowed(host, port):
        log(f"{label}: target refused {host}:{port}")
        try:
            send_message(ws_sock, b"", OP_CLOSE, mask=False)
        except (OSError, WSClosed):
            pass
        try:
            ws_sock.close()
        except OSError:
            pass
        return
    log(f"{label}: {'tcp' if cmd == CMD_TCP else 'udp'} -> {host}:{port}")
    try:
        send_message(ws_sock, bytes([ver, 0]), OP_BINARY, mask=False)
    except (OSError, WSClosed):
        return
    if cmd == CMD_TCP:
        handle_tcp(ws_sock, host, port, rest, label)
    else:
        handle_udp(ws_sock, host, port, rest, label)


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        sock = self.request
        sock.settimeout(300)
        label = f"client {self.client_address[0]}:{self.client_address[1]}"
        try:
            method, raw_path, headers = read_http_request(sock)
        except WSClosed:
            return
        parsed = urlparse(raw_path)
        path, qs = parsed.path, parse_qs(parsed.query)
        if method != "GET":
            sock.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\n\r\n")
            return
        if path == "/health":
            sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 3\r\n\r\nok\n")
            return
        if path == "/":
            body = b"home-proxy vless relay (direct egress)\n"
            sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: "
                         + str(len(body)).encode() + b"\r\n\r\n" + body)
            return
        if headers.get("upgrade", "").lower() != "websocket":
            sock.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
            return
        key = headers.get("sec-websocket-key", "")
        if not key:
            sock.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
            return
        try:
            sock.sendall(server_handshake_response(key))
        except OSError:
            return
        if path == "/vless":
            log(f"{label} connected")
            handle_vless(sock, label)
            log(f"{label} gone")
        else:
            try:
                sock.close()
            except OSError:
                pass


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    if EXPECTED_UUID is None:
        print("relay-direct: VLESS_UUID is not set; refusing to start",
              file=sys.stderr)
        return 2
    srv = Server(("0.0.0.0", PORT), Handler)
    log(f"vless direct relay listening on 0.0.0.0:{PORT}  (/vless, /health)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
