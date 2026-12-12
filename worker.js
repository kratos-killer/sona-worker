"use strict";
const express = require("express");
const helmet = require("helmet");
const rateLimit = require("express-rate-limit");
const Docker = require("dockerode");
const multer = require("multer");
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const http = require("http");
const { WebSocketServer } = require("ws");
const archiver = require("archiver");

const PORT = Number(process.env.PORT || 8080);
const API_KEY = process.env.WORKER_API_KEY || "";
const DATA_DIR = path.resolve(process.env.WORKER_DATA_DIR || "./data");
const SERVERS_DIR = path.join(DATA_DIR, "servers");
const DB_FILE = path.join(DATA_DIR, "servers.json");
const MAX_UPLOAD_MB = Number(process.env.MAX_UPLOAD_MB || 100);
const MAX_RAM_MB = Number(process.env.MAX_RAM_MB || 512);
const MAX_CPU = Number(process.env.MAX_CPU || 1);
const MAX_DISK_MB = Number(process.env.MAX_DISK_MB || 2048);
const DOCKER_SOCKET = process.env.DOCKER_SOCKET || "/var/run/docker.sock";

fs.mkdirSync(SERVERS_DIR, { recursive: true });
if (!fs.existsSync(DB_FILE)) fs.writeFileSync(DB_FILE, "{}");

const app = express();
const server = http.createServer(app);
const wss = new WebSocketServer({ noServer: true });
const docker = new Docker({ socketPath: DOCKER_SOCKET });

const RUNTIMES = {
  python: { image: "python:3.12-slim", cmd: ["python", "-u", "main.py"] },
  nodejs: { image: "node:22-bookworm-slim", cmd: ["node", "main.js"] },
  java: { image: "eclipse-temurin:21-jre", cmd: ["java", "-jar", "app.jar"] },
  php: { image: "php:8.3-cli", cmd: ["php", "main.php"] }
};

app.use(helmet());
app.use(express.json({ limit: "2mb" }));
app.use(rateLimit({ windowMs: 60_000, limit: 180, standardHeaders: true, legacyHeaders: false }));

function readDb() {
  try { return JSON.parse(fs.readFileSync(DB_FILE, "utf8")); }
  catch { return {}; }
}
function writeDb(data) {
  const tmp = DB_FILE + ".tmp";
  fs.writeFileSync(tmp, JSON.stringify(data, null, 2));
  fs.renameSync(tmp, DB_FILE);
}
function auth(req, res, next) {
  if (!API_KEY) return res.status(503).json({ error: "WORKER_API_KEY is not configured" });
  if (req.get("X-Worker-Key") !== API_KEY) return res.status(401).json({ error: "Unauthorized" });
  next();
}
function getServer(id) {
  const row = readDb()[id];
  if (!row) { const e = new Error("Server not found"); e.status = 404; throw e; }
  return row;
}
function serverPath(id) {
  if (!/^[a-f0-9]{12}$/.test(id)) { const e = new Error("Invalid server id"); e.status = 400; throw e; }
  const p = path.join(SERVERS_DIR, id);
  fs.mkdirSync(p, { recursive: true });
  return p;
}
function safePath(base, name) {
  if (typeof name !== "string" || !name || name.includes("\\") || path.isAbsolute(name)) {
    const e = new Error("Invalid path"); e.status = 400; throw e;
  }
  const target = path.resolve(base, name);
  if (target !== base && !target.startsWith(base + path.sep)) {
    const e = new Error("Path escapes server directory"); e.status = 400; throw e;
  }
  return target;
}
function asyncRoute(fn) {
  return (req, res, next) => Promise.resolve(fn(req, res, next)).catch(next);
}
app.get("/health", asyncRoute(async (_req, res) => {
  let dockerOk = false, dockerError = null;
  try { await docker.ping(); dockerOk = true; } catch (e) { dockerError = e.message; }
  res.json({ service: "SONA WORKER", status: "online", docker: dockerOk, dockerError, version: "1.0.0" });
}));
app.get("/", (_req, res) => res.json({ service: "SONA WORKER", health: "/health" }));
app.use("/api", auth);

app.get("/api/runtimes", (_req, res) => res.json({ runtimes: Object.keys(RUNTIMES) }));
app.post("/api/servers", (req, res) => {
  const { owner_id, name, runtime } = req.body || {};
  if (typeof owner_id !== "string" || !owner_id.trim() || owner_id.length > 80) return res.status(400).json({ error: "Invalid owner_id" });
  if (typeof name !== "string" || !/^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$/.test(name)) return res.status(400).json({ error: "Invalid server name" });
  if (!RUNTIMES[runtime]) return res.status(400).json({ error: "Unsupported runtime" });
  const db = readDb(), id = crypto.randomBytes(6).toString("hex");
  serverPath(id);
  db[id] = { id, owner_id, name, runtime, status: "created", container_id: null, created_at: new Date().toISOString() };
  writeDb(db);
  res.status(201).json(db[id]);
});
app.get("/api/servers", (_req, res) => res.json({ servers: Object.values(readDb()) }));
app.get("/api/servers/:id", (req, res) => res.json(getServer(req.params.id)));

app.post("/api/servers/:id/power", asyncRoute(async (req, res) => {
  const row = getServer(req.params.id), action = req.body?.action;
  if (!["start", "stop", "restart"].includes(action)) return res.status(400).json({ error: "action must be start, stop or restart" });
  if (["stop", "restart"].includes(action) && row.container_id) {
    try { const old = docker.getContainer(row.container_id); await old.stop({ t: 5 }); }
    catch (e) { if (e.statusCode !== 404 && e.statusCode !== 304) throw e; }
  }
  const db = readDb();
  if (["start", "restart"].includes(action)) {
    const spec = RUNTIMES[row.runtime], dir = serverPath(row.id);
    const ram = Math.min(Number(req.body.memory_mb || MAX_RAM_MB), MAX_RAM_MB);
    const cpu = Math.min(Number(req.body.cpu || MAX_CPU), MAX_CPU);
    if (!Number.isFinite(ram) || ram < 64 || !Number.isFinite(cpu) || cpu <= 0) return res.status(400).json({ error: "Invalid resource limits" });
    const c = await docker.createContainer({
      Image: spec.image, Cmd: spec.cmd, WorkingDir: "/home/container",
      name: `sona-${row.id}`,
      HostConfig: {
        Binds: [`${dir}:/home/container:rw`],
        Memory: ram * 1024 * 1024,
        NanoCpus: Math.floor(cpu * 1e9),
        NetworkMode: "none",
        ReadonlyRootfs: true,
        Tmpfs: { "/tmp": "rw,noexec,nosuid,size=64m" },
        CapDrop: ["ALL"], SecurityOpt: ["no-new-privileges:true"],
        PidsLimit: 128, RestartPolicy: { Name: "no" }
      }
    });
    await c.start();
    db[row.id].container_id = c.id; db[row.id].status = "running";
  } else {
    db[row.id].container_id = null; db[row.id].status = "stopped";
  }
  writeDb(db);
  res.json({ id: row.id, status: db[row.id].status });
}));
app.get("/api/servers/:id/logs", asyncRoute(async (req, res) => {
  const row = getServer(req.params.id);
  if (!row.container_id) return res.json({ logs: "", status: "stopped" });
  try {
    const c = docker.getContainer(row.container_id);
    const info = await c.inspect();
    const stream = await c.logs({ stdout: true, stderr: true, tail: Math.min(Number(req.query.tail || 200), 2000), timestamps: true });
    res.json({ logs: stream.toString("utf8"), status: info.State.Status });
  } catch (e) { if (e.statusCode === 404) return res.json({ logs: "", status: "stopped" }); throw e; }
}));

app.get("/api/servers/:id/files", (req, res) => {
  getServer(req.params.id);
  const base = serverPath(req.params.id);
  function walk(dir, rel = "") {
    return fs.readdirSync(dir, { withFileTypes: true }).flatMap(d => {
      const r = path.posix.join(rel, d.name), p = path.join(dir, d.name);
      return [{ name: r, type: d.isDirectory() ? "directory" : "file", size: d.isFile() ? fs.statSync(p).size : null },
        ...(d.isDirectory() ? walk(p, r) : [])];
    });
  }
  res.json({ files: walk(base) });
});
app.put("/api/servers/:id/files", (req, res) => {
  getServer(req.params.id);
  const base = serverPath(req.params.id), target = safePath(base, req.body?.name);
  if (typeof req.body?.content !== "string" || req.body.content.length > 2_000_000) return res.status(400).json({ error: "Invalid content" });
  fs.mkdirSync(path.dirname(target), { recursive: true });
  fs.writeFileSync(target, req.body.content, "utf8");
  res.json({ saved: req.body.name });
});
const upload = multer({ dest: path.join(DATA_DIR, "uploads"), limits: { fileSize: MAX_UPLOAD_MB * 1024 * 1024, files: 1 } });
app.post("/api/servers/:id/upload", upload.single("file"), (req, res) => {
  try {
    getServer(req.params.id);
    if (!req.file) return res.status(400).json({ error: "No file uploaded" });
    const base = serverPath(req.params.id), filename = path.basename(req.file.originalname);
    const target = safePath(base, filename);
    fs.renameSync(req.file.path, target);
    res.json({ uploaded: filename, size: fs.statSync(target).size });
  } catch (e) {
    if (req.file?.path && fs.existsSync(req.file.path)) fs.unlinkSync(req.file.path);
    throw e;
  }
});
app.get("/api/servers/:id/download", (req, res) => {
  getServer(req.params.id);
  const target = safePath(serverPath(req.params.id), req.query.name);
  if (!fs.existsSync(target) || !fs.statSync(target).isFile()) return res.status(404).json({ error: "File not found" });
  res.download(target);
});
app.delete("/api/servers/:id/files", (req, res) => {
  getServer(req.params.id);
  const target = safePath(serverPath(req.params.id), req.query.name);
  if (!fs.existsSync(target)) return res.status(404).json({ error: "File not found" });
  fs.rmSync(target, { recursive: true, force: true });
  res.json({ deleted: req.query.name });
});
app.post("/api/servers/:id/unzip", (req, res) => {
  res.status(501).json({ error: "ZIP extraction is not included in this initial Node.js worker build." });
});
app.delete("/api/servers/:id", asyncRoute(async (req, res) => {
  const row = getServer(req.params.id);
  if (row.container_id) {
    try { await docker.getContainer(row.container_id).remove({ force: true }); }
    catch (e) { if (e.statusCode !== 404) throw e; }
  }
  const db = readDb(); delete db[row.id]; writeDb(db);
  fs.rmSync(serverPath(row.id), { recursive: true, force: true });
  res.json({ deleted: row.id });
}));

server.on("upgrade", (req, socket, head) => {
  const url = new URL(req.url, "http://localhost");
  const match = url.pathname.match(/^\/api\/servers\/([a-f0-9]{12})\/console$/);
  if (!match || !API_KEY || url.searchParams.get("key") !== API_KEY) return socket.destroy();
  wss.handleUpgrade(req, socket, head, ws => wss.emit("connection", ws, match[1]));
});
wss.on("connection", async (ws, id) => {
  try {
    const row = getServer(id);
    if (!row.container_id) { ws.send("Server is stopped."); return ws.close(); }
    const stream = await docker.getContainer(row.container_id).logs({ follow: true, stdout: true, stderr: true, timestamps: true });
    stream.on("data", chunk => { if (ws.readyState === 1) ws.send(chunk.toString("utf8")); });
    ws.on("close", () => stream.destroy());
    ws.on("message", () => ws.send("Interactive command input is not enabled in this worker build."));
  } catch (e) { if (ws.readyState === 1) { ws.send(`Console error: ${e.message}`); ws.close(); } }
});

app.use((err, _req, res, _next) => {
  console.error(err);
  res.status(err.status || (err.code === "LIMIT_FILE_SIZE" ? 413 : 500)).json({ error: err.message || "Internal server error" });
});

server.listen(PORT, "0.0.0.0", () => console.log(`SONA WORKER listening on ${PORT}`));
