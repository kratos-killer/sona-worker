# SONA WORKER (starter)

This repository contains the worker API for SONA HOSTING. It is a **starter integration**, not a Wispbyte/Pterodactyl clone and not production-ready multi-tenant hosting.

## Important hosting requirement

The host must provide:
- Linux with Docker Engine installed and running.
- Permission for this service to access the Docker daemon.
- Persistent disk storage.
- A stable HTTPS endpoint.
- Enough RAM/CPU/disk for the worker and containers.

A normal shared Node/Python web-app plan usually does **not** provide Docker daemon access. If Reverhost does not explicitly support Docker/socket access, this worker cannot launch customer containers there. Do not try to bypass the provider's restrictions. Use a Linux VPS or a provider that explicitly supports container workloads.

## Deploy

1. Create a private GitHub repository named `Sona-worker`.
2. Upload the contents of this folder to its root.
3. Create a Python app only if the provider supports the requirements above.
4. Set the startup command to:
   `uvicorn worker:app --host 0.0.0.0 --port $PORT`
5. Configure `WORKER_API_KEY` as a secret in the host panel. Never commit `.env`.
6. Install requirements with `pip install -r requirements.txt`.
7. Confirm `/health` reports `"docker": true`.
8. Open `/docs` only for development/testing; disable public docs in a production deployment.

## API authentication

Send `X-Worker-Key: <secret>` on every HTTP request. For WebSocket console use `wss://HOST/servers/ID/console?key=<secret>`. Use HTTPS/WSS only. The shared key is a bootstrap mechanism; a real panel integration should use per-panel credentials, rotation, scoped identities, audit logs and request signing.

## Current functionality

- Health check and runtime list.
- Create/list/delete server records.
- Start/stop/restart containers for Python, Node.js, Java and PHP templates.
- Read container logs and stream logs over WebSocket.
- List, write, upload, download and delete files.
- Extract ZIP archives with basic path traversal checks.
- Basic container restrictions: dropped Linux capabilities, no-new-privileges, read-only root filesystem, PID and memory/CPU limits, no network by default.

## Known limitations (must be addressed before public launch)

- No integration with the existing SONA Panel API yet. The panel's current routes/schema must be reviewed and an authenticated adapter implemented.
- No interactive stdin/command execution in the console yet; it streams logs only.
- No folders API, recursive file browser, rename, backup scheduler, database provisioning, allocations/ports, user roles, billing, quotas per customer, or admin UI.
- Java requires the user to upload `app.jar`; Python expects `main.py`; Node.js expects `main.js`; PHP expects `main.php`.
- Resource values in this first version are global ceilings, not per-server entitlements. The create request's memory/cpu fields are validated but not yet applied to the container. Do not advertise per-server resource controls as complete.
- ZIP extraction is limited by uncompressed size, but production deployments also need archive entry-count limits, decompression-bomb protections, disk quota enforcement and robust symlink handling.
- SQLite and local files require persistent storage and are suitable only for a single worker instance.
- API key authentication is not sufficient for a public multi-tenant service. Add owner authorization, rate limits, audit logs, key rotation, TLS, backups and a threat model.
- Container isolation is not a substitute for VM/microVM isolation when running untrusted code from strangers. Do not expose this worker publicly or accept untrusted customer workloads until a security review is complete.

## Local development

```bash
python -m venv .venv
# activate the virtual environment
pip install -r requirements.txt
cp .env.example .env
# set WORKER_API_KEY in your environment
uvicorn worker:app --host 127.0.0.1 --port 8080
```

Docker must be installed and running for power actions. Visit `http://127.0.0.1:8080/health`.
