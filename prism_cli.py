#!/usr/bin/env python3
"""Small Prism client for status, project opening, and MCP stdio startup."""

from __future__ import annotations

import argparse
import importlib.util
import http.client
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit
import uuid

sys.dont_write_bytecode = True

DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "orchid-1"
DEFAULT_MCP_PYTHON = str(Path.home() / ".local/share/orchid-prism/mcp-runtime/bin/python")
_BOOTSTRAP_RE = re.compile(r"^bootstrap=[A-Za-z0-9_-]{16,128}$")


def _launcher_module():
    path = Path(__file__).resolve().parent / "packaging" / "prism-launcher.py"
    spec = importlib.util.spec_from_file_location("prism_launcher", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Prism launcher is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse_project_target(value: Any) -> str:
    """Validate exactly ``prism://project/<canonical UUID>`` or a UUID."""
    if type(value) is not str or not value or "\0" in value:
        raise ValueError("project URI or UUID is required")
    if value.startswith("prism://project/"):
        project_id = value.removeprefix("prism://project/")
    else:
        project_id = value
    try:
        parsed = uuid.UUID(project_id)
    except (ValueError, AttributeError) as error:
        raise ValueError("canonical project UUID required") from error
    if str(parsed) != project_id:
        raise ValueError("canonical project UUID required")
    return project_id


parse_project_uri = parse_project_target


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, address, timeout=180):
        super().__init__("localhost", timeout=timeout)
        self.address = str(address)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.address)


def _backend(state_dir: Path, candidate: dict[str, Any]):
    """Load the candidate client only after the launcher verified its hash."""
    path = Path(candidate["files"]["orchid_mcp.py"])
    spec = importlib.util.spec_from_file_location("prism_active_mcp", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("active Prism MCP client is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.BackendClient(state_dir, connection_factory=_UnixConnection)


def status(state_dir: Path, *, client=None) -> dict[str, Any]:
    launcher = _launcher_module()
    candidate = launcher.resolve_active_candidate(state_dir, required=("service.py", "orchid_mcp.py"))
    client = client or _backend(state_dir, candidate)
    result = client.request("GET", "/prism/status")
    if isinstance(result, dict):
        return {**result, "active_candidate": {
            "version": candidate["version"], "source_hash": candidate["source_hash"]}}
    return {"service": result, "active_candidate": {
        "version": candidate["version"], "source_hash": candidate["source_hash"]}}


def open_project(target: Any, state_dir: Path, *, client=None) -> dict[str, Any]:
    project_id = parse_project_target(target)
    launcher = _launcher_module()
    candidate = launcher.resolve_active_candidate(state_dir, required=("service.py", "orchid_mcp.py"))
    client = client or _backend(state_dir, candidate)
    return client.request("POST", "/prism/open", {"project_id": project_id})


def validate_loopback_url(value: Any) -> str:
    if type(value) is not str or not value or "\0" in value:
        raise ValueError("service returned an invalid browser URL")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as error:
        raise ValueError("service returned an invalid browser URL") from error
    if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or
            parsed.username is not None or parsed.password is not None or
            port is None or not 1 <= port <= 65535 or parsed.path != "/index.html" or
            not _BOOTSTRAP_RE.fullmatch(parsed.fragment)):
        raise ValueError("service returned a non-loopback browser URL")
    try:
        query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
    except ValueError as error:
        raise ValueError("service returned an invalid browser URL") from error
    if set(query) - {"project_id", "screen"} or any(len(items) != 1 for items in query.values()):
        raise ValueError("service returned an invalid browser URL")
    if "project_id" in query and parse_project_target(query["project_id"][0]) != query["project_id"][0]:
        raise ValueError("service returned an invalid browser project")
    if "screen" in query and query["screen"] != ["workers"]:
        raise ValueError("service returned an invalid browser screen")
    return value


def monitor_url(value: Any, project_id: str) -> str:
    """Select only this project's local monitor after validating the service URL."""
    project_id = parse_project_target(project_id)
    parsed = urlsplit(validate_loopback_url(value))
    query = parse_qs(parsed.query, strict_parsing=True)
    if query.get("project_id") != [project_id]:
        raise ValueError("monitor project does not match browser session")
    selected = urlunsplit((parsed.scheme, parsed.netloc, parsed.path,
                           urlencode({"project_id": project_id, "screen": "workers"}), parsed.fragment))
    return validate_loopback_url(selected)


def open_browser(value: Any) -> str:
    url = validate_loopback_url(value)
    opener = "/usr/bin/open"
    if not Path(opener).is_file() or not os.access(opener, os.X_OK):
        raise RuntimeError("native macOS browser opener is unavailable")
    subprocess.run([opener, url], check=True)
    return url


def open_monitor(target: Any, state_dir: Path, *, client=None) -> dict[str, Any]:
    project_id = parse_project_target(target)
    issued = open_project(project_id, state_dir, client=client)
    if not isinstance(issued, dict):
        raise ValueError("service returned no browser URL")
    open_browser(monitor_url(issued.get("url"), project_id))
    return {"opened": True, "project_id": project_id, "surface": "local-browser-monitor"}


def start_mcp(state_dir: Path, *, mcp_python: str = DEFAULT_MCP_PYTHON) -> None:
    """Exec the stable launcher; it verifies active.json before MCP import."""
    _launcher_module().resolve_active_candidate(state_dir, required=("orchid_mcp.py",))
    launcher_path = Path(__file__).resolve().parent / "packaging" / "prism-launcher.py"
    if not launcher_path.is_file() or launcher_path.is_symlink():
        raise ValueError("Prism launcher is unavailable")
    if not isinstance(mcp_python, str) or not mcp_python.startswith("/") or "\0" in mcp_python:
        raise ValueError("MCP Python must be an absolute path")
    os.execv(mcp_python, [mcp_python, str(launcher_path), "--mode", "mcp",
                          "--state-dir", str(state_dir), "--mcp-python", mcp_python])


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path,
                        default=Path(os.environ.get('PRISM_SERVICE_STATE_DIR', str(DEFAULT_STATE_DIR))))
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("status", help="Read the authenticated Prism service status")
    open_parser = subparsers.add_parser("open", help="Open one selected Prism project")
    open_parser.add_argument("target", help="prism://project/<UUID> or canonical UUID")
    open_parser.add_argument("--no-browser", action="store_true",
                             help="Validate and print the local URL without launching a browser")
    open_parser.add_argument("--monitor", action="store_true",
                             help="Open the exact project's local lane monitor")
    mcp_parser = subparsers.add_parser("mcp", help="Exec the verified Prism MCP server")
    mcp_parser.add_argument("--mcp-python", default=DEFAULT_MCP_PYTHON)
    return parser.parse_args(argv)


def main(argv=None) -> int:
    try:
        args = parse_args(argv)
        if args.command == "status":
            result = status(args.state_dir)
        elif args.command == "open":
            if args.monitor and not args.no_browser:
                result = open_monitor(args.target, args.state_dir)
            else:
                result = open_project(args.target, args.state_dir)
                if not isinstance(result, dict) or "url" not in result:
                    raise ValueError("service returned no browser URL")
                result["url"] = (monitor_url(result["url"], parse_project_target(args.target))
                                 if args.monitor else validate_loopback_url(result["url"]))
                if not args.no_browser:
                    open_browser(result["url"])
        else:
            start_mcp(args.state_dir, mcp_python=args.mcp_python)
            return 0
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except Exception as error:
        print(f"Prism CLI error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
