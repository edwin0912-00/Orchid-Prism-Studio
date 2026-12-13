"""Read-only discovery of configured native runtimes.

Discovery records facts about installed binaries and trusted profiles.  It does
not start a model task, read credentials, or make an unknown executable
eligible for automatic dispatch.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Iterable, Mapping


VERSION_RE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?(?:[-+].*)?$")
KNOWN_PROVIDERS = {"codex", "claude", "antigravity"}


def _configured_path(home: Path, variable: str, default: str | None = None) -> Path | None:
    value = os.environ.get(variable, "").strip()
    if value:
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            raise ValueError(f"{variable} must be an absolute path")
        return candidate
    return home / default if default else None


def _configured_model(variable: str, default: str = "") -> str:
    return os.environ.get(variable, default).strip()


def _codex_executable(home: Path) -> Path:
    configured = _configured_path(home, "PRISM_CODEX_EXECUTABLE")
    if configured:
        return configured
    packaged = home / ".local/share/prism/codex-bin/codex"
    return packaged if packaged.is_file() else home / "bin/codex"


def version_key(value: str):
    """Return a numeric key; prerelease/build suffixes do not break ordering."""
    match = VERSION_RE.fullmatch(str(value))
    return tuple(int(part or 0) for part in match.groups()) if match else (-1, -1, -1)


def latest_file(root: str | Path, suffix: str) -> Path | None:
    root = Path(root)
    try:
        entries = root.iterdir()
    except OSError:
        return None
    versions = sorted(
        (p for p in entries if p.is_dir() and version_key(p.name)[0] >= 0),
        key=lambda p: version_key(p.name),
        reverse=True,
    )
    return next((p / suffix for p in versions if (p / suffix).is_file()), None)


def companion_path(home: str | Path | None = None) -> Path | None:
    home = Path(home) if home else Path.home()
    return latest_file(home / ".codex/plugins/cache/openai-codex/codex", "scripts/codex-companion.mjs")


def claude_path(home: str | Path | None = None) -> Path | None:
    supplied_home = home is not None
    home = Path(home) if home else Path.home()
    app = latest_file(home / "Library/Application Support/Claude/claude-code", "claude.app/Contents/MacOS/claude")
    candidates = [app, home / "bin/claude"]
    if not supplied_home or home.resolve() == Path.home().resolve():
        candidates.extend([shutil.which("claude"), "/opt/homebrew/bin/claude"])
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            try:
                return Path(candidate).resolve()
            except OSError:
                return Path(candidate)
    return None


def checked_command(argv: Iterable[str], timeout: float = 10) -> dict[str, Any]:
    """Run a bounded help/version/status probe and retain only safe metadata."""
    try:
        result = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError:
        return {"state": "missing", "exit_code": None}
    except subprocess.TimeoutExpired:
        return {"state": "timeout", "exit_code": None}
    except OSError:
        return {"state": "unavailable", "exit_code": None}
    # Inventory queries contain no prompts or credential data; retain only a
    # bounded first couple of lines, never the complete native output.
    summary = (result.stdout or result.stderr or "").splitlines()[:2]
    return {
        "state": "available" if result.returncode == 0 else "incompatible",
        "exit_code": result.returncode,
        "summary": summary,
    }


def _mtime(path: Path | None) -> int | None:
    if path is None:
        return None
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _sha(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _version(probe: dict[str, Any]) -> str | None:
    for line in probe.get("summary", ()):
        match = re.search(r"\b\d+\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z.-]+)?\b", str(line))
        if match:
            return match.group(0)
    return None


def _route(
    route_id: str,
    provider: str,
    executable: Path | None,
    profile: str,
    *,
    model: str,
    effort: str,
    billing_mode: str = "subscription",
    capabilities: tuple[str, ...] = ("code", "read", "observe", "resume", "cancel", "result"),
    secure_profile: str | None = None,
) -> dict[str, Any]:
    path = str(executable) if executable else None
    executable_ready = bool(executable and executable.is_file() and not executable.is_symlink())
    trusted = provider in KNOWN_PROVIDERS and executable_ready
    profile_ready = bool(profile) and (not profile.startswith("/") or Path(profile).exists())
    secure_ready = not secure_profile or not secure_profile.startswith("/") or Path(secure_profile).exists()
    model_ready = (isinstance(model, str) and bool(model.strip()) and
                   "\0" not in model and "\n" not in model and "\r" not in model)
    return {
        "id": route_id,
        "provider": provider,
        "executable": path,
        "profile": profile,
        **({"secure_profile": secure_profile} if secure_profile else {}),
        "model": model,
        "effort": effort,
        "billing_mode": billing_mode,
        "enabled": bool(trusted and profile_ready and secure_ready and model_ready),
        "trusted": trusted,
        "autostart_allowed": bool(trusted and model_ready),
        "capabilities": list(capabilities),
        "observed_version": None,
        "executable_mtime_ns": _mtime(executable),
    }


def default_routes(home: str | Path | None = None) -> list[dict[str, Any]]:
    """Return exact configured route records without launching any task.

    Model and executable choices are explicit route configuration.  Provider
    routes stay disabled until a model has been configured.
    """
    home = Path(home) if home else Path.home()
    codex = _codex_executable(home)
    claude = claude_path(home)
    agy = _configured_path(home, "PRISM_ANTIGRAVITY_EXECUTABLE")
    codex_profile = _configured_path(home, "PRISM_CODEX_PROFILE", ".config/orchid/provider-profiles/codex")
    claude_profile = _configured_path(home, "PRISM_CLAUDE_PROFILE", ".config/orchid/provider-profiles/claude")
    claude_secure_profile = _configured_path(
        home, "PRISM_CLAUDE_SECURE_PROFILE", ".config/orchid/provider-profiles/claude-secure")
    antigravity_profile = _configured_path(
        home, "PRISM_ANTIGRAVITY_PROFILE", ".config/orchid/provider-profiles/antigravity")
    routes = [
        _route(
            "codex-configured",
            "codex",
            codex,
            str(codex_profile) if codex_profile else "",
            model=_configured_model("PRISM_CODEX_MODEL"),
            effort=os.environ.get("PRISM_CODEX_EFFORT", "medium"),
            capabilities=("code", "read", "observe", "resume", "cancel", "result", "probe"),
        ),
        _route(
            "claude-subscription",
            "claude",
            claude,
            str(claude_profile) if claude_profile else "",
            secure_profile=str(claude_secure_profile) if claude_secure_profile else None,
            model=_configured_model("PRISM_CLAUDE_MODEL"),
            effort=os.environ.get("PRISM_CLAUDE_EFFORT", "high"),
            capabilities=("code", "read", "observe", "resume", "cancel", "result", "probe"),
        ),
        _route(
            "antigravity-configured",
            "antigravity",
            agy,
            str(antigravity_profile) if antigravity_profile else "",
            model=_configured_model("PRISM_ANTIGRAVITY_MODEL"),
            effort="high",
            capabilities=("code", "read", "observe", "resume", "cancel", "result", "probe"),
        ),
    ]
    claude_bridge = _configured_path(home, "PRISM_CLAUDE_HEALTH_BRIDGE")
    if claude_bridge:
        routes[1]["bridge_executable"] = str(claude_bridge)
    routes[2]['history_root'] = str(home / '.gemini/antigravity-cli')
    socket_path = _configured_path(home, "PRISM_CODEX_DAEMON_SOCKET",
                                   ".config/orchid/run/codex-app-server.sock")
    if socket_path and socket_path.is_socket():
        routes[0]['daemon_socket'] = str(socket_path)
    for route in routes:
        route['permissions'] = ['read', 'write']
        route['data_scopes'] = ['project']
    return routes


def _trusted_manifest(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def discover_runtimes(home: str | Path | None = None, *, manifest: str | Path | None = None) -> list[dict[str, Any]]:
    """Discover known routes and retain binary/profile changes as evidence.

    A manifest is only metadata/configuration.  Its route is still disabled if
    the executable or profile is not present, and unknown executables never
    become autostart candidates.
    """
    home = Path(home) if home else Path.home()
    routes = default_routes(home)
    manifest_data = _trusted_manifest(Path(manifest) if manifest else home / ".config/prism/routes.json")
    configured = manifest_data.get("routes", ()) if isinstance(manifest_data, dict) else ()
    by_id = {r["id"]: r for r in routes}
    for entry in configured if isinstance(configured, list) else ():
        if not isinstance(entry, dict) or entry.get("id") not in by_id:
            continue
        route = by_id[entry["id"]]
        # Only known route fields can be changed from a trusted local manifest.
        for field in ("model", "effort", "billing_mode", "enabled"):
            if field in entry and isinstance(entry[field], (str, bool)):
                route[field] = entry[field]
        if isinstance(entry.get("capabilities"), list):
            route["capabilities"] = [x for x in entry["capabilities"] if isinstance(x, str) and x]
        route["autostart_allowed"] = bool(route["autostart_allowed"] and route.get("enabled") is True)

    records: list[dict[str, Any]] = []
    checks = {
        "codex": (["--version"],),
        "claude": (["--version"],),
        "antigravity": (["--help"],),
    }
    for route in routes:
        path = Path(route["executable"]) if route.get("executable") else None
        args = checks[route["provider"]][0]
        probe = (checked_command([str(path), *args])
                 if path and path.is_file() and not path.is_symlink()
                 else {"state": "missing", "exit_code": None})
        record = dict(route)
        record.update({
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "probe": probe,
            "version": _version(probe),
            "observed_version": _version(probe),
            "executable_mtime_ns": _mtime(path),
            "executable_sha256": _sha(path),
            "auth": "unverified",
            "quota": "unknown",
            "model_access": "unverified",
            "identity_verified": False,
        })
        record["enabled"] = bool(record.get("enabled") and probe.get("state") == "available")
        record["autostart_allowed"] = bool(record.get("autostart_allowed") and record["enabled"])
        records.append(record)

    companion = companion_path(home)
    records.append({
        "id": "codex-companion",
        "provider": "codex",
        "script": str(companion) if companion else None,
        "script_sha256": _sha(companion),
        "state": "installed" if companion else "missing",
        "trusted": bool(companion),
        "autostart_allowed": False,
        "compatibility": "verify helper effort and session controls before dispatch",
    })
    records.extend(discover_unknown_cli(home))
    return records


def discover_unknown_cli(home: str | Path | None = None) -> list[dict[str, Any]]:
    """List lookalike CLIs as unverified metadata; none is start-eligible."""
    home = Path(home) if home else Path.home()
    known = {Path(r["executable"]).name for r in default_routes(home) if r.get("executable")}
    candidates = []
    for directory in (home / "bin", home / ".local/bin"):
        try:
            entries = directory.iterdir()
        except OSError:
            continue
        for path in entries:
            if path.name in known or not path.is_file() or not os.access(path, os.X_OK):
                continue
            if not any(token in path.name.casefold() for token in ("codex", "claude", "agy", "agent", "gemini")):
                continue
            candidates.append({
                "id": f"unknown:{path.name}",
                "provider": "unknown",
                "executable": str(path.resolve()),
                "profile": None,
                "enabled": False,
                "trusted": False,
                "autostart_allowed": False,
                "verification": "unknown_cli",
                "executable_mtime_ns": _mtime(path),
            })
    return sorted(candidates, key=lambda row: row["id"])


def route_changed(previous: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    """Return whether a pinned executable/profile/version fact changed."""
    if not isinstance(previous, Mapping) or not isinstance(current, Mapping):
        raise TypeError("route records must be mappings")
    fields = ("executable", "profile", "secure_profile", "version", "observed_version", "executable_mtime_ns", "executable_sha256")
    return any(previous.get(field) != current.get(field) for field in fields)


class RuntimeDiscovery:
    """Bounded periodic reconciliation of known runtime facts.

    Discovery records evidence only.  It never changes configured routes or
    starts an unknown executable; unknown lookalikes remain unverified rows.
    """

    def __init__(self, home: str | Path | None = None, *, interval: float = 60.0,
                 manifest: str | Path | None = None,
                 discover: Callable[[str | Path | None], list[dict[str, Any]]] = discover_runtimes,
                 clock: Callable[[], float] = time.monotonic):
        if type(interval) not in (int, float) or not math.isfinite(interval) or interval <= 0:
            raise ValueError("discovery interval must be positive")
        self.home = Path(home) if home else Path.home()
        self.interval = float(interval)
        self.manifest = manifest
        self._discover = discover
        self._clock = clock
        self._lock = threading.RLock()
        self._reconcile_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_checked: float | None = None
        self._records: list[dict[str, Any]] = []
        self._error: str | None = None

    def reconcile(self, *, force: bool = False) -> list[dict[str, Any]]:
        now = float(self._clock())
        with self._lock:
            if not force and self._last_checked is not None and now - self._last_checked < self.interval:
                return [dict(record) for record in self._records]
        if not self._reconcile_lock.acquire(blocking=False):
            with self._lock:
                return [dict(record) for record in self._records]
        try:
            try:
                records = self._discover(self.home, manifest=self.manifest)
                if not isinstance(records, list):
                    raise ValueError("runtime discovery returned an invalid record set")
                records = [dict(record) for record in records if isinstance(record, Mapping)]
                error = None
            except Exception as exc:
                records = None
                error = type(exc).__name__
            with self._lock:
                if records is not None:
                    self._records = records
                self._last_checked = float(self._clock())
                self._error = error
                return [dict(record) for record in self._records]
        finally:
            self._reconcile_lock.release()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "records": [dict(record) for record in self._records],
                "checked_at": self._last_checked,
                "error": self._error,
                "interval": self.interval,
            }

    def _loop(self) -> None:
        self.reconcile(force=True)
        while not self._stop.wait(self.interval):
            self.reconcile(force=True)

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self.snapshot()
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="prism-runtime-discovery", daemon=True)
            self._thread.start()
        return self.snapshot()

    def stop(self, timeout: float = 5.0) -> bool:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=max(0.0, float(timeout)))
            return not thread.is_alive()
        return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path)
    parser.add_argument("--manifest", type=Path)
    args = parser.parse_args()
    print(json.dumps(discover_runtimes(args.home, manifest=args.manifest), ensure_ascii=False, indent=2))
