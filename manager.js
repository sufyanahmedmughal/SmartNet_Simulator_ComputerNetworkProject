/**
 * SmartNet Manager — Dynamic Docker Container Manager
 * Uses Docker daemon HTTP API via /var/run/docker.sock
 * NO docker CLI required — works inside container.
 *
 *   POST /spawn   { type, cityCode, containerName, serverName }
 *   POST /remove  { containerName }
 *   GET  /status
 */
const http = require("http");

const managedContainers = {};

// ── Docker socket HTTP helper ────────────────────────────────────────────────
function dockerRequest(method, path, body) {
  return new Promise((resolve, reject) => {
    const data = body != null ? JSON.stringify(body) : null;
    const options = {
      socketPath: "/var/run/docker.sock",
      path,
      method,
      headers: {
        "Content-Type": "application/json",
        ...(data ? { "Content-Length": Buffer.byteLength(data) } : {}),
      },
    };
    const req = http.request(options, (res) => {
      let buf = "";
      res.on("data", (d) => (buf += d));
      res.on("end", () => {
        try { resolve({ status: res.statusCode, body: JSON.parse(buf) }); }
        catch { resolve({ status: res.statusCode, body: buf }); }
      });
    });
    req.on("error", reject);
    if (data) req.write(data);
    req.end();
  });
}

// ── Auto-discover which Docker network this manager is on ────────────────────
async function getMyNetworks() {
  try {
    const hostname = require("os").hostname();
    const r = await dockerRequest("GET", `/containers/${hostname}/json`);
    if (r.status === 200 && r.body.NetworkSettings && r.body.NetworkSettings.Networks) {
      return Object.keys(r.body.NetworkSettings.Networks);
    }
  } catch {}
  return ["cn_project_paknet", "bridge"];
}

// ── Find a free host port ────────────────────────────────────────────────────
async function findFreePort(start = 4000) {
  try {
    const r = await dockerRequest("GET", "/containers/json?all=0");
    const used = new Set();
    if (Array.isArray(r.body)) {
      r.body.forEach((c) => {
        (c.Ports || []).forEach((p) => { if (p.PublicPort) used.add(p.PublicPort); });
      });
    }
    for (let p = start; p < 6000; p++) if (!used.has(p)) return p;
  } catch {}
  return start;
}

// ── Find a suitable image name ───────────────────────────────────────────────
async function findImage(cityCode) {
  // Try city-specific first, then fall back to any available cn_project image
  const prefixes = [`cn_project-${cityCode}`, `cn_project_${cityCode}`];
  const fallbacks = ["cn_project-lhr", "cn_project-isb", "cn_project-khi", "cn_project_lhr"];
  for (const img of [...prefixes, ...fallbacks]) {
    const r = await dockerRequest("GET", `/images/${encodeURIComponent(img + ":latest")}/json`);
    if (r.status === 200) { console.log(`[image] using: ${img}`); return img; }
    // also try without :latest tag
    const r2 = await dockerRequest("GET", `/images/${encodeURIComponent(img)}/json`);
    if (r2.status === 200) { console.log(`[image] using: ${img}`); return img; }
  }
  // Last resort: list all images and find one with cn_project in name
  const listRes = await dockerRequest("GET", "/images/json");
  if (Array.isArray(listRes.body)) {
    for (const img of listRes.body) {
      const tag = (img.RepoTags || [])[0] || "";
      if (tag.includes("cn_project")) { console.log(`[image] found: ${tag}`); return tag.split(":")[0]; }
    }
  }
  throw new Error("No cn_project image found. Run: docker-compose build first.");
}

// ── Spawn container via Docker API ───────────────────────────────────────────
async function spawnContainer({ type, cityCode, containerName, serverName }) {
  const port = await findFreePort(4000 + Object.keys(managedContainers).length * 5);
  const image = await findImage(cityCode);
  const networks = await getMyNetworks();
  const networkName = networks[0]; // use the same network as this manager

  console.log(`[spawn] image=${image} network=${networkName} port=${port}`);

  const createBody = {
    Image: image,
    Env: [
      `SERVER_NAME=${serverName || cityCode.toUpperCase() + " Server"}`,
      `CITY_CODE=${cityCode}`,
    ],
    ExposedPorts: { "3000/tcp": {} },
    HostConfig: {
      PortBindings: { "3000/tcp": [{ HostPort: String(port) }] },
      NetworkMode: networkName,
    },
  };

  const createRes = await dockerRequest(
    "POST",
    `/containers/create?name=${encodeURIComponent(containerName)}`,
    createBody
  );

  if (createRes.status !== 201) {
    const msg = (createRes.body && createRes.body.message) || JSON.stringify(createRes.body);
    throw new Error(`Create failed (HTTP ${createRes.status}): ${msg}`);
  }

  const id = createRes.body.Id;

  const startRes = await dockerRequest("POST", `/containers/${id}/start`, {});
  if (startRes.status !== 204) {
    const msg = (startRes.body && startRes.body.message) || JSON.stringify(startRes.body);
    throw new Error(`Start failed (HTTP ${startRes.status}): ${msg}`);
  }

  managedContainers[containerName] = { type, cityCode, port, id };
  console.log(`[spawn] OK: ${containerName} id=${id.slice(0, 12)} port=${port}`);
  return { port, containerId: id, image, network: networkName };
}

// ── Remove container ─────────────────────────────────────────────────────────
async function removeContainer(containerName) {
  const entry = managedContainers[containerName];
  const target = entry ? entry.id : containerName;
  try {
    const r = await dockerRequest("DELETE", `/containers/${target}?force=true`);
    console.log(`[remove] ${containerName} status=${r.status}`);
  } catch (e) {
    console.error(`[remove] error: ${e.message}`);
  }
  delete managedContainers[containerName];
}

// ── HTTP helpers ─────────────────────────────────────────────────────────────
function respondJSON(res, status, obj) {
  res.writeHead(status, {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
  });
  res.end(JSON.stringify(obj));
}

function parseBody(req) {
  return new Promise((resolve) => {
    let body = "";
    req.on("data", (d) => (body += d));
    req.on("end", () => { try { resolve(JSON.parse(body || "{}")); } catch { resolve({}); } });
  });
}

// ── HTTP server ──────────────────────────────────────────────────────────────
const server = http.createServer(async (req, res) => {
  if (req.method === "OPTIONS") {
    res.writeHead(204, {
      "Access-Control-Allow-Origin": "*",
      "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
      "Access-Control-Allow-Headers": "Content-Type",
    });
    res.end();
    return;
  }

  const url = req.url.split("?")[0];

  if (req.method === "GET" && url === "/status") {
    respondJSON(res, 200, { containers: managedContainers, count: Object.keys(managedContainers).length });
    return;
  }

  if (req.method === "POST" && url === "/spawn") {
    const body = await parseBody(req);
    const { type, cityCode, containerName, serverName } = body;
    if (!type || !cityCode || !containerName)
      return respondJSON(res, 400, { error: "Missing required fields: type, cityCode, containerName" });
    if (managedContainers[containerName])
      return respondJSON(res, 200, { ok: true, alreadyExists: true, ...managedContainers[containerName] });
    try {
      const result = await spawnContainer({ type, cityCode, containerName, serverName });
      respondJSON(res, 200, { ok: true, ...result });
    } catch (e) {
      console.error("[spawn] error:", e.message);
      respondJSON(res, 500, { ok: false, error: e.message });
    }
    return;
  }

  if (req.method === "POST" && url === "/remove") {
    const body = await parseBody(req);
    const { containerName } = body;
    if (!containerName) return respondJSON(res, 400, { error: "Missing containerName" });
    await removeContainer(containerName);
    respondJSON(res, 200, { ok: true });
    return;
  }

  respondJSON(res, 404, { error: "Not found" });
});

server.listen(3001, "0.0.0.0", async () => {
  console.log("SmartNet Manager on port 3001 (Docker socket API)");
  // On startup, log discovered networks and images
  try {
    const nets = await getMyNetworks();
    console.log(`[init] My networks: ${nets.join(", ")}`);
    const listRes = await dockerRequest("GET", "/images/json");
    const imgs = (listRes.body || []).flatMap(i => i.RepoTags || []).filter(t => t.includes("cn_project"));
    console.log(`[init] Available cn_project images: ${imgs.join(", ") || "none found"}`);
  } catch (e) {
    console.error("[init] Docker socket error:", e.message);
  }
});
