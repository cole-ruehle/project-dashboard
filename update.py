#!/usr/bin/env python3
"""
Project Dashboard Updater
Checks each repo for new commits. Only rebuilds projects that have changed.
The main dashboard nginx stays up the entire time.

Usage: python3 update.py
"""

import fcntl
import json
import os
import shutil
import subprocess

LOCK_FILE      = os.path.join(os.path.dirname(__file__), ".update.lock")
REPOS_FILE     = os.path.join(os.path.dirname(__file__), "repos.json")
PROJECTS_DIR   = os.path.join(os.path.dirname(__file__), "projects")
DASHBOARD_JSON = os.path.join(os.path.dirname(__file__), "dashboard", "projects.json")

COMPOSE_NAMES  = ["docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"]


DOPPLER_STATUS_FILE = os.path.join(os.path.dirname(__file__), "dashboard", "doppler_status.json")


def fetch_doppler_secrets():
    """Fetch shared secrets from Doppler. Returns (secrets_dict, status_dict)."""
    token = os.environ.get("DOPPLER_TOKEN", "")
    if not token:
        status = {"ok": False, "message": "DOPPLER_TOKEN not set"}
        _write_doppler_status(status)
        print("  Doppler: no token configured")
        return {}, status
    try:
        result = subprocess.run(
            ["doppler", "secrets", "download", "--no-file", "--format", "json"],
            capture_output=True, text=True,
            env={**os.environ, "DOPPLER_TOKEN": token},
        )
        if result.returncode == 0:
            secrets = json.loads(result.stdout)
            status = {"ok": True, "message": f"Loaded {len(secrets)} secrets"}
            _write_doppler_status(status)
            print(f"  Doppler: loaded {len(secrets)} secrets")
            return secrets, status
        else:
            status = {"ok": False, "message": f"CLI error: {result.stderr.strip()[:200]}"}
            _write_doppler_status(status)
            print(f"  Doppler: fetch failed — {result.stderr.strip()}")
            return {}, status
    except FileNotFoundError:
        status = {"ok": False, "message": "Doppler CLI not installed"}
        _write_doppler_status(status)
        print("  Doppler: CLI not found")
        return {}, status
    except json.JSONDecodeError:
        status = {"ok": False, "message": "Invalid JSON from Doppler CLI"}
        _write_doppler_status(status)
        print("  Doppler: bad response")
        return {}, status


def _write_doppler_status(status):
    try:
        with open(DOPPLER_STATUS_FILE, "w") as f:
            json.dump(status, f)
    except PermissionError:
        print(f"  Warning: could not write {DOPPLER_STATUS_FILE} (permission denied)")



def run(cmd, cwd=None, env=None):
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)


def stream(cmd, cwd=None, env=None):
    proc = subprocess.Popen(cmd, cwd=cwd, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    for line in proc.stdout:
        print(f"    {line}", end="", flush=True)
    proc.wait()
    return proc.returncode


def find_compose(project_dir):
    for name in COMPOSE_NAMES:
        if os.path.isfile(os.path.join(project_dir, name)):
            return name
    return None


def load_statuses():
    if os.path.isfile(DASHBOARD_JSON):
        with open(DASHBOARD_JSON) as f:
            return {s["name"]: s for s in json.load(f)}
    return {}


def write_statuses(statuses_map):
    with open(DASHBOARD_JSON, "w") as f:
        json.dump(list(statuses_map.values()), f, indent=2)


def has_remote_changes(project_dir, auth_url):
    """Returns True if remote has commits not yet in local HEAD."""
    run(["git", "remote", "set-url", "origin", auth_url], cwd=project_dir)
    if run(["git", "fetch", "origin"], cwd=project_dir).returncode != 0:
        return False
    local  = run(["git", "rev-parse", "HEAD"],        cwd=project_dir).stdout.strip()
    remote = run(["git", "rev-parse", "FETCH_HEAD"],  cwd=project_dir).stdout.strip()
    return local != remote


def main():
    # Cron and the dashboard button can both start a run; overlapping runs clobber projects.json
    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Another update is already running — exiting.")
        return

    with open(REPOS_FILE) as f:
        repos = json.load(f)

    os.makedirs(PROJECTS_DIR, exist_ok=True)

    token    = os.environ.get("GITHUB_TOKEN", "")
    doppler_secrets, _ = fetch_doppler_secrets()
    statuses = load_statuses()

    for repo in repos:
        name        = repo["name"]
        git_url     = repo["git_url"]
        port        = repo["port"]
        project_dir = os.path.join(PROJECTS_DIR, name)

        print(f"\n[{name}]")

        auth_url = git_url
        if token and git_url.startswith("https://github.com/"):
            auth_url = git_url.replace("https://", f"https://{token}@")

        # Clone if missing
        if not os.path.exists(os.path.join(project_dir, ".git")):
            print(f"  Not cloned — cloning {git_url}...")
            result = run(["git", "clone", auth_url, project_dir])
            if result.returncode != 0:
                print(f"  ERROR: {result.stderr.strip()}")
                statuses[name] = {**repo, "status": "clone_failed"}
                write_statuses(statuses)
                continue
            needs_build = True
        else:
            prev_status = statuses.get(name, {}).get("status", "")
            print("  Checking for remote changes...")
            needs_build = has_remote_changes(project_dir, auth_url)
            # "updating" at the start of a run means a previous run died mid-build
            if not needs_build and prev_status in ("build_failed", "clone_failed", "run_failed", "updating"):
                print(f"  No changes but previous status was {prev_status} — retrying")
                needs_build = True
            elif needs_build:
                print("  Changes detected — rebuilding")
            else:
                print("  Up to date — skipping")
                continue

        compose_file = find_compose(project_dir)
        if not compose_file:
            print("  No docker-compose.yml — skipping")
            statuses[name] = {**repo, "status": "no_compose_file"}
            write_statuses(statuses)
            continue

        # Mark as updating so dashboard shows it live
        statuses[name] = {**repo, "status": "updating"}
        write_statuses(statuses)

        # Pull
        print("  Pulling latest...")
        result = run(["git", "pull"], cwd=project_dir)
        if result.returncode != 0:
            print(f"  ERROR: {result.stderr.strip()}")
            statuses[name] = {**repo, "status": "clone_failed"}
            write_statuses(statuses)
            continue

        # Build project .env: Doppler (base) → local env file (override)
        env_dst = os.path.join(project_dir, ".env")
        project_env = dict(doppler_secrets)
        env_src = os.path.join(os.path.dirname(__file__), "envs", f"{name}.env")
        if os.path.isfile(env_src):
            with open(env_src) as ef:
                for line in ef:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        project_env[k.strip()] = v.strip()
            print(f"  Merged envs/{name}.env (overrides Doppler)")
        if project_env:
            with open(env_dst, "w") as ef:
                for k, v in project_env.items():
                    ef.write(f"{k}={v}\n")
            print(f"  Wrote .env ({len(project_env)} vars)")

        # Bring down existing containers for this project only
        print("  Stopping existing containers...")
        stream(["docker-compose", "down"], cwd=project_dir)

        # Build + start — ports injected as shell env (override everything)
        print("  Building and starting...")
        env = {**os.environ, **doppler_secrets, "FRONTEND_PORT": str(port)}
        if repo.get("db_port"):
            env["DB_PORT"] = str(repo["db_port"])
        if repo.get("backend_port"):
            env["BACKEND_PORT"] = str(repo["backend_port"])
        returncode = stream(["docker-compose", "up", "-d", "--build"], cwd=project_dir, env=env)

        if returncode != 0:
            print("  Failed — see output above")
            statuses[name] = {**repo, "status": "build_failed"}
        else:
            print(f"  Running at http://localhost:{port}")
            statuses[name] = {**repo, "status": "running"}
        write_statuses(statuses)

    # Projects removed from repos.json: stop their containers (volumes kept) and drop their status
    active = {r["name"] for r in repos}
    for name in sorted(os.listdir(PROJECTS_DIR)):
        project_dir = os.path.join(PROJECTS_DIR, name)
        if name in active or not find_compose(project_dir):
            continue
        print(f"\n[{name}] no longer in repos.json — stopping containers")
        stream(["docker-compose", "down"], cwd=project_dir)
        statuses.pop(name, None)
    write_statuses(statuses)

    print("\nUpdate complete.")


if __name__ == "__main__":
    main()
