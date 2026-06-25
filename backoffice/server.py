"""Local dashboard server with scan API.

Serves dashboard files from the ``dashboard/`` directory and provides POST
endpoints for triggering agent scans and managing manual backlog items.

Usage::

    python -m backoffice serve [--port 8070]

    # Or via make:
    make jobs TARGET=/path/to/repo
"""
from __future__ import annotations

import hmac
import http.server
import json
import logging
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import yaml

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Request body size limit (1 MB)
# ---------------------------------------------------------------------------

MAX_BODY_SIZE: int = 1_048_576

# ---------------------------------------------------------------------------
# Department registry
# ---------------------------------------------------------------------------

DEPT_SCRIPTS: dict[str, str] = {
    "qa": "agents/qa-scan.sh",
    "seo": "agents/seo-audit.sh",
    "ada": "agents/ada-audit.sh",
    "compliance": "agents/compliance-audit.sh",
    "monetization": "agents/monetization-audit.sh",
    "product": "agents/product-audit.sh",
    "cloud-ops": "agents/cloud-ops-audit.sh",
}

ALL_DEPTS: list[str] = list(DEPT_SCRIPTS.keys())

# ---------------------------------------------------------------------------
# Module-level state (overridden by main())
# ---------------------------------------------------------------------------

_root: Path = Path(__file__).resolve().parents[1]
_dashboard_dir: Path = _root / "dashboard"
_target_repo: str = ""
_allowed_origins: set[str] = {"http://localhost:8070", "http://127.0.0.1:8070"}

# Track running processes to prevent double-starts
running_jobs: set[str] = set()
running_lock = threading.Lock()
GITHUB_ACTIONS_ARCHIVE_JOB = "github-actions-archive"


# ---------------------------------------------------------------------------
# Manual items helpers
# ---------------------------------------------------------------------------

def _manual_items_paths(root: Path) -> tuple[Path, Path]:
    """Return (results_path, dashboard_path) for manual-items.json."""
    return (
        root / "results" / "manual-items.json",
        root / "dashboard" / "manual-items.json",
    )


def _load_manual_items(root: Path | None = None) -> list[dict]:
    """Load manual items list from the results file."""
    results_path, _ = _manual_items_paths(root or _root)
    try:
        with open(results_path) as f:
            raw = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []

    if isinstance(raw, dict):
        items = raw.get("items", [])
    else:
        items = raw

    return [item for item in items if isinstance(item, dict)]


def _save_manual_items(items: list[dict], root: Path | None = None) -> None:
    """Persist manual items to both results/ and dashboard/."""
    results_path, dashboard_path = _manual_items_paths(root or _root)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "items": items,
    }
    results_path.parent.mkdir(parents=True, exist_ok=True)
    with open(results_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
        f.write("\n")

    # Mirror into dashboard directory so the front-end can fetch it directly.
    dashboard_path.parent.mkdir(parents=True, exist_ok=True)
    with open(dashboard_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
        f.write("\n")


def _read_json(path: Path) -> dict | list | None:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


def _local_unattended_allowed() -> bool:
    """Require explicit opt-in for unattended local workflows."""
    if os.environ.get("CI") or os.environ.get("DEPLOY_CI"):
        return True
    return os.environ.get("BACK_OFFICE_ENABLE_UNATTENDED", "").lower() in {"1", "true", "yes", "on"}


def _approved_project_roots(root: Path | None = None) -> list[Path]:
    repo_root = (root or _root).resolve()
    return [
        repo_root,
        Path.home().joinpath("projects").resolve(),
    ]


def _is_within_root(candidate: Path, allowed_root: Path) -> bool:
    try:
        candidate.relative_to(allowed_root)
        return True
    except ValueError:
        return False


def _validate_local_repo_path(raw_path: str, *, root: Path | None = None) -> Path:
    candidate = Path(raw_path).expanduser().resolve(strict=False)
    for allowed_root in _approved_project_roots(root):
        if _is_within_root(candidate, allowed_root):
            return candidate
    raise ValueError(f"path is outside approved project roots: {raw_path}")


def _validate_github_repo(raw_repo: str) -> str:
    repo = raw_repo.strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("github_repo must be in owner/repo format")
    if ".." in repo or repo.startswith((".", "/", "-")):
        raise ValueError("github_repo contains invalid path characters")
    return repo


def _load_yaml_mapping(path: Path) -> dict:
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as handle:
        payload = yaml.safe_load(handle) or {}
    if not isinstance(payload, dict):
        raise ValueError(f"config file is malformed: {path}")
    return payload


def _fetch_json(url: str, *, headers: dict[str, str] | None = None, timeout: int = 5) -> dict | list | None:
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError, OSError):
        return None


def _collect_forgejo_status() -> dict:
    base_url = os.environ.get("FORGEJO_BASE_URL", "http://127.0.0.1:3300").rstrip("/")
    status = {
        "base_url": base_url,
        "healthy": False,
        "description": None,
        "user": None,
        "repo_count": None,
        "runner_count": None,
    }

    health = _fetch_json(f"{base_url}/api/healthz")
    if isinstance(health, dict):
        status["healthy"] = health.get("status") == "pass"
        status["description"] = health.get("description")

    token = os.environ.get("FORGEJO_TOKEN")
    if not token:
        return status

    headers = {"Authorization": f"token {token}", "Accept": "application/json"}
    user = _fetch_json(f"{base_url}/api/v1/user", headers=headers)
    if isinstance(user, dict):
        status["user"] = user.get("login")

    repos = _fetch_json(f"{base_url}/api/v1/user/repos?limit=100", headers=headers)
    if isinstance(repos, list):
        status["repo_count"] = len(repos)

    runners = _fetch_json(f"{base_url}/api/v1/admin/runners", headers=headers)
    if isinstance(runners, dict):
        if isinstance(runners.get("runners"), list):
            status["runner_count"] = len(runners["runners"])
        elif isinstance(runners.get("data"), list):
            status["runner_count"] = len(runners["data"])

    return status


# ---------------------------------------------------------------------------
# Agent runner helpers
# ---------------------------------------------------------------------------

def run_agent(dept: str, target: str, *, sync: bool = False,
              root: Path | None = None) -> bool:
    """Launch an agent script in a background thread.

    Returns ``True`` when the job was accepted, ``False`` if it was already
    running.
    """
    r = root or _root
    script = str(r / DEPT_SCRIPTS[dept])
    args = [script, target]
    if sync:
        args.append("--sync")

    def _run() -> None:
        try:
            subprocess.run(["bash"] + args, cwd=str(r))
        finally:
            with running_lock:
                running_jobs.discard(dept)

    with running_lock:
        if dept in running_jobs:
            return False  # Already running
        running_jobs.add(dept)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    logger.info("Started agent dept=%s target=%s", dept, target)
    return True


def init_jobs(target: str, departments: list[str], root: Path | None = None) -> None:
    """Initialize the jobs file for a set of departments."""
    r = root or _root
    subprocess.run(
        [
            "bash",
            str(r / "scripts" / "job-status.sh"),
            "init",
            target,
            " ".join(departments),
        ],
        cwd=str(r),
    )


def _worktree_is_clean(repo_path: str) -> bool:
    """Return True iff the repo at *repo_path* has no uncommitted changes."""
    import subprocess
    try:
        res = subprocess.run(
            ["git", "-C", repo_path, "status", "--porcelain"],
            capture_output=True, text=True, check=False, timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return True  # conservative: don't block on unknown state
    return res.returncode == 0 and not res.stdout.strip()


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class DashboardHandler(http.server.SimpleHTTPRequestHandler):
    """HTTP handler serving the dashboard directory with a lightweight scan API."""

    # Instance attributes injected by create_handler()
    _root: Path
    _target_repo: str
    _allowed_origins: set[str]
    _api_key: str = ""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, directory=str(self._dashboard_dir), **kwargs)

    # Override so subclasses built by create_handler() can supply their own dir
    @property
    def _dashboard_dir(self) -> str:
        return str(self._root / "dashboard")

    # ------------------------------------------------------------------
    # CORS helpers
    # ------------------------------------------------------------------

    def _origin_allowed(self) -> str | None | bool:
        """Return the origin string if allowed, None if absent, False if blocked."""
        origin = self.headers.get("Origin")
        if not origin:
            return None
        return origin if origin in self._allowed_origins else False

    def _set_cors_headers(self) -> None:
        origin = self._origin_allowed()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    # ------------------------------------------------------------------
    # Auth helpers
    # ------------------------------------------------------------------

    def _check_auth(self) -> bool:
        """Return True if the request passes operator-key auth.

        When no ``api_key`` is configured auth is disabled (open access for
        local dev).  Comparison uses :func:`hmac.compare_digest` to prevent
        timing attacks.  The key can be supplied via the ``Authorization``
        header (``Bearer <key>``) or an ``api_key`` query parameter.

        Agent-token authentication uses :meth:`_authenticate_agent` and
        is checked separately by handlers that need scoped per-agent
        identity.
        """
        key = self._api_key
        if not key:
            return True

        # Check Authorization header first (Bearer token)
        auth_header = self.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:]
            if hmac.compare_digest(token, key):
                return True

        # Fall back to X-API-Key header (matches api_server.py pattern)
        x_api_key = self.headers.get("X-API-Key", "")
        if x_api_key and hmac.compare_digest(x_api_key, key):
            return True

        # Fall back to query parameter
        from urllib.parse import parse_qs  # noqa: PLC0415
        query = urlparse(self.path).query
        params = parse_qs(query)
        param_key = params.get("api_key", [""])[0]
        if param_key and hmac.compare_digest(param_key, key):
            return True

        return False

    def _bearer_token(self) -> str:
        """Extract the Bearer token from the Authorization header (if any)."""
        auth_header = self.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            return auth_header[7:]
        return ""

    def _authenticate_agent(self):
        """Resolve the request to an :class:`AuthResult` for an agent token.

        Returns an unauthenticated AuthResult when no token is present
        or the token is unknown. Operator keys deliberately do not
        authenticate as agents — operators use the operator-key path.
        """
        from backoffice.auth import (  # noqa: PLC0415
            AuthResult,
            authenticate_token,
        )
        from backoffice.store import FileStore  # noqa: PLC0415

        token = self._bearer_token()
        if not token:
            return AuthResult(ok=False, reason="missing_token")
        # Reject the operator key when it shows up in this path —
        # operator-only endpoints use _check_auth() instead.
        if self._api_key and hmac.compare_digest(token, self._api_key):
            return AuthResult(ok=False, reason="operator_key_not_agent")
        return authenticate_token(FileStore(root=self._root), token)

    def _is_operator_authenticated(self) -> bool:
        """Operator key was presented (Bearer/header/query)."""
        return bool(self._api_key) and self._check_auth()

    # ------------------------------------------------------------------
    # Request parsing helpers
    # ------------------------------------------------------------------

    def _read_body(self) -> dict | None:
        """Read and parse a JSON request body.

        Returns ``None`` when the body exceeds :data:`MAX_BODY_SIZE`
        (after sending a 413 response) so callers can bail early.
        """
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            return {}
        if length > MAX_BODY_SIZE:
            self._json_response(413, {"error": "Payload Too Large", "max_bytes": MAX_BODY_SIZE})
            return None
        try:
            return json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, ValueError):
            return {}

    def _check_body_size(self) -> bool:
        """Return True if the Content-Length is within limits.

        Sends a 413 response and returns False when the limit is exceeded.
        """
        length = int(self.headers.get("Content-Length", 0))
        if length > MAX_BODY_SIZE:
            self._json_response(413, {"error": "Payload Too Large", "max_bytes": MAX_BODY_SIZE})
            return False
        return True

    def _json_response(self, code: int, data: dict) -> None:
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._set_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    # ------------------------------------------------------------------
    # Routing
    # ------------------------------------------------------------------

    def do_OPTIONS(self) -> None:
        """Handle CORS preflight."""
        if self._origin_allowed() is False:
            self.send_response(403)
            self.end_headers()
            return

        self.send_response(200)
        self._set_cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Content-Type, Authorization, X-API-Key")
        self.end_headers()

    def do_GET(self) -> None:
        path = urlparse(self.path).path

        # /api/health is intentionally unauthenticated — it is the
        # liveness probe load balancers, smoke tests, and the operator
        # use to confirm the service is up before attempting to auth.
        if path == "/api/health":
            self._handle_health_get()
            return

        # All other API endpoints require auth when api_key is configured
        if path.startswith("/api/") and not self._check_auth():
            self._json_response(401, {"error": "Unauthorized"})
            return

        if path == "/api/ops/status":
            self._handle_ops_status()
        elif path == "/api/ops/backends":
            self._handle_ops_backends()
        elif path == "/api/remediation-plan":
            self._handle_remediation_plan_get()
        elif path == "/api/migration-plan":
            self._handle_migration_plan_get()
        elif path == "/api/migration-plan/comparison":
            self._handle_migration_plan_comparison_get()
        elif path == "/api/tasks":
            self._handle_tasks_get()
        elif path == "/api/deploy/control":
            self._handle_deploy_control_get()
        elif path == "/api/github-actions/history":
            self._handle_github_actions_history_get()
        elif path == "/api/agents":
            self._handle_agents_get()
        elif path == "/api/runs":
            self._handle_runs_get()
        elif path == "/api/audit-events":
            self._handle_audit_events_get()
        elif path == "/api/tokens":
            self._handle_tokens_list()
        else:
            # Fall through to SimpleHTTPRequestHandler for static files
            super().do_GET()

    def do_POST(self) -> None:
        path = urlparse(self.path).path

        # Phase 9 agent endpoints accept either operator key or agent
        # token. They handle their own auth; we only enforce the body
        # size limit here.
        if self._is_agent_endpoint(path):
            if not self._check_body_size():
                return
            self._dispatch_agent_endpoint(path)
            return

        # Auth gate — same pattern as api_server.py
        if not self._check_auth():
            self._json_response(401, {"error": "Unauthorized"})
            return

        # Body size gate
        if not self._check_body_size():
            return

        if path == "/api/run-scan":
            self._handle_run_scan()
        elif path == "/api/run-all":
            self._handle_run_all()
        elif path == "/api/run-regression":
            self._handle_run_regression()
        elif path == "/api/manual-item":
            self._handle_manual_item()
        elif path == "/api/ops/audit":
            self._handle_ops_audit()
        elif path == "/api/ops/overnight/start":
            self._handle_ops_overnight_start()
        elif path == "/api/ops/overnight/stop":
            self._handle_ops_overnight_stop()
        elif path == "/api/ops/product/add":
            self._handle_ops_product_add()
        elif path == "/api/ops/product/suggest":
            self._handle_ops_product_suggest()
        elif path == "/api/ops/mentor/plan":
            self._handle_ops_mentor_plan()
        elif path == "/api/ops/product/approve":
            self._handle_ops_product_approve()
        elif path == "/api/tasks/queue-finding":
            self._handle_task_queue_finding()
        elif path == "/api/tasks/approve":
            self._handle_task_approve()
        elif path == "/api/tasks/apply-fix":
            self._handle_task_apply_fix()
        elif path == "/api/tasks/cancel":
            self._handle_task_cancel()
        elif path == "/api/tasks/request-pr":
            self._handle_task_request_pr()
        elif path == "/api/remediation-plan/item/update":
            self._handle_remediation_plan_item_update()
        elif path == "/api/remediation-plan/updates/add":
            self._handle_remediation_plan_update_add()
        elif path == "/api/remediation-plan/seed-wave-one":
            self._handle_remediation_plan_seed_wave_one()
        elif path == "/api/migration-plan/item/update":
            self._handle_migration_plan_item_update()
        elif path == "/api/migration-plan/updates/add":
            self._handle_migration_plan_update_add()
        elif path == "/api/migration-plan/seed-wave-one":
            self._handle_migration_plan_seed_wave_one()
        elif path == "/api/deploy/dispatch":
            self._handle_deploy_dispatch()
        elif path == "/api/github-actions/archive":
            self._handle_github_actions_archive()
        elif path == "/api/tokens/issue":
            self._handle_tokens_issue()
        elif path == "/api/tokens/revoke":
            self._handle_tokens_revoke()
        else:
            self.send_error(404, "Not found")

    # ------------------------------------------------------------------
    # POST handlers
    # ------------------------------------------------------------------

    def _handle_run_scan(self) -> None:
        if not self._target_repo:
            self._json_response(400, {
                "error": "No TARGET set. Start server with: make jobs TARGET=/path/to/repo"
            })
            return

        body = self._read_body()
        if body is None:
            return
        dept = body.get("department", "")

        if dept not in DEPT_SCRIPTS:
            self._json_response(400, {
                "error": f"Unknown department: {dept}",
                "valid": ALL_DEPTS,
            })
            return

        with running_lock:
            if dept in running_jobs:
                self._json_response(409, {
                    "error": f"{dept} is already running",
                    "status": "running",
                })
                return

        # Merge into an existing jobs file if present; otherwise init fresh.
        jobs_file = self._root / "results" / ".jobs.json"
        if jobs_file.exists():
            try:
                with open(jobs_file) as f:
                    jobs_data = json.load(f)
                if dept not in jobs_data.get("jobs", {}):
                    subprocess.run(
                        [
                            "bash",
                            str(self._root / "scripts" / "job-status.sh"),
                            "start",
                            dept,
                        ],
                        cwd=str(self._root),
                    )
            except (json.JSONDecodeError, OSError):
                pass
        else:
            init_jobs(self._target_repo, [dept], root=self._root)

        started = run_agent(dept, self._target_repo, sync=True, root=self._root)
        if started:
            self._json_response(200, {
                "status": "started",
                "department": dept,
                "target": self._target_repo,
            })
        else:
            self._json_response(409, {"error": f"{dept} is already running"})

    def _handle_run_all(self) -> None:
        if not self._target_repo:
            self._json_response(400, {
                "error": "No TARGET set. Start server with: make jobs TARGET=/path/to/repo"
            })
            return

        body = self._read_body()
        if body is None:
            return
        parallel = body.get("parallel", False)

        with running_lock:
            already = [d for d in ALL_DEPTS if d in running_jobs]
        if already:
            self._json_response(409, {
                "error": f"Jobs already running: {', '.join(already)}",
                "running": already,
            })
            return

        init_jobs(self._target_repo, ALL_DEPTS, root=self._root)

        if parallel:
            for dept in ALL_DEPTS:
                run_agent(dept, self._target_repo, sync=True, root=self._root)
        else:
            root_snapshot = self._root

            def _run_sequential() -> None:
                for dept in ALL_DEPTS:
                    run_agent(dept, self._target_repo, sync=True, root=root_snapshot)
                    while True:
                        with running_lock:
                            if dept not in running_jobs:
                                break
                        time.sleep(1)
                subprocess.run(
                    [
                        "bash",
                        str(root_snapshot / "scripts" / "job-status.sh"),
                        "finalize",
                    ],
                    cwd=str(root_snapshot),
                )

            t = threading.Thread(target=_run_sequential, daemon=True)
            t.start()

        self._json_response(200, {
            "status": "started",
            "departments": ALL_DEPTS,
            "target": self._target_repo,
            "parallel": parallel,
        })

    def _handle_run_regression(self) -> None:
        """Run portfolio regression in the background."""
        if self._origin_allowed() is False:
            self.send_error(403, "Origin not allowed")
            return

        runner = self._root / "scripts" / "regression-runner.py"
        if not runner.exists():
            self._json_response(500, {"error": "regression-runner.py not found"})
            return

        def _run() -> None:
            try:
                subprocess.run(["python3", str(runner)], cwd=str(self._root))
            except Exception:
                pass

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        self._json_response(200, {"status": "started"})

    def _handle_manual_item(self) -> None:
        """Append a manual backlog item and mirror to the dashboard directory."""
        if self._origin_allowed() is False:
            self.send_error(403, "Origin not allowed")
            return

        body = self._read_body()
        if body is None:
            return
        title = (body.get("title") or "").strip()
        if not title:
            self._json_response(400, {"error": "title is required"})
            return

        repo = (body.get("repo") or "").strip()
        department = (body.get("department") or "").strip()
        severity = (body.get("severity") or "medium").strip().lower()
        category = (body.get("category") or "").strip()
        bucket = (body.get("bucket") or "").strip()
        notes = (body.get("notes") or "").strip()
        product_key = (body.get("product_key") or "").strip()
        categories = body.get("categories") or []
        if isinstance(categories, str):
            categories = [c.strip() for c in categories.split(",") if c.strip()]

        items = _load_manual_items(root=self._root)
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        new_id = f"MAN-{len(items) + 1:03d}"
        item = {
            "id": new_id,
            "title": title,
            "repo": repo,
            "department": department,
            "severity": severity,
            "category": category,
            "categories": categories,
            "bucket": bucket,
            "notes": notes,
            "product_key": product_key,
            "created_at": now,
        }
        items.append(item)
        _save_manual_items(items, root=self._root)
        logger.info("Manual item added id=%s title=%r", new_id, title)
        self._json_response(200, {"ok": True, "items": items})

    # ------------------------------------------------------------------
    # Ops GET handlers
    # ------------------------------------------------------------------

    def _handle_tasks_get(self) -> None:
        """GET /api/tasks — current task queue payload."""
        payload = _read_json(self._root / "results" / "task-queue.json")
        if not isinstance(payload, dict):
            payload = {"generated_at": None, "summary": {}, "tasks": []}
        self._json_response(200, payload)

    def _handle_migration_plan_get(self) -> None:
        """GET /api/migration-plan — current migration plan payload."""
        from backoffice import migration_plan  # noqa: PLC0415

        self._json_response(200, migration_plan.load(self._root))

    def _handle_migration_plan_comparison_get(self) -> None:
        """GET /api/migration-plan/comparison — current service mapping and cost comparison."""
        from backoffice import cloud_migration_compare  # noqa: PLC0415

        self._json_response(200, cloud_migration_compare.load(self._root))

    def _handle_remediation_plan_get(self) -> None:
        """GET /api/remediation-plan — current portfolio remediation plan."""
        from backoffice import remediation_plan  # noqa: PLC0415

        self._json_response(200, remediation_plan.load(self._root))

    def _handle_deploy_control_get(self) -> None:
        """GET /api/deploy/control — live deploy inventory and recent run status."""
        from backoffice import deploy_control  # noqa: PLC0415

        try:
            payload = deploy_control.build_deploy_control_payload(self._root)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Failed to build deploy control payload")
            self._json_response(500, {"error": f"Failed to build deploy control payload: {exc}"})
            return

        self._json_response(200, payload)

    def _handle_health_get(self) -> None:
        """GET /api/health — liveness check.

        Returns 200 with a small JSON payload when the server is up
        and the file-backed store directories are accessible. Operators
        and load balancers can curl this without authenticating.
        """
        try:
            from backoffice.store import FileStore  # noqa: PLC0415

            store = FileStore(root=self._root)
            checks = {
                "config": (self._root / "config" / "backoffice.yaml").exists(),
                "results_dir_writable": store.audit_log_path().parent.exists()
                or store.audit_log_path().parent.parent.exists(),
                "dashboard_dir": (self._root / "dashboard").exists(),
            }
            healthy = all(checks.values())
            self._json_response(200 if healthy else 503, {
                "status": "ok" if healthy else "degraded",
                "checks": checks,
            })
        except Exception:  # noqa: BLE001
            logger.exception("health check failed")
            self._json_response(503, {"status": "degraded"})

    def _handle_agents_get(self) -> None:
        """GET /api/agents — agent registry snapshot."""
        from backoffice.dashboard_data import build_agents_payload  # noqa: PLC0415
        from backoffice.store import FileStore  # noqa: PLC0415

        try:
            payload = build_agents_payload(FileStore(root=self._root))
        except Exception as exc:  # noqa: BLE001
            logger.exception("Failed to build agents payload")
            self._json_response(500, {"error": f"Failed to build agents payload: {exc}"})
            return
        self._json_response(200, payload)

    def _handle_runs_get(self) -> None:
        """GET /api/runs — recent runs + active runs."""
        from backoffice.dashboard_data import build_runs_payload  # noqa: PLC0415
        from backoffice.store import FileStore  # noqa: PLC0415

        try:
            payload = build_runs_payload(FileStore(root=self._root))
        except Exception as exc:  # noqa: BLE001
            logger.exception("Failed to build runs payload")
            self._json_response(500, {"error": f"Failed to build runs payload: {exc}"})
            return
        self._json_response(200, payload)

    # ──────────────────────────────────────────────────────────────────
    # Operator-only token management
    # ──────────────────────────────────────────────────────────────────

    def _handle_tokens_list(self) -> None:
        """GET /api/tokens — list issued tokens (hashes only)."""
        from backoffice.auth import list_tokens  # noqa: PLC0415
        from backoffice.store import FileStore  # noqa: PLC0415

        if not self._is_operator_authenticated():
            self._json_response(401, {"error": "operator_only"})
            return
        tokens = list_tokens(FileStore(root=self._root))
        self._json_response(200, {
            "tokens": [
                {
                    "token_hash": t.token_hash,
                    "agent_id": t.agent_id,
                    "scopes": list(t.scopes),
                    "created_at": t.created_at,
                    "last_used_at": t.last_used_at,
                }
                for t in tokens
            ],
        })

    def _dispatch_tokens_issue(self, body: dict) -> None:
        """Operator-only issue path that reuses an already-parsed body."""
        if not self._is_operator_authenticated():
            self._json_response(401, {"error": "operator_only"})
            return
        self._issue_token_with_body(body)

    def _dispatch_tokens_revoke(self, body: dict) -> None:
        if not self._is_operator_authenticated():
            self._json_response(401, {"error": "operator_only"})
            return
        self._revoke_token_with_body(body)

    def _handle_tokens_issue(self) -> None:
        """POST /api/tokens/issue — operator issues a new agent token.

        Returns the **plaintext** in the response. The dashboard must
        capture and display it once; the server never returns it again.
        """
        if not self._is_operator_authenticated():
            self._json_response(401, {"error": "operator_only"})
            return

        body = self._read_body()
        if body is None:
            return
        self._issue_token_with_body(body)

    def _issue_token_with_body(self, body: dict) -> None:
        agent_id = (body.get("agent_id") or "").strip()
        if not agent_id:
            self._json_response(400, {"error": "agent_id required"})
            return

        scopes = body.get("scopes")
        if scopes is not None and not isinstance(scopes, list):
            self._json_response(400, {"error": "scopes must be a list"})
            return

        from backoffice.auth import issue_token  # noqa: PLC0415
        from backoffice.store import FileStore  # noqa: PLC0415

        token = issue_token(
            FileStore(root=self._root),
            agent_id=agent_id,
            scopes=scopes,
            actor=str(body.get("by") or "operator"),
        )
        self._json_response(200, {
            "ok": True,
            "agent_id": agent_id,
            "token": token,
            "warning": "store this token now — it is not retrievable",
        })

    def _handle_tokens_revoke(self) -> None:
        """POST /api/tokens/revoke — revoke a token by hash or plaintext."""
        if not self._is_operator_authenticated():
            self._json_response(401, {"error": "operator_only"})
            return
        body = self._read_body()
        if body is None:
            return
        self._revoke_token_with_body(body)

    def _revoke_token_with_body(self, body: dict) -> None:
        token = (body.get("token") or "").strip()
        token_hash = (body.get("token_hash") or "").strip()
        agent_id = (body.get("agent_id") or "").strip()

        from backoffice.auth import revoke_all_for_agent, revoke_token  # noqa: PLC0415
        from backoffice.store import FileStore  # noqa: PLC0415

        store = FileStore(root=self._root)
        if agent_id and not (token or token_hash):
            count = revoke_all_for_agent(
                store, agent_id, actor=str(body.get("by") or "operator"),
            )
            self._json_response(200, {"ok": True, "revoked": count, "agent_id": agent_id})
            return
        if not (token or token_hash):
            self._json_response(400, {"error": "token, token_hash, or agent_id required"})
            return
        ok = revoke_token(
            store,
            token=token, token_hash=token_hash,
            actor=str(body.get("by") or "operator"),
        )
        self._json_response(200, {"ok": ok})

    def _handle_audit_events_get(self) -> None:
        """GET /api/audit-events — most recent audit events."""
        from backoffice.dashboard_data import build_audit_events_payload  # noqa: PLC0415
        from backoffice.store import FileStore  # noqa: PLC0415

        try:
            payload = build_audit_events_payload(FileStore(root=self._root))
        except Exception as exc:  # noqa: BLE001
            logger.exception("Failed to build audit events payload")
            self._json_response(500, {"error": f"Failed to build audit events payload: {exc}"})
            return
        self._json_response(200, payload)

    def _handle_github_actions_history_get(self) -> None:
        """GET /api/github-actions/history — archived GitHub Actions metadata."""
        from backoffice import github_actions_history  # noqa: PLC0415

        try:
            payload = github_actions_history.build_history_payload(self._root)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Failed to build GitHub Actions history payload")
            self._json_response(500, {"error": f"Failed to build GitHub Actions history payload: {exc}"})
            return

        with running_lock:
            payload["archive_job"] = {
                "running": GITHUB_ACTIONS_ARCHIVE_JOB in running_jobs,
                "job": GITHUB_ACTIONS_ARCHIVE_JOB,
            }

        self._json_response(200, payload)

    def _handle_ops_status(self) -> None:
        """GET /api/ops/status — current operational status."""
        r = self._root
        results_dir = r / "results"

        # Jobs
        jobs: dict = {}
        jobs_file = results_dir / ".jobs.json"
        if jobs_file.exists():
            try:
                with open(jobs_file) as f:
                    jobs = json.load(f)
            except (json.JSONDecodeError, OSError):
                jobs = {}

        # Jobs history — last 10 entries
        jobs_history: list = []
        jobs_history_file = results_dir / ".jobs-history.json"
        if jobs_history_file.exists():
            try:
                with open(jobs_history_file) as f:
                    raw = json.load(f)
                if isinstance(raw, list):
                    jobs_history = raw[-10:]
                elif isinstance(raw, dict):
                    jobs_history = raw.get("history", [])[-10:]
            except (json.JSONDecodeError, OSError):
                jobs_history = []

        # Overnight
        stop_file = results_dir / ".overnight-stop"
        overnight_plan: dict | None = None
        plan_file = results_dir / "overnight-plan.json"
        if plan_file.exists():
            try:
                with open(plan_file) as f:
                    overnight_plan = json.load(f)
            except (json.JSONDecodeError, OSError):
                overnight_plan = None

        overnight_history: list = []
        history_file = results_dir / "overnight-history.json"
        if history_file.exists():
            try:
                with open(history_file) as f:
                    raw = json.load(f)
                if isinstance(raw, list):
                    overnight_history = raw[-5:]
                elif isinstance(raw, dict):
                    overnight_history = raw.get("history", [])[-5:]
            except (json.JSONDecodeError, OSError):
                overnight_history = []

        task_queue = _read_json(results_dir / "task-queue.json")
        if not isinstance(task_queue, dict):
            task_queue = {"generated_at": None, "summary": {"total": 0}, "tasks": []}

        # Backends
        backends: dict = {}
        try:
            from backoffice.backends import get_backend  # noqa: PLC0415
            from backoffice.config import load_config  # noqa: PLC0415
            cfg = load_config()
            for name, backend_cfg in cfg.agent_backends.items():
                be = get_backend(name, {
                    "command": backend_cfg.command,
                    "model": backend_cfg.model,
                    "mode": backend_cfg.mode,
                    "local_budget": backend_cfg.local_budget,
                })
                health = be.health_check()
                caps = be.capabilities()
                limits = be.check_limits()
                backends[name] = {
                    "healthy": health.healthy,
                    "status": limits.status,
                    "capabilities": asdict(caps),
                    "limits": asdict(limits),
                }
        except Exception as exc:
            logger.warning("Could not load backends for ops/status: %s", exc)
            # Fall back to showing known backends as unavailable
            for name in ("claude", "codex"):
                backends[name] = {
                    "healthy": False,
                    "status": "unavailable",
                    "capabilities": {},
                    "limits": {},
                }

        # Targets — load from config
        targets: list = []
        try:
            from backoffice.config import load_config  # noqa: PLC0415
            cfg = load_config()
            for name, target in cfg.targets.items():
                targets.append({
                    "name": name,
                    "path": target.path,
                    "language": target.language,
                    "departments": target.default_departments,
                })
        except Exception as exc:
            logger.warning("Could not load targets for ops/status: %s", exc)

        self._json_response(200, {
            "jobs": jobs,
            "jobs_history": jobs_history,
            "overnight": {
                "running": False,  # Best-effort: no PID tracking currently
                "stop_file_exists": stop_file.exists(),
                "plan": overnight_plan,
                "history": overnight_history,
            },
            "task_queue": task_queue,
            "backends": backends,
            "forgejo": _collect_forgejo_status(),
            "targets": targets,
        })

    def _handle_ops_backends(self) -> None:
        """GET /api/ops/backends — backend health and routing info."""
        backends: dict = {}
        routing_policy: dict = {}
        try:
            from backoffice.backends import get_backend  # noqa: PLC0415
            from backoffice.config import load_config  # noqa: PLC0415
            cfg = load_config()
            routing_policy = dict(cfg.routing_policy.fallback_order)
            for name, backend_cfg in cfg.agent_backends.items():
                be = get_backend(name, {
                    "command": backend_cfg.command,
                    "model": backend_cfg.model,
                    "mode": backend_cfg.mode,
                    "local_budget": backend_cfg.local_budget,
                })
                health = be.health_check()
                caps = be.capabilities()
                limits = be.check_limits()
                backends[name] = {
                    "healthy": health.healthy,
                    "capabilities": asdict(caps),
                    "limits": asdict(limits),
                }
        except Exception as exc:
            logger.warning("Could not load backends for ops/backends: %s", exc)
            self._json_response(500, {"error": f"Failed to load backends: {exc}"})
            return

        self._json_response(200, {
            "backends": backends,
            "routing_policy": routing_policy,
        })

    # ------------------------------------------------------------------
    # Ops POST handlers
    # ------------------------------------------------------------------

    def _handle_ops_audit(self) -> None:
        """POST /api/ops/audit — trigger an audit run."""
        body = self._read_body()
        if body is None:
            return
        if not body:
            self._json_response(400, {"error": "Request body required"})
            return

        target_name = (body.get("target") or "").strip()
        if not target_name:
            self._json_response(400, {"error": "target is required"})
            return

        departments: list[str] = body.get("departments") or ALL_DEPTS
        if isinstance(departments, str):
            departments = [d.strip() for d in departments.split(",") if d.strip()]
        invalid_depts = [d for d in departments if d not in DEPT_SCRIPTS]
        if invalid_depts:
            self._json_response(400, {
                "error": f"Unknown departments: {', '.join(invalid_depts)}",
                "valid": ALL_DEPTS,
            })
            return

        mode = (body.get("mode") or "parallel").strip()
        if mode not in ("parallel", "sequential", "full-scan"):
            self._json_response(400, {
                "error": f"Invalid mode: {mode}",
                "valid": ["parallel", "sequential", "full-scan"],
            })
            return

        # Resolve target path from config
        target_path = ""
        try:
            from backoffice.config import load_config  # noqa: PLC0415
            cfg = load_config()
            t = cfg.targets.get(target_name)
            if t and t.path:
                target_path = t.path
        except Exception as e:
            logger.error(f"Failed to load config: {e}")

        if not target_path:
            self._json_response(400, {
                "error": f"Unknown target: {target_name}. Register it in config/backoffice.yaml",
            })
            return

        # Build the make command
        if mode == "parallel":
            make_target = "audit-all-parallel"
        elif mode == "full-scan":
            make_target = "full-scan"
        else:
            make_target = "audit-all"

        cmd_str = f"make {make_target} TARGET={target_path}"

        try:
            subprocess.Popen(
                ["make", make_target, f"TARGET={target_path}"],
                cwd=str(self._root),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            self._json_response(500, {"error": f"Failed to launch audit: {exc}"})
            return

        logger.info("ops/audit started: %s", cmd_str)
        self._json_response(200, {
            "status": "started",
            "command": cmd_str,
            "target": target_name,
            "target_path": target_path,
            "departments": departments,
            "mode": mode,
        })

    def _handle_ops_overnight_start(self) -> None:
        """POST /api/ops/overnight/start — start the overnight loop."""
        if not _local_unattended_allowed():
            self._json_response(403, {
                "error": (
                    "Unattended local workflows are disabled by default. "
                    "Set BACK_OFFICE_ENABLE_UNATTENDED=1 to enable overnight runs."
                )
            })
            return

        body = self._read_body()
        if body is None:
            return

        interval = int(body.get("interval") or 120)
        targets_str = (body.get("targets") or "").strip()
        dry_run = bool(body.get("dry_run", False))

        overnight_script = self._root / "scripts" / "overnight.sh"
        if not overnight_script.exists():
            self._json_response(500, {"error": "scripts/overnight.sh not found"})
            return

        cmd_parts = ["bash", str(overnight_script), "--interval", str(interval)]
        if targets_str:
            cmd_parts += ["--targets", targets_str]
        if dry_run:
            cmd_parts.append("--dry-run")

        cmd_str = " ".join(cmd_parts)

        try:
            subprocess.Popen(
                cmd_parts,
                cwd=str(self._root),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            self._json_response(500, {"error": f"Failed to launch overnight loop: {exc}"})
            return

        logger.info("ops/overnight/start: %s", cmd_str)
        self._json_response(200, {
            "status": "started",
            "command": cmd_str,
            "interval": interval,
            "targets": targets_str or "all",
            "dry_run": dry_run,
        })

    def _handle_ops_overnight_stop(self) -> None:
        """POST /api/ops/overnight/stop — stop the overnight loop gracefully."""
        stop_file = self._root / "results" / ".overnight-stop"
        try:
            stop_file.parent.mkdir(parents=True, exist_ok=True)
            stop_file.touch()
        except OSError as exc:
            self._json_response(500, {"error": f"Failed to create stop file: {exc}"})
            return

        logger.info("ops/overnight/stop: stop file created at %s", stop_file)
        self._json_response(200, {
            "status": "stop_requested",
            "stop_file": str(stop_file),
            "message": "Overnight loop will stop after the current phase completes.",
        })

    def _task_queue_context(self):
        from backoffice.tasks import load_context  # noqa: PLC0415

        return load_context(
            self._root / "config" / "task-queue.yaml",
            self._root / "config" / "targets.yaml",
            self._root / "results",
            self._root / "dashboard",
        )

    # ──────────────────────────────────────────────────────────────────
    # Phase 9 agent endpoint dispatch
    # ──────────────────────────────────────────────────────────────────

    _AGENT_ROUTE_PATTERNS = (
        re.compile(r"^/api/tasks/(?P<task_id>[^/]+)/checkout$"),
        re.compile(r"^/api/runs/(?P<run_id>[^/]+)/log$"),
        re.compile(r"^/api/runs/(?P<run_id>[^/]+)/cost$"),
        re.compile(r"^/api/runs/(?P<run_id>[^/]+)/ready-for-review$"),
        re.compile(r"^/api/runs/(?P<run_id>[^/]+)/cancel$"),
    )
    _APPROVAL_REQUEST_RE = re.compile(r"^/api/approvals/request$")
    _APPROVAL_DECIDE_RE = re.compile(r"^/api/approvals/(?P<approval_id>[^/]+)/decide$")
    _OPERATOR_TOKEN_ROUTES = ("/api/tokens/issue", "/api/tokens/revoke")

    def _is_agent_endpoint(self, path: str) -> bool:
        if path == "/api/approvals/request":
            return True
        if self._APPROVAL_DECIDE_RE.match(path):
            return True
        if path in self._OPERATOR_TOKEN_ROUTES:
            # Token endpoints self-handle operator-only auth so a
            # missing token returns ``operator_only`` instead of a
            # generic ``Unauthorized``.
            return True
        for pat in self._AGENT_ROUTE_PATTERNS:
            if pat.match(path):
                return True
        return False

    def _dispatch_agent_endpoint(self, path: str) -> None:
        from backoffice.agent_api import (  # noqa: PLC0415
            handle_checkout,
            handle_decide_approval,
            handle_request_approval,
            handle_run_cancel,
            handle_run_cost,
            handle_run_log,
            handle_run_ready_for_review,
        )
        from backoffice.budgets import from_config as budgets_from_config  # noqa: PLC0415
        from backoffice.config import load_config  # noqa: PLC0415
        from backoffice.store import FileStore  # noqa: PLC0415

        body = self._read_body()
        if body is None:
            return  # 413 already sent

        store = FileStore(root=self._root)
        auth = self._authenticate_agent()

        # Operator-only token routes. Body is already parsed; dispatch
        # to the legacy helpers via a small adapter that reuses it.
        if path == "/api/tokens/issue":
            self._dispatch_tokens_issue(body)
            return
        if path == "/api/tokens/revoke":
            self._dispatch_tokens_revoke(body)
            return

        # Approval request — agent OR operator may call it.
        if path == "/api/approvals/request":
            if not auth.ok:
                # Allow operator-key callers; synthesize an operator AuthResult.
                if self._is_operator_authenticated():
                    from backoffice.auth import AuthResult, DEFAULT_AGENT_SCOPES  # noqa: PLC0415
                    auth = AuthResult(ok=True, agent_id="operator", scopes=DEFAULT_AGENT_SCOPES)
                else:
                    self._json_response(401, {"error": auth.reason or "unauthenticated"})
                    return
            code, payload = handle_request_approval(store, auth, body=body)
            self._json_response(code, payload)
            return

        # Approval decide — operator-only.
        m = self._APPROVAL_DECIDE_RE.match(path)
        if m:
            operator = self._is_operator_authenticated()
            from backoffice.auth import AuthResult  # noqa: PLC0415
            decider_auth = auth if auth.ok else AuthResult(ok=True, agent_id="operator", scopes=())
            code, payload = handle_decide_approval(
                store,
                decider_auth,
                approval_id=m.group("approval_id"),
                body=body,
                operator_authenticated=operator,
            )
            self._json_response(code, payload)
            return

        # Per-agent endpoints — must authenticate as an agent.
        if not auth.ok:
            self._json_response(401, {"error": auth.reason or "unauthenticated"})
            return

        for pat in self._AGENT_ROUTE_PATTERNS:
            m = pat.match(path)
            if not m:
                continue
            try:
                config = load_config()
                budgets = budgets_from_config(config.budgets) or None
            except Exception:  # noqa: BLE001
                budgets = None
            if pat.pattern.endswith("/checkout$"):
                code, payload = handle_checkout(
                    store, auth, task_id=m.group("task_id"), body=body, budgets=budgets,
                )
            elif pat.pattern.endswith("/log$"):
                code, payload = handle_run_log(store, auth, run_id=m.group("run_id"), body=body)
            elif pat.pattern.endswith("/cost$"):
                code, payload = handle_run_cost(store, auth, run_id=m.group("run_id"), body=body)
            elif pat.pattern.endswith("/ready-for-review$"):
                code, payload = handle_run_ready_for_review(
                    store, auth, run_id=m.group("run_id"), body=body,
                )
            elif pat.pattern.endswith("/cancel$"):
                code, payload = handle_run_cancel(store, auth, run_id=m.group("run_id"), body=body)
            else:  # pragma: no cover
                self._json_response(404, {"error": "not_found"})
                return
            self._json_response(code, payload)
            return

        self._json_response(404, {"error": "not_found"})

    def _guard_transition(self, from_state: str, to_state: str) -> bool:
        """Return False (and emit a 409) when the transition is illegal."""
        from backoffice.domain.state_machines import (  # noqa: PLC0415
            TASK_TRANSITIONS,
            is_legal_task_transition,
        )
        if is_legal_task_transition(from_state, to_state):
            return True
        legal = sorted(TASK_TRANSITIONS.get(from_state, set()))
        self._json_response(
            409,
            {
                "error": "illegal_transition",
                "from": from_state,
                "to": to_state,
                "legal_targets": legal,
            },
        )
        return False

    def _emit_task_transition_audit(
        self,
        task_id: str,
        from_state: str,
        to_state: str,
        actor: str,
        reason: str,
        *,
        action: str = "task.transition",
        extra_after: dict | None = None,
    ) -> None:
        """Append a structured audit event for a task state change.

        Best-effort: failures here must never break the response.
        Phase 4+ will refactor handlers onto :meth:`Store.transition_task`.
        """
        try:
            from backoffice.domain import AuditEvent, iso_now  # noqa: PLC0415
            from backoffice.store import FileStore  # noqa: PLC0415

            store = FileStore(root=self._root)
            after = {"status": to_state}
            if extra_after:
                after.update(extra_after)
            store.append_audit_event(
                AuditEvent(
                    at=iso_now(),
                    actor_id=actor,
                    action=action,
                    subject_kind="task",
                    subject_id=task_id,
                    before={"status": from_state},
                    after=after,
                    reason=reason,
                )
            )
        except Exception:  # noqa: BLE001
            logger.exception("failed to emit task transition audit event")

    def _save_task_queue(self, context) -> dict:
        from backoffice.tasks import save_payload  # noqa: PLC0415

        return save_payload(
            context.payload,
            context.targets,
            context.config_path,
            context.results_dir,
            context.dashboard_dir,
        )

    def _task_response(self, task: dict, message: str, status: int = 200) -> None:
        self._json_response(status, {"ok": True, "message": message, "task": task})

    def _add_product_from_payload(self, body: dict) -> dict:
        name = (body.get("name") or "").strip()
        if not name:
            raise ValueError("name is required")

        source = (body.get("source") or "local").strip()
        github_repo = (body.get("github_repo") or "").strip()
        local_path = (body.get("local_path") or "").strip()
        language = (body.get("language") or "").strip()
        departments: list[str] = body.get("departments") or ALL_DEPTS
        if isinstance(departments, str):
            departments = [d.strip() for d in departments.split(",") if d.strip()]
        autonomy: dict = body.get("autonomy") or {}

        if source not in {"local", "github", "both"}:
            raise ValueError("source must be one of: local, github, both")
        if not all(dept in ALL_DEPTS for dept in departments):
            raise ValueError("departments contains unsupported entries")

        if source in ("github", "both"):
            if not github_repo:
                raise ValueError("github_repo is required when source is 'github' or 'both'")
            github_repo = _validate_github_repo(github_repo)
            clone_dest = local_path or str(Path.home() / "projects" / name)
            clone_dest_path = _validate_local_repo_path(clone_dest, root=self._root)
            if not clone_dest_path.exists():
                try:
                    result = subprocess.run(
                        ["gh", "repo", "clone", github_repo, str(clone_dest_path)],
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )
                    if result.returncode != 0:
                        result = subprocess.run(
                            ["git", "clone", f"https://github.com/{github_repo}.git", str(clone_dest_path)],
                            capture_output=True,
                            text=True,
                            timeout=120,
                        )
                    if result.returncode != 0:
                        raise OSError(f"Clone failed: {result.stderr.strip()}")
                except subprocess.TimeoutExpired as exc:
                    raise OSError("Clone timed out after 120s") from exc
            resolved_path = str(clone_dest_path)
        else:
            resolved_path = str(_validate_local_repo_path(local_path or str(Path.home() / "projects" / name), root=self._root))

        config_path = self._root / "config" / "backoffice.yaml"
        config_payload = _load_yaml_mapping(config_path)
        targets = config_payload.get("targets")
        if targets is None:
            targets = {}
            config_payload["targets"] = targets
        if not isinstance(targets, dict):
            raise ValueError("config/backoffice.yaml targets section is malformed")
        targets[name] = {
            "path": resolved_path,
            "language": language or "unknown",
            "default_departments": departments,
            "lint_command": "",
            "test_command": "",
            "deploy_command": "",
            "context": f"{name} - added via Back Office approval workflow.\n",
        }
        if autonomy:
            targets[name]["autonomy"] = {k: bool(v) for k, v in autonomy.items()}

        config_path.parent.mkdir(parents=True, exist_ok=True)
        with open(config_path, "w", encoding="utf-8") as f:
            yaml.safe_dump(config_payload, f, sort_keys=False)

        targets_config_path = self._root / "config" / "targets.yaml"
        if targets_config_path.exists():
            targets_payload = _load_yaml_mapping(targets_config_path)
            target_list = targets_payload.get("targets")
            if target_list is None:
                target_list = []
                targets_payload["targets"] = target_list
            if isinstance(target_list, list):
                target_list = [item for item in target_list if isinstance(item, dict) and item.get("name") != name]
                target_list.append({
                    "name": name,
                    "path": resolved_path,
                    "language": language or "unknown",
                    "default_departments": departments,
                    "lint_command": "",
                    "test_command": "",
                    "coverage_command": "",
                    "deploy_command": "",
                    "context": f"{name} - added via Back Office approval workflow.\n",
                    "autonomy": {k: bool(v) for k, v in autonomy.items()},
                })
                targets_payload["targets"] = target_list
                with open(targets_config_path, "w", encoding="utf-8") as f:
                    yaml.safe_dump(targets_payload, f, sort_keys=False)

        return {
            "status": "added",
            "name": name,
            "path": resolved_path,
            "language": language or "unknown",
            "departments": departments,
        }

    def _handle_task_queue_finding(self) -> None:
        """POST /api/tasks/queue-finding — queue a finding for human approval."""
        body = self._read_body()
        if body is None:
            return
        finding = body.get("finding") if isinstance(body.get("finding"), dict) else body
        if not finding or not (finding.get("title") or "").strip() or not (finding.get("repo") or "").strip():
            self._json_response(400, {"error": "finding title and repo are required"})
            return

        from backoffice.tasks import create_finding_task, ensure_task_defaults  # noqa: PLC0415

        context = self._task_queue_context()
        task, created = create_finding_task(context, finding, actor=(body.get("by") or "dashboard"))
        payload = self._save_task_queue(context)
        task = ensure_task_defaults(task, context.targets)
        self._json_response(200 if created else 409, {
            "ok": created,
            "created": created,
            "task": task,
            "summary": payload.get("summary", {}),
            "message": "Finding queued for approval." if created else "Finding already exists in queue.",
        })

    def _handle_task_approve(self) -> None:
        """POST /api/tasks/approve — approve a queue item for human-reviewed execution."""
        body = self._read_body()
        if body is None:
            return
        task_id = (body.get("id") or "").strip()
        if not task_id:
            self._json_response(400, {"error": "id is required"})
            return

        from backoffice.tasks import append_history, find_task, iso_now  # noqa: PLC0415

        context = self._task_queue_context()
        try:
            task = find_task(context.payload.setdefault("tasks", []), task_id)
        except ValueError as exc:
            self._json_response(404, {"error": str(exc)})
            return
        actor = (body.get("by") or "operator").strip()
        note = (body.get("note") or "Approved for queued implementation").strip()
        from_state = str(task.get("status", "proposed"))
        if not self._guard_transition(from_state, "ready"):
            return
        task["status"] = "ready"
        task["updated_at"] = iso_now()
        task["approval"] = {
            **task.get("approval", {}),
            "approved_at": iso_now(),
            "approved_by": actor,
            "note": note,
        }
        append_history(task, "ready", actor, note)
        self._save_task_queue(context)
        self._emit_task_transition_audit(
            task_id, from_state, "ready", actor, note, action="task.approve"
        )
        self._task_response(task, "Task approved and moved to ready queue.")

    def _handle_task_apply_fix(self) -> None:
        """POST /api/tasks/apply-fix — run the safe-apply framework against a queued task.

        Body: ``{"id": "<task-id>", "dry_run": true, "by": "operator"}``.

        - Task must be in ``ready`` state (post-approval).
        - Looks up the source finding by id from the target's results dir.
        - Resolves the target's path / lint_command / test_command from config.
        - Calls ``backoffice.apply.runner.apply_finding`` with the target's autonomy
          policy honored (``allow_fix`` gate, ``allow_auto_commit`` gate).
        - Dry-run: task stays at ``ready``, returns the diff + outcome.
        - Real apply: task transitions to ``ready_for_review`` (success) or ``blocked`` (failure).
        """
        body = self._read_body()
        if body is None:
            return
        task_id = (body.get("id") or "").strip()
        if not task_id:
            self._json_response(400, {"error": "id is required"})
            return
        dry_run = bool(body.get("dry_run", True))
        actor = (body.get("by") or "operator").strip()

        from backoffice.apply.runner import _load_findings, apply_finding  # noqa: PLC0415
        from backoffice.config import load_config  # noqa: PLC0415
        from backoffice.policy import evaluate_gate  # noqa: PLC0415
        from backoffice.tasks import append_history, find_task, iso_now  # noqa: PLC0415

        context = self._task_queue_context()
        try:
            task = find_task(context.payload.setdefault("tasks", []), task_id)
        except ValueError as exc:
            self._json_response(404, {"error": str(exc)})
            return

        if task.get("task_type") != "finding_fix":
            self._json_response(409, {
                "error": "task is not a finding_fix",
                "task_type": task.get("task_type"),
            })
            return

        from_state = str(task.get("status", "proposed"))
        if from_state != "ready":
            self._json_response(409, {
                "error": "task must be in 'ready' state to apply",
                "from": from_state,
            })
            return

        repo_name = task.get("repo", "")
        finding_id = (task.get("source_finding") or {}).get("id", "")
        if not repo_name or not finding_id:
            self._json_response(409, {"error": "task is missing source_finding.id or repo"})
            return

        try:
            cfg = load_config()
        except Exception as exc:  # noqa: BLE001
            self._json_response(500, {"error": f"config load failed: {exc}"})
            return
        target = cfg.targets.get(repo_name)
        if target is None:
            self._json_response(404, {"error": f"target {repo_name!r} not in config"})
            return

        # Look up the source finding by id across both AI and deterministic files.
        results_dir = str(cfg.root / "results")
        findings = _load_findings(repo_name, results_dir)
        finding = next((f for f in findings if f.get("id") == finding_id), None)
        if finding is None:
            self._json_response(404, {
                "error": f"source finding {finding_id!r} not found in results/{repo_name}/",
            })
            return

        # Honor the fix gate.
        fix_decision = evaluate_gate(target.autonomy, "fix", {
            "worktree_clean": _worktree_is_clean(target.path),
        })
        if not fix_decision.allow and not dry_run:
            self._json_response(403, {
                "error": "fix gate denied",
                "reason": fix_decision.reason,
            })
            return
        auto_commit_decision = evaluate_gate(target.autonomy, "auto_commit", {})

        # Run the safe-apply pipeline.
        try:
            outcome = apply_finding(
                finding,
                target_name=repo_name,
                target_path=target.path,
                lint_command=target.lint_command,
                test_command=target.test_command,
                dry_run=dry_run,
                auto_commit_allowed=auto_commit_decision.allow,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("apply_finding crashed for task %s", task_id)
            self._json_response(500, {"error": f"apply failed: {exc}"})
            return

        # Map outcome → task state changes (only on real apply, never on dry-run).
        target_status = None
        commit_message = None
        if not dry_run:
            if outcome.status in ("applied", "applied-uncommitted"):
                target_status = "ready_for_review"
                commit_message = (
                    f"Applied via {outcome.strategy}; branch={outcome.branch}; "
                    f"awaiting human review."
                )
            elif outcome.status == "rolled-back":
                target_status = "blocked"
                commit_message = f"Rolled back: {outcome.reason}"
            elif outcome.status == "failed":
                target_status = "blocked"
                commit_message = f"Apply failed: {outcome.reason}"
            elif outcome.status == "skipped":
                # Skipped is informational; leave task at ready for the operator.
                pass

        if target_status:
            if not self._guard_transition(from_state, target_status):
                return
            task["status"] = target_status
            task["updated_at"] = iso_now()
            task.setdefault("apply_runs", []).append({
                "at": iso_now(),
                "actor": actor,
                "dry_run": dry_run,
                "outcome": outcome.to_dict(),
            })
            if outcome.branch:
                task["branch"] = outcome.branch
            append_history(task, target_status, actor, commit_message or outcome.reason)
            self._save_task_queue(context)
            self._emit_task_transition_audit(
                task_id, from_state, target_status, actor,
                commit_message or outcome.reason,
                action="task.apply_fix",
                extra_after={"branch": outcome.branch, "strategy": outcome.strategy},
            )
        else:
            # Dry-run or skipped — record the run without mutating state.
            task.setdefault("apply_runs", []).append({
                "at": iso_now(),
                "actor": actor,
                "dry_run": dry_run,
                "outcome": outcome.to_dict(),
            })
            self._save_task_queue(context)

        self._json_response(200, {
            "ok": outcome.status in ("dry-run", "applied", "applied-uncommitted"),
            "task": task,
            "outcome": outcome.to_dict(),
            "dry_run": dry_run,
            "message": (
                f"Dry-run complete: {outcome.status}" if dry_run
                else f"Apply complete: {outcome.status} ({outcome.reason})"
            ),
        })

    def _handle_task_cancel(self) -> None:
        """POST /api/tasks/cancel — reject or cancel a queue item."""
        body = self._read_body()
        if body is None:
            return
        task_id = (body.get("id") or "").strip()
        if not task_id:
            self._json_response(400, {"error": "id is required"})
            return

        from backoffice.tasks import append_history, find_task, iso_now  # noqa: PLC0415

        context = self._task_queue_context()
        try:
            task = find_task(context.payload.setdefault("tasks", []), task_id)
        except ValueError as exc:
            self._json_response(404, {"error": str(exc)})
            return
        actor = (body.get("by") or "operator").strip()
        note = (body.get("note") or "Cancelled during approval review").strip()
        from_state = str(task.get("status", "proposed"))
        if not self._guard_transition(from_state, "cancelled"):
            return
        task["status"] = "cancelled"
        task["updated_at"] = iso_now()
        append_history(task, "cancelled", actor, note)
        self._save_task_queue(context)
        self._emit_task_transition_audit(
            task_id, from_state, "cancelled", actor, note, action="task.cancel"
        )
        self._task_response(task, "Task cancelled.")

    def _handle_task_request_pr(self) -> None:
        """POST /api/tasks/request-pr — create a draft GitHub PR for approval."""
        body = self._read_body()
        if body is None:
            return
        task_id = (body.get("id") or "").strip()
        if not task_id:
            self._json_response(400, {"error": "id is required"})
            return

        from backoffice.tasks import append_history, find_task, iso_now  # noqa: PLC0415

        context = self._task_queue_context()
        try:
            task = find_task(context.payload.setdefault("tasks", []), task_id)
        except ValueError as exc:
            self._json_response(404, {"error": str(exc)})
            return
        repo_path_raw = task.get("target_path") or ""
        try:
            repo_path = _validate_local_repo_path(repo_path_raw, root=self._root)
        except ValueError:
            self._json_response(400, {"error": f"task target_path is outside approved roots: {repo_path_raw}"})
            return
        if not repo_path_raw or not repo_path.exists():
            self._json_response(400, {"error": f"task target_path is missing or does not exist: {repo_path}"})
            return

        try:
            branch_result = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=str(repo_path),
                capture_output=True,
                text=True,
                timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self._json_response(500, {"error": f"Could not determine current branch: {exc}"})
            return

        branch = branch_result.stdout.strip()
        if branch_result.returncode != 0 or not branch:
            self._json_response(500, {"error": branch_result.stderr.strip() or "Could not determine current branch"})
            return
        if branch in {"main", "master"}:
            self._json_response(409, {"error": "Refusing to create PR from default branch. Use a review branch first."})
            return

        # State-machine guard: only ready_for_review/in_progress/blocked can open a PR.
        from_state = str(task.get("status", "proposed"))
        if not self._guard_transition(from_state, "pr_open"):
            return

        pr_title = (body.get("title") or f"Review: {task.get('title', 'Queued work')}").strip()

        # Compose the PR body via backoffice.workspaces.pr_body so every
        # PR carries Back Office provenance (task / run / approval /
        # branch). pr_body() raises PRGuardError when attached test
        # results show a failure — propagate as a 409.
        pr_body_text = (body.get("body") or "").strip()
        if not pr_body_text:
            from backoffice.workspaces import (  # noqa: PLC0415
                PRGuardError,
                pr_body as render_pr_body,
            )
            approval = task.get("approval") or {}
            try:
                pr_body_text = render_pr_body(
                    task_id=str(task.get("id", "")),
                    task_title=str(task.get("title", "")),
                    repo=str(task.get("repo", "")),
                    run_id=str(task.get("current_run_id", "")),
                    approval_id=str(approval.get("id", "")),
                    workspace_id="",
                    branch=branch,
                )
            except PRGuardError as exc:
                self._json_response(409, {"error": "tests_failed", "detail": str(exc)})
                return

        try:
            pr_result = subprocess.run(
                ["gh", "pr", "create", "--draft", "--title", pr_title, "--body", pr_body_text],
                cwd=str(repo_path),
                capture_output=True,
                text=True,
                timeout=90,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self._json_response(500, {"error": f"Failed to create GitHub PR: {exc}"})
            return

        if pr_result.returncode != 0:
            self._json_response(500, {"error": pr_result.stderr.strip() or "gh pr create failed"})
            return

        pr_url = pr_result.stdout.strip().splitlines()[-1] if pr_result.stdout.strip() else ""
        actor = (body.get("by") or "operator").strip()
        task["status"] = "pr_open"
        task["updated_at"] = iso_now()
        task["pr"] = {
            "url": pr_url,
            "title": pr_title,
            "branch": branch,
            "created_at": iso_now(),
        }
        append_history(task, "pr_open", actor, f"Draft PR opened on branch {branch}")
        self._save_task_queue(context)
        self._emit_task_transition_audit(
            task_id,
            from_state,
            "pr_open",
            actor,
            f"Draft PR opened on branch {branch}",
            action="task.request_pr",
            extra_after={"pr_url": pr_url, "branch": branch},
        )
        self._json_response(200, {"ok": True, "task": task, "pr_url": pr_url})

    def _handle_migration_plan_item_update(self) -> None:
        """POST /api/migration-plan/item/update — update a migration plan item."""
        from backoffice import migration_plan  # noqa: PLC0415

        body = self._read_body()
        if body is None:
            return
        collection = (body.get("collection") or "").strip()
        item_id = (body.get("id") or "").strip()
        if not collection or not item_id:
            self._json_response(400, {"error": "collection and id are required"})
            return

        try:
            payload = migration_plan.update_item(
                self._root,
                collection,
                item_id,
                status=(body.get("status") or None),
                target=(body.get("target") or None),
                dns_target=(body.get("dns_target") or None),
                registration_target=(body.get("registration_target") or None),
                notes=body.get("notes"),
                next_step=body.get("next_step"),
            )
        except ValueError as exc:
            self._json_response(400, {"error": str(exc)})
            return

        self._json_response(200, {"ok": True, "plan": payload})

    def _handle_migration_plan_update_add(self) -> None:
        """POST /api/migration-plan/updates/add — append a migration update entry."""
        from backoffice import migration_plan  # noqa: PLC0415

        body = self._read_body()
        if body is None:
            return
        try:
            payload = migration_plan.add_update(
                self._root,
                actor=(body.get("actor") or "operator"),
                message=body.get("message") or "",
                kind=(body.get("kind") or "note"),
            )
        except ValueError as exc:
            self._json_response(400, {"error": str(exc)})
            return

        self._json_response(200, {"ok": True, "plan": payload})

    def _handle_migration_plan_seed_wave_one(self) -> None:
        """POST /api/migration-plan/seed-wave-one — seed first migration tasks."""
        from backoffice import migration_plan  # noqa: PLC0415

        payload = migration_plan.seed_wave_one_tasks(self._root)
        self._json_response(200, {"ok": True, **payload})

    def _handle_remediation_plan_seed_wave_one(self) -> None:
        """POST /api/remediation-plan/seed-wave-one — seed first remediation-wave tasks."""
        from backoffice import remediation_plan  # noqa: PLC0415

        payload = remediation_plan.seed_wave_one_tasks(self._root)
        self._json_response(200, {"ok": True, **payload})

    def _handle_remediation_plan_item_update(self) -> None:
        """POST /api/remediation-plan/item/update — update a remediation wave or repo item."""
        from backoffice import remediation_plan  # noqa: PLC0415

        body = self._read_body()
        if body is None:
            return
        collection = (body.get("collection") or "").strip()
        item_id = (body.get("id") or "").strip()
        if not collection or not item_id:
            self._json_response(400, {"error": "collection and id are required"})
            return

        try:
            payload = remediation_plan.update_item(
                self._root,
                collection,
                item_id,
                status=(body.get("status") or None),
                notes=body.get("notes"),
            )
        except ValueError as exc:
            self._json_response(400, {"error": str(exc)})
            return

        self._json_response(200, {"ok": True, "plan": payload})

    def _handle_remediation_plan_update_add(self) -> None:
        """POST /api/remediation-plan/updates/add — append a remediation update entry."""
        from backoffice import remediation_plan  # noqa: PLC0415

        body = self._read_body()
        if body is None:
            return
        try:
            payload = remediation_plan.add_update(
                self._root,
                actor=(body.get("actor") or "operator"),
                message=body.get("message") or "",
                kind=(body.get("kind") or "note"),
            )
        except ValueError as exc:
            self._json_response(400, {"error": str(exc)})
            return

        self._json_response(200, {"ok": True, "plan": payload})


    def _handle_ops_mentor_plan(self) -> None:
        """POST /api/ops/mentor/plan — generate and queue a mentorship plan."""
        body = self._read_body()
        if body is None:
            return
        if not (body.get("goal") or "").strip():
            self._json_response(400, {"error": "goal is required"})
            return

        from backoffice.mentor import build_mentor_plan  # noqa: PLC0415
        from backoffice.tasks import create_mentor_plan_task  # noqa: PLC0415

        context = self._task_queue_context()
        plan = build_mentor_plan(body, context.targets)
        task = create_mentor_plan_task(context, body, plan, actor=(body.get("by") or "mentor"))
        self._save_task_queue(context)
        self._json_response(200, {"ok": True, "task": task, "plan": plan})

    def _handle_ops_product_suggest(self) -> None:
        """POST /api/ops/product/suggest — submit a product suggestion for approval."""
        body = self._read_body()
        if body is None:
            return
        if not (body.get("name") or "").strip():
            self._json_response(400, {"error": "name is required"})
            return

        from backoffice.tasks import create_product_suggestion_task  # noqa: PLC0415

        context = self._task_queue_context()
        task = create_product_suggestion_task(context, body, actor=(body.get("by") or "product-owner"))
        self._save_task_queue(context)
        self._task_response(task, "Product suggestion queued for human approval.")

    def _handle_ops_product_approve(self) -> None:
        """POST /api/ops/product/approve — approve and add a suggested product."""
        body = self._read_body()
        if body is None:
            return
        task_id = (body.get("id") or "").strip()
        if not task_id:
            self._json_response(400, {"error": "id is required"})
            return

        from backoffice.tasks import append_history, find_task, iso_now  # noqa: PLC0415

        context = self._task_queue_context()
        try:
            task = find_task(context.payload.setdefault("tasks", []), task_id)
        except ValueError as exc:
            self._json_response(404, {"error": str(exc)})
            return
        suggestion = task.get("approval", {}).get("suggested_product", {})
        if not isinstance(suggestion, dict) or not suggestion.get("name"):
            self._json_response(400, {"error": "task does not contain a suggested product payload"})
            return

        actor = (body.get("by") or "operator").strip()
        note = (body.get("note") or "Approved product suggestion and added target").strip()
        from_state = str(task.get("status", "pending_approval"))
        # Fail closed before any side effect: an illegal transition must not
        # add the product and then 409. Guard first, mutate config second.
        if not self._guard_transition(from_state, "approved"):
            return

        payload = dict(suggestion)
        payload.update({k: v for k, v in body.items() if k not in {"id", "by", "note"}})
        try:
            add_result = self._add_product_from_payload(payload)
        except (OSError, ValueError) as exc:
            self._json_response(500, {"error": str(exc)})
            return

        task["status"] = "approved"
        task["updated_at"] = iso_now()
        task["approval"] = {
            **task.get("approval", {}),
            "approved_at": iso_now(),
            "approved_by": actor,
            "activation": add_result,
        }
        append_history(task, "approved", actor, note)
        self._save_task_queue(context)
        self._emit_task_transition_audit(
            task_id, from_state, "approved", actor, note, action="task.approve"
        )
        self._json_response(200, {"ok": True, "task": task, "product": add_result})

    def _handle_ops_product_add(self) -> None:
        """POST /api/ops/product/add — add a new product/target."""
        body = self._read_body()
        if body is None:
            return
        if not body:
            self._json_response(400, {"error": "Request body required"})
            return
        try:
            result = self._add_product_from_payload(body)
        except ValueError as exc:
            self._json_response(400, {"error": str(exc)})
            return
        except OSError as exc:
            self._json_response(500, {"error": str(exc)})
            return

        logger.info("ops/product/add: added target %s at %s", result["name"], result["path"])
        self._json_response(200, {
            **result,
            "next_steps": [
                f"Run initial audit: make audit-all-parallel TARGET={result['path']}",
                "Refresh dashboard: python -m backoffice refresh",
            ],
        })

    def _handle_deploy_dispatch(self) -> None:
        """POST /api/deploy/dispatch — trigger a repo deploy workflow via GitHub Actions."""
        from backoffice import deploy_control  # noqa: PLC0415

        body = self._read_body()
        if body is None:
            return
        target_key = str(body.get("target") or "").strip()
        ref = str(body.get("ref") or "").strip() or None

        if not target_key:
            self._json_response(400, {"error": "target is required"})
            return

        try:
            payload = deploy_control.dispatch_deploy_workflow(target_key, ref=ref)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Failed to dispatch deploy workflow")
            self._json_response(500, {"error": str(exc), "target": target_key})
            return

        self._json_response(200, payload)

    def _handle_github_actions_archive(self) -> None:
        """POST /api/github-actions/archive — refresh the local GitHub Actions archive."""
        with running_lock:
            if GITHUB_ACTIONS_ARCHIVE_JOB in running_jobs:
                self._json_response(409, {
                    "error": "GitHub Actions archive is already running",
                    "status": "running",
                })
                return
            running_jobs.add(GITHUB_ACTIONS_ARCHIVE_JOB)

        root_snapshot = self._root

        def _run_archive() -> None:
            try:
                from backoffice import github_actions_history  # noqa: PLC0415

                result = github_actions_history.archive_history(root_snapshot)
                if result["ok"]:
                    logger.info("GitHub Actions archive completed")
                else:
                    logger.warning("GitHub Actions archive failed: %s", result["stderr"] or result["stdout"])
            finally:
                with running_lock:
                    running_jobs.discard(GITHUB_ACTIONS_ARCHIVE_JOB)

        thread = threading.Thread(target=_run_archive, daemon=True)
        thread.start()
        self._json_response(202, {
            "status": "started",
            "job": GITHUB_ACTIONS_ARCHIVE_JOB,
        })

    # ------------------------------------------------------------------
    # Logging
    # ------------------------------------------------------------------

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        """Suppress noisy polling logs for .jobs.json."""
        first_arg = str(args[0]) if args else ""
        if ".jobs.json" in first_arg:
            return
        logger.debug("HTTP %s", format % args)


# ---------------------------------------------------------------------------
# Factory — creates a handler class bound to a specific runtime config
# ---------------------------------------------------------------------------

def create_handler(
    root: Path,
    target_repo: str,
    allowed_origins: set[str],
    api_key: str = "",
) -> type[DashboardHandler]:
    """Return a DashboardHandler subclass pre-configured for the given runtime."""

    class _Handler(DashboardHandler):
        _root = root
        _target_repo = target_repo
        _allowed_origins = allowed_origins
        _api_key = api_key

    return _Handler


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main(port: int = 8070, target: str | None = None) -> int:
    """Start the local dashboard dev server.

    Parameters
    ----------
    port:
        TCP port to listen on (default 8070).
    target:
        Absolute path to the target repository.  When *None* the server
        still starts but ``/api/run-scan`` will return 400 until a target
        is provided.
    """
    # Try to pull allowed_origins and api_key from the package config;
    # fall back to localhost defaults so the server works without a config.
    api_key = ""
    try:
        from backoffice.config import load_config  # noqa: PLC0415
        cfg = load_config()
        allowed_origins: set[str] = set(cfg.api.allowed_origins) or {
            f"http://localhost:{port}",
            f"http://127.0.0.1:{port}",
        }
        root = cfg.root
        api_key = cfg.api.api_key
    except Exception:
        allowed_origins = {
            f"http://localhost:{port}",
            f"http://127.0.0.1:{port}",
        }
        root = Path(__file__).resolve().parents[1]

    target_repo = ""
    if target:
        target_repo = str(Path(target).resolve())
        logger.info("Target repo: %s", target_repo)
    else:
        logger.info(
            "No TARGET specified — Run Scan buttons will prompt for one. "
            "Usage: python -m backoffice serve --target /path/to/repo"
        )

    logger.info("Dashboard server: http://localhost:%d/", port)
    logger.info("Jobs dashboard:   http://localhost:%d/jobs.html", port)
    logger.info("HQ dashboard:     http://localhost:%d/index.html", port)
    logger.info("Auth: %s", "api_key required" if api_key else "open (no api_key configured)")

    handler_cls = create_handler(root, target_repo, allowed_origins, api_key=api_key)
    server = http.server.HTTPServer(("127.0.0.1", port), handler_cls)
    logger.info("Press Ctrl+C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Server stopped.")
    return 0
