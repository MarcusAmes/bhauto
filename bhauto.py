#!/usr/bin/env python3
"""bhauto - run several isolated BloodHound CE instances side by side with docker compose."""

from __future__ import annotations

import sys

if sys.version_info < (3, 11):
    sys.exit("bhauto needs Python 3.11 or newer")

import argparse
import copy
import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROJECTS_DIR = ROOT / "projects"
TEMPLATE = ROOT / "templates" / "docker-compose.yml"
BACKUP_DIR = ROOT / "backups"
VOLUMES = ("postgres-data", "neo4j-data")
# Image used to tar/untar volumes; instances already have it locally.
HELPER_IMAGE = "docker.io/library/postgres:18"
MEM_RE = re.compile(r"^[1-9][0-9]*[kKmMgG]$")
CONFIG_FILE = ROOT / "config.toml"

COMPOSE_PREFIX = "bhauto-"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
PORT_KEYS = ("web", "bolt", "neo4j_http")
SERVICES = ("bloodhound", "graph-db", "app-db")

# Ingest job statuses (BloodHound cmd/api/src/model/jobs.go)
JOB_STATUS = {
    -1: "INVALID", 0: "READY", 1: "RUNNING", 2: "COMPLETE", 3: "CANCELED", 4: "TIMED OUT",
    5: "FAILED", 6: "INGESTING", 7: "ANALYZING", 8: "PARTIALLY COMPLETE",
}
JOB_DONE = {2, 3, 4, 5, 8}

DEFAULT_CONFIG = {
    "admin_password": "BLSP@ssw0rd!",
    "neo4j_password": "bloodhoundcommunityedition",
    "bloodhound_tag": "latest",
    "bind_host": "127.0.0.1",
    "base_ports": {"web": 8080, "bolt": 7687, "neo4j_http": 7474},
    "autostart": False,
    "neo4j": {"heap": "", "pagecache": ""},
    "bloodhound": {
        "disable_cypher_complexity_limit": False,
        "enable_cypher_mutations": False,
        "graph_query_memory_limit": 2,
    },
}

# --------------------------------------------------------------------------- output

def _use_color(stream) -> bool:
    return stream.isatty() and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"


COLOR = _use_color(sys.stdout)
COLOR_ERR = _use_color(sys.stderr)
STYLES = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33", "cyan": "36", "bold_green": "1;32"}


def style(text: str, name: str, enabled: bool | None = None) -> str:
    if not (COLOR if enabled is None else enabled):
        return text
    return f"\033[{STYLES[name]}m{text}\033[0m"


class Status:
    """A single "waiting..." line that updates in place on a terminal (plain lines otherwise)."""

    def __init__(self, msg: str):
        self.msg = msg
        self.start = time.monotonic()
        self.tty = sys.stdout.isatty()
        self.printed = None

    def __enter__(self) -> "Status":
        self.update()
        return self

    def update(self, msg: str | None = None) -> None:
        if msg:
            self.msg = msg
        if self.tty:
            elapsed = int(time.monotonic() - self.start)
            sys.stdout.write(f"\r\033[K{style('...', 'yellow')} {self.msg} ({elapsed}s)")
            sys.stdout.flush()
        elif self.msg != self.printed:
            print(f"... {self.msg}", flush=True)
            self.printed = self.msg

    def __exit__(self, *exc) -> None:
        if self.tty:
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()


class BhError(Exception):
    pass


def info(msg: str) -> None:
    print(f"{style('[*]', 'yellow')} {msg}", flush=True)


def good(msg: str) -> None:
    print(f"{style('[+]', 'green')} {msg}", flush=True)


def warn(msg: str) -> None:
    print(f"{style('[!]', 'red')} {msg}", flush=True)


def error(msg: str) -> None:
    print(f"{style('[-]', 'red', COLOR_ERR)} {msg}", file=sys.stderr, flush=True)


def write_private(path: Path, text: str) -> None:
    """Write a file that is never readable by other users, not even briefly."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        os.fchmod(fh.fileno(), 0o600)  # in case the file already existed with looser permissions
        fh.write(text)


# --------------------------------------------------------------------------- config


def load_config() -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        try:
            user = tomllib.loads(CONFIG_FILE.read_text())
        except tomllib.TOMLDecodeError as e:
            raise BhError(f"{CONFIG_FILE} is not valid TOML: {e}")
        for key, value in user.items():
            if isinstance(value, dict) and isinstance(cfg.get(key), dict):
                cfg[key].update(value)
            else:
                cfg[key] = value
    return cfg


def check_admin_password(pw: str) -> None:
    """Mirror BloodHound's rules: 12+ chars, one each of lower, upper, digit, special."""
    problems = []
    if len(pw) < 12:
        problems.append("at least 12 characters")
    if not any(c.islower() for c in pw):
        problems.append("a lowercase letter")
    if not any(c.isupper() for c in pw):
        problems.append("an uppercase letter")
    if not any(c.isdigit() for c in pw):
        problems.append("a digit")
    if not any(not c.isalnum() and not c.isspace() for c in pw):
        problems.append("a special character")
    if problems:
        raise BhError("Admin password must contain " + ", ".join(problems))
    if "'" in pw or any(ord(c) < 32 for c in pw):
        raise BhError("Admin password may not contain single quotes or control characters")


def check_bind_host(host: str) -> None:
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        raise BhError(f"Bind host '{host}' must be an IPv4 address such as 127.0.0.1 or 0.0.0.0")


def check_port(port: int, what: str) -> int:
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise BhError(f"{what} port {port!r} must be a number between 1 and 65535")
    return port


def check_memory(value: str, what: str) -> str:
    """Neo4j memory sizes like 4G or 512m; empty means Neo4j's own default."""
    value = str(value or "").strip()
    if value and not MEM_RE.match(value):
        raise BhError(f"{what} '{value}' must look like 512m or 4G (empty = Neo4j default)")
    return value


def check_neo4j_password(pw: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,}", pw):
        raise BhError("neo4j_password must be 8+ characters of letters, digits, '-' or '_'")


# --------------------------------------------------------------------------- docker


DOCKER_MISSING = (
    "Docker is not installed (no 'docker' command on your PATH). Install Docker Engine and the "
    "Compose plugin: https://docs.docker.com/engine/install/"
)
DOCKER_DENIED = (
    "Your user is not allowed to talk to the Docker daemon (permission denied on the Docker socket).\n"
    "    Fix: sudo usermod -aG docker $USER   then log out and back in (or run: newgrp docker)"
)
DOCKER_DOWN = (
    "Docker is installed but the daemon is not running.\n"
    "    Fix: sudo systemctl enable --now docker"
)
COMPOSE_MISSING = (
    "The Docker Compose v2 plugin is missing ('docker compose' does not work). Install it, e.g.\n"
    "    Arch: sudo pacman -S docker-compose   Debian/Ubuntu: sudo apt install docker-compose-plugin"
)


def docker_problem(output: str) -> str | None:
    """Turn docker's error output into a friendly explanation, if it's a known setup problem."""
    text = output.lower()
    if "permission denied" in text and ("docker.sock" in text or "docker daemon" in text or "docker api" in text):
        return DOCKER_DENIED
    if any(m in text for m in ("cannot connect to the docker daemon", "is the docker daemon running",
                               "failed to connect to the docker api", "if the daemon is running")):
        return DOCKER_DOWN
    return None


def check_docker() -> None:
    """Fail early with a clear message if docker / compose can't be used."""
    try:
        r = subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"], text=True, capture_output=True)
    except FileNotFoundError:
        raise BhError(DOCKER_MISSING)
    except PermissionError:
        raise BhError("The 'docker' command exists but is not executable by your user")
    if r.returncode != 0:
        output = r.stderr + r.stdout
        raise BhError(docker_problem(output) or f"'docker version' failed:\n{output.strip()}")
    r = subprocess.run(["docker", "compose", "version"], text=True, capture_output=True)
    if r.returncode != 0:
        raise BhError(COMPOSE_MISSING)


def run(cmd: list[str], *, cwd: Path | None = None, capture: bool = False, check: bool = True):
    try:
        return subprocess.run(cmd, cwd=cwd, text=True, capture_output=capture, check=check)
    except FileNotFoundError:
        if cwd is not None and not cwd.exists():
            raise BhError(f"Directory {cwd} does not exist")
        raise BhError(DOCKER_MISSING)
    except subprocess.CalledProcessError as e:
        detail = (e.stderr or e.stdout or "").strip() if capture else ""
        problem = docker_problem(detail)
        if problem:
            raise BhError(problem)
        raise BhError(f"Command failed ({e.returncode}): {' '.join(cmd)}" + (f"\n{detail}" if detail else ""))


def container_states() -> dict[str, dict[str, dict]]:
    """Map compose project name -> service name -> {state, status} for every bhauto container."""
    out = run(
        ["docker", "ps", "-a", "--filter", "label=com.docker.compose.project", "--format", "{{json .}}"],
        capture=True,
    ).stdout
    result: dict[str, dict[str, dict]] = {}
    for line in out.splitlines():
        c = json.loads(line)
        labels = dict(kv.split("=", 1) for kv in c.get("Labels", "").split(",") if "=" in kv)
        proj = labels.get("com.docker.compose.project", "")
        if proj.startswith(COMPOSE_PREFIX):
            svc = labels.get("com.docker.compose.service", c.get("Names", "?"))
            result.setdefault(proj, {})[svc] = {"state": c.get("State", ""), "status": c.get("Status", "")}
    return result


def published_ports() -> dict[str, set[int]]:
    """Host ports published by running containers, keyed by compose project ("" = not compose).

    Only running containers are listed: docker shows no ports for stopped ones. Ports of stopped
    bhauto instances are reserved through their project.json instead.
    """
    out = run(
        ["docker", "ps", "--format", '{{.Label "com.docker.compose.project"}}\t{{.Ports}}'],
        capture=True,
        check=False,
    ).stdout or ""
    result: dict[str, set[int]] = {}
    for line in out.splitlines():
        proj, _, ports = line.partition("\t")
        result.setdefault(proj, set()).update(int(m) for m in re.findall(r":(\d+)->", ports))
    return result


def summarize(services: dict[str, dict]) -> str:
    if not services:
        return "not created"
    running = [s for s in services.values() if s["state"] == "running"]
    if len(running) == len(services) == len(SERVICES):
        if any("starting" in s["status"] for s in running):
            return "starting"
        return "running"
    if not running:
        return "stopped"
    return "partial"


STATUS_STYLE = {"running": "green", "starting": "yellow", "partial": "yellow", "stopped": "red", "not created": "dim"}


def styled_status(state: str) -> str:
    return style(state, STATUS_STYLE.get(state, "bold"))


# --------------------------------------------------------------------------- project


@dataclass
class Project:
    name: str
    ports: dict[str, int]
    bind_host: str
    tag: str
    admin_password: str
    neo4j_password: str
    settings: dict = field(default_factory=dict)
    created: str = ""
    version: str = ""  # BloodHound version last seen running

    @property
    def dir(self) -> Path:
        return PROJECTS_DIR / self.name

    @property
    def compose_name(self) -> str:
        return COMPOSE_PREFIX + self.name

    @property
    def local_host(self) -> str:
        return "127.0.0.1" if self.bind_host == "0.0.0.0" else self.bind_host

    @property
    def web_url(self) -> str:
        return f"http://{self.local_host}:{self.ports['web']}"

    @property
    def bolt_url(self) -> str:
        return f"bolt://{self.local_host}:{self.ports['bolt']}"

    @classmethod
    def load(cls, name: str) -> "Project":
        path = PROJECTS_DIR / name / "project.json"
        if not path.exists():
            raise BhError(f"No instance named '{name}'. Run 'bhauto.py list' to see existing ones.")
        try:
            p = cls(**json.loads(path.read_text()))
        except (json.JSONDecodeError, TypeError) as e:
            raise BhError(
                f"{path} is damaged ({e}). Fix it by hand, or clean up with "
                f"'docker compose -p {COMPOSE_PREFIX}{name} down -v' and remove the folder."
            )
        if p.name != name:
            raise BhError(f"{path} belongs to instance '{p.name}'; rename the folder back to '{p.name}'.")
        return p

    @classmethod
    def all(cls) -> list["Project"]:
        projects = []
        if PROJECTS_DIR.exists():
            for path in sorted(PROJECTS_DIR.glob("*/project.json")):
                try:
                    p = cls(**json.loads(path.read_text()))
                except (json.JSONDecodeError, TypeError) as e:
                    warn(f"Skipping {path}: {e}")
                    continue
                if p.name != path.parent.name:
                    warn(f"Skipping {path}: it belongs to '{p.name}' (folder was renamed?)")
                    continue
                projects.append(p)
        return projects

    def save(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        write_private(self.dir / "project.json", json.dumps(asdict(self), indent=2) + "\n")
        self.write_env()

    def write_env(self) -> None:
        s = self.settings
        env = {
            "COMPOSE_PROJECT_NAME": self.compose_name,
            "BLOODHOUND_TAG": self.tag,
            "BIND_HOST": self.bind_host,
            "WEB_PORT": self.ports["web"],
            "BOLT_PORT": self.ports["bolt"],
            "NEO4J_HTTP_PORT": self.ports["neo4j_http"],
            "ROOT_URL": self.web_url + "/",
            "ADMIN_PASSWORD": self.admin_password,
            "NEO4J_PASSWORD": self.neo4j_password,
            "POSTGRES_USER": "bloodhound",
            "POSTGRES_PASSWORD": "bloodhoundcommunityedition",
            "POSTGRES_DB": "bloodhound",
            "DISABLE_CYPHER_COMPLEXITY_LIMIT": str(s.get("disable_cypher_complexity_limit", False)).lower(),
            "ENABLE_CYPHER_MUTATIONS": str(s.get("enable_cypher_mutations", False)).lower(),
            "GRAPH_QUERY_MEMORY_LIMIT": s.get("graph_query_memory_limit", 2),
            "RESTART_POLICY": "unless-stopped" if s.get("autostart") else "no",
        }
        # Single quotes make docker compose treat values literally (no $ interpolation).
        lines = ["# Generated by bhauto from project.json; edits here are overwritten."]
        lines += [f"{k}='{v}'" for k, v in env.items()]
        write_private(self.dir / ".env", "\n".join(lines) + "\n")
        self.write_override()

    def write_override(self) -> None:
        """Neo4j memory settings go in docker-compose.override.yml, which compose loads automatically.

        Kept out of the main file because an empty setting would break Neo4j's startup.
        """
        path = self.dir / "docker-compose.override.yml"
        heap, pagecache = self.settings.get("neo4j_heap", ""), self.settings.get("neo4j_pagecache", "")
        env = []
        if heap:
            env += [f"NEO4J_dbms_memory_heap_initial__size={heap}", f"NEO4J_dbms_memory_heap_max__size={heap}"]
        if pagecache:
            env.append(f"NEO4J_dbms_memory_pagecache_size={pagecache}")
        if not env:
            path.unlink(missing_ok=True)
            return
        body = "\n".join(f"      - {e}" for e in env)
        path.write_text(
            "# Generated by bhauto (Neo4j memory settings); edits here are overwritten.\n"
            f"services:\n  graph-db:\n    environment:\n{body}\n"
        )

    def compose(self, *args: str, capture: bool = False, check: bool = True):
        return run(["docker", "compose", "-p", self.compose_name, *args], cwd=self.dir, capture=capture, check=check)

    def services(self) -> dict[str, dict]:
        return container_states().get(self.compose_name, {})


# --------------------------------------------------------------------------- ports


def port_bindable(host: str, port: int) -> bool:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except (OSError, OverflowError):
            return False


def port_usage(own: str | None) -> tuple[set[int], set[int]]:
    """Return (ports used by anything other than instance `own`, ports `own`'s containers publish now)."""
    taken = {port for proj in Project.all() if proj.name != own for port in proj.ports.values()}
    by_project = published_ports()
    mine = by_project.pop(COMPOSE_PREFIX + own, set()) if own else set()
    for ports in by_project.values():
        taken |= ports
    return taken, mine


def allocate_ports(cfg: dict, host: str, overrides: dict[str, int | None], exclude: str | None = None) -> dict[str, int]:
    taken, mine = port_usage(exclude)
    chosen: dict[str, int] = {}

    def free(port: int) -> bool:
        # A port the instance itself currently publishes can't be test-bound, but is fine to keep.
        return port not in taken and port not in chosen.values() and (port in mine or port_bindable(host, port))

    for key in PORT_KEYS:
        wanted = overrides.get(key)
        if wanted is not None:
            check_port(wanted, key)
            if not free(wanted):
                raise BhError(f"Port {wanted} ({key}) is already in use")
            chosen[key] = wanted
            continue
        try:
            port = check_port(int(cfg["base_ports"][key]), f"base_ports.{key}")
        except (TypeError, ValueError):
            raise BhError(f"base_ports.{key} in config.toml must be a number")
        while not free(port):
            port += 1
            if port > 65535:
                raise BhError(f"No free port found for {key}")
        chosen[key] = port
    return chosen


def busy_ports(p: Project) -> list[str]:
    """Ports of the instance that something else is now using (its own containers don't count)."""
    taken, mine = port_usage(p.name)
    return [
        f"{k}={v}" for k, v in p.ports.items()
        if v in taken or (v not in mine and not port_bindable(p.bind_host, v))
    ]


# --------------------------------------------------------------------------- API


# Errors meaning "couldn't talk to the server" (connection refused, reset, timeout, bad response).
NET_ERRORS = (urllib.error.URLError, http.client.HTTPException, OSError)

# Instances are always local: ignore any http(s)_proxy environment settings.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@dataclass
class Response:
    status: int
    body: bytes

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.body)


def http_request(method: str, url: str, *, json_body=None, data=None,
                 headers: dict | None = None, params: dict | None = None, timeout: float = 60) -> Response:
    """Minimal HTTP client. HTTP error statuses are returned, network problems raise NET_ERRORS."""
    if params:
        url += "?" + urllib.parse.urlencode(params)
    headers = dict(headers or {})
    if json_body is not None:
        data = json.dumps(json_body).encode()
        headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _opener.open(req, timeout=timeout) as r:
            return Response(r.status, r.read())
    except urllib.error.HTTPError as e:
        with e:
            return Response(e.code, e.read())


class Api:
    def __init__(self, p: Project):
        self.p = p
        self.base = p.web_url
        self.headers = {"User-Agent": "bhauto"}

    def login(self) -> None:
        """Raises PermissionError on bad credentials and NET_ERRORS while the server isn't ready."""
        r = http_request(
            "POST", self.base + "/api/v2/login", headers=self.headers, timeout=15,
            json_body={"login_method": "secret", "username": "admin", "secret": self.p.admin_password},
        )
        if r.status == 401:
            raise PermissionError(r.text)
        if r.status != 200:
            raise ConnectionError(f"login returned HTTP {r.status}")
        try:
            token = r.json()["data"]["session_token"]
        except (ValueError, KeyError, TypeError):
            raise ConnectionError("login returned an unexpected response")
        self.headers["Authorization"] = "Bearer " + token

    def call(self, method: str, path: str, *, json_body=None, data=None,
             headers: dict | None = None, params: dict | None = None, timeout: float = 60) -> Response:
        try:
            r = http_request(method, self.base + path, json_body=json_body, data=data,
                             headers={**self.headers, **(headers or {})}, params=params, timeout=timeout)
        except NET_ERRORS as e:
            raise BhError(f"{method} {path} failed: {e}")
        if r.status >= 400:
            raise BhError(f"{method} {path} -> HTTP {r.status}: {r.text.strip()[:500]}")
        return r

    @classmethod
    def connect(cls, p: Project) -> "Api":
        if summarize(p.services()) not in ("running", "starting"):
            raise BhError(f"Instance '{p.name}' is not running. Start it with: bhauto.py start {p.name}")
        api = cls(p)
        try:
            api.login()
        except PermissionError:
            raise BhError(login_failed_msg(p))
        except NET_ERRORS as e:
            raise BhError(f"Could not reach {p.web_url}: {e}")
        return api


def login_failed_msg(p: Project) -> str:
    return (
        f"Login as admin failed on {p.web_url}. If you changed the admin password in the UI, "
        f"put the new one in {p.dir / 'project.json'} (admin_password)."
    )


def wait_ready(p: Project, timeout: int) -> Api:
    """Poll until BloodHound accepts the admin login; fail fast if a container dies."""
    api = Api(p)
    deadline = time.monotonic() + timeout
    first_response = None
    with Status(f"Waiting for BloodHound on {p.web_url}") as status:
        while time.monotonic() < deadline:
            status.update()
            try:
                api.login()
                return api
            except PermissionError:
                first_response = first_response or time.monotonic()
                if time.monotonic() - first_response > 45:
                    raise BhError(login_failed_msg(p))
            except NET_ERRORS:
                pass
            dead = [n for n, s in p.services().items() if s["state"] in ("exited", "dead", "restarting")]
            if dead:
                logs = p.compose("logs", "--no-log-prefix", "--tail", "40", *dead, capture=True, check=False).stdout
                errors = [l for l in logs.splitlines() if '"level":"ERROR"' in l or "error" in l.lower()]
                detail = "\n".join((errors or logs.splitlines())[-5:])
                raise BhError(
                    f"Container(s) {', '.join(dead)} crashed during startup:\n{detail}\n"
                    f"Full logs: bhauto.py logs {p.name}"
                )
            time.sleep(3)
    raise BhError(f"BloodHound did not come up within {timeout}s. Check: bhauto.py logs {p.name}")


def server_version(api: Api) -> str:
    try:
        return api.call("GET", "/api/version").json()["data"]["server_version"]
    except (BhError, KeyError, ValueError, TypeError):
        return "unknown"


# --------------------------------------------------------------------------- commands


def print_access(p: Project, version: str | None = None) -> None:
    rows = [
        ("Web UI", p.web_url),
        ("", f"user admin   password {p.admin_password}"),
        ("Neo4j", f"{p.bolt_url}   (browser: http://{p.local_host}:{p.ports['neo4j_http']})"),
        ("", f"user neo4j   password {p.neo4j_password}"),
    ]
    if version:
        rows.append(("Version", f"BloodHound CE {version}"))
    s = p.settings
    mem = ", ".join(f"{k} {s[f'neo4j_{k}']}" for k in ("heap", "pagecache") if s.get(f"neo4j_{k}")) or "Neo4j defaults"
    rows.append(("Settings", f"autostart {'on' if s.get('autostart') else 'off'}   memory: {mem}"))
    width = max(len(f"{label:<8} {value}") for label, value in rows)
    title = f" {p.name} "
    print(style("┌─" + title + "─" * max(0, width - len(title)) + "─┐", "green"))
    for label, value in rows:
        pad = " " * (width - len(f"{label:<8} {value}"))
        print(f"{style('│', 'green')} {style(f'{label:<8}', 'bold')} {value}{pad} {style('│', 'green')}")
    print(style("└" + "─" * (width + 2) + "┘", "green"))


def start_project(p: Project, timeout: int, cfg: dict | None = None, new_ports: bool = False) -> None:
    state = summarize(p.services())
    if new_ports:
        # Allocate first so a failure leaves the instance untouched; 'up -d' below
        # recreates the containers on the new ports.
        old = dict(p.ports)
        p.ports = allocate_ports(cfg or load_config(), p.bind_host, {}, exclude=p.name)
        if old != p.ports:
            p.save()
            info(f"Ports changed: {old} -> {p.ports}")
    elif state not in ("running", "starting"):
        busy = busy_ports(p)
        if busy:
            raise BhError(
                f"Port(s) {', '.join(busy)} of '{p.name}' are in use by something else. "
                f"Run 'bhauto.py start {p.name} --new-ports' to pick new ones."
            )
    p.write_env()
    info(f"Starting '{p.name}'...")
    p.compose("--progress", "quiet", "up", "-d", "--remove-orphans")
    api = wait_ready(p, timeout)
    disable_password_expiry(p)
    remember_version(p, api)
    good(f"'{p.name}' is up")
    print_access(p, p.version)


EXPIRY_SQL = """
UPDATE parameters SET value = '{"duration": "P36500D"}' WHERE key = 'auth.password_expiration_window';
UPDATE auth_secrets SET expires_at = '9999-12-31'
 WHERE user_id IN (SELECT id FROM users WHERE principal_name = 'admin');
"""


def disable_password_expiry(p: Project) -> None:
    """Stop the admin password from expiring (BloodHound's default is 90 days).

    An expired password cuts the session down to "change your password" only, which breaks
    upload/clear. BloodHound has no setting for this, so set it in its database: the admin's
    password expires in 9999, and the expiry window for future password changes is 100 years.
    Runs on every start, so it also covers instances created before this existed.
    """
    r = p.compose("exec", "-T", "app-db", "psql", "-q", "-v", "ON_ERROR_STOP=1",
                  "-U", "bloodhound", "-d", "bloodhound", "-c", EXPIRY_SQL, capture=True, check=False)
    if r.returncode != 0:
        warn(f"Could not disable admin password expiry: {(r.stderr or r.stdout).strip()}")


def remember_version(p: Project, api: Api) -> None:
    """Record the running version and pin floating tags (latest, 9, 9.11) to it.

    Instances share docker's local image tags, so an instance left on "latest" would be
    silently upgraded on its next start after any other instance pulled a newer image.
    """
    version = server_version(api)
    if version == "unknown":
        return
    exact = version.lstrip("v")
    changed = version != p.version
    p.version = version
    floating = p.tag in ("latest", "production") or exact.startswith(p.tag + ".")
    if floating and re.fullmatch(r"\d+\.\d+\.\d+", exact):
        info(f"Pinned '{p.name}' to image tag {exact} (was {p.tag})")
        p.tag = exact
        changed = True
    if changed:
        p.save()


def cmd_create(args) -> None:
    cfg = load_config()
    name = args.name
    if not NAME_RE.match(name):
        raise BhError("Name must be lowercase letters, digits, '-' or '_' (max 40 chars), starting with a letter/digit")
    if (PROJECTS_DIR / name / "project.json").exists():
        raise BhError(f"'{name}' already exists. Use 'bhauto.py start {name}' to start it.")
    if (PROJECTS_DIR / name).exists():
        raise BhError(f"{PROJECTS_DIR / name} exists but is not an instance; remove it first.")
    password = args.password or cfg["admin_password"]
    check_admin_password(password)
    check_neo4j_password(cfg["neo4j_password"])
    settings = dict(cfg["bloodhound"])
    settings["autostart"] = bool(cfg["autostart"]) if args.autostart is None else args.autostart == "on"
    settings["neo4j_heap"] = check_memory(args.neo4j_heap if args.neo4j_heap is not None else cfg["neo4j"].get("heap"), "Neo4j heap")
    settings["neo4j_pagecache"] = check_memory(
        args.neo4j_pagecache if args.neo4j_pagecache is not None else cfg["neo4j"].get("pagecache"), "Neo4j page cache")
    host = args.host or cfg["bind_host"]
    check_bind_host(host)
    overrides = {"web": args.web_port, "bolt": args.bolt_port, "neo4j_http": args.neo4j_http_port}
    ports = allocate_ports(cfg, host, overrides)

    p = Project(
        name=name,
        ports=ports,
        bind_host=host,
        tag=args.tag or cfg["bloodhound_tag"],
        admin_password=password,
        neo4j_password=cfg["neo4j_password"],
        settings=settings,
        created=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    p.dir.mkdir(parents=True)
    try:
        shutil.copy(TEMPLATE, p.dir / "docker-compose.yml")
        p.save()
    except BaseException:
        shutil.rmtree(p.dir, ignore_errors=True)  # don't leave a half-made instance behind
        raise
    good(f"Created '{name}' (web {ports['web']}, bolt {ports['bolt']}, neo4j http {ports['neo4j_http']}, tag {p.tag})")
    if args.no_start:
        info(f"Start it with: bhauto.py start {name}")
    else:
        info("Pulling images (only slow the first time)...")
        p.compose("pull")
        start_project(p, args.timeout)


def cmd_start(args) -> None:
    start_project(Project.load(args.name), args.timeout, new_ports=args.new_ports)


def target_projects(args) -> list[Project]:
    if getattr(args, "all", False):
        return Project.all()
    if not args.name:
        raise BhError("Give an instance name or --all")
    return [Project.load(args.name)]


def cmd_stop(args) -> None:
    states = container_states()
    for p in target_projects(args):
        if summarize(states.get(p.compose_name, {})) in ("stopped", "not created"):
            if not args.all:
                info(f"'{p.name}' is not running")
            continue
        info(f"Stopping '{p.name}'...")
        p.compose("--progress", "quiet", "stop")
        good(f"Stopped '{p.name}'")


def cmd_restart(args) -> None:
    p = Project.load(args.name)
    if summarize(p.services()) != "not created":
        info(f"Stopping '{p.name}'...")
        p.compose("--progress", "quiet", "stop")
    start_project(p, args.timeout)


def confirm(prompt: str, expected: str) -> bool:
    try:
        return input(f"{prompt} Type '{expected}' to confirm: ").strip() == expected
    except EOFError:
        return False


def cmd_delete(args) -> None:
    p = Project.load(args.name)
    if not args.yes and not confirm(f"This deletes '{p.name}' and ALL its data (containers + volumes).", p.name):
        raise BhError("Aborted")
    info(f"Removing containers and volumes for '{p.name}'...")
    p.compose("--progress", "quiet", "down", "--volumes", "--remove-orphans")
    shutil.rmtree(p.dir)
    good(f"Deleted '{p.name}'")


def cmd_list(args) -> None:
    projects = Project.all()
    if not projects:
        info("No instances yet. Create one with: bhauto.py create <name>")
        return
    states = container_states()
    header = ("NAME", "STATUS", "WEB", "BOLT", "TAG")
    rows = [
        (p.name, summarize(states.get(p.compose_name, {})), p.web_url, p.bolt_url, p.tag)
        for p in projects
    ]
    widths = [max(len(r[i]) for r in [header, *rows]) for i in range(len(header))]
    print(style("  ".join(h.ljust(w) for h, w in zip(header, widths)).rstrip(), "bold"))
    for row in rows:
        cells = [cell.ljust(w) for cell, w in zip(row, widths)]
        cells[1] = styled_status(row[1]) + " " * (widths[1] - len(row[1]))  # pad outside the color codes
        print("  ".join(cells).rstrip())


def cmd_info(args) -> None:
    p = Project.load(args.name)
    st = summarize(p.services())
    version = None
    if st == "running":
        try:
            version = server_version(Api.connect(p))
        except BhError:
            pass
    print(f"Status: {styled_status(st)}   Directory: {p.dir}")
    print_access(p, version)


def cmd_status(args) -> None:
    p = Project.load(args.name)
    p.compose("ps", "-a", check=False)


def cmd_logs(args) -> None:
    p = Project.load(args.name)
    extra = ["-f"] if args.follow else []
    try:
        p.compose("logs", "--tail", str(args.tail), *extra, *args.service, check=False)
    except KeyboardInterrupt:
        pass


def cmd_open(args) -> None:
    p = Project.load(args.name)
    if summarize(p.services()) != "running":
        warn(f"'{p.name}' does not look fully running")
    info(f"Opening {p.web_url}")
    webbrowser.open(p.web_url)


def collect_files(paths: list[str]) -> list[Path]:
    files: list[Path] = []
    for raw in paths:
        path = Path(raw).expanduser()
        if path.is_dir():
            found = sorted(f for f in path.rglob("*") if f.suffix.lower() in (".json", ".zip") and f.is_file())
            if not found:
                raise BhError(f"No .json or .zip files in {path}")
            files += found
        elif path.is_file():
            if path.suffix.lower() not in (".json", ".zip"):
                raise BhError(f"{path} is not a .json or .zip file")
            files.append(path)
        else:
            raise BhError(f"{path} does not exist")
    return files


def cmd_upload(args) -> None:
    p = Project.load(args.name)
    files = collect_files(args.paths)
    api = Api.connect(p)

    job_id = api.call("POST", "/api/v2/file-upload/start").json()["data"]["id"]
    info(f"Started upload job {job_id} with {len(files)} file(s)")
    failed = 0
    closed = False
    try:
        for f in files:
            is_zip = f.suffix.lower() == ".zip"
            # Stream from disk instead of loading whole (possibly multi-GB) files into memory.
            with f.open("rb") as fh:
                size = f.stat().st_size
                if not is_zip and fh.read(3) == b"\xef\xbb\xbf":
                    size -= 3  # SharpHound JSON often carries a UTF-8 BOM; skip it
                else:
                    fh.seek(0)
                headers = {
                    "Content-Type": "application/zip" if is_zip else "application/json",
                    "Content-Length": str(size),
                    "X-File-Upload-Name": f.name,
                }
                try:
                    api.call("POST", f"/api/v2/file-upload/{job_id}", data=fh, headers=headers, timeout=1800)
                    good(f"  uploaded {f.name} ({size / 1_048_576:.1f} MiB)")
                except BhError as e:
                    failed += 1
                    warn(f"  {f.name} rejected: {e}")
    finally:
        # Close the job even on Ctrl-C or errors, so it doesn't stay open in BloodHound.
        try:
            api.call("POST", f"/api/v2/file-upload/{job_id}/end")
            closed = True
        except BhError as e:
            warn(f"Could not close upload job {job_id}: {e}")
    if not closed:
        raise BhError(f"Upload job {job_id} could not be closed; check Administration > File Ingest in the UI")

    if failed == len(files):
        raise BhError("Every file was rejected")
    if args.no_wait:
        info("Upload finished; BloodHound is ingesting in the background")
        return

    last = None
    start = time.monotonic()
    with Status("Waiting for ingest and analysis") as status:
        while True:
            status.update()
            if args.timeout and time.monotonic() - start > args.timeout:
                raise BhError(f"Still not done after {args.timeout}s; check the UI (Administration > File Ingest)")
            jobs = api.call("GET", "/api/v2/file-upload", params={"sort_by": "-id", "limit": 50}).json()["data"]
            job = next((j for j in jobs if j["id"] == job_id), None)
            if job:
                code = job["status"]
                label = JOB_STATUS.get(code, str(code))
                if label != last:
                    status.update(f"Job {job_id}: {label}")
                    last = label
                if code in JOB_DONE:
                    break
            time.sleep(5)
    msg = f"Job {job_id} finished: {label}"
    if job.get("status_message"):
        msg += f" ({job['status_message']})"
    if job.get("failed_files") or job.get("partial_failed_files"):
        msg += f" - {job.get('failed_files', 0)} failed, {job.get('partial_failed_files', 0)} partially failed file(s)"
    (good if code == 2 else warn)(msg)


def cmd_clear(args) -> None:
    p = Project.load(args.name)
    what = "all collected graph data" + (", file ingest history and data quality history" if args.all else "")
    if not args.yes and not confirm(f"This deletes {what} from '{p.name}'.", p.name):
        raise BhError("Aborted")
    api = Api.connect(p)
    body = {"deleteCollectedGraphData": True}
    if args.all:
        body |= {"deleteFileIngestHistory": True, "deleteDataQualityHistory": True}
    initial = datapipe_status(api)
    api.call("POST", "/api/v2/clear-database", json_body=body)
    if args.no_wait:
        good("Deletion requested; BloodHound finishes it in the background")
        return
    # BloodHound's datapipe picks the request up on its next tick, purges, then re-runs analysis.
    # Done = back to idle after we saw it go busy again (purging/analyzing) since the request.
    # If something was already running, that run ending doesn't count: only an idle -> busy
    # transition after the request does.
    prev = initial.get("status")
    went_busy = False
    deadline = time.monotonic() + 600
    with Status("Waiting for BloodHound to finish deleting") as status:
        while time.monotonic() < deadline:
            time.sleep(1)
            st = datapipe_status(api)
            cur = st.get("status")
            status.update(f"Waiting for BloodHound to finish deleting (datapipe: {cur or '?'})")
            if cur == "purging" or (prev == "idle" and cur not in ("idle", None)):
                went_busy = True
            prev = cur
            if cur != "idle":
                continue
            # The whole purge + analysis can fit between two polls; then only updated_at moves.
            quick = initial.get("status") == "idle" and initial.get("updated_at") and \
                st.get("updated_at") != initial.get("updated_at")
            if went_busy or quick:
                good(f"Cleared {what} from '{p.name}'")
                return
    raise BhError("Deletion is still running after 10 minutes; check the UI")


def datapipe_status(api: Api) -> dict:
    return api.call("GET", "/api/v2/datapipe/status").json().get("data", {})


def cmd_upgrade(args) -> None:
    p = Project.load(args.name)
    old_tag = p.tag
    p.tag = args.tag or load_config()["bloodhound_tag"]
    p.write_env()
    info(f"Pulling specterops/bloodhound:{p.tag} for '{p.name}' (currently {p.version or old_tag})...")
    try:
        p.compose("pull", "bloodhound")
    except BhError:
        p.tag = old_tag
        p.write_env()
        raise BhError(f"Could not pull specterops/bloodhound:{args.tag or p.tag}; '{p.name}' was left unchanged")
    p.save()
    was_running = summarize(p.services()) in ("running", "starting", "partial")
    if was_running or args.start:
        p.compose("--progress", "quiet", "up", "-d", "--remove-orphans")
        try:
            api = wait_ready(p, args.timeout)
        except BhError as e:
            hint = ""
            if p.version:
                hint = (f"\nThe instance last ran {p.version}. Roll back with: "
                        f"bhauto.py upgrade {p.name} --tag {p.version.lstrip('v')}\n"
                        f"Jumping several major versions can fail; go one major at a time "
                        f"(e.g. --tag 8, then plain upgrade).")
            raise BhError(f"{e}{hint}")
        disable_password_expiry(p)
        remember_version(p, api)
        good(f"'{p.name}' now runs BloodHound CE {p.version}")
    else:
        good(f"Image updated; it will be used next time you run: bhauto.py start {p.name}")


def cmd_set(args) -> None:
    p = Project.load(args.name)
    changes = []
    if args.autostart is not None:
        p.settings["autostart"] = args.autostart == "on"
        changes.append(f"autostart {args.autostart}")
    for key, value, label in (("neo4j_heap", args.neo4j_heap, "Neo4j heap"),
                              ("neo4j_pagecache", args.neo4j_pagecache, "Neo4j page cache")):
        if value is not None:
            p.settings[key] = check_memory(value, label)
            changes.append(f"{label} {p.settings[key] or 'default'}")
    if not changes:
        raise BhError("Nothing to change. Options: --autostart on|off, --neo4j-heap SIZE, --neo4j-pagecache SIZE")
    p.save()
    good(f"'{p.name}': " + ", ".join(changes))
    if summarize(p.services()) in ("running", "starting", "partial"):
        info(f"Applies after a restart: bhauto.py restart {p.name}")


def volume_name(p: Project, volume: str) -> str:
    return f"{p.compose_name}_{volume}"


def cmd_backup(args) -> None:
    p = Project.load(args.name)
    if summarize(p.services()) == "not created":
        raise BhError(f"'{p.name}' has never been started, so there is no data to back up")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = Path(args.output).expanduser() if args.output else BACKUP_DIR / f"{p.name}-{stamp}.tar"
    if out.is_dir():
        out = out / f"{p.name}-{stamp}.tar"
    if out.exists():
        raise BhError(f"{out} already exists")
    out.parent.mkdir(parents=True, exist_ok=True)

    was_running = summarize(p.services()) in ("running", "starting", "partial")
    if was_running:
        info(f"Stopping '{p.name}' so the databases are consistent...")
        p.compose("--progress", "quiet", "stop")
    try:
        with tempfile.TemporaryDirectory(dir=out.parent, prefix=".bhauto-backup-") as tmp:
            tmpdir = Path(tmp)
            for vol in VOLUMES:
                info(f"Archiving {vol}...")
                with (tmpdir / f"{vol}.tar.gz").open("wb") as fh:
                    # Stream the tar through stdout so no root-owned files land on the host.
                    r = subprocess.run(
                        ["docker", "run", "--rm", "-v", f"{volume_name(p, vol)}:/data:ro", "--entrypoint", "tar",
                         HELPER_IMAGE, "czf", "-", "-C", "/data", "."],
                        stdout=fh, stderr=subprocess.PIPE, text=False,
                    )
                if r.returncode != 0:
                    raise BhError(f"Backing up {vol} failed: {r.stderr.decode(errors='replace').strip()}")
            fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # contains passwords
            with os.fdopen(fd, "wb") as fh, tarfile.open(fileobj=fh, mode="w") as tar:
                tar.add(p.dir / "project.json", arcname="project.json")
                tar.add(p.dir / "docker-compose.yml", arcname="docker-compose.yml")
                for vol in VOLUMES:
                    tar.add(tmpdir / f"{vol}.tar.gz", arcname=f"{vol}.tar.gz")
    except BaseException:
        out.unlink(missing_ok=True)
        raise
    finally:
        if was_running:
            start_project(p, args.timeout)
    good(f"Backed up '{p.name}' to {out} ({out.stat().st_size / 1_048_576:.1f} MiB)")


def cmd_restore(args) -> None:
    src = Path(args.file).expanduser()
    if not src.is_file():
        raise BhError(f"{src} does not exist")
    try:
        tar = tarfile.open(src, mode="r")
    except tarfile.TarError:
        raise BhError(f"{src} is not a bhauto backup (not a tar file)")
    with tar, tempfile.TemporaryDirectory(prefix=".bhauto-restore-", dir=PROJECTS_DIR.parent) as tmp:
        tmpdir = Path(tmp)
        wanted = {"project.json", "docker-compose.yml", *(f"{v}.tar.gz" for v in VOLUMES)}
        members = {m.name: m for m in tar.getmembers() if m.name in wanted and m.isfile()}
        if set(members) != wanted:
            raise BhError(f"{src} is not a bhauto backup (missing {', '.join(sorted(wanted - set(members)))})")
        for m in members.values():
            if hasattr(tarfile, "data_filter"):  # Python 3.11.4+
                tar.extract(m, tmpdir, filter="data")
            else:
                tar.extract(m, tmpdir)
        try:
            data = json.loads((tmpdir / "project.json").read_text())
            data["name"] = args.name or data["name"]
            p = Project(**data)
        except (ValueError, TypeError, KeyError) as e:
            raise BhError(f"project.json in {src} is damaged: {e}")

        if not NAME_RE.match(p.name):
            raise BhError(f"Invalid instance name '{p.name}'")
        if p.dir.exists():
            raise BhError(f"'{p.name}' already exists. Restore under another name with --name NEW")
        # Prefer the original ports, falling back to the next free ones.
        cfg = load_config()
        cfg["base_ports"] = dict(p.ports)
        p.ports = allocate_ports(cfg, p.bind_host, {})

        p.dir.mkdir(parents=True)
        try:
            shutil.copy(tmpdir / "docker-compose.yml", p.dir / "docker-compose.yml")
            p.save()
            # Create containers and (labelled) volumes without starting, then fill the volumes.
            p.compose("--progress", "quiet", "create")
            for vol in VOLUMES:
                info(f"Restoring {vol}...")
                with (tmpdir / f"{vol}.tar.gz").open("rb") as fh:
                    r = subprocess.run(
                        ["docker", "run", "--rm", "-i", "-v", f"{volume_name(p, vol)}:/data", "--entrypoint", "tar",
                         HELPER_IMAGE, "xzf", "-", "--numeric-owner", "-C", "/data"],
                        stdin=fh, stderr=subprocess.PIPE,
                    )
                if r.returncode != 0:
                    raise BhError(f"Restoring {vol} failed: {r.stderr.decode(errors='replace').strip()}")
        except BaseException:
            run(["docker", "compose", "-p", p.compose_name, "--progress", "quiet", "down", "--volumes"],
                cwd=p.dir, check=False, capture=True)
            shutil.rmtree(p.dir, ignore_errors=True)
            raise
    good(f"Restored '{p.name}' from {src} (web {p.ports['web']}, bolt {p.ports['bolt']})")
    if args.no_start:
        info(f"Start it with: bhauto.py start {p.name}")
    else:
        start_project(p, args.timeout)


# --------------------------------------------------------------------------- CLI


def add_setting_args(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--autostart", choices=("on", "off"), help="start with Docker / after a reboot (default from config.toml)")
    sp.add_argument("--neo4j-heap", metavar="SIZE", help="Neo4j heap size, e.g. 4G ('' = Neo4j default)")
    sp.add_argument("--neo4j-pagecache", metavar="SIZE", help="Neo4j page cache size, e.g. 4G ('' = Neo4j default)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bhauto.py",
        description="Run multiple isolated BloodHound CE instances with docker compose.",
    )
    sub = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    def add(name, func, help_text, timeout=False):
        sp = sub.add_parser(name, help=help_text, description=help_text)
        sp.set_defaults(func=func)
        if timeout:
            sp.add_argument("-t", "--timeout", type=int, default=600, help="seconds to wait for BloodHound (default 600)")
        return sp

    sp = add("create", cmd_create, "Create a new instance and start it", timeout=True)
    sp.add_argument("name")
    sp.add_argument("--tag", help="BloodHound CE image tag (default from config.toml)")
    sp.add_argument("--password", help="admin password for this instance (default from config.toml)")
    sp.add_argument("--host", help="address to publish ports on (default from config.toml)")
    sp.add_argument("--web-port", type=int)
    sp.add_argument("--bolt-port", type=int)
    sp.add_argument("--neo4j-http-port", type=int)
    sp.add_argument("--no-start", action="store_true", help="only create the files")
    add_setting_args(sp)

    sp = add("start", cmd_start, "Start an existing instance", timeout=True)
    sp.add_argument("name")
    sp.add_argument("--new-ports", action="store_true", help="pick new free ports (if the old ones are taken)")

    sp = add("stop", cmd_stop, "Stop an instance (data is kept)")
    sp.add_argument("name", nargs="?")
    sp.add_argument("--all", action="store_true", help="stop every running instance")

    sp = add("restart", cmd_restart, "Stop and start an instance", timeout=True)
    sp.add_argument("name")

    sp = add("delete", cmd_delete, "Delete an instance and all of its data")
    sp.add_argument("name")
    sp.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")

    add("list", cmd_list, "List instances and their status")

    sp = add("info", cmd_info, "Show URLs and credentials for an instance")
    sp.add_argument("name")

    sp = add("status", cmd_status, "Show the containers of an instance")
    sp.add_argument("name")

    sp = add("logs", cmd_logs, "Show container logs")
    sp.add_argument("name")
    sp.add_argument("service", nargs="*", help=f"limit to service(s): {', '.join(SERVICES)}")
    sp.add_argument("-f", "--follow", action="store_true")
    sp.add_argument("-n", "--tail", type=int, default=100, help="lines to show (default 100)")

    sp = add("open", cmd_open, "Open the web UI in your browser")
    sp.add_argument("name")

    sp = add("upload", cmd_upload, "Upload SharpHound/AzureHound/BHCE data (zips, JSON files or folders)")
    sp.add_argument("name")
    sp.add_argument("paths", nargs="+")
    sp.add_argument("--no-wait", action="store_true", help="don't wait for ingestion to finish")
    sp.add_argument("-t", "--timeout", type=int, default=0, help="max seconds to wait for ingestion (default: no limit)")

    sp = add("clear", cmd_clear, "Delete collected graph data but keep the instance")
    sp.add_argument("name")
    sp.add_argument("--all", action="store_true", help="also delete file ingest and data quality history")
    sp.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    sp.add_argument("--no-wait", action="store_true", help="don't wait for the deletion to finish")

    sp = add("set", cmd_set, "Change settings of an existing instance (applied on next restart)")
    sp.add_argument("name")
    add_setting_args(sp)

    sp = add("backup", cmd_backup, "Save an instance's data to a single file (stops it briefly)", timeout=True)
    sp.add_argument("name")
    sp.add_argument("-o", "--output", help="file or folder to write to (default: backups/<name>-<date>.tar)")

    sp = add("restore", cmd_restore, "Recreate an instance from a backup file", timeout=True)
    sp.add_argument("file")
    sp.add_argument("--name", help="restore under a different name (default: the original name)")
    sp.add_argument("--no-start", action="store_true", help="don't start it after restoring")

    sp = add("upgrade", cmd_upgrade, "Pull a newer BloodHound image and recreate the instance (data is kept)", timeout=True)
    sp.add_argument("name")
    sp.add_argument("--tag", help="target image tag, e.g. 9.11.0 or 9 (default: bloodhound_tag from config.toml, i.e. latest)")
    sp.add_argument("--start", action="store_true", help="start the instance even if it was stopped")

    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        check_docker()
        args.func(args)
    except BhError as e:
        error(str(e))
        return 1
    except KeyboardInterrupt:
        print()
        error("Interrupted")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
