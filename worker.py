import os, re, json, uuid, shlex, asyncio, sqlite3, pathlib, zipfile, io
from datetime import datetime, timezone
from typing import Optional
from fastapi import FastAPI, Header, HTTPException, UploadFile, File, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, FileResponse
from pydantic import BaseModel, Field
import docker
from docker.errors import DockerException, NotFound, APIError

APP_NAME = "SONA WORKER"
DATA_DIR = pathlib.Path(os.getenv("WORKER_DATA_DIR", "./data")).resolve()
SERVERS_DIR = DATA_DIR / "servers"
DB_PATH = DATA_DIR / "worker.db"
API_KEY = os.getenv("WORKER_API_KEY", "")
DOCKER_NETWORK = os.getenv("DOCKER_NETWORK", "none")
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "100"))
MAX_RAM_MB = int(os.getenv("MAX_RAM_MB", "512"))
MAX_CPU = float(os.getenv("MAX_CPU", "1.0"))
MAX_DISK_MB = int(os.getenv("MAX_DISK_MB", "2048"))
PORT = int(os.getenv("PORT", "8080"))

DATA_DIR.mkdir(parents=True, exist_ok=True)
SERVERS_DIR.mkdir(parents=True, exist_ok=True)
app = FastAPI(title=APP_NAME, version="0.1.0")

RUNTIMES = {
    "python": {"image": "python:3.12-slim", "cmd": ["python", "-u", "main.py"]},
    "nodejs": {"image": "node:22-bookworm-slim", "cmd": ["node", "main.js"]},
    "java": {"image": "eclipse-temurin:21-jre", "cmd": ["java", "-jar", "app.jar"]},
    "php": {"image": "php:8.3-cli", "cmd": ["php", "main.php"]},
}
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$")
FILE_RE = re.compile(r"^[A-Za-z0-9_. -]{1,120}$")

def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    with db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS servers(
            id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, name TEXT NOT NULL,
            runtime TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'created',
            container_id TEXT, created_at TEXT NOT NULL
        )""")
init_db()

def auth(x_worker_key: Optional[str]):
    if not API_KEY:
        raise HTTPException(503, "WORKER_API_KEY is not configured")
    if not x_worker_key or x_worker_key != API_KEY:
        raise HTTPException(401, "Invalid worker key")

def get_docker():
    try:
        return docker.from_env()
    except DockerException as e:
        raise HTTPException(503, f"Docker is unavailable: {e}")

def server_row(server_id):
    with db() as con:
        row = con.execute("SELECT * FROM servers WHERE id=?", (server_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Server not found")
    return dict(row)

def server_dir(server_id):
    p = (SERVERS_DIR / server_id).resolve()
    if p.parent != SERVERS_DIR.resolve():
        raise HTTPException(400, "Invalid server path")
    p.mkdir(parents=True, exist_ok=True)
    return p

def safe_file(base: pathlib.Path, name: str):
    if not FILE_RE.fullmatch(name) or name in {".", ".."} or ".." in pathlib.PurePosixPath(name).parts:
        raise HTTPException(400, "Invalid file name")
    p = (base / name).resolve()
    if base.resolve() not in p.parents:
        raise HTTPException(400, "Invalid path")
    return p

class CreateServer(BaseModel):
    owner_id: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=48)
    runtime: str
    memory_mb: int = Field(default=256, ge=64, le=MAX_RAM_MB)
    cpu: float = Field(default=0.5, gt=0, le=MAX_CPU)

class ServerAction(BaseModel):
    action: str

class WriteFile(BaseModel):
    name: str
    content: str = Field(max_length=2_000_000)

@app.get("/health")
def health():
    docker_ok = False
    try:
        get_docker().ping()
        docker_ok = True
    except Exception:
        pass
    return {"name": APP_NAME, "status": "online", "docker": docker_ok, "version": "0.1.0"}

@app.get("/runtimes")
def runtimes(x_worker_key: Optional[str] = Header(default=None)):
    auth(x_worker_key)
    return {"runtimes": list(RUNTIMES.keys())}

@app.post("/servers")
def create_server(body: CreateServer, x_worker_key: Optional[str] = Header(default=None)):
    auth(x_worker_key)
    if not NAME_RE.fullmatch(body.name):
        raise HTTPException(400, "Server name must use letters, numbers, dot, underscore or dash")
    if body.runtime not in RUNTIMES:
        raise HTTPException(400, "Unsupported runtime")
    sid = uuid.uuid4().hex[:12]
    now = datetime.now(timezone.utc).isoformat()
    server_dir(sid)
    with db() as con:
        con.execute("INSERT INTO servers(id,owner_id,name,runtime,status,created_at) VALUES(?,?,?,?,?,?)",
                    (sid, body.owner_id, body.name, body.runtime, "created", now))
    return {"id": sid, "name": body.name, "runtime": body.runtime, "status": "created"}

@app.get("/servers")
def list_servers(x_worker_key: Optional[str] = Header(default=None)):
    auth(x_worker_key)
    with db() as con:
        rows = con.execute("SELECT id,owner_id,name,runtime,status,created_at FROM servers ORDER BY created_at DESC").fetchall()
    return {"servers": [dict(r) for r in rows]}

@app.get("/servers/{sid}")
def server_info(sid: str, x_worker_key: Optional[str] = Header(default=None)):
    auth(x_worker_key)
    row = server_row(sid)
    return {k: row[k] for k in ("id","owner_id","name","runtime","status","created_at")}

@app.post("/servers/{sid}/power")
def power(sid: str, body: ServerAction, x_worker_key: Optional[str] = Header(default=None)):
    auth(x_worker_key)
    row = server_row(sid)
    if body.action not in {"start", "stop", "restart"}:
        raise HTTPException(400, "Action must be start, stop or restart")
    client = get_docker()
    if body.action in {"stop", "restart"} and row["container_id"]:
        try:
            c = client.containers.get(row["container_id"])
            c.stop(timeout=5)
        except NotFound:
            pass
        except APIError as e:
            raise HTTPException(502, str(e))
    if body.action in {"start", "restart"}:
        cfg = RUNTIMES[row["runtime"]]
        folder = server_dir(sid)
        try:
            c = client.containers.run(
                cfg["image"], command=cfg["cmd"], detach=True, name=f"sona-{sid}",
                working_dir="/home/container",
                volumes={str(folder): {"bind": "/home/container", "mode": "rw"}},
                mem_limit=f"{MAX_RAM_MB}m", nano_cpus=int(MAX_CPU * 1_000_000_000),
                network_disabled=(DOCKER_NETWORK == "none"),
                read_only=True, tmpfs={"/tmp": "rw,noexec,nosuid,size=64m"},
                cap_drop=["ALL"], security_opt=["no-new-privileges:true"],
                pids_limit=128, restart_policy={"Name": "no"}
            )
        except APIError as e:
            raise HTTPException(502, f"Docker start failed: {e}")
        with db() as con:
            con.execute("UPDATE servers SET status='running',container_id=? WHERE id=?", (c.id, sid))
        return {"id": sid, "status": "running", "container_id": c.id}
    with db() as con:
        con.execute("UPDATE servers SET status='stopped',container_id=NULL WHERE id=?", (sid,))
    return {"id": sid, "status": "stopped"}

@app.get("/servers/{sid}/logs")
def logs(sid: str, tail: int = 200, x_worker_key: Optional[str] = Header(default=None)):
    auth(x_worker_key)
    if tail < 1 or tail > 2000:
        raise HTTPException(400, "tail must be between 1 and 2000")
    row = server_row(sid)
    if not row["container_id"]:
        return {"logs": "", "status": row["status"]}
    try:
        c = get_docker().containers.get(row["container_id"])
        return {"logs": c.logs(tail=tail, timestamps=True).decode("utf-8", "replace"), "status": c.status}
    except NotFound:
        return {"logs": "", "status": "stopped"}

@app.get("/servers/{sid}/files")
def list_files(sid: str, x_worker_key: Optional[str] = Header(default=None)):
    auth(x_worker_key)
    server_row(sid)
    base = server_dir(sid)
    items = []
    for p in sorted(base.iterdir()):
        items.append({"name": p.name, "type": "directory" if p.is_dir() else "file",
                      "size": p.stat().st_size if p.is_file() else None})
    return {"files": items}

@app.put("/servers/{sid}/files")
def write_file(sid: str, body: WriteFile, x_worker_key: Optional[str] = Header(default=None)):
    auth(x_worker_key)
    server_row(sid)
    p = safe_file(server_dir(sid), body.name)
    p.write_text(body.content, encoding="utf-8")
    return {"saved": p.name}

@app.post("/servers/{sid}/upload")
async def upload_file(sid: str, file: UploadFile = File(...), x_worker_key: Optional[str] = Header(default=None)):
    auth(x_worker_key)
    server_row(sid)
    if not file.filename or "/" in file.filename or "\\" in file.filename:
        raise HTTPException(400, "Invalid upload filename")
    p = safe_file(server_dir(sid), file.filename)
    data = await file.read(MAX_UPLOAD_MB * 1024 * 1024 + 1)
    if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(413, f"Upload limit is {MAX_UPLOAD_MB} MB")
    p.write_bytes(data)
    return {"uploaded": p.name, "size": len(data)}

@app.post("/servers/{sid}/unzip/{filename}")
def unzip_file(sid: str, filename: str, x_worker_key: Optional[str] = Header(default=None)):
    auth(x_worker_key)
    server_row(sid)
    base = server_dir(sid)
    archive = safe_file(base, filename)
    if archive.suffix.lower() != ".zip" or not archive.is_file():
        raise HTTPException(400, "A ZIP file is required")
    total = 0
    try:
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                target = (base / info.filename).resolve()
                if base.resolve() not in target.parents and target != base.resolve():
                    raise HTTPException(400, "Unsafe ZIP path")
                total += info.file_size
                if total > MAX_DISK_MB * 1024 * 1024:
                    raise HTTPException(413, "Unpacked ZIP exceeds disk limit")
            z.extractall(base)
    except zipfile.BadZipFile:
        raise HTTPException(400, "Invalid ZIP archive")
    return {"extracted": filename, "bytes": total}

@app.get("/servers/{sid}/download/{filename}")
def download_file(sid: str, filename: str, x_worker_key: Optional[str] = Header(default=None)):
    auth(x_worker_key)
    server_row(sid)
    p = safe_file(server_dir(sid), filename)
    if not p.is_file():
        raise HTTPException(404, "File not found")
    return FileResponse(p, filename=p.name)

@app.delete("/servers/{sid}/files/{filename}")
def delete_file(sid: str, filename: str, x_worker_key: Optional[str] = Header(default=None)):
    auth(x_worker_key)
    server_row(sid)
    p = safe_file(server_dir(sid), filename)
    if not p.is_file():
        raise HTTPException(404, "File not found")
    p.unlink()
    return {"deleted": filename}

@app.websocket("/servers/{sid}/console")
async def console_ws(ws: WebSocket, sid: str):
    # WebSocket auth is supplied as ?key=...; use TLS in deployment.
    if not API_KEY or ws.query_params.get("key") != API_KEY:
        await ws.close(code=4401)
        return
    try:
        row = server_row(sid)
        client = get_docker()
        if not row["container_id"]:
            await ws.accept()
            await ws.send_text("Server is stopped. Start it to view console logs.")
            await ws.close()
            return
        c = client.containers.get(row["container_id"])
        await ws.accept()
        stream = c.logs(stream=True, follow=True, timestamps=True)
        async for chunk in stream:
            await ws.send_text(chunk.decode("utf-8", "replace"))
    except WebSocketDisconnect:
        pass
    except Exception as e:
        try:
            await ws.send_text(f"Console stream error: {e}")
            await ws.close()
        except Exception:
            pass

@app.delete("/servers/{sid}")
def delete_server(sid: str, x_worker_key: Optional[str] = Header(default=None)):
    auth(x_worker_key)
    row = server_row(sid)
    if row["container_id"]:
        try:
            get_docker().containers.get(row["container_id"]).remove(force=True)
        except NotFound:
            pass
    with db() as con:
        con.execute("DELETE FROM servers WHERE id=?", (sid,))
    import shutil
    shutil.rmtree(server_dir(sid), ignore_errors=True)
    return {"deleted": sid}

@app.get("/")
def index():
    return {"service": APP_NAME, "docs": "/docs", "health": "/health"}
