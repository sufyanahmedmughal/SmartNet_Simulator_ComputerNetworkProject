"""
SmartNet Manager API (Python)
==============================
Run this on the HOST machine (CMD/PowerShell), NOT inside Docker.

  pip install flask docker pyyaml
  python manager_api.py

Endpoints:
  POST /spawn   { type, cityCode, serverName }
  POST /remove  { containerName }
  GET  /status
  GET  /health

It will:
  1. Create a real Docker container with correct name (e.g. isb_server, lhr_lb)
  2. Append the new service to docker-compose.yml
  3. Update nginx.conf with new upstream and location blocks
  4. Reload nginx container
"""

import os, sys, time, json, threading, subprocess
from flask import Flask, request, jsonify
from flask_cors import CORS

# ── Try to import docker SDK ──────────────────────────────────────────────────
try:
    import docker
    docker_client = docker.from_env()
    DOCKER_AVAILABLE = True
    print("[init] Docker SDK connected")
except Exception as e:
    DOCKER_AVAILABLE = False
    print(f"[init] WARNING: Docker SDK not available: {e}")
    print("  Install: pip install docker")

# ── Try to import yaml ────────────────────────────────────────────────────────
try:
    import yaml
    YAML_AVAILABLE = True
except ImportError:
    YAML_AVAILABLE = False
    print("[init] WARNING: PyYAML not available. Install: pip install pyyaml")

# ── Path resolution ───────────────────────────────────────────────────────────
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
COMPOSE_FILE = os.path.join(SCRIPT_DIR, "docker-compose.yml")
NGINX_CONF   = os.path.join(SCRIPT_DIR, "nginx.conf")

# Docker network name — must match docker-compose.yml
DOCKER_NETWORK = "cn_project_paknet"

# Docker image to use for new containers (built by docker-compose build)
IMAGE_NAME = "cn_project-isb"   # will auto-detect the correct image

app = Flask(__name__)
CORS(app, resources={r"/*": {"origins": "*"}})

# Track containers we created (in-memory, restarting clears it)
managed = {}  # containerName -> { cityCode, type, port, id }

# ── Detect the right image name ───────────────────────────────────────────────
def detect_image():
    if not DOCKER_AVAILABLE:
        return "cn_project-isb"
    try:
        imgs = docker_client.images.list()
        for img in imgs:
            for tag in (img.tags or []):
                if "cn_project" in tag.lower():
                    name = tag.split(":")[0]
                    print(f"[image] Auto-detected: {name}")
                    return name
    except Exception as e:
        print(f"[image] Detection error: {e}")
    return "cn_project-isb"

DETECTED_IMAGE = detect_image()

# ── Find a free host port ──────────────────────────────────────────────────────
def find_free_port(start=4000):
    if not DOCKER_AVAILABLE:
        return start
    try:
        containers = docker_client.containers.list()
        used = set()
        for c in containers:
            for port_info in c.ports.values():
                if port_info:
                    for p in port_info:
                        used.add(int(p.get("HostPort", 0)))
        for p in range(start, 6000):
            if p not in used:
                return p
    except Exception as e:
        print(f"[port] Error: {e}")
    return start

# ── Docker container creation ──────────────────────────────────────────────────
def create_docker_container(city_code, type_, container_name, server_name, host_port):
    """
    Create and start a Docker container.
    Naming convention:
      server → {cityCode}_server   e.g. isb_server, pew_server
      lb     → {cityCode}_lb       e.g. isb_lb, pew_lb
    """
    if not DOCKER_AVAILABLE:
        raise Exception("Docker SDK not available. Install: pip install docker")

    image = DETECTED_IMAGE

    # Check if image exists, try fallbacks
    try:
        docker_client.images.get(image)
    except docker.errors.ImageNotFound:
        # Try other names
        for fallback in ["cn_project-lhr", "cn_project-khi", "cn_project_isb", "cn_project_lhr"]:
            try:
                docker_client.images.get(fallback)
                image = fallback
                print(f"[spawn] Using fallback image: {image}")
                break
            except:
                pass
        else:
            raise Exception(
                f"No cn_project image found. Run: docker-compose build\n"
                f"Then restart manager_api.py"
            )

    # Remove any existing container with same name
    try:
        old = docker_client.containers.get(container_name)
        old.remove(force=True)
        print(f"[spawn] Removed existing container: {container_name}")
    except docker.errors.NotFound:
        pass

    env = [
        f"SERVER_NAME={server_name}",
        f"CITY_CODE={city_code}",
    ]

    # For server type, bind host_port -> 3000
    ports = {}
    if type_ == "server":
        ports = {"3000/tcp": host_port}
    # LB type uses nginx internally, still expose 3000 for monitoring
    else:
        ports = {"3000/tcp": host_port}

    print(f"[spawn] Creating container: {container_name}")
    print(f"  image={image}, port={host_port}, network={DOCKER_NETWORK}")

    try:
        container = docker_client.containers.run(
            image=image,
            name=container_name,
            environment=env,
            ports=ports,
            network=DOCKER_NETWORK,
            detach=True,
        )
        print(f"[spawn] OK: {container_name} id={container.id[:12]}")
        return container
    except docker.errors.APIError as e:
        # If network not found, try without specifying network
        if "network" in str(e).lower():
            print(f"[spawn] Network {DOCKER_NETWORK} not found, trying without network spec...")
            container = docker_client.containers.run(
                image=image,
                name=container_name,
                environment=env,
                ports=ports,
                detach=True,
            )
            # Connect to network manually
            try:
                net = docker_client.networks.get(DOCKER_NETWORK)
                net.connect(container)
            except:
                pass
            return container
        raise

# ── Update docker-compose.yml ──────────────────────────────────────────────────
def update_compose_file(city_code, type_, container_name, server_name):
    """Add new service to docker-compose.yml"""
    if not os.path.exists(COMPOSE_FILE):
        print(f"[compose] File not found: {COMPOSE_FILE}")
        return False

    try:
        with open(COMPOSE_FILE, "r", encoding="utf-8") as f:
            content = f.read()

        # Service name = same as container_name without prefix (e.g. isb_server_2 -> isb_server_2)
        service_name = container_name

        # Check if already exists
        if f"container_name: {container_name}" in content:
            print(f"[compose] Service already exists: {container_name}")
            return True

        # Build new service block
        new_service = f"""
  # ── Dynamic: {server_name} ─────────────────────────────────────────────────
  {service_name}:
    build: .
    container_name: {container_name}
    environment:
      - SERVER_NAME={server_name}
      - CITY_CODE={city_code}
    expose:
      - "3000"
    networks:
      - paknet
"""
        # Insert before 'networks:' at root level
        if "\nnetworks:" in content:
            content = content.replace("\nnetworks:", new_service + "\nnetworks:", 1)
        else:
            content += new_service

        with open(COMPOSE_FILE, "w", encoding="utf-8") as f:
            f.write(content)

        print(f"[compose] Updated: added {service_name}")
        return True

    except Exception as e:
        print(f"[compose] Error: {e}")
        return False

# ── Remove from docker-compose.yml ────────────────────────────────────────────
def remove_from_compose(container_name):
    """Remove a dynamic service from docker-compose.yml"""
    if not os.path.exists(COMPOSE_FILE):
        return False
    try:
        with open(COMPOSE_FILE, "r", encoding="utf-8") as f:
            content = f.read()

        # Find the block for this container and remove it
        # Look for the comment block + service block
        import re
        # Pattern: from "  # ── Dynamic:" line until next "  something:" at same indent level
        pattern = rf"(\n  # ── Dynamic:.*?container_name: {re.escape(container_name)}.*?)(?=\n  \w|\n\nnetworks:|\Z)"
        # Simpler: just find from container_name backwards to the service def
        # and forward to the next service or networks section

        # Split by service blocks
        lines = content.split("\n")
        new_lines = []
        skip = False
        i = 0
        while i < len(lines):
            line = lines[i]
            # Detect start of our dynamic service block
            if f"# ── Dynamic: " in line:
                # peek ahead to see if this is our service
                block_lines = [line]
                j = i + 1
                while j < len(lines):
                    if lines[j].startswith("  ") or lines[j] == "":
                        block_lines.append(lines[j])
                        if f"container_name: {container_name}" in lines[j]:
                            skip = True
                        j += 1
                    else:
                        break
                if skip:
                    # Also collect the rest of this service block
                    while j < len(lines) and (lines[j].startswith("  ") or lines[j] == ""):
                        j += 1
                    i = j
                    skip = False
                    continue
                else:
                    new_lines.extend(block_lines)
                    i = j
                    continue
            new_lines.append(line)
            i += 1

        with open(COMPOSE_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join(new_lines))

        print(f"[compose] Removed: {container_name}")
        return True

    except Exception as e:
        print(f"[compose] Remove error: {e}")
        return False

# ── Update nginx.conf ──────────────────────────────────────────────────────────
def update_nginx_conf(city_code, type_, container_name, is_remove=False):
    """
    Add or remove nginx upstream + location blocks for a new dynamic server.
    Uses a simple suffix like _2, _3 for multiple servers per city.
    """
    if not os.path.exists(NGINX_CONF):
        print(f"[nginx] Conf not found: {NGINX_CONF}")
        return False

    try:
        with open(NGINX_CONF, "r", encoding="utf-8") as f:
            content = f.read()

        if type_ == "server":
            upstream_name = f"{city_code}_backend"
            server_line   = f"        server {container_name}:3000;"

            if is_remove:
                # Remove the server line from upstream
                content = content.replace(server_line + "\n", "")
                content = content.replace(server_line, "")
            else:
                # Add to existing upstream or create a new one
                if f"upstream {upstream_name}" in content:
                    # Insert server line inside this upstream block
                    marker = f"upstream {upstream_name} {{"
                    insert_after = "        least_conn;"
                    target_block_start = content.find(marker)
                    if target_block_start != -1:
                        # Find the first closing brace after this upstream
                        block_end = content.find("}", target_block_start)
                        block = content[target_block_start:block_end]
                        if container_name + ":3000" not in block:
                            # Insert after the last 'server' line in this block
                            last_server = block.rfind("server ")
                            if last_server != -1:
                                insert_at = content.find("\n", target_block_start + last_server) + 1
                                content = content[:insert_at] + server_line + "\n" + content[insert_at:]
                            else:
                                # Insert after least_conn
                                lc_pos = content.find(insert_after, target_block_start)
                                insert_at = content.find("\n", lc_pos) + 1
                                content = content[:insert_at] + server_line + "\n" + content[insert_at:]
                else:
                    # Create a brand new upstream + location block
                    new_upstream = f"""
    # ─── {city_code.upper()} upstream (dynamic) ───────────────────────────────
    upstream {upstream_name} {{
        least_conn;
        server {city_code}:3000;
        {server_line.strip()}
    }}
"""
                    # Also add location blocks
                    new_location = f"""
        location /{city_code}/ {{
            proxy_pass http://{upstream_name}/;
            proxy_set_header Host $host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_http_version 1.1;
        }}

        location /{city_code}/stats {{
            proxy_pass http://{city_code}:3000/stats;
            proxy_set_header Host $host;
            add_header Access-Control-Allow-Origin *;
        }}
"""
                    # Insert upstream before the server block
                    server_block_pos = content.find("    server {")
                    if server_block_pos != -1:
                        content = content[:server_block_pos] + new_upstream + "\n" + content[server_block_pos:]
                    else:
                        content += new_upstream

                    # Also add to all_backends upstream
                    if "upstream all_backends {" in content:
                        all_upstream_start = content.find("upstream all_backends {")
                        all_block_end = content.find("}", all_upstream_start)
                        all_block = content[all_upstream_start:all_block_end]
                        if container_name + ":3000" not in all_block and city_code + ":3000" not in all_block:
                            last_srv = all_block.rfind("server ")
                            insert_at = content.find("\n", all_upstream_start + last_srv) + 1
                            content = content[:insert_at] + f"        server {city_code}:3000;\n" + content[insert_at:]

                    # Insert location blocks inside the server block
                    # Find a good spot: before the closing brace of the server block
                    srv_end = content.rfind("    }")
                    if srv_end != -1:
                        content = content[:srv_end] + new_location + "\n" + content[srv_end:]

        elif type_ == "lb":
            # LB additions: add to all_backends
            lb_server_line = f"        server {container_name}:80;"
            if not is_remove:
                if "upstream all_backends {" in content:
                    all_start = content.find("upstream all_backends {")
                    all_end = content.find("}", all_start)
                    if container_name not in content[all_start:all_end]:
                        insert_at = content.find("\n", content.rfind("server ", all_start, all_end)) + 1
                        content = content[:insert_at] + lb_server_line + "\n" + content[insert_at:]

        with open(NGINX_CONF, "w", encoding="utf-8") as f:
            f.write(content)

        print(f"[nginx] Updated nginx.conf for {container_name} (remove={is_remove})")
        return True

    except Exception as e:
        print(f"[nginx] Error: {e}")
        return False

# ── Reload nginx container ─────────────────────────────────────────────────────
def reload_nginx():
    """Send 'nginx -s reload' to the nginx_lb container"""
    if not DOCKER_AVAILABLE:
        print("[nginx] Skipping reload (Docker not available)")
        return False
    try:
        nginx = docker_client.containers.get("nginx_lb")
        result = nginx.exec_run("nginx -s reload")
        print(f"[nginx] Reload exit={result.exit_code}")
        return result.exit_code == 0
    except docker.errors.NotFound:
        print("[nginx] nginx_lb container not found — reload skipped")
        return False
    except Exception as e:
        print(f"[nginx] Reload error: {e}")
        return False

# ── Remove Docker container ────────────────────────────────────────────────────
def remove_docker_container(container_name):
    if not DOCKER_AVAILABLE:
        raise Exception("Docker SDK not available")
    try:
        container = docker_client.containers.get(container_name)
        container.remove(force=True)
        print(f"[remove] Removed: {container_name}")
        return True
    except docker.errors.NotFound:
        print(f"[remove] Not found: {container_name}")
        return True
    except Exception as e:
        print(f"[remove] Error: {e}")
        raise

# ═════════════════════════════════════════════════════════════════════════════
# ROUTES
# ═════════════════════════════════════════════════════════════════════════════

@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "ok": True,
        "docker": DOCKER_AVAILABLE,
        "image": DETECTED_IMAGE,
        "managed_count": len(managed),
    })

@app.route("/status", methods=["GET"])
def status():
    containers_info = {}
    for name, info in managed.items():
        containers_info[name] = info
    return jsonify({"containers": containers_info, "count": len(managed)})

@app.route("/spawn", methods=["POST", "OPTIONS"])
def spawn():
    if request.method == "OPTIONS":
        return jsonify({}), 204

    body = request.get_json(force=True, silent=True) or {}
    type_        = body.get("type")         # "server" or "lb"
    city_code    = body.get("cityCode")     # e.g. "isb", "lhr"
    server_name  = body.get("serverName")   # e.g. "Islamabad Server"

    if not type_ or not city_code:
        return jsonify({"ok": False, "error": "Missing: type, cityCode"}), 400

    city_code = city_code.lower()

    # ── Build container name using docker-compose convention ──────────────────
    # First server:  isb_server  | First LB:  isb_lb
    # Second server: isb_server_2 | Second LB: isb_lb_2
    base_name = f"{city_code}_{type_}"
    container_name = base_name

    # Check for existing containers with same base name
    suffix = 2
    while container_name in managed:
        container_name = f"{base_name}_{suffix}"
        suffix += 1

    # Also check if Docker already has this container
    if DOCKER_AVAILABLE:
        try:
            docker_client.containers.get(container_name)
            # Already exists — use it
            print(f"[spawn] Container already exists: {container_name}")
            managed[container_name] = {
                "cityCode": city_code, "type": type_,
                "containerName": container_name, "port": None
            }
            return jsonify({
                "ok": True, "alreadyExists": True,
                "containerName": container_name, "port": None
            })
        except docker.errors.NotFound:
            pass
        except Exception:
            pass

    if not server_name:
        server_name = f"{city_code.upper()} {type_.capitalize()}"

    host_port = find_free_port(4000 + len(managed) * 3)

    try:
        # 1. Create Docker container
        container = create_docker_container(city_code, type_, container_name, server_name, host_port)
        container_id = container.id

        # 2. Update docker-compose.yml
        compose_ok = update_compose_file(city_code, type_, container_name, server_name)

        # 3. Update nginx.conf (only for server type — adds upstream)
        nginx_ok = update_nginx_conf(city_code, type_, container_name)

        # 4. Reload nginx
        time.sleep(1)  # give container a moment to start
        nginx_reload = reload_nginx()

        # 5. Track it
        managed[container_name] = {
            "cityCode": city_code,
            "type": type_,
            "containerName": container_name,
            "port": host_port,
            "containerId": container_id[:12],
        }

        print(f"[spawn] Done: {container_name} port={host_port}")
        return jsonify({
            "ok": True,
            "containerName": container_name,
            "containerId": container_id[:12],
            "port": host_port,
            "composeUpdated": compose_ok,
            "nginxUpdated": nginx_ok,
            "nginxReloaded": nginx_reload,
        })

    except Exception as e:
        print(f"[spawn] ERROR: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/remove", methods=["POST", "OPTIONS"])
def remove():
    if request.method == "OPTIONS":
        return jsonify({}), 204

    body = request.get_json(force=True, silent=True) or {}
    container_name = body.get("containerName")

    if not container_name:
        return jsonify({"ok": False, "error": "Missing: containerName"}), 400

    try:
        # 1. Remove Docker container
        remove_docker_container(container_name)

        # 2. Get metadata
        info = managed.pop(container_name, {})
        city_code = info.get("cityCode", "")
        type_ = info.get("type", "server")

        # 3. Remove from docker-compose.yml
        remove_from_compose(container_name)

        # 4. Update nginx.conf
        if city_code:
            update_nginx_conf(city_code, type_, container_name, is_remove=True)

        # 5. Reload nginx
        reload_nginx()

        return jsonify({"ok": True, "containerName": container_name})

    except Exception as e:
        print(f"[remove] ERROR: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500


if __name__ == "__main__":
    print("=" * 60)
    print("  SmartNet Manager API (Python)")
    print("  Listening on http://0.0.0.0:3001")
    print("=" * 60)
    print(f"  Project dir : {SCRIPT_DIR}")
    print(f"  Compose file: {COMPOSE_FILE}")
    print(f"  Nginx conf  : {NGINX_CONF}")
    print(f"  Docker image: {DETECTED_IMAGE}")
    print(f"  Docker ready: {DOCKER_AVAILABLE}")
    print("=" * 60)
    app.run(host="0.0.0.0", port=3001, debug=False)
