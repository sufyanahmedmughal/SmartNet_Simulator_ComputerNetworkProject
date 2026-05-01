const http = require("http");

const serverName = process.env.SERVER_NAME || "Unknown Server";
const cityCode = process.env.CITY_CODE || "unk";

let requestCount = 0;

const server = http.createServer((req, res) => {
  res.setHeader("Access-Control-Allow-Origin", "*");
  res.setHeader("Content-Type", "application/json");

  requestCount++;

  const response = {
    server: serverName,
    city: cityCode,
    requestCount,
    timestamp: new Date().toISOString(),
    status: "ok",
  };

  res.end(JSON.stringify(response));
});

server.listen(3000, () => {
  console.log(`${serverName} (${cityCode}) running on port 3000`);
});