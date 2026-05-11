"""
PakNet — Flask Backend
======================
Real NGINX load balancing via file-based config management.

Flow:
  User request → Dijkstra finds nearest LB container
               → Flask rewrites nginx.conf on disk
               → Reloads NGINX via "docker exec lb nginx -s reload"
               → Sends HTTP request to NGINX host port
               → NGINX does native round-robin across all server IPs
               → X-Upstream-Server header tells us which server was picked
               → CPU burn runs on that exact container (original logic preserved)
"""

import os
import re
import time
import heapq
import threading
import subprocess

import requests as req_lib
from flask import Flask, jsonify, request
from flask_cors import CORS
import docker

app = Flask(__name__)
CORS(app)

client = docker.from_env()

# =============================================================
# CONFIG — can be overridden via environment variables
# =============================================================
NGINX_CONF_PATH    = os.environ.get("NGINX_CONF_PATH",    "./nginx/nginx.conf")
NGINX_CONTAINER    = os.environ.get("NGINX_CONTAINER_NAME", "lb_isb")
COMPOSE_PATH       = os.environ.get("COMPOSE_PATH",        "./docker-compose.yml")

# =============================================================
# PAKISTAN CITY DATA
# =============================================================
PAKISTAN_CITIES = {
    "Karachi":     {"lat": 24.8607, "lng": 67.0011},
    "Lahore":      {"lat": 31.5497, "lng": 74.3436},
    "Islamabad":   {"lat": 33.6844, "lng": 73.0479},
    "Rawalpindi":  {"lat": 33.5651, "lng": 73.0169},
    "Peshawar":    {"lat": 34.0151, "lng": 71.5249},
    "Quetta":      {"lat": 30.1798, "lng": 66.9750},
    "Multan":      {"lat": 30.1575, "lng": 71.5249},
    "Faisalabad":  {"lat": 31.4504, "lng": 73.1350},
    "Hyderabad":   {"lat": 25.3960, "lng": 68.3578},
    "Sukkur":      {"lat": 27.7052, "lng": 68.8574},
}

CITY_GRAPH = {
    "Karachi":    {"Hyderabad": 163, "Sukkur": 473, "Quetta": 683},
    "Hyderabad":  {"Karachi": 163, "Sukkur": 320, "Multan": 620},
    "Sukkur":     {"Hyderabad": 320, "Karachi": 473, "Quetta": 540, "Multan": 390},
    "Quetta":     {"Karachi": 683, "Sukkur": 540, "Multan": 610},
    "Multan":     {"Sukkur": 390, "Quetta": 610, "Hyderabad": 620, "Faisalabad": 330, "Lahore": 340},
    "Faisalabad": {"Multan": 330, "Lahore": 128, "Islamabad": 290, "Rawalpindi": 280},
    "Lahore":     {"Multan": 340, "Faisalabad": 128, "Islamabad": 375, "Rawalpindi": 370},
    "Islamabad":  {"Lahore": 375, "Faisalabad": 290, "Rawalpindi": 14, "Peshawar": 170},
    "Rawalpindi": {"Islamabad": 14, "Faisalabad": 280, "Lahore": 370, "Peshawar": 175},
    "Peshawar":   {"Islamabad": 170, "Rawalpindi": 175},
}

CITY_ALIASES = {
    "isb": "Islamabad", "islamabad": "Islamabad",
    "lhr": "Lahore",    "lahore": "Lahore",    "lah": "Lahore",
    "khi": "Karachi",   "karachi": "Karachi",
    "rwp": "Rawalpindi","rawalpindi": "Rawalpindi", "pindi": "Rawalpindi",
    "pew": "Peshawar",  "peshawar": "Peshawar",
    "qta": "Quetta",    "quetta": "Quetta",
    "mux": "Multan",    "multan": "Multan",
    "lyp": "Faisalabad","faisalabad": "Faisalabad", "fsd": "Faisalabad",
    "hyd": "Hyderabad", "hyderabad": "Hyderabad",
    "skz": "Sukkur",    "sukkur": "Sukkur",
}


def detect_city(name: str):
    lo = name.lower()
    for alias, city in CITY_ALIASES.items():
        if alias in lo:
            return city
    return None


def detect_type(name: str):
    lo = name.lower()
    if any(k in lo for k in ("nginx", "-lb", "_lb", "lb_", "lb-", "loadbalancer", "load-balancer")):
        return "lb"
    return "server"


# =============================================================
# IN-MEMORY TOPOLOGY
# =============================================================
topology = {"nodes": {}, "users": {}}
node_counter = [0]
user_counter = [0]


# =============================================================
# DOCKER-COMPOSE.YML AUTO-UPDATE
# =============================================================
def update_docker_compose(name: str, node_type: str) -> bool:
    """
    Appends a new service block to docker-compose.yml when a node
    is created via the UI. No-ops silently if file is not accessible
    (e.g. Flask is inside Docker without the file mounted).
    """
    if not os.path.exists(COMPOSE_PATH):
        print(f"[compose] {COMPOSE_PATH} not found — skipping update")
        return False
    try:
        with open(COMPOSE_PATH, "r") as f:
            content = f.read()

        # Don't add duplicates
        if f"container_name: {name}" in content:
            return True

        if node_type == "server":
            new_block = (
                f"\n  {name}:\n"
                f"    image: python:3.11-slim\n"
                f"    container_name: {name}\n"
                f"    networks:\n"
                f"      - paknet\n"
                f"    command: python3 -m http.server 80\n"
                f"    restart: unless-stopped\n"
            )
        elif node_type == "lb":
            host_port = _find_free_compose_port(content)
            new_block = (
                f"\n  {name}:\n"
                f"    image: nginx:alpine\n"
                f"    container_name: {name}\n"
                f"    networks:\n"
                f"      - paknet\n"
                f"    ports:\n"
                f"      - \"{host_port}:80\"\n"
                f"    volumes:\n"
                f"      - ./nginx/nginx.conf:/etc/nginx/nginx.conf:rw\n"
                f"      - ./nginx/logs:/var/log/nginx\n"
                f"    restart: unless-stopped\n"
            )
        else:
            return True  # city nodes are virtual, nothing to add

        # Insert before the Flask API service block
        anchor = "  # ── Flask API backend"
        if anchor in content:
            content = content.replace(anchor, new_block + anchor, 1)
        else:
            content = content.rstrip("\n") + new_block

        with open(COMPOSE_PATH, "w") as f:
            f.write(content)
        print(f"[compose] Added {node_type} '{name}' to docker-compose.yml")
        return True
    except Exception as exc:
        print(f"[compose] Failed to update docker-compose.yml: {exc}")
        return False


def _find_free_compose_port(content: str) -> int:
    """Find a host port not already used in docker-compose.yml."""
    import re
    used = set(int(m) for m in re.findall(r'"(\d+):80"', content))
    port = 8081
    while port in used:
        port += 1
    return port


def remove_from_docker_compose(name: str) -> bool:
    """Remove a service block from docker-compose.yml by container name."""
    if not os.path.exists(COMPOSE_PATH):
        return False
    try:
        with open(COMPOSE_PATH, "r") as f:
            lines = f.readlines()

        out, skip, depth = [], False, 0
        for i, line in enumerate(lines):
            stripped = line.lstrip()
            indent = len(line) - len(stripped)

            if not skip:
                # Detect start of the service block we want to remove
                if stripped.startswith(f"{name}:") and indent == 2:
                    skip = True
                    depth = indent
                    continue
                out.append(line)
            else:
                # Keep skipping until we hit another top-level service (indent==2, not blank)
                if stripped and indent <= depth and not stripped.startswith("#"):
                    skip = False
                    out.append(line)

        with open(COMPOSE_PATH, "w") as f:
            f.writelines(out)
        print(f"[compose] Removed '{name}' from docker-compose.yml")
        return True
    except Exception as exc:
        print(f"[compose] Failed to remove from docker-compose.yml: {exc}")
        return False



# =============================================================
# DIJKSTRA — find nearest LB node from source city
# =============================================================
def dijkstra_nearest_lb(source_city: str):
    lb_nodes = [
        (n["city"], nid)
        for nid, n in topology["nodes"].items()
        if n["type"] == "lb" and n["city"] in CITY_GRAPH
    ]
    if not lb_nodes:
        return None, None, []

    dist = {c: float("inf") for c in CITY_GRAPH}
    prev = {c: None for c in CITY_GRAPH}
    dist[source_city] = 0
    pq = [(0, source_city)]

    while pq:
        d, u = heapq.heappop(pq)
        if d > dist[u]:
            continue
        for v, w in CITY_GRAPH.get(u, {}).items():
            nd = d + w
            if nd < dist[v]:
                dist[v] = nd
                prev[v] = u
                heapq.heappush(pq, (nd, v))

    best_city = best_nid = None
    best_dist = float("inf")
    for city, nid in lb_nodes:
        if dist.get(city, float("inf")) < best_dist:
            best_dist = dist[city]
            best_city = city
            best_nid = nid

    if not best_city:
        return None, None, []

    path, cur = [], best_city
    while cur:
        path.append(cur)
        cur = prev[cur]
    path.reverse()
    return best_nid, best_dist, path


# =============================================================
# NGINX CONFIG — file-based, real disk writes
# =============================================================

def get_server_ips() -> list[dict]:
    """
    Returns list of {id, name, city, ip} for every server node
    that has a running Docker container with a Docker network IP.
    """
    result = []
    for nid, n in topology["nodes"].items():
        if n["type"] != "server" or not n.get("container_id"):
            continue
        try:
            c = client.containers.get(n["container_id"])
            networks = c.attrs["NetworkSettings"]["Networks"]
            ip = None
            for net_data in networks.values():
                if net_data.get("IPAddress"):
                    ip = net_data["IPAddress"]
                    break
            if ip:
                result.append({"id": nid, "name": n["name"], "city": n["city"], "ip": ip})
        except Exception as exc:
            print(f"[nginx] IP lookup failed for {n['name']}: {exc}")
    return result


def build_upstream_block(servers: list[dict]) -> str:
    """
    Generates the upstream{} section.
    Empty servers → dummy entry so NGINX doesn't crash on reload.
    """
    if not servers:
        return "    upstream backend {\n        server 127.0.0.1:1;   # dummy — no servers yet\n    }\n"

    lines = ["    upstream backend {",
             "        # NGINX native round-robin — managed by PakNet backend"]
    for s in servers:
        lines.append(f"        server {s['ip']}:80;   # {s['name']} ({s['city']})")
    lines.append("    }")
    return "\n".join(lines) + "\n"


def rewrite_nginx_conf(servers: list[dict]) -> tuple[bool, str]:
    """
    Reads nginx.conf from disk, replaces the upstream backend { ... } block
    with freshly computed one, writes back to disk.
    Returns (success, message).
    """
    conf_path = NGINX_CONF_PATH
    try:
        # Ensure parent directory + file are writable
        os.makedirs(os.path.dirname(os.path.abspath(conf_path)), exist_ok=True)

        if os.path.exists(conf_path):
            with open(conf_path, "r") as f:
                content = f.read()
        else:
            content = _DEFAULT_NGINX_CONF

        new_upstream = build_upstream_block(servers)

        # Replace everything between "upstream backend {" and its closing "}"
        pattern = r"(\s*upstream\s+backend\s*\{)[^}]*(\})"
        new_content = re.sub(pattern, "\n" + new_upstream, content, flags=re.DOTALL)

        if new_content == content and "upstream backend" not in content:
            # File doesn't have the upstream block yet — append it inside http{}
            new_content = content.replace(
                "http {", "http {\n" + new_upstream, 1
            )

        with open(conf_path, "w") as f:
            f.write(new_content)

        server_names = [s["name"] for s in servers]
        return True, f"nginx.conf written with {len(servers)} servers: {server_names}"

    except Exception as exc:
        return False, str(exc)


def reload_nginx_container(lb_node: dict) -> tuple[bool, str]:
    """
    Runs 'nginx -t && nginx -s reload' inside the LB Docker container.
    Works whether we're in Docker Compose or running bare Docker.
    """
    cid = lb_node.get("container_id")
    if not cid:
        return False, "LB node has no container_id"
    try:
        c = client.containers.get(cid)

        # Test config first
        test = c.exec_run("nginx -t", stdout=True, stderr=True)
        if test.exit_code != 0:
            return False, f"nginx -t FAILED: {test.output.decode(errors='replace')}"

        # Hot reload — zero downtime
        rel = c.exec_run("nginx -s reload", stdout=True, stderr=True)
        if rel.exit_code != 0:
            return False, f"nginx -s reload FAILED: {rel.output.decode(errors='replace')}"

        return True, "nginx reloaded successfully"
    except Exception as exc:
        return False, str(exc)


def sync_nginx_for_all_lbs() -> list[dict]:
    """
    Recompute server IPs, rewrite nginx.conf, reload every LB container.
    Called after any add/remove server operation.
    """
    servers = get_server_ips()
    write_ok, write_msg = rewrite_nginx_conf(servers)
    results = [{"step": "write_conf", "ok": write_ok, "msg": write_msg}]

    for nid, n in topology["nodes"].items():
        if n["type"] != "lb":
            continue
        rel_ok, rel_msg = reload_nginx_container(n)
        n["upstream_servers"] = [s["name"] for s in servers]
        results.append({"lb": n["name"], "ok": rel_ok, "msg": rel_msg})

    return results


def get_lb_host_port(lb_node: dict):
    """Returns the host-mapped port for display purposes only."""
    cid = lb_node.get("container_id")
    if not cid:
        return None
    try:
        c = client.containers.get(cid)
        ports = c.attrs["NetworkSettings"]["Ports"]
        entries = ports.get("80/tcp") or []
        if entries:
            return int(entries[0]["HostPort"])
    except Exception:
        pass
    return None


def get_lb_internal_url(lb_node: dict) -> str | None:
    """
    Returns a URL reachable by Flask → NGINX using the container's
    internal Docker network IP (port 80).
    Works whether Flask is inside Docker or running locally.
    Falls back to localhost:host_port if no internal IP found.
    """
    cid = lb_node.get("container_id")
    if not cid:
        return None
    try:
        c = client.containers.get(cid)
        # Try internal Docker network IP first (works inside Docker)
        networks = c.attrs["NetworkSettings"]["Networks"]
        for net_data in networks.values():
            ip = net_data.get("IPAddress")
            if ip:
                return f"http://{ip}:80"
        # Fallback: host-mapped port (works when Flask runs locally)
        ports = c.attrs["NetworkSettings"]["Ports"]
        entries = ports.get("80/tcp") or []
        if entries:
            return f"http://localhost:{entries[0]['HostPort']}"
    except Exception:
        pass
    return None


# =============================================================
# DEFAULT nginx.conf (used if file doesn't exist on disk yet)
# =============================================================
_DEFAULT_NGINX_CONF = """\
worker_processes auto;
error_log /var/log/nginx/error.log warn;

events { worker_connections 1024; }

http {
    log_format uplog '$remote_addr -> upstream:[$upstream_addr] [$time_local] "$request" $status';
    access_log /var/log/nginx/access.log uplog;

    upstream backend {
        server 127.0.0.1:1;   # dummy placeholder
    }

    server {
        listen 80;
        server_name _;

        location / {
            proxy_pass         http://backend;
            proxy_http_version 1.1;
            proxy_set_header   Host            $host;
            proxy_set_header   X-Real-IP       $remote_addr;
            proxy_set_header   X-Forwarded-For $proxy_add_x_forwarded_for;
            add_header         X-Upstream-Server $upstream_addr always;
            proxy_connect_timeout 3s;
            proxy_read_timeout    10s;
        }

        location /nginx_status { stub_status on; allow all; }
        location /health { return 200 "nginx-ok\\n"; add_header Content-Type text/plain; }
    }
}
"""


# =============================================================
# CPU LOAD — ORIGINAL LOGIC PRESERVED EXACTLY
# =============================================================
def run_cpu_load(container_id: str, sec: int = 4):
    c = client.containers.get(container_id)
    c.exec_run("pkill -f cpu_load.sh", stderr=False, stdout=False)
    script = f"""cat << 'EOF' > /cpu_load.sh
end=$(( $(date +%s) + {sec} ))
while [ $(date +%s) -lt $end ]; do
    start=$(date +%s%N)
    while [ $(($(date +%s%N) - start)) -lt 60000000 ]; do
        :
    done
    sleep 0.04
done
EOF
chmod +x /cpu_load.sh
/bin/sh /cpu_load.sh"""
    c.exec_run(script, detach=True)


# =============================================================
# ROUTES — Cities
# =============================================================
@app.route("/cities", methods=["GET"])
def get_cities():
    return jsonify({
        "cities": list(PAKISTAN_CITIES.keys()),
        "coords": PAKISTAN_CITIES,
        "graph":  CITY_GRAPH,
    })


# =============================================================
# ROUTES — Topology Nodes
# =============================================================
@app.route("/topology/nodes", methods=["GET"])
def get_nodes():
    return jsonify(list(topology["nodes"].values()))


@app.route("/topology/sync-containers", methods=["POST"])
def sync_containers():
    """
    Scan all Docker containers, auto-detect city+type from name,
    register them in topology, then rewrite nginx.conf + reload.
    """
    existing_cids = {n["container_id"] for n in topology["nodes"].values() if n.get("container_id")}
    added, skipped = [], []

    for c in client.containers.list(all=True):
        if c.id in existing_cids:
            skipped.append(c.name)
            continue
        city = detect_city(c.name)
        if not city:
            skipped.append(f"{c.name} (no city alias in name)")
            continue
        ntype = detect_type(c.name)

        # Auto-create city virtual node if missing
        if not any(n["city"] == city and n["type"] == "city" for n in topology["nodes"].values()):
            node_counter[0] += 1
            cid = f"node_{node_counter[0]}"
            topology["nodes"][cid] = {
                "id": cid, "city": city, "type": "city", "name": city,
                "container_id": None, "status": "virtual", "upstream_servers": [],
            }

        node_counter[0] += 1
        nid = f"node_{node_counter[0]}"
        node = {
            "id": nid, "city": city, "type": ntype,
            "name": c.name, "container_id": c.id,
            "status": c.status, "upstream_servers": [],
        }
        topology["nodes"][nid] = node
        added.append(node)

    nginx_results = sync_nginx_for_all_lbs()
    return jsonify({"added": added, "skipped": skipped, "nginx": nginx_results})


@app.route("/topology/add-node", methods=["POST"])
def add_node():
    data      = request.json
    city      = data.get("city")
    node_type = data.get("type")
    name      = data.get("name", "").strip() or None

    if city not in PAKISTAN_CITIES:
        return jsonify({"error": "Unknown city"}), 400

    node_counter[0] += 1
    nid        = f"node_{node_counter[0]}"
    auto_name  = name or f"{city.lower()[:3]}-{node_type}-{node_counter[0]}"
    container_id = None

    if node_type == "server":
        try:
            container = client.containers.run(
                "python:3.11-slim", name=auto_name, detach=True,
                command=f'python3 -c "import http.server, os; os.chdir(\\"/tmp\\"); http.server.HTTPServer((\\"\\", 80), http.server.SimpleHTTPRequestHandler).serve_forever()"',
                network="paknet",
            )
            container_id = container.id
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500

    elif node_type == "lb":
        try:
            container = client.containers.run(
                "nginx:alpine", name=auto_name, detach=True,
                ports={"80/tcp": None},
                volumes={
                    os.path.abspath(NGINX_CONF_PATH): {
                        "bind": "/etc/nginx/nginx.conf",
                        "mode": "rw",
                    }
                },
                network="paknet",
            )
            container_id = container.id
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500

    node = {
        "id": nid, "city": city, "type": node_type,
        "name": auto_name, "container_id": container_id,
        "status": "running" if container_id else "virtual",
        "upstream_servers": [],
    }
    topology["nodes"][nid] = node

    # Auto-update docker-compose.yml
    if container_id:
        update_docker_compose(auto_name, node_type)

    # Rebuild nginx.conf whenever servers change
    nginx_results = sync_nginx_for_all_lbs()
    node["nginx"] = nginx_results
    return jsonify(node)


@app.route("/topology/remove-node", methods=["POST"])
def remove_node():
    nid  = request.json.get("id")
    node = topology["nodes"].get(nid)
    if not node:
        return jsonify({"error": "Not found"}), 404

    if node.get("container_id"):
        try:
            c = client.containers.get(node["container_id"])
            c.stop()
            c.remove()
        except Exception:
            pass
        # Remove from docker-compose.yml too
        remove_from_docker_compose(node["name"])

    del topology["nodes"][nid]

    # Rebuild nginx.conf after removal
    nginx_results = sync_nginx_for_all_lbs()
    return jsonify({"message": "Removed", "nginx": nginx_results})


# =============================================================
# ROUTES — NGINX manual reload
# =============================================================
@app.route("/topology/reload-lb", methods=["POST"])
def reload_lb():
    """Force rewrite nginx.conf + reload all LB containers."""
    results = sync_nginx_for_all_lbs()
    servers  = get_server_ips()
    return jsonify({
        "results":       results,
        "upstream_pool": [s["name"] for s in servers],
        "conf_path":     os.path.abspath(NGINX_CONF_PATH),
    })


@app.route("/topology/lb-status", methods=["GET"])
def lb_status():
    result = []
    for n in topology["nodes"].values():
        if n["type"] == "lb":
            result.append({
                "lb":               n["name"],
                "city":             n["city"],
                "host_port":        get_lb_host_port(n),
                "upstream_servers": n.get("upstream_servers", []),
                "conf_path":        os.path.abspath(NGINX_CONF_PATH),
            })
    return jsonify(result)


@app.route("/topology/nginx-conf", methods=["GET"])
def view_nginx_conf():
    """Return current nginx.conf content for debugging."""
    try:
        with open(NGINX_CONF_PATH, "r") as f:
            return f.read(), 200, {"Content-Type": "text/plain"}
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# =============================================================
# ROUTES — Users
# =============================================================
@app.route("/topology/users", methods=["GET"])
def get_users():
    return jsonify(list(topology["users"].values()))


@app.route("/topology/add-user", methods=["POST"])
def add_user():
    data = request.json
    city = data.get("city")
    name = data.get("name", f"User-{user_counter[0]+1}")

    if city not in PAKISTAN_CITIES:
        return jsonify({"error": "Unknown city"}), 400
    if not any(n["city"] == city for n in topology["nodes"].values()):
        return jsonify({"error": "City not in topology yet — add a node for this city first"}), 400

    user_counter[0] += 1
    uid  = f"user_{user_counter[0]}"
    user = {"id": uid, "name": name, "city": city}
    topology["users"][uid] = user
    return jsonify(user)


# =============================================================
# ROUTES — Send Request (Dijkstra → NGINX → CPU burn)
# =============================================================
@app.route("/topology/send-request", methods=["POST"])
def send_request():
    data    = request.json
    user_id = data.get("user_id")
    sec     = int(data.get("sec", 4))

    user = topology["users"].get(user_id)
    if not user:
        return jsonify({"error": "User not found"}), 404

    # ── Step 1: Dijkstra → nearest LB ────────────────────────
    lb_nid, distance, path = dijkstra_nearest_lb(user["city"])
    if not lb_nid:
        return jsonify({"error": "No LB nodes in topology"}), 400
    lb_node = topology["nodes"][lb_nid]

    # ── Step 2: Ensure nginx.conf is up-to-date ──────────────
    sync_nginx_for_all_lbs()

    # ── Step 3: Get reachable URL for this LB ────────────────
    host_port = get_lb_host_port(lb_node)          # display only
    lb_url    = get_lb_internal_url(lb_node)       # actual connection
    if not lb_url:
        return jsonify({"error": f"LB '{lb_node['name']}' has no reachable address"}), 400

    # ── Step 4: Send REAL HTTP request to NGINX ───────────────
    # Use internal Docker IP so this works whether Flask is in Docker or local.
    # NGINX does the round-robin — we just read which server it picked.
    upstream_addr = "unknown"
    http_status   = None
    try:
        resp          = req_lib.get(f"{lb_url}/", timeout=5)
        upstream_addr = resp.headers.get("X-Upstream-Server", "unknown")
        http_status   = resp.status_code
        print(f"[nginx] Sent to {lb_url}/ → upstream: {upstream_addr}")
    except Exception as exc:
        upstream_addr = f"error:{str(exc)[:80]}"
        print(f"[nginx] Request to {lb_url}/ FAILED: {exc}")

    # ── Step 5: Match NGINX-picked IP back to topology node ──
    servers     = get_server_ips()
    server_node = None
    for s in servers:
        # upstream_addr may look like "172.18.0.3:80"
        if s["ip"] in upstream_addr:
            server_node = topology["nodes"].get(s["id"])
            break

    # ── Step 6: CPU burn on server NGINX selected ─────────────
    # Original cpu burn logic preserved exactly
    burned_on = None
    burn_error = None

    if server_node and server_node.get("container_id"):
        try:
            run_cpu_load(server_node["container_id"], sec)
            burned_on = server_node["name"]
        except Exception as exc:
            burn_error = str(exc)
    else:
        # Fallback: if IP match failed, pick first available server
        fallbacks = [n for n in topology["nodes"].values()
                     if n["type"] == "server" and n.get("container_id")]
        if fallbacks:
            server_node = fallbacks[0]
            try:
                run_cpu_load(server_node["container_id"], sec)
                burned_on = server_node["name"] + " (IP-match fallback)"
            except Exception as exc:
                burn_error = str(exc)

    return jsonify({
        "message":        "Request routed via real NGINX round-robin",
        "user":           user,
        "path":           path,
        "distance_km":    distance,
        "lb": {
            "id":        lb_nid,
            "name":      lb_node["name"],
            "city":      lb_node["city"],
            "host_port": host_port,
        },
        "nginx_http_status":     http_status,
        "nginx_upstream_picked": upstream_addr,
        "server": {
            "id":   server_node["id"]   if server_node else "unknown",
            "name": server_node["name"] if server_node else "unknown",
            "city": server_node["city"] if server_node else "unknown",
        },
        "cpu_burned_on":  burned_on,
        "burn_error":     burn_error,
        "upstream_pool":  [s["name"] for s in servers],
    })


# =============================================================
# ROUTES — Raw container stats (original endpoints preserved)
# =============================================================
@app.route("/containers", methods=["GET"])
def containers():
    result = []
    for c in client.containers.list(all=True):
        try:
            s         = c.stats(stream=False)
            cpu_delta = (s["cpu_stats"]["cpu_usage"]["total_usage"] -
                         s["precpu_stats"]["cpu_usage"]["total_usage"])
            mem_usage = s["memory_stats"]["usage"]
            stats     = {"cpu": cpu_delta, "memory": mem_usage}
        except Exception:
            stats = {"cpu": 0, "memory": 0}
        result.append({"id": c.id, "name": c.name, "status": c.status, "stats": stats})
    return jsonify(result)


@app.route("/add-server", methods=["POST"])
def add_server():
    name      = request.json.get("name", "server")
    container = client.containers.run(
        "python:3.11-slim", name=name, detach=True,
        command='python3 -c "import http.server, os; os.chdir(\"/tmp\"); http.server.HTTPServer((\"\", 80), http.server.SimpleHTTPRequestHandler).serve_forever()"',
        network="paknet",
    )
    return jsonify({"message": "Server Created", "id": container.id})


@app.route("/delete-server", methods=["POST"])
def delete_server():
    cid = request.json.get("id")
    c   = client.containers.get(cid)
    c.stop(); c.remove()
    return jsonify({"message": "Server Deleted"})


@app.route("/load", methods=["POST"])
def load():
    """Original CPU burst endpoint — logic preserved exactly."""
    data = request.json
    cid  = data.get("id")
    sec  = int(data.get("sec", 4))

    c = client.containers.get(cid)
    c.exec_run("pkill -f cpu_load.sh", stderr=False, stdout=False)

    script = f"""
cat << 'EOF' > /cpu_load.sh
end=$(( $(date +%s) + {sec} ))
while [ $(date +%s) -lt $end ]; do
    start=$(date +%s%N)
    while [ $(($(date +%s%N) - start)) -lt 60000000 ]; do
        :
    done
    sleep 0.04
done
EOF
chmod +x /cpu_load.sh
/bin/sh /cpu_load.sh
"""
    c.exec_run(script, detach=True)
    return jsonify({"message": f"Stable ~60% load running for {sec}s on {cid[:12]}"})


# =============================================================
# AUTO MONITOR — restart crashed containers
# =============================================================
def monitor():
    while True:
        for c in client.containers.list():
            try:
                if c.status != "running":
                    print(f"[monitor] Restarting {c.name}")
                    c.restart()
            except Exception:
                pass
        time.sleep(10)


threading.Thread(target=monitor, daemon=True).start()

if __name__ == "__main__":
    print(f"[startup] NGINX conf path : {os.path.abspath(NGINX_CONF_PATH)}")
    print(f"[startup] NGINX container : {NGINX_CONTAINER}")
    app.run(host="0.0.0.0", port=5000, debug=True, use_reloader=False)