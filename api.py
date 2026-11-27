#!/usr/bin/env python3
"""
Dashboard update API.
Exposes endpoints nginx proxies under /api/ so the dashboard
can trigger updates and poll status without any CORS issues.
"""

import json
import os
import subprocess
import threading

from fastapi import FastAPI

app = FastAPI()

WORKSPACE           = "/workspace"
DASHBOARD_JSON      = os.path.join(WORKSPACE, "dashboard", "projects.json")
DOPPLER_STATUS_FILE = os.path.join(WORKSPACE, "dashboard", "doppler_status.json")

_lock    = threading.Lock()
_running = False
_self_updating = False
_self_update_status = {"status": "idle"}


def _run_update():
    global _running
    env = {**os.environ}
    subprocess.run(["python3", os.path.join(WORKSPACE, "update.py")],
                   cwd=WORKSPACE, env=env)
    with _lock:
        _running = False


def _git(*args):
    return subprocess.run(["git", *args], cwd=WORKSPACE, capture_output=True, text=True)


def _restart_dashboard_containers():
    """Recreate api + nginx via a helper container that sees the repo at its real host path.

    Running docker-compose in this container directly would resolve `.` to /workspace on the host
    and use the wrong project name; the helper also survives this container being replaced.
    """
    info = json.loads(subprocess.run(["docker", "inspect", "dashboard-api"],
                                     capture_output=True, text=True, check=True).stdout)[0]
    host_dir = next(m["Source"] for m in info["Mounts"] if m["Destination"] == WORKSPACE)
    project  = info["Config"]["Labels"]["com.docker.compose.project"]
    return subprocess.run(
        ["docker", "run", "--rm", "--sig-proxy=false",
         "-v", "/var/run/docker.sock:/var/run/docker.sock",
         "-v", f"{host_dir}:{host_dir}", "-w", host_dir,
         info["Config"]["Image"],
         "docker-compose", "-p", project, "up", "-d", "--build", "--force-recreate", "--no-deps",
         "api", "dashboard"],
        capture_output=True, text=True,
    )


def _run_self_update():
    global _self_updating, _self_update_status
    try:
        _self_update_status = {"status": "pulling"}

        # Ensure git trusts the workspace directory (owned by host user, container runs as root)
        _git("config", "--global", "--add", "safe.directory", "*")

        old_head = _git("rev-parse", "HEAD").stdout.strip()
        result = _git("pull")
        if result.returncode != 0:
            _self_update_status = {"status": "failed", "message": f"git pull failed: {result.stderr.strip()}"}
            return
        changed = _git("diff", "--name-only", old_head, "HEAD").stdout.split()

        # Docker prune: build cache + dangling images (not named volumes — projects use those)
        _self_update_status = {"status": "pruning"}
        subprocess.run(["docker", "builder", "prune", "-a", "-f"], capture_output=True, text=True)
        subprocess.run(["docker", "image", "prune", "-a", "-f"], capture_output=True, text=True)
        subprocess.run(["docker", "container", "prune", "-f"], capture_output=True, text=True)

        # index.html, repos.json and update.py are read live; these only take effect on restart
        needs_restart = any(f.startswith("Dockerfile") or f in ("docker-compose.yml", "api.py", "dashboard/nginx.conf")
                            for f in changed)

        if needs_restart:
            _self_update_status = {"status": "rebuilding"}
            result = _restart_dashboard_containers()
            # Normally never reached: the restart replaces this container
            if result.returncode != 0:
                _self_update_status = {"status": "failed", "message": f"Rebuild failed: {result.stderr.strip()[-300:]}"}
                return
            _self_update_status = {"status": "done", "message": "Pulled + rebuilt containers"}
        elif not changed:
            _self_update_status = {"status": "done", "message": "Already up to date (pruned Docker cache)"}
        else:
            _self_update_status = {"status": "done", "message": "Pulled latest code (no rebuild needed)"}
    except Exception as e:
        _self_update_status = {"status": "failed", "message": str(e)}
    finally:
        with _lock:
            _self_updating = False


@app.get("/api/status")
def get_status():
    if os.path.isfile(DASHBOARD_JSON):
        with open(DASHBOARD_JSON) as f:
            return json.load(f)
    return []


@app.get("/api/doppler")
def doppler_status():
    if os.path.isfile(DOPPLER_STATUS_FILE):
        with open(DOPPLER_STATUS_FILE) as f:
            return json.load(f)
    return {"ok": False, "message": "No status yet — run setup or update first"}


@app.get("/api/update/running")
def is_running():
    return {"running": _running}


@app.post("/api/update")
def trigger_update():
    global _running
    with _lock:
        if _running:
            return {"ok": False, "message": "Update already in progress"}
        _running = True
    threading.Thread(target=_run_update, daemon=True).start()
    return {"ok": True, "message": "Update started"}


@app.post("/api/self-update")
def trigger_self_update():
    global _self_updating
    with _lock:
        if _self_updating or _running:
            return {"ok": False, "message": "An update is already in progress"}
        _self_updating = True
    threading.Thread(target=_run_self_update, daemon=True).start()
    return {"ok": True, "message": "Self-update started"}


@app.get("/api/self-update/status")
def self_update_status():
    return {**_self_update_status, "running": _self_updating}
