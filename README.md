# SONA WORKER (Node.js)

Node.js/Express worker API for the SONA HOSTING panel.

## Runtime requirement

Node.js 20+ and a Linux host with Docker Engine access are required for actual container power actions. A regular shared Node.js web-app service generally does not expose the Docker socket. If the provider does not explicitly support Docker daemon access, this worker can start as an API but cannot launch customer containers. Do not attempt to bypass host restrictions.

## Deploy

1. Upload these files to the private GitHub repository `Sona-worker`.
2. Create a Node.js app in the hosting panel and connect this repository.
3. Install command: `npm install`
4. Start command: `npm start`
5. Add `WORKER_API_KEY` as a secret environment variable in the host panel. Do not commit `.env`.
6. Set persistent storage for `WORKER_DATA_DIR`.
7. Test `/health`. It must report `docker: true` for container management.

## API

All `/api/*` requests require `X-Worker-Key: <secret>`.
- `GET /health`
- `GET /api/runtimes`
- `POST /api/servers` JSON `{ "owner_id":"...", "name":"bot1", "runtime":"python" }`
- `GET /api/servers`
- `GET /api/servers/:id`
- `POST /api/servers/:id/power` JSON `{ "action":"start|stop|restart", "memory_mb":256, "cpu":0.5 }`
- `GET /api/servers/:id/logs`
- `GET /api/servers/:id/files`
- `PUT /api/servers/:id/files` JSON `{ "name":"main.py", "content":"print('hi')" }`
- `POST /api/servers/:id/upload` multipart field `file`
- `GET /api/servers/:id/download?name=main.py`
- `DELETE /api/servers/:id/files?name=main.py`
- `DELETE /api/servers/:id`

WebSocket console: `wss://HOST/api/servers/SERVER_ID/console?key=WORKER_API_KEY`

## Important limitations

This is a first Node.js worker integration build, not a complete Wispbyte/Pterodactyl replacement:
- Console streams logs but does not yet accept interactive stdin commands.
- ZIP extraction endpoint is not implemented yet.
- No panel adapter/owner authorization integration yet; the panel must enforce ownership and call this API securely.
- No backup scheduler, database provisioning, allocations/ports, admin UI, quotas/billing, or per-user permissions.
- Supported templates: Python, Node.js, Java and PHP. Expected entry files: `main.py`, `main.js`, `app.jar`, `main.php`.
- `MAX_DISK_MB` is a configuration placeholder; hard disk quotas are not enforced in this build.
- Container network is disabled by default. This is deliberate until safe per-server networking and port allocation are implemented.
- Local JSON metadata and files require persistent disk and a single worker instance.
- Docker socket access is highly privileged. Never expose the Docker socket over TCP or mount it into customer containers.
- Running untrusted code needs a security review and stronger isolation (often VM/microVM isolation), quotas, monitoring, backups, TLS, key rotation and audit logs before public use.
