# home-proxy-relay — VLESS direct-egress relay (Render, free tier)

Single-user VLESS-over-WebSocket relay. The phone (Shadowrocket) connects
over `wss://` and this process terminates VLESS itself, dials the target
directly from Render's own network, and splices bytes. No agent, no
sing-box, no VM behind it — Render is the exit, so the phone's TLS to
Google is end-to-end and the certificate is Google's own.

## Files

- `relay-direct.py` — the relay (Python stdlib only, no dependencies)
- `wsframing.py` — minimal WebSocket helpers (shared with the original relay)
- `Dockerfile` — `python:3.12-slim`, runs `relay-direct.py`
- `render.yaml` — Render Blueprint: Docker web service, free plan,
  health check on `/health`, `VLESS_UUID` left unset for the dashboard

## Deploy on Render (free, no card)

Render free tier, verified Dec 2026: 750 instance hours/month (covers one
service around the clock), 512 MB RAM, 0.1 CPU, no credit card required.
A free service sleeps after 15 minutes without traffic and takes about
a minute to wake; the phone client retries, so the first connection
after a sleep is slow once, then normal.

1. Sign up / log in at https://render.com (GitHub login works).
2. New → Web Service → pick this repo and branch `home-proxy-relay`
   (or use the Blueprint: New → Blueprint → same repo; `render.yaml`
   fills in the plan and health check).
3. Plan: **Free**. Region: Oregon (default) is fine.
4. Environment variable: `VLESS_UUID` = the UUID in
   `~/workspace/home-proxy/etc/keys/uuid` (never paste it in chat;
   read it from that file). The relay refuses to start without it.
5. Deploy. Wait for "Live".
6. Health check: `https://<name>.onrender.com/health` must return `ok`.
7. Tell Muse the host (`<name>.onrender.com`). Muse then verifies
   end-to-end through it (exit IP, Google page + real Google certificate,
   DNS via DoH) and generates the Shadowrocket VLESS link + QR code.

## Client (Shadowrocket)

```
vless://<UUID>@<host>:443?encryption=none&security=tls&sni=<host>&type=ws&path=/vless#home-proxy-ws
```

Generate it with `python3 gen-link-ws.py <host>` in
`~/workspace/home-proxy/scripts/ws-relay/` (reads the UUID from
`etc/keys/uuid` and writes `state/link-ws.txt`).

## Notes

- The relay refuses: wrong UUID, port 25, private/loopback/link-local
  targets (unless `ALLOW_LOOPBACK=1`, local testing only).
- TCP (cmd 1) and UDP (cmd 2, e.g. DNS) are both relayed.
- Keep traffic light and personal: this is a single-user relay, and
  free hosts suspend accounts that look like public VPN services.
- Local test: `python3 ../test-direct.py` (needs sing-box at
  `~/workspace/home-proxy/bin/sing-box`). Core checks: TCP dial,
  UDP DNS with matching TXID, wrong-UUID refused.
