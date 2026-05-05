const http = require("http");
const os = require("os");

const serverName = process.env.SERVER_NAME || "Unknown Server";
const cityCode = process.env.CITY_CODE || "unk";

let requestCount = 0;
let activeWorkers = 0;

function burnCPU(durationMs) {
  const end = Date.now() + durationMs;
  let x = Math.random() + 1.0;
  let iterations = 0;
  while (Date.now() < end) {
    x = Math.sqrt(x * 999983.123456);
    x = Math.sin(x) * 1234.567 + Math.cos(x * 0.9876) * 765.432;
    x = Math.log(Math.abs(x) + 1.0);
    x = (x * 48271.0) % 2147483647.0;
    x = Math.abs(Math.tan(x * 0.0001)) + 0.001;
    if (x > 1e6) x = x % 999983.0;
    iterations++;
  }
  return { iterations, checksum: x };
}

function handleStats(res) {
  res.writeHead(200, {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
  });
  res.end(JSON.stringify({
    server: serverName,
    city: cityCode,
    requestCount,
    activeWorkers,
    uptime: Math.floor(process.uptime()),
    cpuCores: os.cpus().length,
    status: "ok",
  }));
}

function handleRequest(res) {
  requestCount++;
  activeWorkers++;
  const t0 = Date.now();
  const burn = burnCPU(3000);
  const elapsed = Date.now() - t0;
  activeWorkers--;
  res.writeHead(200, {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
  });
  res.end(JSON.stringify({
    server: serverName,
    city: cityCode,
    requestCount,
    burnMs: elapsed,
    iterations: burn.iterations,
    timestamp: new Date().toISOString(),
    status: "ok",
  }));
}

const server = http.createServer((req, res) => {
  if (req.method === "OPTIONS") {
    res.writeHead(204, {
      "Access-Control-Allow-Origin": "*",
      "Access-Control-Allow-Methods": "GET,OPTIONS",
      "Access-Control-Allow-Headers": "Content-Type",
    });
    res.end();
    return;
  }

  // Nginx proxy_pass strips the location prefix, so server always gets:
  //   /        → from /citycode/ route  (CPU burn)
  //   /stats   → from /citycode/stats route (lightweight)
  // But just in case any prefix leaks through, strip it:
  let url = req.url.split("?")[0];
  url = url.replace(/^(\/[a-z]{2,4})?(\/stats)$/, "/stats");
  url = url.replace(/^\/[a-z]{2,4}\//, "/");
  if (!url.startsWith("/")) url = "/" + url;

  console.log(`[${cityCode}] ${req.method} ${req.url} → normalized: ${url}`);

  if (url === "/stats") return handleStats(res);

  // Everything else → CPU burn
  handleRequest(res);
});

server.listen(3000, () => {
  console.log(`[${cityCode.toUpperCase()}] ${serverName} — port 3000`);
  console.log(`  /stats → lightweight, no burn`);
  console.log(`  /      → 3s CPU burn`);
});