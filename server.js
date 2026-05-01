const http = require("http");

const serverName = process.env.SERVER_NAME || "Unknown Server";

const server = http.createServer((req, res) => {
    res.end(`Response from ${serverName}`);
});

server.listen(3000, () => {
    console.log(`${serverName} running on port 3000`);
});