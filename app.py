import base64
import hashlib
import hmac
import io
import json
import math
import os
import pprint
import re
import secrets
import shlex
import socket
import ssl
import threading
import time
import traceback
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from functools import wraps
from urllib.parse import quote, unquote, urlparse

import requests
import toml
import urllib3
import websocket
import yaml
from flask import (
    Flask,
    Response,
    abort,
    flash,
    get_flashed_messages,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_sock import Sock
from proxmoxer import ProxmoxAPI

# Disable SSL warnings if needed
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Default timeout for Proxmox API operations (in seconds)
PROXMOX_TIMEOUT = 30

# Retry configuration for slow operations
RETRY_MAX_ATTEMPTS = 3
RETRY_BASE_DELAY = 2  # seconds
RETRY_MAX_DELAY = 30  # seconds


def retry_on_timeout(
    func,
    *args,
    max_attempts=RETRY_MAX_ATTEMPTS,
    base_delay=RETRY_BASE_DELAY,
    job_id=None,
    job_queue_ref=None,
    operation_name="operation",
    **kwargs,
):
    """
    Retry a function on timeout errors with exponential backoff.

    Args:
        func: The function to call
        *args: Positional arguments for the function
        max_attempts: Maximum number of retry attempts
        base_delay: Initial delay between retries (doubles each attempt)
        job_id: Optional job ID for logging to job queue
        job_queue_ref: Optional reference to job queue for logging
        operation_name: Name of the operation for logging
        **kwargs: Keyword arguments for the function

    Returns:
        The result of the function call

    Raises:
        The last exception if all retries fail
    """
    last_exception = None

    for attempt in range(1, max_attempts + 1):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            error_str = str(e).lower()
            # Check if it's a timeout-related error
            is_timeout = any(
                x in error_str
                for x in [
                    "timed out",
                    "timeout",
                    "read timeout",
                    "connection timeout",
                    "connecttimeout",
                ]
            )

            if not is_timeout:
                # Not a timeout error, re-raise immediately
                raise

            last_exception = e

            if attempt < max_attempts:
                # Calculate delay with exponential backoff
                delay = min(base_delay * (2 ** (attempt - 1)), RETRY_MAX_DELAY)

                log_msg = f"Timeout on {operation_name} (attempt {attempt}/{max_attempts}). Retrying in {delay}s..."
                print(log_msg)

                if job_id and job_queue_ref:
                    job_queue_ref.add_step(job_id, log_msg)

                time.sleep(delay)
            else:
                log_msg = f"Timeout on {operation_name} after {max_attempts} attempts. Giving up."
                print(log_msg)
                if job_id and job_queue_ref:
                    job_queue_ref.add_step(job_id, log_msg)

    # All retries exhausted
    raise last_exception


app = Flask(__name__)


def _get_secret_key():
    secret_key = os.environ.get("PROXUI_SECRET_KEY") or os.environ.get("SECRET_KEY")
    if secret_key:
        return secret_key

    print(
        "WARNING: PROXUI_SECRET_KEY is not set; using a temporary generated "
        "secret key. Set PROXUI_SECRET_KEY for stable, secure sessions."
    )
    return secrets.token_hex(32)


app.secret_key = _get_secret_key()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE=os.environ.get("PROXUI_SESSION_COOKIE_SAMESITE", "Lax"),
    SESSION_COOKIE_SECURE=os.environ.get("PROXUI_SESSION_COOKIE_SECURE", "").lower()
    in ("1", "true", "yes"),
    # Sliding: each request renews it.
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
)

CSRF_SAFE_METHODS = {"GET", "HEAD", "OPTIONS", "TRACE"}
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
ALLOWED_DOWNLOAD_SCHEMES = {"http", "https"}


def app_auth_credentials():
    username = os.environ.get("PROXUI_AUTH_USERNAME", "").strip()
    password = os.environ.get("PROXUI_AUTH_PASSWORD", "")
    if username and password:
        return username, password
    return None, None


def app_auth_challenge():
    return Response(
        "Authentication required",
        401,
        {"WWW-Authenticate": 'Basic realm="ProxUI"'},
    )


def _login_stamp(username, password):
    """Ties a session to the current credentials, so changing them logs out."""
    key = str(app.secret_key).encode()
    return hmac.new(key, f"{username}:{password}".encode(), "sha256").hexdigest()


def _credentials_match(username, password, given_user, given_password):
    user_ok = secrets.compare_digest((given_user or "").encode(), username.encode())
    pass_ok = secrets.compare_digest((given_password or "").encode(), password.encode())
    return user_ok and pass_ok


def is_logged_in():
    username, password = app_auth_credentials()
    return bool(username) and session.get("auth") == _login_stamp(username, password)


@app.before_request
def require_app_auth():
    username, password = app_auth_credentials()
    if not username or request.endpoint in ("static", "login"):
        return
    if is_logged_in():
        return

    # Scripts keep working with HTTP Basic, without a login session.
    auth = request.authorization
    if auth and _credentials_match(username, password, auth.username, auth.password):
        return

    wants_page = "text/html" in request.headers.get("Accept", "")
    if not auth and wants_page and request.method == "GET":
        return redirect(url_for("login", next=request.full_path.rstrip("?")))
    # Browsers send Sec-Fetch-Mode; challenging their background requests would
    # pop up the native password box.
    if "Sec-Fetch-Mode" in request.headers:
        return jsonify({"error": "Login required"}), 401
    return app_auth_challenge()


def _safe_next(target):
    """A local path to return to after login, never another site."""
    if target and target.startswith("/") and not target.startswith("//"):
        if "\\" not in target and not any(ord(c) < 32 for c in target):
            return target
    return "/"


@app.route("/login", methods=["GET", "POST"])
def login():
    username, password = app_auth_credentials()
    target = _safe_next(request.values.get("next"))
    if not username or is_logged_in():
        return redirect(target)

    error = None
    if request.method == "POST":
        if _credentials_match(
            username,
            password,
            request.form.get("username"),
            request.form.get("password"),
        ):
            session.clear()
            session["auth"] = _login_stamp(username, password)
            session.permanent = True
            return redirect(target)
        time.sleep(1)  # slows down password guessing
        error = "Wrong username or password"
    return render_template("login.html", error=error, next=target), (
        401 if error else 200
    )


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


def csrf_protection_enabled():
    if app.config.get("TESTING") and not app.config.get("ENABLE_CSRF_IN_TESTS"):
        return False
    return app.config.get("WTF_CSRF_ENABLED", True)


def csrf_token():
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


app.jinja_env.globals["csrf_token"] = csrf_token


@app.before_request
def validate_csrf_token():
    if (
        not csrf_protection_enabled()
        or request.method in CSRF_SAFE_METHODS
        or request.endpoint == "static"
    ):
        return

    sent_token = (
        request.form.get("_csrf_token")
        or request.headers.get("X-CSRF-Token")
        or request.headers.get("X-CSRFToken")
    )
    expected_token = session.get("_csrf_token")

    if not sent_token or not expected_token:
        if request.path.startswith("/api/"):
            return jsonify({"error": "Missing CSRF token"}), 400
        abort(400)

    if not secrets.compare_digest(sent_token, expected_token):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Invalid CSRF token"}), 400
        abort(400)


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


def is_allowed_download_url(url):
    if not isinstance(url, str):
        return False

    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False

    if parsed.scheme.lower() not in ALLOWED_DOWNLOAD_SCHEMES:
        return False
    if not parsed.netloc:
        return False
    if parsed.username or parsed.password:
        return False
    return True


def filename_from_url(url):
    try:
        path = urlparse(url.strip()).path
    except ValueError:
        return ""
    return path.rsplit("/", 1)[-1]


def is_safe_download_filename(filename, allowed_suffixes):
    if not isinstance(filename, str):
        return False

    filename = filename.strip()
    if not filename or filename in {".", ".."}:
        return False
    if "/" in filename or "\\" in filename or "\x00" in filename:
        return False
    if ".." in filename:
        return False
    if any(ord(char) < 32 for char in filename):
        return False
    if not filename.endswith(allowed_suffixes):
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9._ -]+", filename))


# Initialize Flask-Sock for WebSocket support
sock = Sock(app)

# =============================================================================
# VNC Proxy Session Store
# =============================================================================

vnc_sessions = {}  # session_id -> {ticket, port, node, vmid, created_at, proxmox_host}
vnc_sessions_lock = threading.Lock()
VNC_SESSION_TIMEOUT = 300  # 5 minutes

# Terminal (termproxy) sessions. The browser only ever sees the session id —
# the PVE tickets stay here and are used by the websocket proxy.
shell_sessions = {}
shell_sessions_lock = threading.Lock()
SHELL_SESSION_TIMEOUT = 60  # single-use, redeemed immediately by the websocket

lxc_config_backups = (
    {}
)  # "node:vmid" -> {"config": {...}, "timestamp": "...", "features": "..."}


def cleanup_expired_vnc_sessions():
    """Remove expired VNC sessions"""
    now = time.time()
    with vnc_sessions_lock:
        expired = [
            sid
            for sid, data in vnc_sessions.items()
            if now - data["created_at"] > VNC_SESSION_TIMEOUT
        ]
        for sid in expired:
            del vnc_sessions[sid]


# =============================================================================
# Background Job Queue System
# =============================================================================


class JobQueue:
    """Queue of background jobs, kept in memory and mirrored to a file."""

    MAX_SAVED = 200

    def __init__(self):
        self.jobs = {}  # job_id -> job_info
        self.lock = threading.Lock()
        self.path = None  # nothing is written until load() sets it

    def load(self, path):
        """Restore the history saved at ``path`` and keep saving to it."""
        with self.lock:
            self.path = path
            try:
                with open(path) as f:
                    saved = json.load(f)
                for job in saved:
                    job["params"] = {}
                    if job["status"] in ("queued", "running"):
                        # Its thread died with the old process.
                        job.update(
                            status="failed",
                            error="Interrupted by a ProxUI restart. Proxmox tasks "
                            "it had started may still be running.",
                            current_step="Interrupted",
                            completed_at=datetime.now().isoformat(),
                        )
                    self.jobs[job["id"]] = job
            except FileNotFoundError:
                pass
            except (OSError, ValueError, KeyError, TypeError) as e:
                print(f"Could not read job history {path}: {e}")

    def _save(self):
        """Write the history. Caller is responsible for holding ``self.lock``."""
        if not self.path:
            return
        newest = sorted(self.jobs.values(), key=lambda j: j["created_at"])
        # params can hold guest passwords and SSH keys, so they stay in memory.
        records = [
            {k: v for k, v in job.items() if k != "params"}
            for job in newest[-self.MAX_SAVED :]
        ]
        temp = f"{self.path}.tmp"
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(records, f, default=str)
            os.replace(temp, self.path)
        except OSError as e:
            print(f"Could not save job history: {e}")

    def _new_job(self, job_type, description, params):
        """Build a job record. Caller is responsible for holding ``self.lock``."""
        job_id = str(uuid.uuid4())[:8]
        job = {
            "id": job_id,
            "type": job_type,
            "description": description,
            "params": params,
            "status": "queued",  # queued, running, completed, failed
            "progress": 0,
            "current_step": "",
            "steps": [],
            "upids": [],  # native Proxmox tasks this job started: {"node", "upid"}
            "result": None,
            "error": None,
            "created_at": datetime.now().isoformat(),
            "started_at": None,
            "completed_at": None,
        }
        return job_id, job

    def create_job(self, job_type, description, params):
        """Create a new job and return its ID."""
        with self.lock:
            job_id, job = self._new_job(job_type, description, params)
            self.jobs[job_id] = job
            self._save()
        return job_id

    def create_unique_job(self, job_type, description, params):
        """Create a job unless an active job with the same type and params exists.

        The lookup and insert share one lock so callers cannot start competing
        destructive operations from simultaneous requests.
        """
        with self.lock:
            for job in self.jobs.values():
                if (
                    job["type"] == job_type
                    and job["params"] == params
                    and job["status"] in {"queued", "running"}
                ):
                    return job["id"], False
            job_id, job = self._new_job(job_type, description, params)
            self.jobs[job_id] = job
            self._save()
            return job_id, True

    def get_job(self, job_id):
        """Get job info by ID"""
        with self.lock:
            return self.jobs.get(job_id)

    def get_all_jobs(self, limit=50):
        """Get all jobs, most recent first"""
        with self.lock:
            jobs = list(self.jobs.values())
        jobs.sort(key=lambda x: x["created_at"], reverse=True)
        return jobs[:limit]

    def update_job(self, job_id, **kwargs):
        """Update job fields"""
        with self.lock:
            if job_id in self.jobs:
                self.jobs[job_id].update(kwargs)
                self._save()

    def add_step(self, job_id, step_msg):
        """Add a step message to the job log"""
        with self.lock:
            if job_id in self.jobs:
                timestamp = datetime.now().strftime("%H:%M:%S")
                self.jobs[job_id]["steps"].append(f"[{timestamp}] {step_msg}")
                self.jobs[job_id]["current_step"] = step_msg
                self._save()

    def add_upid(self, job_id, node, upid):
        """Link a native Proxmox task to the job so the activity feed nests it."""
        with self.lock:
            job = self.jobs.get(job_id)
            if job is not None and all(u["upid"] != upid for u in job["upids"]):
                job["upids"].append({"node": node, "upid": upid})
                self._save()

    def set_running(self, job_id):
        """Mark job as running"""
        self.update_job(job_id, status="running", started_at=datetime.now().isoformat())

    def set_completed(self, job_id, result=None):
        """Mark job as completed"""
        self.update_job(
            job_id,
            status="completed",
            progress=100,
            result=result,
            completed_at=datetime.now().isoformat(),
            current_step="Completed",
        )

    def set_failed(self, job_id, error):
        """Mark job as failed"""
        self.update_job(
            job_id,
            status="failed",
            error=str(error),
            completed_at=datetime.now().isoformat(),
            current_step=f"Failed: {error}",
        )

    def delete_job(self, job_id):
        """Delete a job"""
        with self.lock:
            if job_id in self.jobs:
                del self.jobs[job_id]
                self._save()
                return True
        return False

    def cleanup_old_jobs(self, max_age_hours=24):
        """Remove jobs older than max_age_hours"""
        cutoff = datetime.now().timestamp() - (max_age_hours * 3600)
        with self.lock:
            to_delete = []
            for job_id, job in self.jobs.items():
                created = datetime.fromisoformat(job["created_at"]).timestamp()
                if created < cutoff and job["status"] in ["completed", "failed"]:
                    to_delete.append(job_id)
            for job_id in to_delete:
                del self.jobs[job_id]
            self._save()


# Global job queue instance
job_queue = JobQueue()


# Custom Jinja filters
def humanize_uptime(seconds):
    """Convert uptime seconds to human readable format"""
    if not seconds or seconds == 0:
        return "N/A"

    try:
        seconds = int(float(seconds))
    except (ValueError, TypeError):
        return "N/A"

    if seconds < 60:
        return f"{seconds}s"
    elif seconds < 3600:
        minutes = seconds // 60
        secs = seconds % 60
        return f"{minutes}m {secs}s"
    elif seconds < 86400:
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        return f"{hours}h {minutes}m"
    else:
        days = seconds // 86400
        hours = (seconds % 86400) // 3600
        minutes = ((seconds % 86400) % 3600) // 60
        return f"{days}d {hours}h {minutes}m"


app.jinja_env.filters["humanize_uptime"] = humanize_uptime


def humanize_bytes(num_bytes, decimals=1):
    """Convert a byte count to an adaptive-unit string (B/KB/MB/GB/TB/PB),
    keeping the numeric value between roughly 1.0 and 999.9."""
    try:
        num_bytes = float(num_bytes)
    except (ValueError, TypeError):
        return "N/A"
    if num_bytes <= 0:
        return "0 B"

    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    k = 1024
    unit_index = int(math.floor(math.log(num_bytes, k)))
    unit_index = max(0, min(unit_index, len(units) - 1))
    value = num_bytes / (k**unit_index)

    if unit_index == 0:
        return f"{int(value)} B"
    return f"{value:.{decimals}f} {units[unit_index]}"


app.jinja_env.filters["humanize_bytes"] = humanize_bytes

# Configuration file path for Docker volume
import os

# Try Docker path first, fallback to local data directory
try:
    CONFIG_FILE_PATH = os.environ.get("CONFIG_FILE_PATH", "/app/data/config.toml")
    os.makedirs(os.path.dirname(CONFIG_FILE_PATH), exist_ok=True)
except PermissionError:
    # Fallback to local data directory for development
    CONFIG_FILE_PATH = "./data/config.toml"
    os.makedirs(os.path.dirname(CONFIG_FILE_PATH), exist_ok=True)

job_queue.load(os.path.join(os.path.dirname(CONFIG_FILE_PATH), "jobs.json"))

# Load configuration
config_file_exists = True
try:
    with open(CONFIG_FILE_PATH, "r") as f:
        config = toml.load(f)
        if not config.get("clusters"):
            config_file_exists = False
            config = {"clusters": []}
except Exception as e:
    print(f"Error loading {CONFIG_FILE_PATH}: {e}")
    config_file_exists = False
    config = {"clusters": []}


def save_config_file(config_data):
    with open(CONFIG_FILE_PATH, "w") as f:
        toml.dump(config_data, f)
    try:
        os.chmod(CONFIG_FILE_PATH, 0o600)
    except OSError:
        pass


# App version — set via PROXUI_VERSION env var (Docker build arg),
# falls back to short git commit hash for local development
def _get_app_version():
    version = os.environ.get("PROXUI_VERSION", "").strip()
    if version:
        return version
    try:
        import subprocess

        return (
            subprocess.check_output(
                ["git", "rev-parse", "--short", "HEAD"], stderr=subprocess.DEVNULL
            )
            .decode()
            .strip()
        )
    except Exception:
        return "dev"


APP_VERSION = _get_app_version()

# Demo mode configuration
# Can be enabled via environment variable or config file
DEMO_MODE = os.environ.get("PROXUI_DEMO_MODE", "").lower() in ("1", "true", "yes")
if not DEMO_MODE:
    DEMO_MODE = config.get("demo_mode", False)

DEMO_MESSAGE = os.environ.get(
    "PROXUI_DEMO_MESSAGE",
    config.get(
        "demo_message",
        "This is a demo instance with read-only access. You can explore all features, but changes will not be saved due to permission restrictions.",
    ),
)

if DEMO_MODE:
    print(f"Demo mode enabled: {DEMO_MESSAGE}")

# Cloud image definitions for VM templates
# Load cloud images from external JSON file
# Can be overridden via CLOUD_IMAGES_PATH environment variable
CLOUD_IMAGES_DEFAULT_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "cloud_images.json"
)
CLOUD_IMAGES_FILE = os.environ.get("CLOUD_IMAGES_PATH", CLOUD_IMAGES_DEFAULT_PATH)

# Control behavior when cloud image already exists on storage
# REUSE (default): Skip download if image exists, use existing file
# OVERWRITE: Delete existing file and download fresh copy
CLOUD_IMAGE_CACHE_MODE = os.environ.get("CLOUD_IMAGE_CACHE", "REUSE").upper()


def load_cloud_images():
    """Load cloud images configuration from JSON file

    The file path can be overridden by setting the CLOUD_IMAGES_PATH environment variable.
    This is useful for container deployments where a custom images list can be mounted.
    """
    try:
        with open(CLOUD_IMAGES_FILE, "r") as f:
            images = json.load(f)
            print(f"Loaded {len(images)} cloud images from {CLOUD_IMAGES_FILE}")
            return images
    except FileNotFoundError:
        print(f"Warning: Cloud images file not found: {CLOUD_IMAGES_FILE}")
        return {}
    except json.JSONDecodeError as e:
        print(f"Warning: Invalid JSON in cloud images file: {e}")
        return {}


CLOUD_IMAGES = load_cloud_images()

VM_BIOS_TYPES = ("seabios", "ovmf")


def cloud_image_firmware(image_info):
    """Firmware types a cloud image can boot with; images without a "firmware"
    key are hybrid (BIOS boot partition + ESP)."""
    return image_info.get("firmware") or list(VM_BIOS_TYPES)


def efidisk_spec(storage, secure_boot):
    # efitype=4m is required for Secure Boot; pre-enrolled keys turn it on.
    return f"{storage}:1,efitype=4m,pre-enrolled-keys={1 if secure_boot else 0}"


VM_MACHINE_TYPES = ("i440fx", "q35")

# OVMF on i440fx runs without SMM, so PVE loads the non-Secure-Boot OVMF
# build, and some guests (Ubuntu 26.04) never detect the IDE cloud-init CD.
OVMF_MACHINE = "q35"


def split_machine(machine):
    """Split a PVE machine string ("pc-q35-9.2+pve0,viommu=intel") into the
    machine type and its remaining key=value options."""
    mtype, opts = "", []
    for part in filter(None, str(machine or "").split(",")):
        if part.startswith("type="):
            mtype = part[len("type=") :]
        elif "=" not in part:
            mtype = part
        else:
            opts.append(part)
    return mtype, opts


def machine_family(machine):
    return "q35" if "q35" in split_machine(machine)[0] else "i440fx"


LXC_PROFILES_DEFAULT_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "lxc_profiles.json"
)
LXC_PROFILES_FILE = os.environ.get("LXC_PROFILES_PATH", LXC_PROFILES_DEFAULT_PATH)


def load_lxc_profiles():
    """Load LXC profile bundles from JSON file (path overridable via LXC_PROFILES_PATH)."""
    try:
        with open(LXC_PROFILES_FILE, "r") as f:
            profiles = json.load(f)
            print(f"Loaded {len(profiles)} LXC profiles from {LXC_PROFILES_FILE}")
            return profiles
    except FileNotFoundError:
        print(f"Warning: LXC profiles file not found: {LXC_PROFILES_FILE}")
        return {}
    except json.JSONDecodeError as e:
        print(f"Warning: Invalid JSON in LXC profiles file: {e}")
        return {}


LXC_PROFILES = load_lxc_profiles()

# Store Proxmox connections for multiple clusters
all_clusters = {}  # cluster_id -> cluster config
current_cluster_id = None
proxmox_nodes = {}  # node_name -> proxmox connection for current cluster
cluster_nodes = []  # Store all nodes from current cluster
connection_metadata = {}  # Store connection metadata for renewal


def create_proxmox_connection(node_config, timeout=None):
    """Create a ProxmoxAPI connection from node config, supporting both password and API token auth

    Args:
        node_config: Dictionary with connection settings (host, user, password/token, etc.)
        timeout: Request timeout in seconds (default: PROXMOX_TIMEOUT)

    Returns:
        ProxmoxAPI instance
    """
    host = node_config["host"]
    user = node_config["user"]
    verify_ssl = node_config.get("verify_ssl", True)
    req_timeout = timeout if timeout is not None else PROXMOX_TIMEOUT

    # Check if using API token authentication
    if node_config.get("token_name") and node_config.get("token_value"):
        return ProxmoxAPI(
            host,
            user=user,
            token_name=node_config["token_name"],
            token_value=node_config["token_value"],
            verify_ssl=verify_ssl,
            timeout=req_timeout,
        )
    else:
        # Password-based authentication
        return ProxmoxAPI(
            host,
            user=user,
            password=node_config["password"],
            verify_ssl=verify_ssl,
            timeout=req_timeout,
        )


def init_all_clusters():
    """Initialize all cluster configurations"""
    global all_clusters, current_cluster_id

    all_clusters = {}

    # Load all clusters from config
    if "clusters" in config:
        for cluster_config in config["clusters"]:
            cluster_id = cluster_config.get("id", "default")
            all_clusters[cluster_id] = cluster_config

    # Set default cluster if none specified
    if all_clusters and not current_cluster_id:
        current_cluster_id = list(all_clusters.keys())[0]

    print(f"Loaded {len(all_clusters)} cluster(s): {list(all_clusters.keys())}")


def init_proxmox_connections(cluster_id=None):
    """Initialize connections to Proxmox nodes for specified cluster"""
    # Only current_cluster_id is rebound; the three collections are mutated in
    # place so imported references stay valid.
    global current_cluster_id

    if cluster_id:
        current_cluster_id = cluster_id

    if not current_cluster_id or current_cluster_id not in all_clusters:
        print("No valid cluster selected")
        return False

    # Cleared in place, not rebound: `from app import proxmox_nodes` elsewhere
    # (and in the tests) would otherwise keep pointing at the orphaned dict and
    # silently read stale connection state after a cluster switch.
    proxmox_nodes.clear()
    cluster_nodes.clear()
    connection_metadata.clear()
    node_cluster_ips.clear()

    cluster_config = all_clusters[current_cluster_id]
    discovered_nodes = set()

    print(
        f"Initializing connections for cluster: {cluster_config.get('name', current_cluster_id)}"
    )

    # Connect to configured nodes for this cluster
    for node_config in cluster_config.get("nodes", []):
        try:
            proxmox = create_proxmox_connection(node_config)

            # Test connection
            version = proxmox.version.get()
            print(f"Connected to {node_config['host']} - PVE {version['version']}")

            # Store connection metadata for renewal
            metadata = {
                "host": node_config["host"],
                "user": node_config["user"],
                "verify_ssl": node_config.get("verify_ssl", True),
                "last_authenticated": datetime.now(),
                "pve_version": version.get("version", ""),
            }
            # Store auth credentials (token or password)
            if node_config.get("token_name") and node_config.get("token_value"):
                metadata["token_name"] = node_config["token_name"]
                metadata["token_value"] = node_config["token_value"]
            else:
                metadata["password"] = node_config["password"]
            connection_metadata[node_config["host"]] = metadata

            # Get all nodes in the cluster through this connection
            try:
                nodes = proxmox.nodes.get()
                for node in nodes:
                    node_name = node["node"]
                    if node_name not in discovered_nodes:
                        discovered_nodes.add(node_name)
                        # Store the connection that can access this node
                        if node_name not in proxmox_nodes:
                            proxmox_nodes[node_name] = proxmox
                            # Store metadata for each node
                            if node_name not in connection_metadata:
                                connection_metadata[node_name] = connection_metadata[
                                    node_config["host"]
                                ]
                        cluster_nodes.append(
                            {
                                "name": node_name,
                                "status": node["status"],
                                "connection": proxmox,
                            }
                        )
            except Exception as e:
                print(f"Error getting cluster nodes from {node_config['host']}: {e}")
                # If cluster endpoint fails, at least add this node
                proxmox_nodes[node_config["host"]] = proxmox

        except Exception as e:
            print(f"Failed to connect to {node_config['host']}: {e}")

    print(
        f"Discovered {len(cluster_nodes)} cluster nodes: {[n['name'] for n in cluster_nodes]}"
    )
    print(f"Active connections to {len(proxmox_nodes)} nodes")

    # Learn the other nodes' own addresses now, while something is reachable --
    # they are the failover targets once the entry host stops answering.
    for connection in proxmox_nodes.values():
        _refresh_node_cluster_ips(connection)
        if node_cluster_ips:
            break

    return len(proxmox_nodes) > 0


# Transport failures, i.e. the node is down, rebooting or unroutable. These
# must be told apart from auth failures: proxmoxer re-authenticates against
# /api2/json/access/ticket, so an unreachable node raises a connection error
# whose text contains that URL -- and therefore the word "ticket". Classifying
# that as an auth error sends it to a renewal against the same dead host
# instead of failing over to a live one.
_CONNECTION_ERROR_INDICATORS = (
    "max retries exceeded",
    "connection refused",
    "connecttimeout",
    "readtimeout",
    "read timed out",
    "timed out",
    "newconnectionerror",
    "connection aborted",
    "connection reset",
    "network is unreachable",
    "no route to host",
    "name or service not known",
    "temporary failure in name resolution",
)


def is_connection_error(error):
    """True if the node could not be reached at all."""
    error_str = str(error).lower()
    return any(i in error_str for i in _CONNECTION_ERROR_INDICATORS)


def is_authentication_error(error):
    """Check if an error is related to authentication/authorization"""
    # A node we cannot reach has not rejected our credentials.
    if is_connection_error(error):
        return False

    error_str = str(error).lower()
    auth_indicators = [
        "couldn't authenticate",
        "authentication failed",
        "401",
        "unauthorized",
        "permission denied",
        "ticket",
        "authentication failure",
        "invalid ticket",
        "authentication required",
    ]
    return any(indicator in error_str for indicator in auth_indicators)


def renew_proxmox_connection(node_name):
    """Renew a Proxmox connection for a specific node"""
    global proxmox_nodes, cluster_nodes, connection_metadata

    if node_name not in connection_metadata:
        print(f"No connection metadata found for node {node_name}")
        return None

    metadata = connection_metadata[node_name]

    try:
        print(f"Renewing connection for node {node_name}...")

        # Create new connection using stored metadata
        new_proxmox = create_proxmox_connection(metadata)

        # Test the new connection
        version = new_proxmox.version.get()
        print(
            f"Successfully renewed connection to {node_name} - PVE {version['version']}"
        )

        # Update the stored connection
        proxmox_nodes[node_name] = new_proxmox

        # Update cluster_nodes list
        for node_info in cluster_nodes:
            if node_info["name"] == node_name:
                node_info["connection"] = new_proxmox
                break

        # Update metadata timestamp
        metadata["last_authenticated"] = datetime.now()

        return new_proxmox

    except Exception as e:
        print(f"Failed to renew connection for {node_name}: {e}")
        return None


# Cluster addresses discovered at init, used to reach a sibling node when the
# host we normally go through stops answering. Every node in a cluster is
# usually reached through one entry point, so losing it costs us every node.
node_cluster_ips = {}

_failover_lock = threading.Lock()
# -inf, not 0.0: time.monotonic() counts from boot, so on a host up for less
# than FAILOVER_RETRY_SECONDS a 0.0 start would throttle the first failover.
_last_failover_attempt = float("-inf")

# How long to wait before trying to fail over again after a failed sweep, so a
# fully unreachable cluster costs one probe round per window instead of one per
# request. Probes use a short timeout: a rebooting node usually hangs rather
# than refusing, and the default 30s would stall the request that triggered it.
FAILOVER_RETRY_SECONDS = 30
FAILOVER_PROBE_TIMEOUT = 5


def _refresh_node_cluster_ips(proxmox):
    """Record each node's cluster address, for failover. Best effort."""
    try:
        for entry in proxmox.cluster.status.get() or []:
            if entry.get("type") == "node" and entry.get("name") and entry.get("ip"):
                node_cluster_ips[entry["name"]] = entry["ip"]
    except Exception:
        # A standalone node has no cluster status, and a malformed reply must
        # not take down connection setup -- failover just has fewer targets.
        return


def _failover_candidates(failed_host):
    """Connection configs worth trying when failed_host stops answering."""
    seen = {failed_host} if failed_host else set()
    candidates = []

    cluster_config = all_clusters.get(current_cluster_id) or {}
    for node_config in cluster_config.get("nodes", []):
        host = node_config.get("host")
        if host and host not in seen:
            seen.add(host)
            candidates.append(dict(node_config))

    # PVE authentication is cluster-wide, so the credentials we already hold
    # work against any other node's address just as well.
    template = next(
        (m for m in connection_metadata.values() if m.get("host") == failed_host),
        None,
    ) or next(iter(connection_metadata.values()), None)
    if template:
        for ip in node_cluster_ips.values():
            if ip and ip not in seen:
                seen.add(ip)
                candidate = dict(template)
                candidate["host"] = ip
                candidates.append(candidate)
    return candidates


def _remap_connection(old_conn, new_conn, metadata=None):
    """Point every node that used old_conn at new_conn."""
    moved = [n for n, c in proxmox_nodes.items() if c is old_conn]
    for name in moved:
        proxmox_nodes[name] = new_conn
        if metadata is not None:
            connection_metadata[name] = metadata
    for node_info in cluster_nodes:
        if node_info.get("connection") is old_conn:
            node_info["connection"] = new_conn
    return moved


def _failover_from(failed_conn, failed_host):
    """Route around a node that stopped answering. Returns a live connection.

    Only connectivity failures land here; an auth failure is handled by
    renew_proxmox_connection against the same host.
    """
    global _last_failover_attempt

    with _failover_lock:
        if proxmox_nodes.get(_any_name_for(failed_conn)) is not failed_conn:
            # Another request already failed this connection over.
            replacement = _any_live_connection(exclude=failed_conn)
            if replacement:
                return replacement

        now = time.monotonic()
        if now - _last_failover_attempt < FAILOVER_RETRY_SECONDS:
            return None
        _last_failover_attempt = now

        # A connection to a different host may already be in the pool.
        for conn in list(proxmox_nodes.values()):
            if conn is failed_conn:
                continue
            try:
                conn.version.get()
            except Exception:
                continue
            moved = _remap_connection(failed_conn, conn)
            print(f"Connection failover: moved {len(moved)} node(s) to a live peer")
            _last_failover_attempt = float("-inf")
            return conn

        for candidate in _failover_candidates(failed_host):
            host = candidate.get("host")
            try:
                conn = create_proxmox_connection(
                    candidate, timeout=FAILOVER_PROBE_TIMEOUT
                )
                version = conn.version.get()
            except Exception:
                continue
            metadata = dict(candidate)
            metadata["last_authenticated"] = datetime.now()
            metadata["pve_version"] = (version or {}).get("version", "")
            moved = _remap_connection(failed_conn, conn, metadata)
            print(
                f"Connection failover: {failed_host or 'previous host'} is not "
                f"answering, moved {len(moved)} node(s) to {host}"
            )
            _refresh_node_cluster_ips(conn)
            _last_failover_attempt = float("-inf")
            return conn

    print(f"Connection failover: no reachable node found for {failed_host}")
    return None


def _any_name_for(conn):
    return next((n for n, c in proxmox_nodes.items() if c is conn), None)


def _any_live_connection(exclude=None):
    for conn in proxmox_nodes.values():
        if conn is exclude:
            continue
        try:
            conn.version.get()
            return conn
        except Exception:
            continue
    return None


def get_proxmox_connection(node_name, auto_renew=True):
    """Get a Proxmox connection with automatic renewal on auth errors"""
    connection = get_proxmox_for_node(node_name)

    if not connection:
        return None

    # If auto_renew is disabled, return the connection as-is
    if not auto_renew:
        return connection

    # Test the connection with a simple API call
    try:
        connection.version.get()
        return connection
    except Exception as e:
        if is_authentication_error(e):
            print(
                f"Authentication error detected for {node_name}, attempting renewal..."
            )
            renewed_connection = renew_proxmox_connection(node_name)
            if renewed_connection:
                return renewed_connection
            print(f"Failed to renew connection for {node_name}")
            # Renewal dials the same host. If that host is the one that died,
            # a peer may still be able to serve this node.
            failed_host = (connection_metadata.get(node_name) or {}).get("host", "")
            replacement = _failover_from(connection, failed_host)
            if replacement:
                return replacement
            return None
        else:
            # Connectivity failure: the node is down or rebooting. The whole
            # cluster is normally reached through one entry host, so this
            # connection is dead for every node, not just this one -- try to
            # route through a peer before giving the caller a dead handle.
            failed_host = (connection_metadata.get(node_name) or {}).get("host", "")
            replacement = _failover_from(connection, failed_host)
            if replacement:
                return replacement
            # Nothing reachable; hand back the original so the caller surfaces
            # the real transport error rather than a bare "node not found".
            return connection


def proxmox_api_call(connection, api_func, *args, **kwargs):
    """Execute a Proxmox API call with automatic retry on authentication errors"""
    max_retries = 2

    for attempt in range(max_retries):
        try:
            return api_func(*args, **kwargs)
        except Exception as e:
            if is_authentication_error(e) and attempt < max_retries - 1:
                print(f"Authentication error on attempt {attempt + 1}, retrying...")
                # Find the node name for this connection
                node_name = None
                for name, conn in proxmox_nodes.items():
                    if conn == connection:
                        node_name = name
                        break

                if node_name:
                    renewed_connection = renew_proxmox_connection(node_name)
                    if renewed_connection:
                        connection = renewed_connection
                        # Update the api_func if it's bound to the old connection
                        continue

            # If we get here, either it's not an auth error or renewal failed
            raise e

    return None


def update_cluster_next_id(proxmox, vmid):
    """Update the cluster's next-id lower bound after VM/container creation.

    This prevents VMID reuse when incremental_vmid is enabled for the cluster.
    It sets the next-id lower bound to vmid + 1, but only if this would
    increase the lower bound (not decrease it).

    Args:
        proxmox: Proxmox API connection
        vmid: The VMID that was just created
    """
    try:
        # Check if incremental_vmid is enabled for current cluster
        if current_cluster_id and current_cluster_id in all_clusters:
            cluster_config = all_clusters[current_cluster_id]
            if not cluster_config.get("incremental_vmid", False):
                return  # Feature not enabled

            # Get current cluster options to preserve existing bounds
            try:
                options = proxmox.cluster.options.get()
                current_next_id = options.get("next-id", "")
            except Exception:
                current_next_id = ""

            # Parse existing lower and upper bounds
            current_lower = None
            upper_bound = None
            if current_next_id:
                # Format: "lower=X,upper=Y" or just values
                for part in current_next_id.split(","):
                    part = part.strip()
                    if part.startswith("lower="):
                        try:
                            current_lower = int(part.split("=")[1])
                        except (ValueError, IndexError):
                            pass
                    elif part.startswith("upper="):
                        try:
                            upper_bound = int(part.split("=")[1])
                        except (ValueError, IndexError):
                            pass

            # Calculate new lower bound
            new_lower = int(vmid) + 1

            # Only update if new lower bound is greater than current
            if current_lower is not None and new_lower <= current_lower:
                print(
                    f"Skipping next-id update: new lower {new_lower} <= "
                    f"current lower {current_lower}"
                )
                return

            # Build new next-id value
            if upper_bound:
                next_id_value = f"lower={new_lower},upper={upper_bound}"
            else:
                next_id_value = f"lower={new_lower}"

            # Update cluster options
            proxmox.cluster.options.put(**{"next-id": next_id_value})
            print(f"Updated cluster next-id lower bound to {new_lower}")

    except Exception as e:
        # Don't fail VM creation if next-id update fails
        print(f"Warning: Failed to update cluster next-id: {e}")


def get_proxmox_for_node(node_name):
    """Get the appropriate Proxmox connection for a specific node"""
    # Self-heal: if we have a configured cluster but no live connections
    # (e.g. after a process restart / reloader cycle), re-establish them
    # lazily so requests don't fail with a storm of "Node not found" 404s.
    if not proxmox_nodes and current_cluster_id and current_cluster_id in all_clusters:
        print("No active Proxmox connections; re-initializing for current cluster...")
        init_proxmox_connections()

    # First check if we have a direct connection to this node
    if node_name in proxmox_nodes:
        return proxmox_nodes[node_name]

    # Otherwise, find a connection that can access this node
    for node_info in cluster_nodes:
        if node_info["name"] == node_name:
            return node_info["connection"]

    # Fallback to any available connection (they should all work in a cluster)
    if proxmox_nodes:
        return next(iter(proxmox_nodes.values()))

    return None


def get_all_vms_and_containers():
    """Get all VMs and containers from all nodes using cluster resources endpoint"""
    all_resources = []
    processed_vmids = set()  # Track processed VMs to avoid duplicates

    # Use the first available connection to get cluster-wide resources
    if proxmox_nodes:
        try:
            # Get any working connection with auto-renewal
            node_name = next(iter(proxmox_nodes.keys()))
            proxmox = get_proxmox_connection(node_name, auto_renew=True)

            if not proxmox:
                print("No valid Proxmox connection available")
                return []

            # Get all VMs and containers from cluster endpoint
            resources = proxmox.cluster.resources.get(type="vm")

            for resource in resources:
                # Skip if we've already processed this VM
                vm_key = f"{resource['node']}-{resource['vmid']}"
                if vm_key in processed_vmids:
                    continue
                processed_vmids.add(vm_key)

                # Calculate resource usage percentages
                if resource.get("maxcpu"):
                    resource["cpu_percent"] = resource.get("cpu", 0) * 100
                else:
                    resource["cpu_percent"] = 0

                if resource.get("maxmem") and resource.get("maxmem") > 0:
                    resource["mem_percent"] = (
                        resource.get("mem", 0) / resource.get("maxmem", 1)
                    ) * 100
                else:
                    resource["mem_percent"] = 0

                if resource.get("maxdisk") and resource.get("maxdisk") > 0:
                    resource["disk_percent"] = (
                        resource.get("disk", 0) / resource.get("maxdisk", 1)
                    ) * 100
                else:
                    resource["disk_percent"] = 0

                all_resources.append(resource)

        except Exception as e:
            print(f"Error getting cluster resources: {e}")
            # Fallback to node-by-node retrieval
            return get_all_vms_and_containers_fallback()

    return all_resources


def get_all_vms_and_containers_fallback():
    """Fallback method to get VMs/containers node by node"""
    all_resources = []
    processed_vmids = set()

    for node_info in cluster_nodes:
        try:
            node_name = node_info["name"]
            proxmox = get_proxmox_connection(node_name, auto_renew=True)

            if not proxmox:
                print(f"No valid connection for node {node_name}")
                continue

            # Get VMs
            vms = proxmox.nodes(node_name).qemu.get()
            for vm in vms:
                vm_key = f"{node_name}-{vm['vmid']}"
                if vm_key not in processed_vmids:
                    processed_vmids.add(vm_key)
                    vm["node"] = node_name
                    vm["type"] = "qemu"
                    # Calculate percentages
                    vm["cpu_percent"] = vm.get("cpu", 0) * 100 if vm.get("cpu") else 0
                    vm["mem_percent"] = (
                        (vm.get("mem", 0) / vm.get("maxmem", 1)) * 100
                        if vm.get("maxmem")
                        else 0
                    )
                    vm["disk_percent"] = (
                        (vm.get("disk", 0) / vm.get("maxdisk", 1)) * 100
                        if vm.get("maxdisk")
                        else 0
                    )
                    all_resources.append(vm)

            # Get containers
            containers = proxmox.nodes(node_name).lxc.get()
            for container in containers:
                ct_key = f"{node_name}-{container['vmid']}"
                if ct_key not in processed_vmids:
                    processed_vmids.add(ct_key)
                    container["node"] = node_name
                    container["type"] = "lxc"
                    # Calculate percentages
                    container["cpu_percent"] = (
                        container.get("cpu", 0) * 100 if container.get("cpu") else 0
                    )
                    container["mem_percent"] = (
                        (container.get("mem", 0) / container.get("maxmem", 1)) * 100
                        if container.get("maxmem")
                        else 0
                    )
                    container["disk_percent"] = (
                        (container.get("disk", 0) / container.get("maxdisk", 1)) * 100
                        if container.get("maxdisk")
                        else 0
                    )
                    all_resources.append(container)

        except Exception as e:
            print(f"Error getting resources from node {node_info['name']}: {e}")

    return all_resources


def get_qemu_guest_disk_info(proxmox, node, vmid):
    """Get disk usage information from QEMU guest agent"""
    try:
        # Check if guest agent is available by trying to get filesystem info
        fsinfo = proxmox.nodes(node).qemu(vmid).agent.get("get-fsinfo")
        disk_info = []
        # Filter some filesystems
        ignore_fs_type = ["squashfs"]
        if isinstance(fsinfo.get("result"), list):
            for fs in fsinfo.get("result"):
                # Extract relevant filesystem information
                if not fs.get("type") in ignore_fs_type:
                    disk_info.append(
                        {
                            "name": fs.get("name", "Unknown"),
                            "mountpoint": fs.get("mountpoint", "/"),
                            "type": fs.get("type", "unknown"),
                            "used_bytes": fs.get("used-bytes", 0),
                            "total_bytes": fs.get("total-bytes", 0),
                            "disk_name": (
                                fs.get("disk", [{}])[0].get("serial", "Unknown")
                                if fs.get("disk")
                                else "Unknown"
                            ),
                        }
                    )

        # Calculate usage percentages
        for disk in disk_info:
            if disk["total_bytes"] > 0:
                disk["used_percent"] = (disk["used_bytes"] / disk["total_bytes"]) * 100
                disk["used_gb"] = disk["used_bytes"] / (1024**3)
                disk["total_gb"] = disk["total_bytes"] / (1024**3)
                disk["free_gb"] = (disk["total_bytes"] - disk["used_bytes"]) / (1024**3)
            else:
                disk["used_percent"] = 0
                disk["used_gb"] = 0
                disk["total_gb"] = 0
                disk["free_gb"] = 0

        return disk_info

    except Exception as e:
        print(f"Error getting guest agent disk info: {e}")
        return None


# Docker's own bridges and container veth ends; br-<12 hex> is a compose network.
GUEST_IGNORED_IFACE_RE = re.compile(
    r"^(lo|docker\d*|docker_gwbridge|veth.*|br-[0-9a-f]{12})$"
)


def get_qemu_guest_network_info(proxmox, node, vmid):
    """Get guest IP addresses from the QEMU guest agent.

    Skips loopback and Docker interfaces and IPv6 link-local addresses, which
    aren't useful for reaching the VM. Returns a list of
    {name, mac, addresses: [{address, prefix, family}]}, or None on failure.
    """
    try:
        result = (
            proxmox.nodes(node).qemu(vmid).agent.get("network-get-interfaces") or {}
        ).get("result")
        if not isinstance(result, list):
            return None
        return _parse_guest_interfaces(result)
    except Exception as e:
        print(f"Error getting guest agent network info: {e}")
        return None


def _parse_guest_interfaces(result):
    interfaces = []
    for iface in result:
        name = iface.get("name", "")
        if GUEST_IGNORED_IFACE_RE.match(name):
            continue
        addresses = []
        for ip in iface.get("ip-addresses") or []:
            addr = ip.get("ip-address", "")
            family = ip.get("ip-address-type", "")
            if (
                not addr
                or addr.startswith("127.")
                or addr == "::1"
                or addr.lower().startswith("fe80:")
            ):
                continue
            addresses.append(
                {"address": addr, "prefix": ip.get("prefix"), "family": family}
            )
        if addresses:
            interfaces.append(
                {
                    "name": name,
                    "mac": iface.get("hardware-address", ""),
                    "addresses": addresses,
                }
            )
    return interfaces


def get_lxc_disk_info(status):
    """Build rootfs disk-usage info for an LXC container from status/current.

    Containers have no guest agent, but the host reports the container's rootfs
    usage directly — the same value 'pct df' shows for the rootfs mountpoint.
    Only the rootfs is exposed via the API; per-mountpoint usage (mp0, mp1, …)
    that 'pct df' also prints has no REST equivalent.

    Returns a one-element list shaped like get_qemu_guest_disk_info so the same
    template UI can render it, or None when usage is unavailable.
    """
    total_bytes = status.get("maxdisk") or 0
    used_bytes = status.get("disk") or 0
    if total_bytes <= 0:
        return None

    return [
        {
            "name": "rootfs",
            "mountpoint": "/",
            "type": "rootfs",
            "used_bytes": used_bytes,
            "total_bytes": total_bytes,
            "disk_name": "rootfs",
            "used_percent": (used_bytes / total_bytes) * 100,
            "used_gb": used_bytes / (1024**3),
            "total_gb": total_bytes / (1024**3),
            "free_gb": (total_bytes - used_bytes) / (1024**3),
        }
    ]


def is_agent_enabled(config):
    """True if a VM config's 'agent' value has the guest agent enabled.

    Handles the '1', '0', '1,fstrim_cloned_disks=1' and 'enabled=1,...' forms.
    """
    first = str(config.get("agent", "0")).split(",")[0].strip()
    if first.startswith("enabled="):
        first = first.split("=", 1)[1].strip()
    return first == "1"


def apply_agent_after_clone(source_node, target_node, target_vmid, task_upid, enabled):
    """Best-effort background apply of the guest-agent flag to a fresh clone.

    A clone inherits the source's 'agent' setting, and the target VM stays locked
    until the clone task finishes — so wait for the task, then set the flag. The
    create/clone default is disabled so the detail page never blocks waiting on a
    guest agent that isn't installed yet.
    """
    try:
        proxmox = get_proxmox_connection(source_node, auto_renew=True)
        if not proxmox:
            return
        waited = 0
        while waited < 1800:
            try:
                st = proxmox.nodes(source_node).tasks(task_upid).status.get()
                if st.get("status") == "stopped":
                    break
            except Exception:
                pass
            time.sleep(3)
            waited += 3

        conn = get_proxmox_connection(target_node, auto_renew=True) or proxmox
        # Preserve any extra agent options already present on the clone.
        try:
            cfg = conn.nodes(target_node).qemu(target_vmid).config.get()
            extra = [p for p in str(cfg.get("agent", "")).split(",")[1:] if p.strip()]
        except Exception:
            extra = []
        flag = "1" if enabled else "0"
        agent_val = ",".join([flag] + extra) if extra else flag
        conn.nodes(target_node).qemu(target_vmid).config.put(agent=agent_val)
    except Exception as e:
        print(f"Post-clone agent config failed for {target_vmid}: {e}")


def spawn_agent_after_clone(source_node, target_node, target_vmid, task_upid, enabled):
    """Run apply_agent_after_clone in a daemon thread (non-blocking)."""
    threading.Thread(
        target=apply_agent_after_clone,
        args=(source_node, target_node, target_vmid, task_upid, enabled),
        daemon=True,
    ).start()


def parse_vm_configuration(config, vm_type="qemu"):
    """Parse VM/LXC configuration into structured groups"""
    parsed_config = {
        "cpu": {},
        "memory": {},
        "network": [],
        "storage": [],
        "disks": [],
        "cdrom": [],
        "cloudinit_drive": None,
        "devices": [],
        "cloud_init": {},
        "general": {},
        "other": {},
    }

    for key, value in config.items():
        # CPU Configuration
        if key in ["cores", "sockets", "vcpus", "cpu", "cpulimit", "cpuunits"]:
            parsed_config["cpu"][key] = value

        # Memory Configuration
        elif key in ["memory", "balloon", "shares"]:
            parsed_config["memory"][key] = value

        # Network Configuration
        elif key.startswith("net"):
            net_info = {"interface": key, "config": value}
            if "=" in str(value):
                # Parse network config like "virtio,bridge=vmbr0,firewall=1"
                parts = str(value).split(",")
                if "=" in parts[0]:
                    net_info["model"] = parts[0].split("=")[0]
                    net_info["mac"] = parts[0].split("=")[1]
                else:
                    net_info["model"] = parts[0] if parts else "unknown"
                    net_info["mac"] = "unknown"
                for part in parts[1:]:
                    if "=" in part:
                        k, v = part.split("=", 1)
                        net_info[k] = v
            parsed_config["network"].append(net_info)

        # Storage Configuration
        elif key.startswith(("scsi", "ide", "sata", "virtio", "rootfs", "mp")):
            storage_info = {"device": key, "config": value}
            value_str = str(value)
            if "=" in value_str or ":" in value_str:
                # Parse storage config like "local-lvm:vm-100-disk-0,size=32G"
                storage_info["details"] = value_str

            # Categorize storage by type
            if "cloudinit" in value_str.lower():
                # Cloud-init drive
                parsed_config["cloudinit_drive"] = storage_info
            elif ".iso" in value_str.lower() or "media=cdrom" in value_str.lower():
                # CD/DVD/ISO image
                # Extract ISO filename if present
                if ".iso" in value_str.lower():
                    parts = value_str.split("/")
                    for part in parts:
                        if ".iso" in part.lower():
                            iso_name = part.split(",")[0]
                            storage_info["iso_name"] = iso_name
                            break
                parsed_config["cdrom"].append(storage_info)
            else:
                # Regular disk
                # Extract size if present
                if "size=" in value_str:
                    for part in value_str.split(","):
                        if part.startswith("size="):
                            storage_info["size"] = part.replace("size=", "")
                            break
                parsed_config["disks"].append(storage_info)

            # Also add to general storage for backwards compatibility
            parsed_config["storage"].append(storage_info)

        # Hardware Devices
        elif key.startswith(("hostpci", "usb", "serial", "audio")):
            parsed_config["devices"].append({"device": key, "config": value})

        # Cloud-init Configuration
        elif key in [
            "ciuser",
            "cipassword",
            "sshkeys",
            "ipconfig0",
            "ipconfig1",
            "ipconfig2",
            "nameserver",
            "searchdomain",
            "cicustom",
        ]:
            if key == "sshkeys":
                # Parse SSH keys to extract meaningful information
                parsed_config["cloud_init"][key] = {
                    "raw": value,
                    "parsed": parse_ssh_keys(value),
                }
            else:
                parsed_config["cloud_init"][key] = value

        # General VM Settings
        elif key in [
            "name",
            "ostype",
            "boot",
            "bootdisk",
            "onboot",
            "startup",
            "protection",
            "template",
            "tags",
        ]:
            parsed_config["general"][key] = value

        # Everything else
        else:
            parsed_config["other"][key] = value

    # Add default CPU values if CPU section is empty (Proxmox defaults)
    if not parsed_config["cpu"]:
        parsed_config["cpu"] = {"sockets": 1, "cores": 1}
    else:
        # Ensure default values exist if not specified
        if "sockets" not in parsed_config["cpu"]:
            parsed_config["cpu"]["sockets"] = 1
        if "cores" not in parsed_config["cpu"]:
            parsed_config["cpu"]["cores"] = 1

    return parsed_config


def parse_ssh_keys(ssh_keys_string):
    """Parse SSH keys from URL-encoded string and extract key info"""
    if not ssh_keys_string:
        return []

    import urllib.parse

    # URL decode the string
    decoded_keys = urllib.parse.unquote(ssh_keys_string)

    # Split by newlines to get individual keys
    key_lines = [line.strip() for line in decoded_keys.split("\n") if line.strip()]

    parsed_keys = []
    for key_line in key_lines:
        if not key_line:
            continue

        # SSH key format: <type> <key-data> <comment>
        parts = key_line.split(" ", 2)
        if len(parts) >= 2:
            key_type = parts[0]  # ssh-rsa, ssh-ed25519, etc.
            key_data = parts[1]  # The actual key data
            comment = parts[2] if len(parts) > 2 else "no comment"

            # Truncate key data for display
            key_preview = (
                key_data[:10] + "..." + key_data[-10:]
                if len(key_data) > 20
                else key_data
            )

            parsed_keys.append(
                {
                    "type": key_type,
                    "preview": key_preview,
                    "comment": comment,
                    "full_key": key_line,
                }
            )
        else:
            # Fallback for malformed keys
            parsed_keys.append(
                {
                    "type": "unknown",
                    "preview": (
                        key_line[:30] + "..." if len(key_line) > 30 else key_line
                    ),
                    "comment": "malformed key",
                    "full_key": key_line,
                }
            )

    return parsed_keys


# ─── LXC Advanced Configuration Helpers ──────────────────────────────────────

LXC_FEATURE_FLAGS = [
    ("nesting", "Container nesting (Docker-in-LXC, systemd, nested LXC)"),
    ("keyctl", "Key retention service (required by some apps)"),
    ("fuse", "FUSE filesystem support"),
    ("mount", "Mount arbitrary filesystems (cifs, nfs, ext4…)"),
    ("mknod", "Allow mknod in unprivileged containers"),
]

_LXC_FLAG_ORDER = [name for name, _ in LXC_FEATURE_FLAGS]


def parse_lxc_features(features_str):
    """Parse LXC features string into a flag dict.

    'nesting=1,keyctl=1' → {'nesting': '1', 'keyctl': '1'}
    """
    if not features_str:
        return {}
    result = {}
    for part in str(features_str).split(","):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            k, v = part.split("=", 1)
            result[k.strip()] = v.strip()
        else:
            result[part] = "1"
    return result


def serialize_lxc_features(flags_dict):
    """Serialize a flag dict to a PVE features string.

    Only enabled flags (value truthy/1) are included.
    Known flags are written in canonical order; unknown flags appended.
    """
    parts = []
    seen = set()
    for k in _LXC_FLAG_ORDER:
        if k in flags_dict:
            seen.add(k)
            if str(flags_dict[k]) in ("1", "true", "True"):
                parts.append(f"{k}=1")
    for k, v in flags_dict.items():
        if k not in seen and str(v) in ("1", "true", "True"):
            parts.append(f"{k}=1")
    return ",".join(parts)


def check_lxc_write_permission(proxmox, vmid, node=None):
    """Return True if the current connection can write to this container's config."""
    # root@pam and the Proxmox root user always have unconditional superuser access.
    if node:
        meta = connection_metadata.get(node) or {}
        user = meta.get("user", "")
        username = user.split("@")[0]  # strip realm: "root@pam" → "root"
        if user == "root@pam" or username == "root":
            return True
    try:
        perms = proxmox.access.permissions.get(path=f"/vms/{vmid}")
        # Empty dict: Proxmox returns {} for superusers with implicit access.
        if not perms:
            return True
        # Proxmox nests privileges under the path key:
        # {'/vms/210': {'VM.Config.Options': 1, ...}}
        path_key = f"/vms/{vmid}"
        privs = perms.get(path_key, perms)
        if not privs:
            return True
        write_privs = {
            "VM.Config.Options",
            "VM.Allocate",
            "VM.Config.Disk",
            "VM.Config.Network",
        }
        return any(privs.get(p) for p in write_privs)
    except Exception:
        return True  # Assume write access if permission check is unavailable


# ─── LXC Device & Mount Helpers ──────────────────────────────────────────────

# Known device cgroup info for PVE < 8.2 fallback (type, major, minor)
KNOWN_LXC_DEVICE_CGROUPS = {
    "/dev/dri/card0": ("c", 226, 0),
    "/dev/dri/card1": ("c", 226, 1),
    "/dev/dri/renderD128": ("c", 226, 128),
    "/dev/dri/renderD129": ("c", 226, 129),
    "/dev/net/tun": ("c", 10, 200),
    "/dev/fuse": ("c", 10, 229),
    "/dev/kvm": ("c", 10, 232),
}


def parse_lxc_dev(dev_str):
    """Parse a dev[n] config value → dict with path and optional uid/gid/mode."""
    if not dev_str:
        return {}
    parts = str(dev_str).split(",")
    result = {"path": parts[0].strip()}
    for part in parts[1:]:
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            result[k.strip()] = v.strip()
    return result


def serialize_lxc_dev(dev_dict):
    """Serialize a dev[n] dict → PVE config string."""
    parts = [dev_dict.get("path", "")]
    for k in ["uid", "gid", "mode"]:
        v = dev_dict.get(k)
        if v is not None and str(v) != "":
            parts.append(f"{k}={v}")
    return ",".join(p for p in parts if p)


def parse_lxc_mp(mp_str):
    """Parse an mp[n] config value → dict with host_path and options."""
    if not mp_str:
        return {}
    parts = str(mp_str).split(",")
    result = {"host_path": parts[0].strip()}
    for part in parts[1:]:
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            result[k.strip()] = v.strip()
    return result


def serialize_lxc_mp(mp_dict):
    """Serialize an mp[n] dict → PVE config string."""
    parts = [mp_dict.get("host_path", "")]
    for k in ["mp", "ro", "backup", "quota", "shared"]:
        v = mp_dict.get(k)
        if v is not None and str(v) != "":
            parts.append(f"{k}={v}")
    return ",".join(p for p in parts if p)


def is_lxc_bind_mount(mp_str):
    """True if mp[n] value is a host-path bind mount (starts with '/')."""
    return bool(mp_str) and str(mp_str).strip().startswith("/")


def get_pve_version_tuple(node):
    """Return PVE version as (major, minor, patch) for a node."""
    meta = connection_metadata.get(node) or {}
    ver_str = meta.get("pve_version", "")
    if not ver_str:
        return (0, 0, 0)
    try:
        clean = ver_str.replace("-", ".").split(".")
        nums = [int(x) for x in clean if x.isdigit()]
        return tuple((nums + [0, 0, 0])[:3])
    except (ValueError, AttributeError):
        return (0, 0, 0)


def _next_key_index(config, prefix):
    """Return the lowest unused numeric index for a config key prefix (dev, mp, lxc…)."""
    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)$")
    used = {int(m.group(1)) for k in config for m in [pattern.match(k)] if m}
    i = 0
    while i in used:
        i += 1
    return i


# Max index per PVE hardware bus (inclusive), from the /config API schema
# descriptions ("n is 0 to 30" etc.) — see qemu/{vmid}/config PUT parameters.
DISK_BUS_MAX_INDEX = {"scsi": 30, "virtio": 15, "ide": 3, "sata": 5}
MP_MAX_INDEX = 255
NET_MAX_INDEX = 31


def _build_qemu_disk_value(
    storage, size_gb, cache=None, discard=None, ssd=None, iothread=None, backup=None
):
    """Build a scsiN/virtioN/ideN/sataN value that allocates a new volume.

    STORAGE_ID:SIZE_IN_GiB is the PVE syntax for allocating a fresh volume
    (as opposed to referencing an existing vm-<id>-disk-N).
    """
    parts = [f"{storage}:{size_gb}"]
    if cache:
        parts.append(f"cache={cache}")
    if discard:
        parts.append("discard=on")
    if ssd:
        parts.append("ssd=1")
    if iothread:
        parts.append("iothread=1")
    if backup is False:
        parts.append("backup=0")
    return ",".join(parts)


def _build_lxc_mp_value(storage, size_gb, path, backup=None):
    """Build an mpN value that allocates a new volume mounted at `path`."""
    parts = [f"{storage}:{size_gb}", f"mp={path}"]
    if backup is False:
        parts.append("backup=0")
    return ",".join(parts)


def _build_qemu_net_value(model, bridge, vlan=None, firewall=None, mac=None, rate=None):
    """Build a netN value for a QEMU guest (model is the format's default_key)."""
    head = f"{model}={mac}" if mac else model
    parts = [head, f"bridge={bridge}"]
    if vlan:
        parts.append(f"tag={vlan}")
    if firewall:
        parts.append("firewall=1")
    if rate:
        parts.append(f"rate={rate}")
    return ",".join(parts)


def _build_lxc_net_value(name, bridge, vlan=None, firewall=None, mac=None, rate=None):
    """Build a netN value for an LXC container (name= is required, no model=)."""
    parts = [f"name={name}", f"bridge={bridge}"]
    if mac:
        parts.append(f"hwaddr={mac}")
    if vlan:
        parts.append(f"tag={vlan}")
    if firewall:
        parts.append("firewall=1")
    if rate:
        parts.append(f"rate={rate}")
    return ",".join(parts)


def _proxmox_error_response(e):
    """Convert a proxmoxer/requests exception to a JSON Flask response."""
    traceback.print_exc()
    err = str(e)
    if "403" in err or "Forbidden" in err:
        return jsonify({"error": err}), 403
    if "400" in err or "Bad Request" in err:
        return jsonify({"error": err}), 400
    if "404" in err or "Not Found" in err:
        return jsonify({"error": err}), 404
    return jsonify({"error": err}), 500


def _check_is_root(node):
    """Return True if the connection for this node authenticated as root@pam."""
    meta = connection_metadata.get(node) or {}
    user = meta.get("user", "")
    return user == "root@pam" or user.split("@")[0] == "root"


def _backup_lxc_config(node, vmid, config):
    """Snapshot current LXC config before any write."""
    lxc_config_backups[f"{node}:{vmid}"] = {
        "config": dict(config),
        "timestamp": datetime.now().isoformat(),
        "features": config.get("features", ""),
    }


def _restore_advanced_keys(proxmox, node, vmid, backup_config, current_config):
    """Restore all LXC advanced keys (features, dev[n], lxc[n], mp[n] binds) from backup."""
    adv_pattern = re.compile(r"^(dev|lxc)\d+$")

    def is_advanced(key, cfg):
        return (
            key == "features"
            or bool(adv_pattern.match(key))
            or (re.match(r"^mp\d+$", key) and is_lxc_bind_mount(cfg.get(key, "")))
        )

    backup_adv = {
        k: v for k, v in backup_config.items() if is_advanced(k, backup_config)
    }
    current_adv = {
        k: v for k, v in current_config.items() if is_advanced(k, current_config)
    }

    params = {}
    delete_list = [k for k in current_adv if k not in backup_adv]

    for k, v in backup_adv.items():
        if current_config.get(k) != v:
            params[k] = v

    if delete_list:
        params["delete"] = ",".join(delete_list)

    if params:
        proxmox.nodes(node).lxc(vmid).config.put(**params)

    return params, delete_list


# ─── End Device & Mount Helpers ───────────────────────────────────────────────

# ─── LXC idmap Helpers ───────────────────────────────────────────────────────


def parse_lxc_idmap_line(raw_value):
    """Parse a raw lxc.idmap value into a structured dict.

    Expected format (from lxc[n] raw key): 'lxc.idmap = u 0 100000 65536'
    Also accepts the bare mapping portion: 'u 0 100000 65536'
    Returns None if the value is not an idmap line.
    """
    raw = str(raw_value).strip()
    # Strip the 'lxc.idmap = ' prefix if present
    if "lxc.idmap" in raw:
        idx = raw.find("=")
        if idx == -1:
            return None
        raw = raw[idx + 1 :].strip()

    parts = raw.split()
    if len(parts) != 4 or parts[0] not in ("u", "g"):
        return None
    try:
        return {
            "type": parts[0],  # 'u' or 'g'
            "ct_id": int(parts[1]),  # start ID inside container
            "host_id": int(parts[2]),  # start ID on host
            "count": int(parts[3]),  # count of IDs mapped
        }
    except ValueError:
        return None


def serialize_lxc_idmap_line(idmap_dict):
    """Serialize an idmap dict to the raw lxc.idmap config value string."""
    return (
        f"lxc.idmap = {idmap_dict['type']} "
        f"{idmap_dict['ct_id']} {idmap_dict['host_id']} {idmap_dict['count']}"
    )


def collect_lxc_idmaps(config):
    """Return all lxc.idmap entries from a container config as a list of dicts.

    Each dict has 'key' (the lxc[n] config key), 'raw', and parsed fields.
    """
    result = []
    lxc_pattern = re.compile(r"^lxc(\d+)$")
    for key in sorted(
        config, key=lambda k: int(k[3:]) if lxc_pattern.match(k) else 999
    ):
        if not lxc_pattern.match(key):
            continue
        raw = str(config[key])
        if "lxc.idmap" not in raw:
            continue
        parsed = parse_lxc_idmap_line(raw)
        if parsed:
            parsed["key"] = key
            parsed["raw"] = raw
            result.append(parsed)
    return result


# ─── End LXC idmap Helpers ───────────────────────────────────────────────────

# ─── LXC Profile Helpers ─────────────────────────────────────────────────────


def compute_profile_diff(profile, config):
    """Compute what a profile would add to an existing container config.

    Returns a dict with:
    - features_to_add: list of 'flag=1' strings not yet enabled
    - features_already_set: list already enabled
    - devices_to_add: list of device dicts not yet in config
    - devices_already_present: list already matching a dev[n] or lxc[n] entry
    - changes_needed: True if any addition is required
    - devices_require_stop: True if new devices would be added
    """
    current_features = parse_lxc_features(config.get("features", ""))
    profile_features = profile.get("features", {})

    features_to_add = []
    features_already_set = []
    for flag, val in profile_features.items():
        if str(val) in ("1", "true", "True"):
            if current_features.get(flag) == "1":
                features_already_set.append(f"{flag}=1")
            else:
                features_to_add.append(f"{flag}=1")

    # Collect existing device paths from dev[n] and lxc.mount.entry
    existing_paths = set()
    dev_pattern = re.compile(r"^dev\d+$")
    lxc_pattern = re.compile(r"^lxc\d+$")
    for key, val in config.items():
        if dev_pattern.match(key):
            parsed = parse_lxc_dev(val)
            if parsed.get("path"):
                existing_paths.add(parsed["path"])
        elif lxc_pattern.match(key) and "lxc.mount.entry" in str(val):
            # Extract path from: lxc.mount.entry = /dev/... dev/... none ...
            parts = str(val).split()
            if len(parts) >= 4:
                existing_paths.add(parts[2])  # source path

    devices_to_add = []
    devices_already_present = []
    for dev in profile.get("devices", []):
        if dev.get("path") in existing_paths:
            devices_already_present.append(dev)
        else:
            devices_to_add.append(dev)

    return {
        "features_to_add": features_to_add,
        "features_already_set": features_already_set,
        "devices_to_add": devices_to_add,
        "devices_already_present": devices_already_present,
        "changes_needed": bool(features_to_add or devices_to_add),
        "devices_require_stop": bool(devices_to_add),
    }


# ─── End LXC Profile Helpers ─────────────────────────────────────────────────

# ─── End LXC helpers ──────────────────────────────────────────────────────────

# ROUTES - Make sure all routes are defined


@app.route("/api/clusters")
def api_clusters():
    """API endpoint to get all available clusters"""
    clusters_info = []
    for cluster_id, cluster_config in all_clusters.items():
        clusters_info.append(
            {
                "id": cluster_id,
                "name": cluster_config.get("name", cluster_id),
                "active": cluster_id == current_cluster_id,
            }
        )
    return jsonify({"clusters": clusters_info, "current": current_cluster_id})


@app.route("/api/switch-cluster/<cluster_id>", methods=["POST"])
def api_switch_cluster(cluster_id):
    """API endpoint to switch to a different cluster"""

    if cluster_id not in all_clusters:
        return jsonify({"error": "Cluster not found"}), 404

    try:
        success = init_proxmox_connections(cluster_id)
        if success:
            return jsonify(
                {
                    "success": True,
                    "cluster": {
                        "id": current_cluster_id,
                        "name": all_clusters[current_cluster_id].get(
                            "name", current_cluster_id
                        ),
                    },
                }
            )
        else:
            return jsonify({"error": "Failed to connect to cluster nodes"}), 500
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# Template context processor to make cluster info available in all templates
@app.context_processor
def inject_cluster_info():
    return {
        "current_cluster": {
            "id": current_cluster_id,
            "name": (
                all_clusters.get(current_cluster_id, {}).get("name", current_cluster_id)
                if current_cluster_id
                else "No Cluster"
            ),
        },
        "all_clusters": [
            {"id": cluster_id, "name": cluster_config.get("name", cluster_id)}
            for cluster_id, cluster_config in all_clusters.items()
        ],
        "demo_mode": DEMO_MODE,
        "demo_message": DEMO_MESSAGE,
        "app_version": APP_VERSION,
        "auth_enabled": app_auth_credentials()[0] is not None,
        "logged_in": is_logged_in(),
    }


@app.route("/connect", methods=["GET", "POST"])
def connect():
    """Connection setup page"""
    global config, config_file_exists

    if request.method == "GET":
        # Pass existing clusters to template
        existing_clusters = []
        for cluster_id, cluster_config in all_clusters.items():
            existing_clusters.append(
                {
                    "id": cluster_id,
                    "name": cluster_config.get("name", cluster_id),
                    "nodes": cluster_config.get("nodes", []),
                }
            )

        return render_template("connect.html", existing_clusters=existing_clusters)

    # Handle form submission

    if DEMO_MODE:
        flash("Cluster configuration is disabled in demo mode.", "error")
        return render_template(
            "connect.html",
            existing_clusters=[
                {"id": cid, "name": cfg.get("name", cid), "nodes": cfg.get("nodes", [])}
                for cid, cfg in all_clusters.items()
            ],
        )

    try:
        cluster_name = request.form.get("cluster_name")
        cluster_id = request.form.get("cluster_id")
        node_host = request.form.get("node_host")
        node_user = request.form.get("node_user")
        auth_type = request.form.get("auth_type", "password")
        node_password = request.form.get("node_password")
        token_name = request.form.get("token_name")
        token_value = request.form.get("token_value")
        verify_ssl = "verify_ssl" in request.form
        incremental_vmid = "incremental_vmid" in request.form

        # Check if cluster ID already exists
        if cluster_id in all_clusters:
            flash(
                f'Cluster ID "{cluster_id}" already exists. Please choose a different ID.',
                "error",
            )
            return render_template(
                "connect.html",
                existing_clusters=[
                    {
                        "id": cid,
                        "name": cfg.get("name", cid),
                        "nodes": cfg.get("nodes", []),
                    }
                    for cid, cfg in all_clusters.items()
                ],
            )

        # Create node config based on auth type
        node_config = {
            "host": node_host,
            "user": node_user,
            "verify_ssl": verify_ssl,
        }

        if auth_type == "token":
            if not token_name or not token_value:
                flash(
                    "Token name and token value are required for API token authentication.",
                    "error",
                )
                return render_template("connect.html")
            node_config["token_name"] = token_name
            node_config["token_value"] = token_value
        else:
            if not node_password:
                flash("Password is required for password authentication.", "error")
                return render_template("connect.html")
            node_config["password"] = node_password

        # Create new cluster config
        new_cluster = {
            "id": cluster_id,
            "name": cluster_name,
            "incremental_vmid": incremental_vmid,
            "nodes": [node_config],
        }

        # Add to existing config or create new
        if config.get("clusters"):
            config["clusters"].append(new_cluster)
        else:
            config = dict(config)  # Explicit assignment for linter
            config["clusters"] = [new_cluster]

        # Test connection first
        try:
            test_proxmox = create_proxmox_connection(node_config)
            version = test_proxmox.version.get()
            print(f"Test connection successful - PVE {version['version']}")
        except Exception as e:
            flash(f"Connection test failed: {str(e)}", "error")
            return render_template("connect.html")

        # Save config file
        save_config_file(config)

        # Reload configuration
        config_file_exists = True

        # Reinitialize clusters
        init_all_clusters()

        # Switch to the new cluster if no current cluster or it's the first one
        if not current_cluster_id or len(all_clusters) == 1:
            init_proxmox_connections(cluster_id)

        flash(f'Successfully added cluster "{cluster_name}"!', "success")
        return redirect(url_for("connect"))

    except Exception as e:
        flash(f"Error saving configuration: {str(e)}", "error")
        return render_template("connect.html")


@app.route("/api/test-connection", methods=["POST"])
def api_test_connection():
    """Test connection to Proxmox without saving config"""
    try:
        node_host = request.form.get("node_host")
        node_user = request.form.get("node_user")
        auth_type = request.form.get("auth_type", "password")
        node_password = request.form.get("node_password")
        token_name = request.form.get("token_name")
        token_value = request.form.get("token_value")
        verify_ssl = "verify_ssl" in request.form

        # Build node config for connection helper
        node_config = {
            "host": node_host,
            "user": node_user,
            "verify_ssl": verify_ssl,
        }

        if auth_type == "token":
            node_config["token_name"] = token_name
            node_config["token_value"] = token_value
        else:
            node_config["password"] = node_password

        # Test connection
        test_proxmox = create_proxmox_connection(node_config)

        version = test_proxmox.version.get()
        nodes = test_proxmox.nodes.get()

        # Also test permissions to read cluster resources
        permission_warning = None
        try:
            test_proxmox.cluster.resources.get(type="vm")
        except Exception as perm_error:
            error_str = str(perm_error).lower()
            if "permission" in error_str or "403" in error_str:
                permission_warning = (
                    "Connection successful but token may lack permissions to read resources. "
                    "If using API tokens, ensure 'Privilege Separation' is unchecked or "
                    "assign appropriate permissions (e.g., PVEAuditor role) to the token."
                )

        response = {
            "success": True,
            "version": version["version"],
            "node_name": nodes[0]["node"] if nodes else "Unknown",
            "nodes_count": len(nodes),
        }
        if permission_warning:
            response["warning"] = permission_warning

        return jsonify(response)

    except Exception as e:
        return jsonify({"success": False, "error": str(e)})


@app.route("/api/delete-cluster/<cluster_id>", methods=["DELETE"])
def api_delete_cluster(cluster_id):
    """Delete a cluster configuration"""
    global config

    if DEMO_MODE:
        return (
            jsonify({"error": "Cluster configuration is disabled in demo mode."}),
            403,
        )

    try:
        if cluster_id not in all_clusters:
            return jsonify({"error": "Cluster not found"}), 404

        # Don't allow deleting the last cluster
        if len(all_clusters) <= 1:
            return jsonify({"error": "Cannot delete the last cluster"}), 400

        # Remove cluster from config
        config = dict(config)  # Explicit assignment for linter
        config["clusters"] = [
            c for c in config["clusters"] if c.get("id") != cluster_id
        ]

        # Save config file
        save_config_file(config)

        # If we deleted the current cluster, switch to another one
        if current_cluster_id == cluster_id:
            init_all_clusters()
            remaining_clusters = list(all_clusters.keys())
            if remaining_clusters:
                init_proxmox_connections(remaining_clusters[0])
        else:
            # Just reload cluster list
            init_all_clusters()

        return jsonify({"success": True})

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/cluster/<cluster_id>", methods=["GET"])
def api_get_cluster(cluster_id):
    """Get cluster configuration (credentials masked)"""
    try:
        if cluster_id not in all_clusters:
            return jsonify({"error": "Cluster not found"}), 404

        cluster_config = all_clusters[cluster_id]

        # Build response with masked credentials
        nodes = []
        for node in cluster_config.get("nodes", []):
            node_info = {
                "host": node.get("host", ""),
                "user": node.get("user", ""),
                "verify_ssl": node.get("verify_ssl", True),
            }
            # Indicate auth type without exposing credentials
            if node.get("token_name"):
                node_info["auth_type"] = "token"
                node_info["token_name"] = node.get("token_name", "")
                node_info["has_token_value"] = bool(node.get("token_value"))
            else:
                node_info["auth_type"] = "password"
                node_info["has_password"] = bool(node.get("password"))
            nodes.append(node_info)

        return jsonify(
            {
                "success": True,
                "cluster": {
                    "id": cluster_id,
                    "name": cluster_config.get("name", cluster_id),
                    "incremental_vmid": cluster_config.get("incremental_vmid", False),
                    "nodes": nodes,
                },
            }
        )

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/cluster/<cluster_id>", methods=["PUT"])
def api_update_cluster(cluster_id):
    """Update cluster configuration"""
    global config

    if DEMO_MODE:
        return (
            jsonify({"error": "Cluster configuration is disabled in demo mode."}),
            403,
        )

    try:
        if cluster_id not in all_clusters:
            return jsonify({"error": "Cluster not found"}), 404

        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        # Find and update cluster in config
        for i, cluster in enumerate(config["clusters"]):
            if cluster.get("id") == cluster_id:
                # Update cluster name if provided
                if "name" in data:
                    config["clusters"][i]["name"] = data["name"]

                # Update incremental_vmid setting if provided
                if "incremental_vmid" in data:
                    config["clusters"][i]["incremental_vmid"] = data["incremental_vmid"]

                # Update nodes if provided
                if "nodes" in data and len(data["nodes"]) > 0:
                    node_data = data["nodes"][0]  # Currently support single node
                    existing_node = (
                        config["clusters"][i]["nodes"][0]
                        if config["clusters"][i].get("nodes")
                        else {}
                    )

                    updated_node = {
                        "host": node_data.get("host", existing_node.get("host", "")),
                        "user": node_data.get("user", existing_node.get("user", "")),
                        "verify_ssl": node_data.get(
                            "verify_ssl", existing_node.get("verify_ssl", True)
                        ),
                    }

                    # Handle auth type - ensure we don't mix password and token auth
                    auth_type = node_data.get("auth_type", "password")
                    if auth_type == "token":
                        # Token auth - do NOT include password field
                        token_name = node_data.get("token_name")
                        token_value = node_data.get("token_value")

                        if token_name:
                            updated_node["token_name"] = token_name
                        elif existing_node.get("token_name"):
                            updated_node["token_name"] = existing_node["token_name"]

                        if token_value:
                            updated_node["token_value"] = token_value
                        elif existing_node.get("token_value"):
                            updated_node["token_value"] = existing_node["token_value"]

                        # Validate that we have both token fields
                        if not updated_node.get("token_name") or not updated_node.get(
                            "token_value"
                        ):
                            return (
                                jsonify(
                                    {
                                        "error": "Both token name and token value are required for API token authentication"
                                    }
                                ),
                                400,
                            )
                    else:
                        # Password auth - do NOT include token fields
                        password = node_data.get("password")
                        if password:
                            updated_node["password"] = password
                        elif existing_node.get("password"):
                            updated_node["password"] = existing_node["password"]

                        # Validate that we have password
                        if not updated_node.get("password"):
                            return (
                                jsonify(
                                    {
                                        "error": "Password is required for password authentication"
                                    }
                                ),
                                400,
                            )

                    config["clusters"][i]["nodes"] = [updated_node]

                break

        # Test connection before saving
        if "nodes" in data and data.get("test_connection", True):
            try:
                test_node = config["clusters"][i]["nodes"][0]
                test_proxmox = create_proxmox_connection(test_node)
                # Basic connectivity test
                test_proxmox.version.get()
                # Also test that we can read cluster resources (catches permission issues)
                try:
                    test_proxmox.cluster.resources.get(type="vm")
                except Exception as perm_error:
                    error_str = str(perm_error).lower()
                    if "permission" in error_str or "403" in error_str:
                        return (
                            jsonify(
                                {
                                    "error": "Connection successful but token lacks permissions to read resources. "
                                    "If using API tokens, ensure 'Privilege Separation' is unchecked or "
                                    "assign appropriate permissions (e.g., PVEAuditor role) to the token."
                                }
                            ),
                            400,
                        )
                    raise
            except Exception as e:
                return jsonify({"error": f"Connection test failed: {str(e)}"}), 400

        # Save config file
        save_config_file(config)

        # Reinitialize clusters
        init_all_clusters()

        # Reinitialize connections if this is the current cluster
        if current_cluster_id == cluster_id:
            init_proxmox_connections(cluster_id)

        return jsonify({"success": True})

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/cluster-status/<cluster_id>")
def api_cluster_status(cluster_id):
    """Check if cluster is reachable"""
    try:
        if cluster_id not in all_clusters:
            return jsonify({"success": False, "error": "Cluster not found"})

        cluster_config = all_clusters[cluster_id]
        nodes = cluster_config.get("nodes", [])

        if not nodes:
            return jsonify({"success": False, "error": "No nodes configured"})

        # Test connection to first node
        node = nodes[0]
        test_proxmox = create_proxmox_connection(node)

        # Simple version check to test connectivity
        version = test_proxmox.version.get()

        return jsonify(
            {
                "success": True,
                "version": version.get("version", "Unknown"),
                "node_count": len(nodes),
            }
        )

    except Exception as e:
        return jsonify({"success": False, "error": str(e)})


# Redirect to connect page if no config
@app.before_request
def check_config():
    # Skip check for connect-related routes and static files
    if request.endpoint in [
        "login",
        "logout",
        "connect",
        "api_test_connection",
        "api_delete_cluster",
        "api_cluster_status",
        "static",
    ]:
        return

    # Redirect to connect page if no valid config
    if not config_file_exists or not all_clusters:
        return redirect(url_for("connect"))


@app.route("/")
def index():
    """Dashboard with overview"""
    resources = get_all_vms_and_containers()

    # Separate templates from regular VMs/containers
    templates = [r for r in resources if r.get("template")]
    non_templates = [r for r in resources if not r.get("template")]
    running_resources = [r for r in non_templates if r.get("status") == "running"]

    # Calculate statistics (excluding templates)
    total_vms = len([r for r in non_templates if r["type"] == "qemu"])
    total_containers = len([r for r in non_templates if r["type"] == "lxc"])
    total_templates = len(templates)
    running = len(running_resources)
    stopped = len([r for r in non_templates if r.get("status") == "stopped"])

    # Find top resource consumers (only running VMs/containers)
    top_cpu = sorted(running_resources, key=lambda x: x.get("cpu", 0), reverse=True)[:5]
    top_memory = sorted(running_resources, key=lambda x: x.get("mem", 0), reverse=True)[
        :5
    ]

    # Get node list for metrics
    nodes = [n["name"] for n in cluster_nodes if n.get("status") == "online"]
    total_nodes = len(cluster_nodes)
    online_nodes = len(nodes)

    return render_template(
        "index.html",
        total_vms=total_vms,
        total_containers=total_containers,
        total_templates=total_templates,
        running=running,
        stopped=stopped,
        top_cpu=top_cpu,
        top_memory=top_memory,
        nodes=nodes,
        total_nodes=total_nodes,
        online_nodes=online_nodes,
    )


@app.route("/vms")
def vms():
    """List all VMs and containers (sorted and filtered in the browser)."""
    resources = get_all_vms_and_containers()
    online_nodes = sorted(
        n["name"] for n in cluster_nodes if n.get("status") == "online"
    )
    return render_template("vms.html", resources=resources, online_nodes=online_nodes)


def _guest_state(status):
    """'paused' for a suspended-to-RAM VM, which PVE still reports as running."""
    if status.get("qmpstatus") == "paused":
        return "paused"
    return status.get("status", "unknown")


@app.route("/vm/<node>/<vmid>")
def vm_detail(node, vmid):
    """Show detailed VM information"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        flash("Node connection not found", "error")
        return redirect(url_for("vms"))

    try:
        # Get VM config
        vm_type = "qemu"  # Default to qemu
        try:
            config = proxmox.nodes(node).qemu(vmid).config.get()
        except:
            vm_type = "lxc"
            config = proxmox.nodes(node).lxc(vmid).config.get()

        # Get current status
        if vm_type == "qemu":
            status = proxmox.nodes(node).qemu(vmid).status.current.get()
        else:
            status = proxmox.nodes(node).lxc(vmid).status.current.get()
        status["status"] = _guest_state(status)

        # Get available nodes for migration (all cluster nodes except current)
        available_nodes = sorted(
            [
                n["name"]
                for n in cluster_nodes
                if n["name"] != node and n.get("status") == "online"
            ]
        )

        # Get guest agent disk information for QEMU VMs — only when the agent is
        # actually enabled, otherwise the agent call stalls the whole page load.
        guest_disk_info = None
        guest_network_info = None
        if (
            vm_type == "qemu"
            and status.get("status") == "running"
            and is_agent_enabled(config)
        ):
            guest_disk_info = get_qemu_guest_disk_info(proxmox, node, vmid)
            # A failed fsinfo usually means the agent isn't running in the guest;
            # skip the second call so the page doesn't wait out another timeout.
            if guest_disk_info is not None:
                guest_network_info = get_qemu_guest_network_info(proxmox, node, vmid)
        elif vm_type == "lxc" and status.get("status") == "running":
            # Containers have no guest agent; the host reports rootfs usage
            # directly via status/current (same as 'pct df' rootfs row).
            guest_disk_info = get_lxc_disk_info(status)

        # Check for active migration tasks
        migration_info = None
        try:
            all_tasks = proxmox.nodes(node).tasks.get()
            for task in all_tasks:
                task_id = task.get("id", "")
                task_type = task.get("type", "")
                task_status = task.get("status", "").lower()

                # Check if this is an active migration task for this VM/container
                if (
                    task_type in ["qmigrate", "vzmigrate"]
                    and vmid in str(task_id)
                    and "running" in task_status
                ):

                    migration_info = {
                        "status": task.get("status"),
                        "target": task.get("target"),
                        "start_time": (
                            datetime.fromtimestamp(task.get("starttime")).strftime(
                                "%Y-%m-%d %H:%M:%S"
                            )
                            if task.get("starttime")
                            else "Unknown"
                        ),
                        "task_id": task.get("upid"),
                    }
                    break
        except Exception as e:
            print(f"Error checking migration status: {e}")

        # Parse configuration into structured groups
        parsed_config = parse_vm_configuration(config, vm_type)

        return render_template(
            "vm_detail.html",
            vm_type=vm_type,
            vmid=vmid,
            node=node,
            config=config,
            parsed_config=parsed_config,
            status=status,
            available_nodes=available_nodes,
            migration_info=migration_info,
            guest_disk_info=guest_disk_info,
            guest_network_info=guest_network_info,
        )
    except Exception as e:
        flash(f"Error getting VM details: {e}", "error")
        return redirect(url_for("vms"))


@app.route("/vm/<node>/<vmid>/edit")
def vm_edit(node, vmid):
    """Show VM/Container configuration edit page"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        flash("Node connection not found", "error")
        return redirect(url_for("vms"))

    try:
        # Determine VM type and get info/config
        vm_type = "qemu"
        try:
            vm_info = proxmox.nodes(node).qemu(vmid).status.current.get()
            config = proxmox.nodes(node).qemu(vmid).config.get()
        except:
            vm_type = "lxc"
            vm_info = proxmox.nodes(node).lxc(vmid).status.current.get()
            config = proxmox.nodes(node).lxc(vmid).config.get()

        ci_sshkeys = unquote(config.get("sshkeys", "")) if config.get("sshkeys") else ""
        efi_default_storage = next(
            (
                str(config[k]).split(":", 1)[0]
                for k in sorted(config)
                if re.match(r"^(scsi|virtio|sata|ide)\d+$", k)
                and ":" in str(config[k])
                and "media=cdrom" not in str(config[k])
            ),
            "",
        )
        return render_template(
            "vm_edit.html",
            node=node,
            vm=vm_info,
            config=config,
            vm_type=vm_type,
            ci_sshkeys=ci_sshkeys,
            efi_default_storage=efi_default_storage,
            machine_family=machine_family(config.get("machine")),
        )
    except Exception as e:
        flash(f"Error loading VM/Container configuration: {e}", "error")
        return redirect(url_for("vm_detail", node=node, vmid=vmid))


@app.route("/vm/<node>/<vmid>/clone")
def vm_clone(node, vmid):
    """Show VM clone page"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        flash("Node connection not found", "error")
        return redirect(url_for("vms"))

    try:
        vm_type = _guest_type(proxmox, node, vmid)
        guest = _guest_endpoint(proxmox, node, vmid, vm_type)
        vm_info = guest.status.current.get()
        config = guest.config.get()

        # Get available nodes for cloning
        available_nodes = sorted(
            [n["name"] for n in cluster_nodes if n.get("status") == "online"]
        )

        return render_template(
            "vm_clone.html",
            vm_type=vm_type,
            node=node,
            vmid=vmid,
            vm=vm_info,
            config=config,
            available_nodes=available_nodes,
        )
    except Exception as e:
        flash(f"Error loading VM information: {e}", "error")
        return redirect(url_for("vms"))


def _watch_task(upid, label):
    """Announce a task as requested and let the browser report how it ends.

    PVE only queues the work, so success isn't known when the POST returns.
    """
    flash(f"{label} requested", "info")
    if isinstance(upid, str) and upid.startswith("UPID:"):
        flash(json.dumps({"upid": upid, "label": label}), "watch")


@app.route("/api/task-status/<path:upid>")
def api_task_status(upid):
    """Whether a task is still running, and how it ended."""
    parsed = _parse_upid(upid)
    if not parsed:
        return jsonify({"error": "Invalid task ID"}), 400
    proxmox = get_proxmox_connection(parsed["node"], auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    try:
        status = proxmox.nodes(parsed["node"]).tasks(upid).status.get()
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return jsonify(
        {
            "running": status.get("status") == "running",
            "exitstatus": status.get("exitstatus", ""),
        }
    )


def _action_response(node, vmid):
    """Answer a power action: JSON for in-page requests, else back to the guest."""
    if request.accept_mimetypes.best != "application/json":
        return redirect(url_for("vm_detail", node=node, vmid=vmid))

    # The action reports through flash(); turn that into the response.
    result = {"success": True}
    for category, message in get_flashed_messages(with_categories=True):
        if category == "watch":
            result["task"] = json.loads(message)
        elif category == "info":
            result["message"] = message
        else:
            return jsonify({"error": message}), 400
    return jsonify(result)


@app.route("/vm/<node>/<vmid>/<action>", methods=["POST"])
def vm_action(node, vmid, action):
    """Perform action on VM"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node connection not found"}), 404

    try:
        # Determine VM type
        vm_type = "qemu"
        try:
            proxmox.nodes(node).qemu(vmid).config.get()
        except:
            vm_type = "lxc"

        # Get VM object
        if vm_type == "qemu":
            vm = proxmox.nodes(node).qemu(vmid)
        else:
            vm = proxmox.nodes(node).lxc(vmid)

        # Perform action
        kind = "VM" if vm_type == "qemu" else "Container"
        if action == "start":
            _watch_task(vm.status.start.post(), f"{kind} {vmid}: start")
        elif action == "stop":
            _watch_task(vm.status.stop.post(), f"{kind} {vmid}: stop")
        elif action == "shutdown":
            _watch_task(vm.status.shutdown.post(), f"{kind} {vmid}: shutdown")
        elif action == "reset" and vm_type == "qemu":
            _watch_task(vm.status.reset.post(), f"{kind} {vmid}: reset")
        elif action == "reboot":
            _watch_task(vm.status.reboot.post(), f"{kind} {vmid}: reboot")
        elif action == "suspend" and vm_type == "qemu":
            _watch_task(vm.status.suspend.post(), f"{kind} {vmid}: pause")
        elif action == "hibernate" and vm_type == "qemu":
            _watch_task(vm.status.suspend.post(todisk=1), f"{kind} {vmid}: hibernate")
        elif action == "resume" and vm_type == "qemu":
            _watch_task(vm.status.resume.post(), f"{kind} {vmid}: resume")
        elif action == "template":
            _watch_task(vm.template.post(), f"{kind} {vmid}: convert to template")
        elif action == "migrate":
            target_node = request.form.get("target_node")
            target_storage = request.form.get("target_storage")

            # Check if migration is already in progress
            try:
                all_tasks = proxmox.nodes(node).tasks.get()
                for task in all_tasks:
                    task_id = task.get("id", "")
                    task_type = task.get("type", "")
                    task_status = task.get("status", "").lower()

                    if (
                        task_type in ["qmigrate", "vzmigrate"]
                        and vmid in str(task_id)
                        and "running" in task_status
                    ):
                        flash(
                            "Migration already in progress. Please wait for current migration to complete.",
                            "warning",
                        )
                        return _action_response(node, vmid)
            except Exception as e:
                print(f"Error checking migration status: {e}")

            if target_node:
                params = {"target": target_node}
                if vm_type == "qemu":
                    # Live migration when running; local disks are copied along.
                    params["online"] = 1
                    params["with-local-disks"] = 1
                    if target_storage:
                        params["targetstorage"] = target_storage
                else:
                    # Containers can't migrate live, PVE restarts them.
                    params["restart"] = 1
                    if target_storage:
                        params["target-storage"] = target_storage

                _watch_task(
                    vm.migrate.post(**params),
                    f"{kind} {vmid}: migration to {target_node}",
                )
            else:
                flash("Target node not specified", "error")
        else:
            flash(f"Unknown action: {action}", "error")

    except Exception as e:
        flash(f"Error performing action: {e}", "error")

    return _action_response(node, vmid)


@app.route("/tasks")
def tasks():
    """Show all recent tasks from the cluster"""
    return render_template("tasks.html")


# CPU models offered on the Create page; "host" stays the default.
VM_CPU_TYPES = (
    "host",
    "x86-64-v2-AES",
    "x86-64-v3",
    "x86-64-v4",
    "x86-64-v2",
    "kvm64",
    "qemu64",
)


def _form_vlan(form):
    """The VLAN tag from a form: None when blank, ValueError when invalid."""
    value = (form.get("vlan") or "").strip()
    if not value:
        return None
    if not value.isdigit() or not 1 <= int(value) <= 4094:
        raise ValueError("VLAN tag must be between 1 and 4094")
    return int(value)


def build_lxc_params(data):
    """PVE container-create parameters, shared by the Create page and the API."""
    params = {
        "vmid": int(data["vmid"]),
        "ostemplate": data["ostemplate"],
        "hostname": data["hostname"],
        "storage": data["storage"],
        "rootfs": f"{data['storage']}:{data.get('rootfs_size') or 8}",
        "cores": int(data.get("cores", 1)),
        "memory": int(data.get("memory", 512)),
        "swap": int(data.get("swap", 512)),
        "unprivileged": 1 if data.get("unprivileged", True) else 0,
        "start": 1 if data.get("start", False) else 0,
    }
    if data.get("net0"):
        params["net0"] = data["net0"]
    if data.get("password"):
        params["password"] = data["password"]
    if data.get("ssh_public_keys"):
        params["ssh-public-keys"] = data["ssh_public_keys"]
    return params


@app.route("/create", methods=["GET", "POST"])
def create_vm():
    """Create new VM or container"""
    if request.method == "POST":
        try:
            node = request.form.get("node")
            vm_type = request.form.get("type")
            creation_method = request.form.get("creation_method")
            name = request.form.get("name")
            vmid = request.form.get("vmid")
            storage = request.form.get("storage")
            disk_size = request.form.get("disk_size")
            bridge = request.form.get(
                "bridge", "vmbr0"
            )  # Default to vmbr0 if not specified

            proxmox = get_proxmox_connection(node, auto_renew=True)
            if not proxmox:
                flash("Invalid node selected", "error")
                return redirect(url_for("create_vm"))

            vlan = _form_vlan(request.form)
            net_tag = f",tag={vlan}" if vlan else ""
            cpu_type = request.form.get("cpu_type", "")
            if cpu_type and cpu_type not in VM_CPU_TYPES:
                flash(f"Invalid CPU type: {cpu_type}", "error")
                return redirect(url_for("create_vm"))
            start = bool(request.form.get("start"))

            if creation_method == "template" and vm_type == "qemu":
                # Clone from VM template
                template_vmid = request.form.get("template")
                if not template_vmid:
                    flash("Template must be selected", "error")
                    return redirect(url_for("create_vm"))

                # Blank form fields keep the template's value.
                overrides = {
                    key: int(request.form[key])
                    for key in ("cores", "sockets", "memory", "disk_size")
                    if request.form.get(key)
                }
                if request.form.get("bridge"):
                    overrides["bridge"] = request.form["bridge"]
                if vlan:
                    overrides["vlan"] = vlan
                if cpu_type:
                    overrides["cpu"] = cpu_type
                if start:
                    overrides["start"] = True

                # Clone the VM
                clone_params = {"newid": vmid, "name": name, "full": 1}
                if storage:
                    clone_params["storage"] = storage
                upid = (
                    proxmox.nodes(node).qemu(template_vmid).clone.post(**clone_params)
                )
                # Update next-id if incremental VMID is enabled
                update_cluster_next_id(proxmox, vmid)

                agent_enabled = request.form.get("agent") in ("1", "on", "true", "yes")
                job_id = job_queue.create_job(
                    job_type="clone",
                    description=f"Clone VM {template_vmid} → {vmid} ({name})",
                    params={
                        "source_node": node,
                        "target_node": node,
                        "target_vmid": vmid,
                        "agent": agent_enabled,
                    },
                )
                threading.Thread(
                    target=run_clone_job,
                    args=(job_id, node, node, vmid, upid, agent_enabled, overrides),
                    daemon=True,
                ).start()
                flash(f"Cloning {name}; progress is shown under Tasks", "success")
                return redirect(url_for("vms"))

            elif vm_type == "qemu":
                # Create VM from scratch
                params = {
                    "vmid": vmid,
                    "name": name,
                    "memory": int(request.form.get("memory", 512)),
                    "cores": int(request.form.get("cores", 1)),
                    "sockets": int(request.form.get("sockets", 1)),
                    "cpu": cpu_type or "host",
                    "net0": f"virtio,bridge={bridge}{net_tag}",
                    "boot": "c",
                    "scsihw": "virtio-scsi-pci",
                }

                # Add disk if storage is specified
                if storage:
                    params["scsi0"] = f"{storage}:{disk_size}"
                    params["bootdisk"] = "scsi0"

                # Add ISO image if specified
                iso_image = request.form.get("iso")
                if iso_image:
                    params["ide2"] = f"{iso_image},media=cdrom"
                    # Update boot order to include CD-ROM first for OS installation
                    params["boot"] = "dc"  # CD-ROM first, then disk

                # QEMU guest agent — off by default (avoids slow detail-page loads
                # when the agent isn't installed in the guest).
                if request.form.get("agent") in ("1", "on", "true", "yes"):
                    params["agent"] = "1"

                bios = request.form.get("bios", "seabios")
                if bios not in VM_BIOS_TYPES:
                    flash(f"Invalid BIOS type: {bios}", "error")
                    return redirect(url_for("create_vm"))
                if bios == "ovmf":
                    params["bios"] = "ovmf"
                    params["machine"] = OVMF_MACHINE
                    if storage:
                        secure_boot = request.form.get("secure_boot") in (
                            "1",
                            "on",
                            "true",
                            "yes",
                        )
                        params["efidisk0"] = efidisk_spec(storage, secure_boot)

                if start:
                    params["start"] = 1

                # Create the VM
                proxmox.nodes(node).qemu.create(**params)
                # Update next-id if incremental VMID is enabled
                update_cluster_next_id(proxmox, vmid)

            elif vm_type == "lxc":
                # Create container
                ostemplate = request.form.get("ostemplate")
                if not ostemplate:
                    flash("OS Template must be selected", "error")
                    return redirect(url_for("create_vm"))

                if not storage:
                    flash("Storage must be selected", "error")
                    return redirect(url_for("create_vm"))

                params = build_lxc_params(
                    {
                        "vmid": vmid,
                        "ostemplate": ostemplate,
                        "hostname": name,
                        "storage": storage,
                        "rootfs_size": disk_size,
                        "cores": request.form.get("cores", 1),
                        "memory": request.form.get("memory", 512),
                        "unprivileged": bool(request.form.get("unprivileged")),
                        "start": bool(request.form.get("start")),
                        "net0": f"name=eth0,bridge={bridge},ip=dhcp{net_tag}",
                        "password": request.form.get("password"),
                        "ssh_public_keys": request.form.get(
                            "ssh_public_keys", ""
                        ).strip(),
                    }
                )

                # Create the container
                proxmox.nodes(node).lxc.create(**params)
                # Update next-id if incremental VMID is enabled
                update_cluster_next_id(proxmox, vmid)

            flash(f"{vm_type.upper()} {name} created successfully", "success")
            return redirect(url_for("vms"))

        except Exception as e:
            flash(f"Error creating VM: {e}", "error")

    # Get all online nodes for the form
    nodes = sorted([n["name"] for n in cluster_nodes if n.get("status") == "online"])

    return render_template("create_vm.html", nodes=nodes, cpu_types=VM_CPU_TYPES)


@app.route("/storages")
def storages():
    """List all storage"""
    all_storages = []
    processed_storages = set()  # Track processed storages to avoid duplicates

    # Try to get storage info from cluster endpoint first
    if proxmox_nodes:
        try:
            node_name = next(iter(proxmox_nodes.keys()))
            proxmox = get_proxmox_connection(node_name, auto_renew=True)

            if not proxmox:
                return get_storages_fallback()

            storages = proxmox.cluster.resources.get(type="storage")

            for storage in storages:
                storage_key = f"{storage['node']}-{storage['storage']}"
                if storage_key not in processed_storages:
                    processed_storages.add(storage_key)
                    if storage.get("maxdisk") and storage.get("maxdisk") > 0:
                        storage["used_percent"] = (
                            storage.get("disk", 0) / storage["maxdisk"]
                        ) * 100
                    else:
                        storage["used_percent"] = 0
                    all_storages.append(storage)

        except Exception as e:
            print(f"Error getting cluster storage: {e}")
            # Fallback to node-by-node
            all_storages = get_storages_fallback()

    # Group shared storage by storage name
    grouped_storages = group_shared_storages(all_storages)

    # Sort storages alphabetically by storage name
    grouped_storages.sort(key=lambda x: x.get("storage", "").lower())

    node_names = sorted(n["name"] for n in cluster_nodes)
    return render_template(
        "storages.html", storages=grouped_storages, node_names=node_names
    )


def get_storages_fallback():
    """Fallback method to get storage node by node"""
    all_storages = []
    processed_storages = set()

    for node_info in cluster_nodes:
        try:
            node_name = node_info["name"]
            proxmox = get_proxmox_connection(node_name, auto_renew=True)

            if not proxmox:
                print(f"No valid connection for node {node_name}")
                continue

            storages = proxmox.nodes(node_name).storage.get()
            for storage in storages:
                storage_key = f"{node_name}-{storage['storage']}"
                if storage_key not in processed_storages:
                    processed_storages.add(storage_key)
                    storage["node"] = node_name
                    if storage.get("total") and storage.get("total") > 0:
                        storage["used_percent"] = (
                            storage.get("used", 0) / storage["total"]
                        ) * 100
                    else:
                        storage["used_percent"] = 0
                    all_storages.append(storage)
        except Exception as e:
            print(f"Error getting storage from node {node_info['name']}: {e}")

    return all_storages


def group_shared_storages(all_storages):
    """Group storage by storage name and combine nodes only if shared=1"""
    storage_groups = defaultdict(list)

    # Group storages by storage name
    for storage in all_storages:
        storage_name = storage.get("storage", "")
        storage_groups[storage_name].append(storage)

    grouped_storages = []

    for storage_name, storage_list in storage_groups.items():
        if not storage_list:
            continue

        # Check if this storage is shared (has shared=1 flag)
        is_shared = any(storage.get("shared", 0) == 1 for storage in storage_list)

        if is_shared and len(storage_list) > 1:
            # Combine shared storage across multiple nodes
            base_storage = storage_list[0].copy()
            nodes = []
            max_disk = 0
            max_maxdisk = 0
            enabled_count = 0

            for storage in storage_list:
                nodes.append(storage.get("node", ""))
                # For shared storage, use max values instead of sum (same storage seen from different nodes)
                if storage.get("disk"):
                    max_disk = max(max_disk, storage.get("disk", 0))
                if storage.get("maxdisk"):
                    max_maxdisk = max(max_maxdisk, storage.get("maxdisk", 0))
                if (
                    storage.get("enabled", 0) == 1
                    or storage.get("status") == "available"
                ):
                    enabled_count += 1

            # Update the base storage with combined data
            base_storage["nodes"] = nodes
            base_storage["node_count"] = len(nodes)
            base_storage["disk"] = max_disk
            base_storage["maxdisk"] = max_maxdisk

            # Calculate usage percentage
            if max_maxdisk > 0:
                base_storage["used_percent"] = (max_disk / max_maxdisk) * 100
            else:
                base_storage["used_percent"] = 0

            # Storage is considered active if it's enabled on any node
            base_storage["is_active"] = enabled_count > 0

            grouped_storages.append(base_storage)
        else:
            # Add each storage separately (not shared or only on one node)
            for storage in storage_list:
                # Ensure individual storage has proper is_active flag
                storage["is_active"] = (
                    storage.get("enabled", 0) == 1
                    or storage.get("status") == "available"
                )
                grouped_storages.append(storage)

    return grouped_storages


# Types ProxUI can add/edit/remove. iscsi/iscsidirect/btrfs/esxi and ZFS-over-
# iSCSI are left out: they need target/LUN or vendor setup with no safe defaults.
_STORAGE_TYPES = (
    "nfs",
    "cifs",
    "dir",
    "pbs",
    "zfspool",
    "lvm",
    "lvmthin",
    "rbd",
    "cephfs",
)
_STORAGE_CONTENT_CHOICES = ("images", "rootdir", "vztmpl", "iso", "backup", "snippets")
_STORAGE_ID_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]*$")


def _storage_params(data, stype, creating):
    """Validate a storage form into API parameters. Raises ValueError.

    PUT /storage/{id} has no 'export'/'share'/'path'/'type' parameters — the
    backing location and type are fixed at creation, only metadata (content,
    nodes, credentials, disable/shared) can be changed afterwards.
    """
    params = {}

    content = data.get("content") or []
    if isinstance(content, str):
        content = [c.strip() for c in content.split(",") if c.strip()]
    content = [c for c in content if c in _STORAGE_CONTENT_CHOICES]
    if not content:
        raise ValueError("Select at least one content type")
    params["content"] = ",".join(content)

    nodes = data.get("nodes")
    if isinstance(nodes, list):
        nodes = ",".join(n.strip() for n in nodes if n.strip())
    else:
        nodes = (nodes or "").strip()
    if nodes:
        params["nodes"] = nodes

    params["disable"] = 1 if data.get("disable") else 0
    params["shared"] = 1 if data.get("shared") else 0

    if stype == "nfs":
        if creating:
            export = (data.get("export") or "").strip()
            if not export:
                raise ValueError("NFS export is required")
            params["export"] = export
        server = (data.get("server") or "").strip()
        if creating and not server:
            raise ValueError("NFS server is required")
        if server:
            params["server"] = server
        options = (data.get("options") or "").strip()
        if options:
            params["options"] = options
    elif stype == "cifs":
        if creating:
            share = (data.get("share") or "").strip()
            if not share:
                raise ValueError("CIFS share is required")
            params["share"] = share
        server = (data.get("server") or "").strip()
        if creating and not server:
            raise ValueError("CIFS server is required")
        if server:
            params["server"] = server
        username = (data.get("username") or "").strip()
        if username:
            params["username"] = username
        password = data.get("password") or ""
        if password:
            params["password"] = password
        domain = (data.get("domain") or "").strip()
        if domain:
            params["domain"] = domain
    elif stype == "dir":
        if creating:
            path = (data.get("path") or "").strip()
            if not path:
                raise ValueError("Path is required")
            params["path"] = path
        params["mkdir"] = 1 if data.get("mkdir") else 0
        params["is_mountpoint"] = 1 if data.get("is_mountpoint") else 0
    elif stype == "pbs":
        if creating:
            datastore = (data.get("datastore") or "").strip()
            if not datastore:
                raise ValueError("PBS datastore is required")
            params["datastore"] = datastore
        server = (data.get("server") or "").strip()
        if creating and not server:
            raise ValueError("PBS server is required")
        if server:
            params["server"] = server
        for key in ("username", "fingerprint", "namespace"):
            value = (data.get(key) or "").strip()
            if value:
                params[key] = value
        password = data.get("password") or ""
        if password:
            params["password"] = password
    elif stype == "zfspool":
        # `pool` is accepted by PUT, but repointing a live storage at another
        # pool orphans every volume on it, so it is only set at creation.
        if creating:
            pool = (data.get("pool") or "").strip()
            if not pool:
                raise ValueError("ZFS pool is required")
            params["pool"] = pool
        params["sparse"] = 1 if data.get("sparse") else 0
        blocksize = (data.get("blocksize") or "").strip()
        if blocksize:
            params["blocksize"] = blocksize
        mountpoint = (data.get("mountpoint") or "").strip()
        if mountpoint:
            params["mountpoint"] = mountpoint
    elif stype in ("lvm", "lvmthin"):
        if creating:
            vgname = (data.get("vgname") or "").strip()
            if not vgname:
                raise ValueError("Volume group name is required")
            params["vgname"] = vgname
            if stype == "lvmthin":
                thinpool = (data.get("thinpool") or "").strip()
                if not thinpool:
                    raise ValueError("Thin pool name is required")
                params["thinpool"] = thinpool
            else:
                base = (data.get("base") or "").strip()
                if base:
                    params["base"] = base
    elif stype == "rbd":
        # An external Ceph cluster needs monhost/keyring; a hyperconverged one
        # reads both from the node, so neither can be required here.
        if creating:
            pool = (data.get("pool") or "").strip()
            if not pool:
                raise ValueError("Ceph pool is required")
            params["pool"] = pool
        for key in ("monhost", "username", "namespace"):
            value = (data.get(key) or "").strip()
            if value:
                params[key] = value
        keyring = data.get("keyring") or ""
        if keyring.strip():
            params["keyring"] = keyring
        params["krbd"] = 1 if data.get("krbd") else 0
    elif stype == "cephfs":
        for key in ("monhost", "username", "fs-name", "subdir"):
            value = (data.get(key) or "").strip()
            if value:
                params[key] = value
        keyring = data.get("keyring") or ""
        if keyring.strip():
            params["keyring"] = keyring

    return params


def _storage_error_response(e, *secrets):
    """Like _proxmox_error_response, but keeps storage credentials out of the log.

    ResourceException's message is built from the server's response body, not
    the outgoing request, so a CIFS/PBS password or a Ceph keyring should never
    appear here in practice -- this just makes sure a future PVE error that
    echoes back a bad field can't leak one.
    """
    err = str(e)
    secrets = [str(v) for v in secrets if v]
    if secrets:
        for secret in secrets:
            err = err.replace(secret, "***")
        print(f"Storage API error: {err}")
    else:
        traceback.print_exc()
    if "403" in err or "Forbidden" in err:
        return jsonify({"error": err}), 403
    if "400" in err or "Bad Request" in err:
        return jsonify({"error": err}), 400
    if "404" in err or "Not Found" in err:
        return jsonify({"error": err}), 404
    return jsonify({"error": err}), 500


@app.route("/api/storages", methods=["GET"])
def api_storages():
    """List cluster storage definitions. PVE never returns stored passwords."""
    proxmox = _any_proxmox()
    if not proxmox:
        return jsonify({"error": "No Proxmox connection"}), 404
    try:
        return jsonify(proxmox.storage.get())
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/storages/<storage_id>", methods=["GET"])
def api_storage_get(storage_id):
    """Read one storage's full config, for the edit form."""
    proxmox = _any_proxmox()
    if not proxmox:
        return jsonify({"error": "No Proxmox connection"}), 404
    try:
        return jsonify(proxmox.storage(storage_id).get())
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/storages", methods=["POST"])
def api_storage_create():
    """Create an nfs, cifs or dir storage definition (cluster-wide)."""
    if DEMO_MODE:
        return jsonify({"error": "Creating storage is disabled in demo mode"}), 403
    proxmox = _any_proxmox()
    if not proxmox:
        return jsonify({"error": "No Proxmox connection"}), 404
    data = request.get_json(silent=True) or {}
    stype = (data.get("type") or "").strip()
    if stype not in _STORAGE_TYPES:
        return (
            jsonify({"error": f"Type must be one of: {', '.join(_STORAGE_TYPES)}"}),
            400,
        )
    storage_id = (data.get("storage") or "").strip()
    if not storage_id or not _STORAGE_ID_RE.match(storage_id):
        return (
            jsonify(
                {
                    "error": "Storage ID is required and may only contain letters, "
                    "digits, '_' or '-', starting with a letter"
                }
            ),
            400,
        )
    try:
        params = _storage_params(data, stype, creating=True)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    try:
        proxmox.storage.post(storage=storage_id, type=stype, **params)
    except Exception as e:
        return _storage_error_response(e, data.get("password"), data.get("keyring"))
    return jsonify(
        {
            "success": True,
            "message": f"Storage '{storage_id}' created.",
            "storage": storage_id,
        }
    )


@app.route("/api/storages/<storage_id>", methods=["PUT"])
def api_storage_update(storage_id):
    """Update an existing storage's content types, nodes, credentials, etc.

    The storage ID and its type/location (export, share, path) are immutable
    here -- PVE's own PUT endpoint has no parameters for them.
    """
    if DEMO_MODE:
        return jsonify({"error": "Editing storage is disabled in demo mode"}), 403
    proxmox = _any_proxmox()
    if not proxmox:
        return jsonify({"error": "No Proxmox connection"}), 404
    data = request.get_json(silent=True) or {}
    try:
        current = proxmox.storage(storage_id).get()
    except Exception as e:
        return _proxmox_error_response(e)
    stype = current.get("type")
    if stype not in _STORAGE_TYPES:
        return (
            jsonify({"error": f"Editing '{stype}' storage is not supported here"}),
            400,
        )
    try:
        params = _storage_params(data, stype, creating=False)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    try:
        proxmox.storage(storage_id).put(**params)
    except Exception as e:
        return _storage_error_response(e, data.get("password"), data.get("keyring"))
    return jsonify({"success": True, "message": f"Storage '{storage_id}' updated."})


@app.route("/api/storages/<storage_id>", methods=["DELETE"])
def api_storage_delete(storage_id):
    """Remove a storage definition. Does not touch the underlying data."""
    if DEMO_MODE:
        return jsonify({"error": "Deleting storage is disabled in demo mode"}), 403
    data = request.get_json(silent=True) or {}
    if (data.get("confirm") or "").strip() != storage_id:
        return jsonify({"error": "Confirmation does not match the storage ID"}), 400
    proxmox = _any_proxmox()
    if not proxmox:
        return jsonify({"error": "No Proxmox connection"}), 404
    try:
        proxmox.storage(storage_id).delete()
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify(
        {
            "success": True,
            "message": f"Storage '{storage_id}' removed from the cluster. "
            "The underlying data was not deleted.",
        }
    )


@app.route("/api/storage-scan/nfs", methods=["POST"])
def api_storage_scan_nfs():
    """List NFS exports available on a server, via a node's scan endpoint."""
    data = request.get_json(silent=True) or {}
    node = data.get("node")
    server = (data.get("server") or "").strip()
    if not node or not server:
        return jsonify({"error": "node and server are required"}), 400
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    try:
        return jsonify(proxmox.nodes(node).scan.nfs.get(server=server))
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/storage-scan/cifs", methods=["POST"])
def api_storage_scan_cifs():
    """List CIFS shares available on a server, via a node's scan endpoint."""
    data = request.get_json(silent=True) or {}
    node = data.get("node")
    server = (data.get("server") or "").strip()
    if not node or not server:
        return jsonify({"error": "node and server are required"}), 400
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    kwargs = {"server": server}
    username = (data.get("username") or "").strip()
    if username:
        kwargs["username"] = username
    password = data.get("password") or ""
    if password:
        kwargs["password"] = password
    domain = (data.get("domain") or "").strip()
    if domain:
        kwargs["domain"] = domain
    try:
        return jsonify(proxmox.nodes(node).scan.cifs.get(**kwargs))
    except Exception as e:
        return _storage_error_response(e, password)


@app.route("/networks")
def networks():
    """Show every node's network interfaces, grouped per node and editable."""
    return render_template("networks.html", nodes=_collect_node_networks())


@app.route("/api/networks")
def api_networks():
    """Re-read the per-node interface lists without a page reload."""
    return jsonify({"nodes": _collect_node_networks()})


# Interface edits are written to /etc/network/interfaces.new and only take
# effect once applied. The API's interface listing carries no marker for that
# (the GET envelope holds nothing but "data"), so ProxUI records which nodes it
# has written to itself. That misses pending changes made outside ProxUI and is
# lost on restart — the Apply/Revert buttons stay usable either way.
network_pending = {}


_NET_CREATE_TYPES = ("bridge", "bond", "vlan")

# Form fields passed straight through to the API, with the value coercion each
# one needs. Addresses travel as cidr/cidr6; the API splits them into
# address/netmask itself.
_NET_STR_FIELDS = (
    "cidr",
    "gateway",
    "cidr6",
    "gateway6",
    "bridge_ports",
    "bridge_vids",
    "slaves",
    "bond_mode",
    "bond_xmit_hash_policy",
    "bond-primary",
    "vlan-raw-device",
    "comments",
)
_NET_INT_FIELDS = ("mtu", "vlan-id")
_NET_BOOL_FIELDS = ("autostart", "bridge_vlan_aware")

# Stored keys worth clearing when the form leaves the matching field empty.
_NET_CLEARABLE = (
    "address",
    "netmask",
    "gateway",
    "address6",
    "netmask6",
    "gateway6",
    "bridge_ports",
    "bridge_vids",
    "slaves",
    "bond-primary",
    "bond_xmit_hash_policy",
    "mtu",
    "comments",
)


def _node_network_get(proxmox, node):
    """Interface list plus Proxmox's own diff of the pending configuration.

    PVE hangs the unified diff of /etc/network/interfaces against
    interfaces.new off the GET envelope as "changes", next to "data", and
    proxmoxer hands back only "data" (core.py: serializer.loads). Going through
    the session directly is the only way to see it, so this reaches into
    proxmoxer's private _store and falls back to the supported call if that
    shape ever changes -- a diff we cannot read must not cost us the listing.
    """
    try:
        store = proxmox._store
        resp = store["session"].request(
            "GET", "{}/nodes/{}/network".format(store["base_url"], node)
        )
        if resp.status_code == 200:
            envelope = resp.json()
            return envelope.get("data") or [], (envelope.get("changes") or "")
    except Exception:
        pass
    return proxmox.nodes(node).network.get(), ""


def _collect_node_networks():
    """Interface list, pending-change state and management NIC for every node."""
    nodes = []
    cluster_ips = _node_cluster_ips()
    for node_info in sorted(cluster_nodes, key=lambda n: n["name"]):
        name = node_info["name"]
        entry = {
            "node": name,
            "online": False,
            "error": None,
            "interfaces": [],
            "pending": name in network_pending,
            "pending_since": network_pending.get(name),
            "changes": "",
            "management": None,
        }
        proxmox = get_proxmox_connection(name, auto_renew=True)
        if proxmox:
            try:
                interfaces, changes = _node_network_get(proxmox, name)
                entry["online"] = True
                entry["interfaces"] = sorted(
                    interfaces,
                    key=lambda i: (i.get("priority", 99), i.get("iface", "")),
                )
                entry["changes"] = changes
                # PVE knows the real state, including edits made outside ProxUI
                # and those surviving a restart; our own tracker is the fallback
                # for the node whose diff we could not read.
                if changes:
                    entry["pending"] = True
                entry["management"] = _management_iface(
                    name, entry["interfaces"], cluster_ips.get(name)
                )
            except Exception as e:
                entry["error"] = str(e)
        nodes.append(entry)
    return nodes


def _node_cluster_ips():
    """Each node's own cluster address, keyed by node name.

    Every node in a cluster is usually reached through one entry point, so the
    host from config.toml only ever identifies that one node's interface. PVE
    knows the address each node joined the cluster on, which is what has to stay
    up for the node to keep talking to its peers -- and to us.
    """
    for node_info in cluster_nodes:
        proxmox = get_proxmox_connection(node_info["name"], auto_renew=True)
        if not proxmox:
            continue
        try:
            return {
                e["name"]: e["ip"]
                for e in proxmox.cluster.status.get()
                if e.get("type") == "node" and e.get("name") and e.get("ip")
            }
        except Exception:
            continue
    return {}


def _management_iface(node, interfaces, cluster_ip=None):
    """Name of the interface carrying the address this node is reached on.

    Prefers the node's own cluster address, falling back to the host ProxUI
    connects through. A hostname in config.toml is not resolved, so this returns
    None rather than guessing, and the UI simply shows no management warning.
    """
    for host in (cluster_ip, (connection_metadata.get(node) or {}).get("host", "")):
        if not host:
            continue
        for iface in interfaces:
            if host in (iface.get("address"), iface.get("address6")):
                return iface.get("iface")
    return None


def _network_params(data, creating):
    """Validate an interface form into API parameters. Raises ValueError."""
    params = {}
    if creating:
        iface = (data.get("iface") or "").strip()
        if not iface:
            raise ValueError("Interface name is required")
        if len(iface) > 15 or not re.match(r"^[a-zA-Z][a-zA-Z0-9_.]*$", iface):
            raise ValueError(
                "Interface name must start with a letter, use only letters, "
                "digits, '.' or '_', and be at most 15 characters"
            )
        params["iface"] = iface

    iface_type = (data.get("type") or "").strip()
    if creating and iface_type not in _NET_CREATE_TYPES:
        raise ValueError(f"Type must be one of: {', '.join(_NET_CREATE_TYPES)}")
    if not iface_type:
        raise ValueError("Interface type is required")
    params["type"] = iface_type

    for key in _NET_STR_FIELDS:
        value = str(data.get(key) or "").strip()
        if value:
            params[key] = value
    for key in _NET_INT_FIELDS:
        value = str(data.get(key) or "").strip()
        if value:
            try:
                params[key] = int(value)
            except ValueError:
                raise ValueError(f"{key} must be a number")
    for key in _NET_BOOL_FIELDS:
        if data.get(key):
            params[key] = 1

    if iface_type == "bond" and not params.get("slaves"):
        raise ValueError("A bond needs at least one slave interface")
    if iface_type == "vlan" and not params.get("vlan-raw-device"):
        raise ValueError("A VLAN interface needs a raw device")
    return params


def _network_stale_keys(current, params):
    """Stored keys to clear because the form left the matching field empty."""
    covered = set(params)
    if "cidr" in params:
        covered |= {"address", "netmask"}
    if "cidr6" in params:
        covered |= {"address6", "netmask6"}
    if not params.get("autostart"):
        covered.discard("autostart")
    return [k for k in _NET_CLEARABLE if k in current and k not in covered]


def _network_connection(node):
    """Connection for a node, or (None, error response) when unreachable."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return None, (jsonify({"error": f"No connection to node {node}"}), 404)
    return proxmox, None


@app.route("/api/network/<node>", methods=["POST"])
def api_network_create(node):
    """Create a bridge, bond or VLAN interface (pending until applied)."""
    if DEMO_MODE:
        return jsonify({"error": "Creating interfaces is disabled in demo mode"}), 403
    proxmox, err = _network_connection(node)
    if err:
        return err
    try:
        params = _network_params(request.get_json(silent=True) or {}, creating=True)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    try:
        proxmox.nodes(node).network.post(**params)
    except Exception as e:
        return _proxmox_error_response(e)
    network_pending[node] = datetime.now().isoformat()
    return jsonify(
        {
            "success": True,
            "message": f"{params['iface']} created on {node}. "
            "Apply the pending changes to activate it.",
        }
    )


@app.route("/api/network/<node>/<iface>", methods=["PUT"])
def api_network_update(node, iface):
    """Update an interface's configuration (pending until applied)."""
    if DEMO_MODE:
        return jsonify({"error": "Editing interfaces is disabled in demo mode"}), 403
    proxmox, err = _network_connection(node)
    if err:
        return err
    try:
        params = _network_params(request.get_json(silent=True) or {}, creating=False)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    try:
        current = proxmox.nodes(node).network(iface).get()
    except Exception as e:
        return _proxmox_error_response(e)

    stale = _network_stale_keys(current, params)
    if stale:
        params["delete"] = ",".join(stale)
    try:
        proxmox.nodes(node).network(iface).put(**params)
    except Exception as e:
        return _proxmox_error_response(e)
    network_pending[node] = datetime.now().isoformat()
    return jsonify(
        {
            "success": True,
            "message": f"{iface} updated on {node}. "
            "Apply the pending changes to activate them.",
        }
    )


@app.route("/api/network/<node>/<iface>", methods=["DELETE"])
def api_network_delete(node, iface):
    """Delete an interface (pending until applied).

    The interface carrying the address ProxUI reaches this node on is refused —
    applying that change would cut the connection to the node.
    """
    if DEMO_MODE:
        return jsonify({"error": "Deleting interfaces is disabled in demo mode"}), 403
    proxmox, err = _network_connection(node)
    if err:
        return err
    try:
        interfaces = proxmox.nodes(node).network.get()
    except Exception as e:
        return _proxmox_error_response(e)

    if _management_iface(node, interfaces, _node_cluster_ips().get(node)) == iface:
        return (
            jsonify(
                {
                    "error": f"{iface} carries the address ProxUI connects to "
                    f"{node} on. Deleting it would cut off the node."
                }
            ),
            400,
        )
    try:
        proxmox.nodes(node).network(iface).delete()
    except Exception as e:
        return _proxmox_error_response(e)
    network_pending[node] = datetime.now().isoformat()
    return jsonify(
        {
            "success": True,
            "message": f"{iface} marked for deletion on {node}. "
            "Apply the pending changes to remove it.",
        }
    )


@app.route("/api/network/<node>/apply", methods=["POST"])
def api_network_apply(node):
    """Apply this node's pending interface changes (reloads networking)."""
    if DEMO_MODE:
        return jsonify({"error": "Applying changes is disabled in demo mode"}), 403
    proxmox, err = _network_connection(node)
    if err:
        return err
    try:
        upid = proxmox.nodes(node).network.put()
    except Exception as e:
        return _proxmox_error_response(e)
    network_pending.pop(node, None)
    return jsonify(
        {
            "success": True,
            "upid": upid,
            "message": f"Network configuration reloaded on {node}.",
        }
    )


@app.route("/api/network/<node>/revert", methods=["POST"])
def api_network_revert(node):
    """Discard this node's pending interface changes."""
    if DEMO_MODE:
        return jsonify({"error": "Reverting changes is disabled in demo mode"}), 403
    proxmox, err = _network_connection(node)
    if err:
        return err
    try:
        proxmox.nodes(node).network.delete()
    except Exception as e:
        return _proxmox_error_response(e)
    network_pending.pop(node, None)
    return jsonify(
        {"success": True, "message": f"Pending changes discarded on {node}."}
    )


@app.route("/isos-templates")
def isos_templates():
    """Show ISOs and Templates management page"""
    return render_template("isos_templates.html")


@app.route("/cluster")
def cluster():
    """Show cluster information"""
    # Get current cluster info
    current_cluster_config = all_clusters.get(current_cluster_id, {})
    cluster_info = {
        "id": current_cluster_id,
        "name": current_cluster_config.get(
            "name", current_cluster_id or "Unknown Cluster"
        ),
        "nodes": [],
    }

    # Get detailed status for each node
    for node_info in cluster_nodes:
        try:
            node_name = node_info["name"]
            proxmox = node_info["connection"]

            # Get node status. The cached connection is used directly so the
            # healthy path costs no extra probe, but every node in a cluster is
            # normally reached through one host: if that host is the one that
            # died, this would report the whole cluster offline. Retry once
            # through the failover path before believing that.
            try:
                status = proxmox.nodes(node_name).status.get()
            except Exception as e:
                if not is_connection_error(e):
                    raise
                proxmox = get_proxmox_connection(node_name, auto_renew=True)
                if proxmox is None:
                    raise
                status = proxmox.nodes(node_name).status.get()
            status["host"] = node_name
            status["online"] = True

            # Get additional node information
            try:
                # Get node subscription status if available
                subscription = proxmox.nodes(node_name).subscription.get()
                status["subscription"] = subscription
            except:
                pass

            cluster_info["nodes"].append(status)

        except Exception as e:
            cluster_info["nodes"].append(
                {"host": node_info["name"], "error": str(e), "online": False}
            )

    # Sort nodes by name
    cluster_info["nodes"].sort(key=lambda x: x["host"])

    return render_template("cluster.html", cluster=cluster_info)


HA_RULE_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]+")
HA_SID = re.compile(r"(vm|ct):\d+")
HA_RULE_TYPES = {"node-affinity", "resource-affinity"}


def _ha_list(value):
    """PVE writes lists as "a,b"; accept a list or mapping as well."""
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return list(value or [])


def _ha_rule_view(rule):
    nodes = []
    for entry in _ha_list(rule.get("nodes")):
        name, _, priority = entry.partition(":")
        nodes.append({"name": name, "priority": priority})
    errors = rule.get("errors")
    return {
        "rule": rule["rule"],
        "type": rule.get("type"),
        "affinity": rule.get("affinity", "positive"),
        "resources": _ha_list(rule.get("resources")),
        "nodes": nodes,
        "strict": bool(int(rule.get("strict") or 0)),
        "disabled": bool(int(rule.get("disable") or 0)),
        "comment": rule.get("comment", ""),
        "digest": rule.get("digest"),
        "errors": str(errors) if errors else "",
    }


@app.route("/api/cluster/ha")
def api_cluster_ha():
    """HA status, managed guests and placement rules for the whole cluster."""
    proxmox = _any_live_connection()
    if not proxmox:
        return jsonify({"error": "No live connection"}), 503

    try:
        entries = proxmox.cluster.ha.status.current.get()
        configured = proxmox.cluster.ha.resources.get()
    except Exception as e:
        return _proxmox_error_response(e)

    warnings = []
    guests = {}
    try:
        for guest in proxmox.cluster.resources.get(type="vm"):
            kind = "vm" if guest.get("type") == "qemu" else "ct"
            guests[f"{kind}:{guest['vmid']}"] = guest
    except Exception as e:
        warnings.append(f"Cannot read guest names: {e}")

    rules, rules_supported = [], True
    try:
        rules = [_ha_rule_view(r) for r in proxmox.cluster.ha.rules.get()]
    except Exception as e:
        rules_supported = False
        warnings.append(f"Cannot read HA rules (they need Proxmox VE 9): {e}")

    live = {e.get("sid"): e for e in entries if e.get("type") == "service"}
    resources = []
    for resource in configured:
        sid = resource["sid"]
        guest = guests.get(sid, {})
        resources.append(
            {
                "sid": sid,
                "name": guest.get("name"),
                "node": guest.get("node") or live.get(sid, {}).get("node"),
                "requested": resource.get("state", "started"),
                "state": live.get(sid, {}).get("state"),
            }
        )
    return jsonify(
        {
            "status": [
                {"id": e.get("id"), "status": e.get("status")}
                for e in entries
                if e.get("type") != "service"
            ],
            "resources": sorted(resources, key=lambda r: r["sid"]),
            "rules": sorted(rules, key=lambda r: r["rule"]),
            "rulesSupported": rules_supported,
            "nodes": sorted({n["name"] for n in cluster_nodes}),
            "warnings": warnings,
        }
    )


def _ha_rule_params(data):
    """Validate a full rule body into (params, error)."""
    rule_type, affinity = data.get("type"), data.get("affinity")
    if rule_type not in HA_RULE_TYPES or affinity not in ("positive", "negative"):
        return None, "Invalid rule type"

    resources = [str(r) for r in data.get("resources") or []]
    if not all(HA_SID.fullmatch(r) for r in resources):
        return None, "Invalid guest selection"
    needed = 1 if rule_type == "node-affinity" else 2
    if len(set(resources)) < needed:
        return None, f"Choose at least {needed} guest{'s' if needed > 1 else ''}"
    params = {
        "type": rule_type,
        "affinity": affinity,
        "resources": ",".join(resources),
    }

    if rule_type == "node-affinity":
        known = {n["name"] for n in cluster_nodes}
        nodes = []
        for node in data.get("nodes") or []:
            name, priority = node.get("name"), str(node.get("priority") or "")
            if name not in known or (priority and not priority.isdigit()):
                return None, "Invalid node or priority"
            nodes.append(f"{name}:{priority}" if priority else name)
        if not nodes:
            return None, "Choose at least one node"
        params["nodes"] = ",".join(nodes)
        params["strict"] = int(bool(data.get("strict")))
    return params, None


@app.route("/api/cluster/ha/rules", methods=["POST"])
def api_cluster_ha_rule_add():
    """Create an HA placement rule."""
    proxmox = _any_live_connection()
    if not proxmox:
        return jsonify({"error": "No live connection"}), 503

    data = request.get_json(silent=True) or {}
    rule = str(data.get("rule") or "")
    if not HA_RULE_ID.fullmatch(rule):
        return jsonify({"error": "Invalid rule name"}), 400
    params, error = _ha_rule_params(data)
    if error:
        return jsonify({"error": error}), 400
    # Positive is the default for node rules, and early PVE 9 releases do not
    # accept the parameter there.
    if params["type"] == "node-affinity" and params["affinity"] == "positive":
        del params["affinity"]
    if data.get("comment"):
        params["comment"] = str(data["comment"])
    try:
        proxmox.cluster.ha.rules.post(rule=rule, **params)
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": f"HA rule {rule} created."})


@app.route("/api/cluster/ha/rules/<rule>", methods=["PUT", "DELETE"])
def api_cluster_ha_rule(rule):
    """Edit, enable, disable or delete an HA placement rule."""
    proxmox = _any_live_connection()
    if not proxmox:
        return jsonify({"error": "No live connection"}), 503
    if not HA_RULE_ID.fullmatch(rule):
        return jsonify({"error": "Invalid rule name"}), 400

    endpoint = proxmox.cluster.ha.rules(rule)
    if request.method == "DELETE":
        try:
            endpoint.delete()
        except Exception as e:
            return _proxmox_error_response(e)
        return jsonify({"success": True, "message": f"HA rule {rule} deleted."})

    data = request.get_json(silent=True) or {}
    if "disable" in data:
        if data.get("type") not in HA_RULE_TYPES:
            return jsonify({"error": "Invalid rule type"}), 400
        params = {"type": data["type"], "disable": int(bool(data["disable"]))}
    else:
        params, error = _ha_rule_params(data)
        if error:
            return jsonify({"error": error}), 400
    try:
        if "disable" not in params:
            current = endpoint.get()
            if (
                params["type"] == "node-affinity"
                and params["affinity"] == "positive"
                and "affinity" not in current
            ):
                del params["affinity"]
            if data.get("comment"):
                params["comment"] = str(data["comment"])
            elif current.get("comment"):
                params["delete"] = "comment"
        if data.get("digest"):
            params["digest"] = str(data["digest"])
        endpoint.put(**params)
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": f"HA rule {rule} updated."})


MAPPING_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]+")


def _device_ids(vendor, device):
    """PVE reports PCI IDs as 0x8086 but expects 8086 in mappings."""
    return ":".join(str(v or "").removeprefix("0x") for v in (vendor, device))


def _mappable_devices(proxmox, node):
    """Host devices as {kind: {key: {label, entry}}}; entry is PVE's map syntax."""
    pci = {}
    for d in proxmox.nodes(node).hardware.pci.get():
        entry = {"id": _device_ids(d.get("vendor"), d.get("device"))}
        group = d.get("iommugroup")
        grouped = group is not None and int(group) >= 0
        if grouped:
            entry["iommugroup"] = group
        entry.update(node=node, path=d["id"])
        if d.get("subsystem_vendor") and d.get("subsystem_device"):
            entry["subsystem-id"] = _device_ids(
                d["subsystem_vendor"], d["subsystem_device"]
            )
        name = " ".join(filter(None, [d.get("vendor_name"), d.get("device_name")]))
        suffix = f" (IOMMU group {group})" if grouped else ""
        pci[d["id"]] = {"label": f"{d['id']} {name}{suffix}", "entry": entry}

    usb = {}
    for d in proxmox.nodes(node).hardware.usb.get():
        # Class 9 is a hub, which cannot be passed through.
        if str(d.get("class")) == "9":
            continue
        ident = _device_ids(d.get("vendid"), d.get("prodid"))
        name = " ".join(filter(None, [d.get("manufacturer"), d.get("product")]))
        usb[ident] = {
            "label": f"{ident} {name}".strip(),
            "entry": {"id": ident, "node": node},
        }
    return {"pci": pci, "usb": usb}


@app.route("/api/node/<node>/mappable-devices")
def api_node_mappable_devices(node):
    """PCI and USB devices of a node that a resource mapping can point at."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    try:
        devices = _mappable_devices(proxmox, node)
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify(
        {
            kind: [{"key": k, "label": found[k]["label"]} for k in sorted(found)]
            for kind, found in devices.items()
        }
    )


@app.route("/api/cluster/mappings", methods=["GET", "POST", "DELETE"])
def api_cluster_mappings():
    """List resource mappings, or add/remove one node's device in a mapping."""
    proxmox = _any_live_connection()
    if not proxmox:
        return jsonify({"error": "No live connection"}), 503

    if request.method == "GET":
        entries = []
        try:
            for kind in ("pci", "usb"):
                for mapping in getattr(proxmox.cluster.mapping, kind).get():
                    for raw in mapping.get("map") or []:
                        fields = dict(
                            part.split("=", 1) for part in raw.split(",") if "=" in part
                        )
                        entries.append(
                            {
                                "kind": kind,
                                "mapping": mapping["id"],
                                "description": mapping.get("description", ""),
                                "node": fields.get("node"),
                                "id": fields.get("id"),
                                "path": fields.get("path"),
                                "raw": raw,
                            }
                        )
        except Exception as e:
            return _proxmox_error_response(e)
        entries.sort(key=lambda e: (e["mapping"], e["node"] or ""))
        nodes = sorted(
            {n["name"] for n in cluster_nodes if n.get("status") == "online"}
        )
        return jsonify({"entries": entries, "nodes": nodes})

    data = request.get_json(silent=True) or {}
    kind, name = data.get("kind"), str(data.get("mapping") or "")
    if kind not in ("pci", "usb") or not MAPPING_ID.fullmatch(name):
        return jsonify({"error": "Invalid mapping name or type"}), 400
    try:
        endpoint = getattr(proxmox.cluster.mapping, kind)
        existing = next((m for m in endpoint.get() if m["id"] == name), None)
        current = list(existing.get("map") or []) if existing else []

        if request.method == "DELETE":
            if data.get("raw") not in current:
                return jsonify({"error": "That mapping entry no longer exists"}), 404
            current.remove(data["raw"])
            message = f"Device removed from {name}."
            if not current:
                endpoint(name).delete()
                return jsonify({"success": True, "message": f"{name} deleted."})
        else:
            node = data.get("node")
            if node not in {n["name"] for n in cluster_nodes}:
                return jsonify({"error": "Unknown node"}), 400
            device = _mappable_devices(proxmox, node)[kind].get(data.get("device"))
            if not device:
                return jsonify({"error": "Device not found on that node"}), 404
            entry = ",".join(f"{k}={v}" for k, v in device["entry"].items())
            if entry in current:
                return jsonify({"error": "That device is already mapped"}), 400
            current.append(entry)
            message = f"Device added to {name}."
            if not existing:
                endpoint.post(id=name, map=current)
                return jsonify({"success": True, "message": message})

        params = {"map": current}
        if existing.get("digest"):
            params["digest"] = existing["digest"]
        endpoint(name).put(**params)
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": message})


def _dedupe_apt_updates(raw):
    """Collapse Proxmox's apt/update entries to one per package name.

    A package can appear twice (e.g. offered by two Origins/repos for the same
    candidate version) — apt itself and Proxmox's own Updates grid only ever
    count/show it once, so do the same here rather than over-counting pending
    updates.
    """
    seen = {}
    for u in raw:
        pkg = u.get("Package", "")
        if pkg not in seen:
            seen[pkg] = u
    return sorted(seen.values(), key=lambda u: u.get("Package", ""))


@app.route("/maintenance")
def maintenance():
    """Show pending package updates for every node in the current cluster"""
    nodes_summary = []
    for node_info in cluster_nodes:
        name = node_info["name"]
        proxmox = get_proxmox_connection(name, auto_renew=True)
        entry = {"node": name, "online": False, "updates": [], "error": None}
        entry.update(_get_node_reboot_status(name))
        if proxmox:
            try:
                raw = proxmox.nodes(name).apt.update.get()
                entry["online"] = True
                entry["updates"] = _dedupe_apt_updates(raw)
            except Exception as e:
                entry["error"] = str(e)
        nodes_summary.append(entry)

    nodes_summary.sort(key=lambda x: x["node"])
    return render_template("maintenance.html", nodes=nodes_summary)


def _backup_storages(proxmox):
    """Backup-capable storages that are currently usable, one entry per storage.

    A shared storage is reachable from every node, so it is listed once with an
    arbitrary owning node to query it through. Inactive storages are skipped —
    Proxmox raises "storage X is disabled" on any content listing for those.
    """
    try:
        node_names = sorted(
            s["name"] for s in proxmox.cluster.status.get() if s.get("type") == "node"
        )
    except Exception:
        node_names = sorted(n["name"] for n in cluster_nodes)

    seen = set()
    storages = []
    for node in node_names:
        node_proxmox = get_proxmox_connection(node, auto_renew=True) or proxmox
        try:
            node_storages = node_proxmox.nodes(node).storage.get()
        except Exception:
            continue
        for s in node_storages:
            if "backup" not in (s.get("content") or ""):
                continue
            if not s.get("active"):
                continue
            shared = bool(s.get("shared"))
            key = s["storage"] if shared else f"{node}/{s['storage']}"
            if key in seen:
                continue
            seen.add(key)
            storages.append(
                {
                    "storage": s["storage"],
                    "node": node,
                    "shared": shared,
                    "type": s.get("type", ""),
                    "total": s.get("total", 0),
                    "used": s.get("used", 0),
                    "avail": s.get("avail", 0),
                    "error": None,
                }
            )
    storages.sort(key=lambda s: s["storage"])
    return storages


def _backup_item(item, storage, node):
    """Normalise one storage content entry into the shape the UI consumes."""
    try:
        guest_type = _parse_backup_volid(item.get("volid", ""))[1]
    except ValueError:
        guest_type = ""
    return {
        "volid": item.get("volid", ""),
        "type": guest_type,
        "storage": storage,
        "node": node,
        "vmid": int(item["vmid"]) if item.get("vmid") else None,
        "size": item.get("size", 0),
        "ctime": item.get("ctime", 0),
        "format": item.get("format", ""),
        "subtype": item.get("subtype", ""),
        "notes": item.get("notes", ""),
        "protected": bool(item.get("protected")),
        "verification": (item.get("verification") or {}).get("state", ""),
    }


def _collect_backups(storages):
    """Fetch backup volumes from each storage, annotating them with their origin.

    Storages are read independently so one slow or broken target degrades to an
    error on its own card rather than failing the whole page.
    """
    backups = []
    for s in storages:
        proxmox = get_proxmox_connection(s["node"], auto_renew=True)
        if not proxmox:
            s["error"] = f"No connection to {s['node']}"
            continue
        try:
            items = (
                proxmox.nodes(s["node"])
                .storage(s["storage"])
                .content.get(content="backup")
            )
        except Exception as e:
            s["error"] = str(e)
            continue
        for item in items:
            backups.append(_backup_item(item, s["storage"], s["node"]))
    backups.sort(key=lambda b: b.get("ctime") or 0, reverse=True)
    return backups


def _apply_real_sizes(storages, backups):
    """Attach an on-disk size to every backup, alongside the reported one.

    A file-based storage reports an archive's real compressed size, so it is
    used as-is. Proxmox Backup Server reports each snapshot's *logical* size
    instead, and summing deduplicated snapshots overstates disk use by an order
    of magnitude — so those are scaled by the datastore's own used-to-logical
    ratio. That makes a PBS guest's figure an estimate of its share of the
    datastore, not a measurement; only the storage total is exact.
    """
    logical = defaultdict(int)
    for b in backups:
        logical[b["storage"]] += b["size"] or 0

    ratios = {}
    for s in storages:
        s["logical"] = logical.get(s["storage"], 0)
        s["dedup"] = s.get("type") == "pbs"
        s["ratio"] = None
        if s["dedup"] and s["logical"] and s.get("used"):
            s["ratio"] = s["used"] / s["logical"]
            ratios[s["storage"]] = s["ratio"]
        # What the backups on this storage actually occupy: the datastore's own
        # figure when it deduplicates, otherwise the archives add up exactly.
        s["backup_used"] = s["used"] if s["dedup"] else s["logical"]

    for b in backups:
        ratio = ratios.get(b["storage"])
        b["real"] = int((b["size"] or 0) * ratio) if ratio else (b["size"] or 0)
        b["estimated"] = ratio is not None
    return backups


def _group_backups_by_guest(backups, guests):
    """Join backups onto the cluster's guests, keeping unmatched ones as orphans.

    An orphan is a backup whose VMID no longer exists in the cluster (the guest
    was destroyed) — worth surfacing, since nothing else will ever prune it.
    """
    by_vmid = defaultdict(list)
    for b in backups:
        by_vmid[b["vmid"]].append(b)

    rows = []
    for g in guests:
        vmid = int(g["vmid"])
        items = by_vmid.pop(vmid, [])
        rows.append(
            {
                "vmid": vmid,
                "name": g.get("name") or f"VM {vmid}",
                "type": g.get("type", ""),
                "node": g.get("node", ""),
                "status": g.get("status", ""),
                "template": bool(g.get("template")),
                "orphan": False,
                "count": len(items),
                "size": sum(i["size"] or 0 for i in items),
                "real": sum(i.get("real", i["size"]) or 0 for i in items),
                "estimated": any(i.get("estimated") for i in items),
                "latest": max((i["ctime"] or 0 for i in items), default=0),
                "backups": items,
            }
        )

    for vmid, items in by_vmid.items():
        rows.append(
            {
                "vmid": vmid,
                "name": f"VMID {vmid}",
                "type": "lxc" if items[0].get("subtype") == "lxc" else "qemu",
                "node": "",
                "status": "",
                "template": False,
                "orphan": True,
                "count": len(items),
                "size": sum(i["size"] or 0 for i in items),
                "real": sum(i.get("real", i["size"]) or 0 for i in items),
                "estimated": any(i.get("estimated") for i in items),
                "latest": max((i["ctime"] or 0 for i in items), default=0),
                "backups": items,
            }
        )

    rows.sort(key=lambda r: (r["orphan"], r["vmid"] or 0))
    return rows


@app.route("/firewall")
def firewall():
    """Datacenter-wide firewall options and rules"""
    return render_template("firewall.html")


@app.route("/backups")
def backups():
    """Show scheduled backup jobs and stored backups, grouped per guest."""
    proxmox = _any_proxmox()
    if not proxmox:
        return render_template(
            "backups.html",
            jobs=[],
            storages=[],
            guests=[],
            totals={},
            pools=[],
            error="No Proxmox connection available.",
        )

    error = None
    try:
        jobs = proxmox.cluster.backup.get()
    except Exception as e:
        jobs = []
        error = str(e)

    try:
        resources = [
            r for r in proxmox.cluster.resources.get(type="vm") if r.get("vmid")
        ]
    except Exception as e:
        resources = []
        error = error or str(e)

    try:
        pools = sorted(p["poolid"] for p in proxmox.pools.get() if p.get("poolid"))
    except Exception:
        pools = []

    storages = _backup_storages(proxmox)
    backup_items = _apply_real_sizes(storages, _collect_backups(storages))
    guests = _group_backups_by_guest(backup_items, resources)

    real_guests = [g for g in guests if not g["orphan"] and not g["template"]]
    totals = {
        "count": len(backup_items),
        "size": sum(b["size"] or 0 for b in backup_items),
        "real": sum(s["backup_used"] or 0 for s in storages),
        "estimated": any(s["dedup"] for s in storages),
        "covered": len([g for g in real_guests if g["count"] > 0]),
        "guests": len(real_guests),
        "latest": max((b["ctime"] or 0 for b in backup_items), default=0),
        "orphans": len([g for g in guests if g["orphan"]]),
    }

    return render_template(
        "backups.html",
        jobs=sorted(jobs, key=lambda j: j.get("id", "")),
        storages=storages,
        guests=guests,
        totals=totals,
        pools=pools,
        error=error,
    )


@app.route("/node/<node>")
def node_detail(node):
    """Show detailed status, storage, disks, and guests for a single node"""
    node_info = next((n for n in cluster_nodes if n["name"] == node), None)
    if not node_info:
        flash(f"Node '{node}' not found", "error")
        return redirect(url_for("cluster"))

    if node_info.get("status") != "online":
        return render_template(
            "node_detail.html",
            node=node,
            online=False,
            status=None,
            storages=[],
            guests=[],
        )

    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return render_template(
            "node_detail.html",
            node=node,
            online=False,
            status=None,
            storages=[],
            guests=[],
        )

    try:
        status = proxmox.nodes(node).status.get()
    except Exception as e:
        flash(f"Error loading node status: {e}", "error")
        return render_template(
            "node_detail.html",
            node=node,
            online=False,
            status=None,
            storages=[],
            guests=[],
        )

    # All storages configured on this node (unfiltered by content type).
    node_storages = []
    try:
        for storage in proxmox.nodes(node).storage.get():
            total = storage.get("total", 0) or 0
            used = storage.get("used", 0) or 0
            storage["used_percent"] = (used / total * 100) if total > 0 else 0
            node_storages.append(storage)
        node_storages.sort(key=lambda s: s.get("storage", "").lower())
    except Exception as e:
        print(f"Error getting storages for node {node}: {e}")

    # Guests (VMs/containers) living on this node.
    guests = [r for r in get_all_vms_and_containers() if r.get("node") == node]
    guests.sort(key=lambda g: (g.get("name") or "").lower())

    return render_template(
        "node_detail.html",
        node=node,
        online=True,
        status=status,
        storages=node_storages,
        guests=guests,
    )


@app.route("/api/node/<node>/metrics")
def api_node_metrics(node):
    """Historical CPU/load/memory/network metrics for a node (RRD-backed)."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    timeframe = request.args.get("timeframe", "day")
    timeframe_mapping = {
        "hour": "hour",
        "day": "day",
        "week": "week",
        "month": "month",
        "year": "year",
    }
    proxmox_timeframe = timeframe_mapping.get(timeframe, "day")

    try:
        status = proxmox.nodes(node).status.get()
        try:
            rrd_data = proxmox.nodes(node).rrddata.get(timeframe=proxmox_timeframe)
        except Exception:
            rrd_data = []

        chart_data = {
            "labels": [],
            "cpu": [],
            "loadavg": [],
            "memory": [],
            "network_in": [],
            "network_out": [],
        }

        for entry in rrd_data:
            timestamp = entry.get("time", 0)
            if not timestamp:
                continue

            mem_total = entry.get("memtotal") or 0
            mem_used = entry.get("memused") or 0

            # Send the raw Unix timestamp (seconds) — the browser formats it
            # in the viewer's own local timezone, so this is correct
            # everywhere regardless of what timezone the server runs in.
            chart_data["labels"].append(timestamp)
            chart_data["cpu"].append(
                (entry.get("cpu", 0) * 100) if entry.get("cpu") is not None else 0
            )
            chart_data["loadavg"].append(
                entry.get("loadavg", 0) if entry.get("loadavg") is not None else 0
            )
            chart_data["memory"].append(
                (mem_used / mem_total * 100) if mem_total else 0
            )
            chart_data["network_in"].append(
                (entry.get("netin", 0) or 0) / (1024 * 1024)
            )  # MB
            chart_data["network_out"].append(
                (entry.get("netout", 0) or 0) / (1024 * 1024)
            )  # MB

        loadavg = status.get("loadavg") or [0, 0, 0]
        mem = status.get("memory", {}) or {}
        current = {
            "cpu_percent": (status.get("cpu", 0) or 0) * 100,
            "cores": status.get("cpuinfo", {}).get("cpus", 1),
            "loadavg": loadavg,
            "memory": {
                "used": mem.get("used", 0),
                "total": mem.get("total", 0),
                "usage_percent": (
                    (mem.get("used", 0) / mem.get("total", 1)) * 100
                    if mem.get("total")
                    else 0
                ),
            },
            "uptime": status.get("uptime", 0),
        }

        return jsonify(
            {
                "current": current,
                "historical": chart_data,
                "timeframe": timeframe,
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/node/<node>/disks")
def api_node_disks(node):
    """List local disk devices for a node, including SMART health/model/serial."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        disks = proxmox.nodes(node).disks.list.get()
        disks.sort(key=lambda d: d.get("devpath", ""))
        return jsonify(disks)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# Stopping one of these takes away the API that ProxUI would use to start it again.
UNSTOPPABLE_SERVICES = {"pve-cluster", "pvedaemon", "pveproxy"}
SERVICE_ACTIONS = {"start", "stop", "restart", "reload"}


@app.route("/api/node/<node>/disks/smart")
def api_node_disk_smart(node):
    """SMART health and attributes of one disk."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    disk = request.args.get("disk", "")
    if not re.fullmatch(r"/dev/[A-Za-z0-9/_-]+", disk):
        return jsonify({"error": "Invalid disk path"}), 400
    try:
        return jsonify(proxmox.nodes(node).disks.smart.get(disk=disk))
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/node/<node>/services")
def api_node_services(node):
    """System services PVE knows about on this node."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    try:
        services = proxmox.nodes(node).services.get()
    except Exception as e:
        return _proxmox_error_response(e)
    services.sort(key=lambda s: s.get("service", ""))
    for service in services:
        service["stoppable"] = service.get("service") not in UNSTOPPABLE_SERVICES
    return jsonify(services)


@app.route("/api/node/<node>/services/<service>/<action>", methods=["POST"])
def api_node_service_action(node, service, action):
    """Start, stop, restart or reload a node service."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    if action not in SERVICE_ACTIONS:
        return jsonify({"error": f"Unknown action '{action}'"}), 400
    if not re.fullmatch(r"[a-z0-9-]+", service):
        return jsonify({"error": "Invalid service name"}), 400
    if action == "stop" and service in UNSTOPPABLE_SERVICES:
        return jsonify({"error": f"{service} is required by the API"}), 400
    try:
        getattr(proxmox.nodes(node).services(service), action).post()
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": f"{action} of {service} requested."})


@app.route("/api/node/<node>/journal")
def api_node_journal(node):
    """The newest lines of the node's systemd journal."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    lines = min(max(request.args.get("lines", 200, type=int), 1), 2000)
    params = {"lastentries": lines}
    unit = request.args.get("service", "").strip()
    if unit:
        if not re.fullmatch(r"[A-Za-z0-9@_.-]+", unit):
            return jsonify({"error": "Invalid service name"}), 400
        params["service"] = unit
    try:
        entries = proxmox.nodes(node).journal.get(**params)
    except Exception as e:
        return _proxmox_error_response(e)
    # PVE brackets the lines with journal cursors ("s=...").
    return jsonify({"lines": [e for e in entries if not str(e).startswith("s=")]})


@app.route("/api/node/<node>/zfs")
def api_node_zfs(node):
    """List ZFS pools for a node, if any (empty list if ZFS is not in use)."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        pools = proxmox.nodes(node).disks.zfs.get()
        return jsonify(pools)
    except Exception as e:
        # No ZFS support / not configured on this node — not a real error.
        return jsonify([])


@app.route("/api/nodes")
def api_nodes():
    """API endpoint to get all cluster nodes"""
    nodes = []
    seen = set()
    for node_info in cluster_nodes:
        name = node_info["name"]
        # Guard against duplicate/blank node names reaching the UI: a duplicate
        # key crashes Alpine's keyed x-for and blanks the whole page.
        if not name or name in seen:
            continue
        seen.add(name)
        nodes.append({"name": name, "status": node_info.get("status", "unknown")})
    # Sort nodes alphabetically by name
    nodes.sort(key=lambda x: x["name"])
    return jsonify(nodes)


@app.route("/api/nodes/status")
def api_nodes_status():
    """API endpoint to get detailed status of all cluster nodes"""
    nodes_status = []

    for node_info in cluster_nodes:
        node_name = node_info["name"]
        if node_info.get("status") != "online":
            nodes_status.append(
                {"name": node_name, "online": False, "status": node_info.get("status")}
            )
            continue

        # Use the stored connection from cluster_nodes
        proxmox = node_info.get("connection")
        if not proxmox:
            # Fallback to looking up by node name
            proxmox = get_proxmox_connection(node_name, auto_renew=True)

        if not proxmox:
            nodes_status.append(
                {"name": node_name, "online": False, "error": "No connection"}
            )
            continue

        try:
            status = proxmox.nodes(node_name).status.get()
            # Use same format as cluster page
            cpu = float(status.get("cpu", 0))
            memory = status.get("memory", {})
            mem_used = memory.get("used", 0)
            mem_total = memory.get("total", 1)

            nodes_status.append(
                {
                    "name": node_name,
                    "online": True,
                    "cpu": cpu,
                    "mem_used": mem_used,
                    "mem_total": mem_total,
                    "uptime": status.get("uptime", 0),
                }
            )
        except Exception as e:
            nodes_status.append({"name": node_name, "online": False, "error": str(e)})

    # Sort nodes alphabetically by name
    nodes_status.sort(key=lambda x: x["name"])
    return jsonify(nodes_status)


@app.route("/api/vm/<node>/<vmid>/ips")
def api_vm_ips(node, vmid):
    """IP addresses of a running guest, for the VM list.

    VMs need the guest agent; without it enabled nothing is asked, because the
    agent call stalls for several seconds.
    """
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    try:
        vm_type = _guest_type(proxmox, node, vmid)
        if vm_type == "lxc":
            found = _parse_guest_interfaces(
                proxmox.nodes(node).lxc(vmid).interfaces.get() or []
            )
        elif is_agent_enabled(proxmox.nodes(node).qemu(vmid).config.get()):
            found = get_qemu_guest_network_info(proxmox, node, vmid) or []
        else:
            found = []
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return jsonify([a["address"] for i in found for a in i["addresses"]])


@app.route("/api/resources")
def api_resources():
    """API endpoint to get all resources"""
    resources = get_all_vms_and_containers()
    return jsonify(resources)


@app.route("/api/node/<node>/status")
def api_node_status(node):
    """API endpoint to get specific node status"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        status = proxmox.nodes(node).status.get()
        return jsonify(status)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# PVE 9 introduced 'vm-vol'/'ct-vol' as successors of 'images'/'rootdir';
# storages may report either name.
_GUEST_DISK_CONTENT = {
    "qemu": {"images", "vm-vol"},
    "lxc": {"rootdir", "ct-vol"},
}


@app.route("/api/node/<node>/storages")
def api_node_storages(node):
    """API endpoint to get storage pools for a specific node"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    # Get vm_type from query parameter (qemu or lxc)
    vm_type = request.args.get("vm_type", "qemu")

    try:
        storages = proxmox.nodes(node).storage.get()
        # Filter storages based on VM type
        vm_storages = []
        for storage in storages:
            if storage.get("enabled", 0) == 1:
                content_types = storage.get("content", "").split(",")

                is_suitable = bool(
                    _GUEST_DISK_CONTENT.get(vm_type, set()) & set(content_types)
                )

                if is_suitable:
                    # Calculate available space
                    if storage.get("total") and storage.get("total") > 0:
                        storage["available_bytes"] = storage.get(
                            "total", 0
                        ) - storage.get("used", 0)
                        storage["available_gb"] = round(
                            storage["available_bytes"] / (1024**3), 2
                        )
                        storage["used_percent"] = (
                            storage.get("used", 0) / storage["total"]
                        ) * 100
                    else:
                        storage["available_bytes"] = 0
                        storage["available_gb"] = 0
                        storage["used_percent"] = 0

                    vm_storages.append(storage)

        # Sort by available space (descending - most space first)
        vm_storages.sort(key=lambda x: x["available_bytes"], reverse=True)
        return jsonify(vm_storages)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/node/<node>/templates")
def api_node_templates(node):
    """API endpoint to get VM templates and container templates for a specific node"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        result = {"qemu": [], "lxc": []}  # VM templates  # Container templates

        # Get VM templates
        try:
            vms = proxmox.nodes(node).qemu.get()
            templates = [vm for vm in vms if vm.get("template") == 1]
            result["qemu"] = templates
        except Exception as e:
            print(f"Error getting VM templates: {e}")

        # Get container templates
        try:
            storages = proxmox.nodes(node).storage.get()
            for storage in storages:
                if (
                    "vztmpl" in storage.get("content", "").split(",")
                    and storage.get("enabled", 0) == 1
                ):
                    # Get templates in this storage
                    try:
                        templates = (
                            proxmox.nodes(node)
                            .storage(storage["storage"])
                            .content.get(content="vztmpl")
                        )
                        result["lxc"].extend(templates)
                    except Exception as e:
                        print(
                            f"Error getting templates from storage {storage.get('storage')}: {e}"
                        )
        except Exception as e:
            print(f"Error getting LXC templates: {e}")

        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/node/<node>/iso-images")
def api_node_iso_images(node):
    """API endpoint to get ISO images for a specific node"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        iso_images = []

        # Get all storages and look for ISO content
        storages = proxmox.nodes(node).storage.get()
        for storage in storages:
            if storage.get("enabled", 0) == 1 and "iso" in storage.get(
                "content", ""
            ).split(","):
                # Get ISO files in this storage
                try:
                    isos = (
                        proxmox.nodes(node)
                        .storage(storage["storage"])
                        .content.get(content="iso")
                    )
                    iso_images.extend(isos)
                except Exception as e:
                    print(
                        f"Error getting ISOs from storage {storage.get('storage')}: {e}"
                    )

        # Sort by filename
        iso_images.sort(key=lambda x: x.get("volid", "").split("/")[-1].lower())

        return jsonify(iso_images)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/node/<node>/iso-storages")
def api_node_iso_storages(node):
    """API endpoint to get storage pools that support ISO content for a specific node"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        storages = proxmox.nodes(node).storage.get()
        iso_storages = []

        for storage in storages:
            if storage.get("enabled", 0) == 1 and "iso" in storage.get(
                "content", ""
            ).split(","):
                # Calculate available space
                if storage.get("total") and storage.get("total") > 0:
                    storage["available_bytes"] = storage.get("total", 0) - storage.get(
                        "used", 0
                    )
                    storage["available_gb"] = round(
                        storage["available_bytes"] / (1024**3), 2
                    )
                    storage["used_percent"] = (
                        storage.get("used", 0) / storage["total"]
                    ) * 100
                else:
                    storage["available_bytes"] = 0
                    storage["available_gb"] = 0
                    storage["used_percent"] = 0

                iso_storages.append(storage)

        # Sort by available space (descending - most space first)
        iso_storages.sort(key=lambda x: x["available_bytes"], reverse=True)
        return jsonify(iso_storages)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/node/<node>/download-iso", methods=["POST"])
def api_node_download_iso(node):
    """API endpoint to download ISO from URL to a specific node storage"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        data = request.get_json()
        if not data or "url" not in data or "storage" not in data:
            return jsonify({"error": "Missing URL or storage parameter"}), 400

        url = data["url"].strip() if isinstance(data["url"], str) else data["url"]
        storage = data["storage"]
        filename = data.get("filename", "")

        if not is_allowed_download_url(url):
            return (
                jsonify(
                    {
                        "error": "Only http:// and https:// URLs without embedded credentials are supported"
                    }
                ),
                400,
            )

        # If no filename provided, extract from URL
        if not filename:
            filename = filename_from_url(url)

        # Validate filename
        if not is_safe_download_filename(filename, (".iso",)):
            return (
                jsonify(
                    {
                        "error": "Filename must be a simple .iso filename without path separators"
                    }
                ),
                400,
            )

        # Check Proxmox version and try appropriate download method
        try:
            # Get Proxmox version to determine API capabilities
            version_info = proxmox.version.get()

            # Try the newer download-url endpoint (PVE 7.0+)
            try:
                result = (
                    proxmox.nodes(node)
                    .storage(storage)("download-url")
                    .post(content="iso", filename=filename, url=url)
                )
            except Exception as download_error:
                # If download-url doesn't work, provide fallback message
                if "not implemented" in str(download_error).lower() or "501" in str(
                    download_error
                ):
                    return (
                        jsonify(
                            {
                                "error": "Direct URL download is not supported on this Proxmox version. Please download the ISO manually and upload it to the storage.",
                            }
                        ),
                        501,
                    )
                else:
                    # Other error, re-raise
                    raise download_error

        except Exception as e:
            # Handle any other errors
            return jsonify({"error": f"Failed to start download: {str(e)}"}), 500

        return jsonify(
            {
                "success": True,
                "message": f"Download started for {filename}",
                "task": result,
            }
        )

    except Exception as e:
        return jsonify({"error": str(e)}), 500


# Extensions PVE accepts for each uploadable content type.
UPLOAD_EXTENSIONS = {
    "iso": (".iso", ".img"),
    "vztmpl": (".tar.gz", ".tar.xz", ".tar.zst"),
}


class _MultipartStream:
    """A multipart/form-data body read from disk on demand.

    proxmoxer only streams uploads with requests_toolbelt installed; without it
    the file is held in memory and anything over 2 GiB fails. requests streams
    any object with read() and __len__, which is all this is.
    """

    def __init__(self, content, filename, fileobj):
        self.boundary = secrets.token_hex(16)
        # PVE expects the 'content' field ahead of the file part.
        head = (
            f"--{self.boundary}\r\n"
            'Content-Disposition: form-data; name="content"\r\n\r\n'
            f"{content}\r\n"
            f"--{self.boundary}\r\n"
            'Content-Disposition: form-data; name="filename"; '
            f'filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        tail = f"\r\n--{self.boundary}--\r\n".encode()
        size = fileobj.seek(0, os.SEEK_END)
        fileobj.seek(0)
        self.content_type = f"multipart/form-data; boundary={self.boundary}"
        self._length = len(head) + size + len(tail)
        self._parts = [io.BytesIO(head), fileobj, io.BytesIO(tail)]

    def __len__(self):
        return self._length

    def read(self, size=-1):
        out = b""
        while self._parts and (size < 0 or len(out) < size):
            chunk = self._parts[0].read(-1 if size < 0 else size - len(out))
            if chunk:
                out += chunk
            else:
                self._parts.pop(0)
        return out


def _upload_to_storage(proxmox, node, storage, body):
    """POST a multipart body to PVE with the connection's own credentials."""
    session = proxmox._store["session"]
    auth = session.auth
    # Session.request directly: proxmoxer's override only accepts dict bodies.
    response = requests.Session.request(
        session,
        "POST",
        f"{proxmox._store['base_url']}/nodes/{node}/storage/{storage}/upload",
        data=body,
        headers={"Content-Type": body.content_type},
        auth=auth,
        cookies=auth.get_cookies(),
        verify=auth.verify_ssl,
        timeout=(30, 3600),
    )
    if not response.ok:
        raise RuntimeError(f"{response.status_code} {response.reason}")
    return response.json().get("data")


@app.route("/api/node/<node>/storage/<storage>/upload", methods=["POST"])
def api_node_upload(node, storage):
    """Upload an ISO or container template from the browser to a storage."""
    content = request.form.get("content")
    upload = request.files.get("file")
    extensions = UPLOAD_EXTENSIONS.get(content)
    if not extensions:
        return jsonify({"error": "Content must be 'iso' or 'vztmpl'"}), 400
    if not upload or not is_safe_download_filename(upload.filename, extensions):
        return (
            jsonify({"error": f"Choose a file ending in {', '.join(extensions)}"}),
            400,
        )
    # Both end up in the request URL.
    if not all(re.fullmatch(r"[A-Za-z][\w.-]*", part) for part in (node, storage)):
        return jsonify({"error": "Invalid node or storage name"}), 400

    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        body = _MultipartStream(content, upload.filename, upload.stream)
        task = _upload_to_storage(proxmox, node, storage, body)
        return jsonify({"success": True, "task": task})
    except Exception as e:
        return jsonify({"error": f"Upload failed: {e}"}), 500


@app.route("/api/node/<node>/iso/<path:volid>", methods=["DELETE"])
def api_delete_iso(node, volid):
    """API endpoint to delete an ISO image"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        # volid format: storage:content-type/filename.iso (e.g. local:iso/foo.iso)
        if ":" not in volid or "/" not in volid:
            return jsonify({"error": "Invalid volume ID format"}), 400

        storage = volid.split(":")[0]
        proxmox.nodes(node).storage(storage).content(volid).delete()

        return jsonify(
            {"success": True, "message": f"ISO {volid} deleted successfully"}
        )

    except Exception as e:
        return jsonify({"error": f"Failed to delete ISO: {str(e)}"}), 500


@app.route("/api/node/<node>/template/<vmid>", methods=["DELETE"])
def api_delete_vm_template(node, vmid):
    """API endpoint to delete a VM template"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        # Verify it's a template
        config = proxmox.nodes(node).qemu(vmid).config.get()
        if not config.get("template"):
            return jsonify({"error": "VM is not a template"}), 400

        # Delete the template (purge=1 removes disks too)
        proxmox.nodes(node).qemu(vmid).delete(purge=1)

        return jsonify(
            {"success": True, "message": f"Template {vmid} deleted successfully"}
        )

    except Exception as e:
        error_msg = str(e)
        if "does not exist" in error_msg.lower():
            return jsonify({"error": f"Template {vmid} does not exist"}), 404
        return jsonify({"error": f"Failed to delete template: {error_msg}"}), 500


@app.route("/api/node/<node>/lxc-template/<path:volid>", methods=["DELETE"])
def api_delete_lxc_template(node, volid):
    """API endpoint to delete an LXC container template"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        # volid format: storage:content-type/template-name.tar.xz
        # (e.g. local:vztmpl/debian-12.tar.zst)
        if ":" not in volid or "/" not in volid:
            return jsonify({"error": "Invalid volume ID format"}), 400

        storage = volid.split(":")[0]
        proxmox.nodes(node).storage(storage).content(volid).delete()

        return jsonify(
            {"success": True, "message": "Container template deleted successfully"}
        )

    except Exception as e:
        return jsonify({"error": f"Failed to delete template: {str(e)}"}), 500


@app.route("/api/node/<node>/available-lxc-templates")
def api_available_lxc_templates(node):
    """API endpoint to get available LXC appliance templates from Proxmox repo"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        # Get available appliance templates from Proxmox repository
        templates = proxmox.nodes(node).aplinfo.get()

        # Group templates by section/category
        grouped = {}
        for template in templates:
            section = template.get("section", "other")
            if section not in grouped:
                grouped[section] = []

            grouped[section].append(
                {
                    "template": template.get("template", ""),
                    "headline": template.get("headline", ""),
                    "description": template.get("description", ""),
                    "os": template.get("os", ""),
                    "version": template.get("version", ""),
                    "package": template.get("package", ""),
                    "source": template.get("source", ""),
                    "sha512sum": template.get("sha512sum", ""),
                    "infopage": template.get("infopage", ""),
                }
            )

        # Sort templates within each section by template name
        for section in grouped:
            grouped[section].sort(key=lambda x: x["template"])

        return jsonify({"templates": grouped, "total": len(templates)})

    except Exception as e:
        return jsonify({"error": f"Failed to get available templates: {str(e)}"}), 500


def run_lxc_template_download_job(job_id, node, params):
    """Background job to download LXC container template and track progress"""
    job_queue.set_running(job_id)

    try:
        proxmox = get_proxmox_connection(node, auto_renew=True)
        if not proxmox:
            job_queue.set_failed(job_id, "Failed to connect to node")
            return

        source_type = params.get("source_type", "proxmox")
        storage = params.get("storage")
        template_name = params.get("template_name", "template")

        job_queue.add_step(job_id, f"Starting {source_type} download...")
        job_queue.update_job(job_id, progress=5)

        task_upid = None

        if source_type == "proxmox":
            template = params.get("template")
            job_queue.add_step(job_id, f"Downloading template: {template}")
            job_queue.update_job(job_id, progress=10)

            # Download from Proxmox appliance repository
            task_upid = proxmox.nodes(node).aplinfo.post(
                storage=storage, template=template
            )
            job_queue.add_step(job_id, f"Download task started: {task_upid}")

        elif source_type == "url":
            url = params.get("url")
            filename = params.get("filename")
            job_queue.add_step(job_id, f"Downloading from URL: {url}")
            job_queue.update_job(job_id, progress=10)

            # Download from URL
            task_upid = (
                proxmox.nodes(node)
                .storage(storage)("download-url")
                .post(url=url, filename=filename, content="vztmpl")
            )
            job_queue.add_step(job_id, f"Download task started: {task_upid}")

        elif source_type == "oci":
            image = params.get("image")
            filename = params.get("filename")
            # Remove docker:// prefix for the API call
            image_ref = (
                image.replace("docker://", "")
                if image.startswith("docker://")
                else image
            )
            job_queue.add_step(job_id, f"Node: {node}, Storage: {storage}")
            job_queue.add_step(job_id, f"Downloading OCI image: {image_ref}")
            job_queue.add_step(job_id, f"Output filename: {filename}")
            job_queue.update_job(job_id, progress=10)

            # OCI images are downloaded via oci-registry-pull endpoint (Proxmox 8+)
            # Use direct path construction for proxmoxer compatibility
            # API requires 'reference' parameter (not 'image')
            try:
                storage_api = proxmox.nodes(node).storage(storage)
                task_upid = storage_api.post(
                    "oci-registry-pull", reference=image_ref, filename=filename
                )
                job_queue.add_step(job_id, f"Download task started: {task_upid}")
            except Exception as oci_error:
                job_queue.set_failed(
                    job_id,
                    f"OCI download failed: {str(oci_error)}",
                )
                return

        if not task_upid:
            job_queue.set_failed(job_id, "Failed to start download task")
            return

        # Wait for the download task to complete
        job_queue.add_step(job_id, "Waiting for download to complete...")
        job_queue.update_job(job_id, progress=20)

        result = wait_for_task(proxmox, node, task_upid, job_id, timeout=1800)

        if not result["success"]:
            job_queue.set_failed(
                job_id, f"Download failed: {result.get('error', 'Unknown error')}"
            )
            return

        job_queue.add_step(job_id, "Download completed successfully!")
        job_queue.update_job(job_id, progress=100)

        job_queue.set_completed(
            job_id,
            {
                "template": template_name,
                "storage": storage,
                "source_type": source_type,
            },
        )

    except Exception as e:
        job_queue.set_failed(job_id, str(e))


@app.route("/api/node/<node>/download-lxc-template", methods=["POST"])
def api_download_lxc_template(node):
    """API endpoint to download LXC container template from various sources"""
    if DEMO_MODE:
        return (
            jsonify({"error": "Template download is disabled in demo mode"}),
            403,
        )

    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    data = request.json
    if not data:
        return jsonify({"error": "No data provided"}), 400

    storage = data.get("storage")
    if not storage:
        return jsonify({"error": "Storage is required"}), 400

    source_type = data.get("source_type", "proxmox")  # proxmox, url, or oci

    # Validate inputs based on source type
    template_name = ""
    params = {"storage": storage, "source_type": source_type}

    try:
        if source_type == "proxmox":
            template = data.get("template")
            if not template:
                return jsonify({"error": "Template name is required"}), 400
            params["template"] = template
            template_name = template

        elif source_type == "url":
            url = data.get("url")
            if not url:
                return jsonify({"error": "URL is required"}), 400
            url = url.strip() if isinstance(url, str) else url

            if not is_allowed_download_url(url):
                return (
                    jsonify(
                        {
                            "error": "Only http:// and https:// URLs without embedded credentials are supported"
                        }
                    ),
                    400,
                )

            filename = data.get("filename")
            if not filename:
                filename = filename_from_url(url)

            if not is_safe_download_filename(
                filename, (".tar.xz", ".tar.gz", ".tar.zst")
            ):
                return (
                    jsonify(
                        {
                            "error": "Filename must be a simple .tar.xz, .tar.gz, or .tar.zst filename without path separators"
                        }
                    ),
                    400,
                )

            params["url"] = url
            params["filename"] = filename
            template_name = filename

        elif source_type == "oci":
            image = data.get("image")
            if not image:
                return jsonify({"error": "OCI image reference is required"}), 400

            # Normalize the image reference
            if not image.startswith("docker://"):
                image = f"docker://{image}"

            # Generate filename from image reference
            # e.g., docker://docker.io/library/alpine:3.14 -> alpine-3.14.tar
            # OCI images use .tar extension (Proxmox adds compression internally)
            image_ref = image.replace("docker://", "")
            image_name = image_ref.split("/")[-1]  # alpine:3.14
            if ":" in image_name:
                name, tag = image_name.split(":", 1)
                filename = f"{name}-{tag}.tar"
            else:
                filename = f"{image_name}-latest.tar"

            # Sanitize filename (replace invalid chars)
            filename = filename.replace("/", "-").replace(":", "-")

            params["image"] = image
            params["filename"] = filename
            template_name = filename

        else:
            return jsonify({"error": f"Unknown source type: {source_type}"}), 400

        params["template_name"] = template_name
        params["node"] = node

        # Create background job
        job_id = job_queue.create_job(
            job_type="lxc_template_download",
            description=f"Download LXC template: {template_name}",
            params=params,
        )

        # Start background thread
        thread = threading.Thread(
            target=run_lxc_template_download_job,
            args=(job_id, node, params),
            daemon=True,
        )
        thread.start()

        return jsonify(
            {
                "success": True,
                "message": f"Download started for {template_name}. Track progress in the Jobs dropdown.",
                "job_id": job_id,
            }
        )

    except Exception as e:
        error_msg = str(e)
        return jsonify({"error": f"Failed to start download: {error_msg}"}), 500


@app.route("/api/node/<node>/lxc-storages")
def api_lxc_storages(node):
    """API endpoint to get storages that support container templates (vztmpl)"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        storages = proxmox.nodes(node).storage.get()

        # Filter for storages that can hold container templates
        lxc_storages = []
        for storage in storages:
            # Skip disabled storages
            if storage.get("enabled") == 0 or storage.get("active") == 0:
                continue

            content_types = storage.get("content", "").split(",")
            # Check if storage supports vztmpl (container templates)
            if "vztmpl" in content_types:
                available_bytes = storage.get("avail", 0)
                total_bytes = storage.get("total", 0)
                lxc_storages.append(
                    {
                        "storage": storage.get("storage"),
                        "type": storage.get("type"),
                        "content": storage.get("content"),
                        "available": available_bytes,
                        "available_gb": (
                            round(available_bytes / (1024**3), 2)
                            if available_bytes
                            else 0
                        ),
                        "total": total_bytes,
                        "total_gb": (
                            round(total_bytes / (1024**3), 2) if total_bytes else 0
                        ),
                    }
                )

        return jsonify(lxc_storages)

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/node/<node>/lxc", methods=["POST"])
def api_create_lxc(node):
    """API endpoint to create a new LXC container from a template"""
    if DEMO_MODE:
        return (
            jsonify({"error": "Container creation is disabled in demo mode"}),
            403,
        )

    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    data = request.json
    if not data:
        return jsonify({"error": "No data provided"}), 400

    # Required parameters
    ostemplate = data.get("ostemplate")
    hostname = data.get("hostname")
    storage = data.get("storage")

    if not ostemplate:
        return jsonify({"error": "Template (ostemplate) is required"}), 400
    if not hostname:
        return jsonify({"error": "Hostname is required"}), 400
    if not storage:
        return jsonify({"error": "Storage is required"}), 400

    try:
        # Get next available VMID if not provided
        vmid = data.get("vmid")
        if not vmid:
            vmid = proxmox.cluster.nextid.get()

        params = build_lxc_params({**data, "vmid": vmid})

        # Create the container
        task = proxmox.nodes(node).lxc.post(**params)

        # Update next-id if incremental VMID is enabled
        update_cluster_next_id(proxmox, vmid)

        return jsonify(
            {
                "success": True,
                "message": f"Container {vmid} creation started",
                "vmid": vmid,
                "upid": task,
            }
        )

    except Exception as e:
        error_msg = str(e)
        return jsonify({"error": f"Failed to create container: {error_msg}"}), 500


@app.route("/api/node/<node>/networks")
def api_node_networks(node):
    """API endpoint to get network interfaces for a specific node"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        networks = proxmox.nodes(node).network.get()
        # Filter for bridge interfaces
        bridges = [net for net in networks if net.get("type") == "bridge"]
        return jsonify(bridges)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/cluster/nextid")
def api_next_vmid():
    """API endpoint to get the next available VMID"""
    if not proxmox_nodes:
        return jsonify({"error": "No Proxmox connections available"}), 500

    try:
        # Get any working connection with auto-renewal
        node_name = next(iter(proxmox_nodes.keys()))
        proxmox = get_proxmox_connection(node_name, auto_renew=True)

        if not proxmox:
            return (
                jsonify(
                    {"error": "No valid Proxmox connection available", "vmid": 100}
                ),
                500,
            )

        # Get next available VMID
        next_id = proxmox.cluster.nextid.get()
        return jsonify({"vmid": next_id})
    except Exception as e:
        return jsonify({"error": str(e), "vmid": 100}), 500


@app.route("/api/cluster/vmid/<vmid>/check")
def api_check_vmid(vmid):
    """API endpoint to check if a VMID is available (not in use)"""
    if not proxmox_nodes:
        return jsonify({"error": "No Proxmox connections available"}), 500

    try:
        # Validate VMID is a number
        vmid_int = int(vmid)
        if vmid_int < 100:
            return jsonify({"available": False, "reason": "VMID must be >= 100"})

        # Get any working connection with auto-renewal
        node_name = next(iter(proxmox_nodes.keys()))
        proxmox = get_proxmox_connection(node_name, auto_renew=True)

        if not proxmox:
            return jsonify({"error": "No valid Proxmox connection available"}), 500

        # Get all VMs and containers from cluster resources
        resources = proxmox.cluster.resources.get(type="vm")

        # Check if VMID is in use
        for resource in resources:
            if resource.get("vmid") == vmid_int:
                return jsonify(
                    {
                        "available": False,
                        "reason": f"VMID {vmid} is already in use",
                        "name": resource.get("name", ""),
                        "node": resource.get("node", ""),
                        "type": resource.get("type", ""),
                    }
                )

        return jsonify({"available": True})

    except ValueError:
        return jsonify({"available": False, "reason": "Invalid VMID format"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/vm/<node>/<vmid>/tasks")
def api_vm_tasks(node, vmid):
    """API endpoint to get recent tasks for a specific VM/container"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        # Get all tasks from the node
        all_tasks = proxmox.nodes(node).tasks.get()

        # Filter tasks related to this specific VM/container
        vm_tasks = []
        for task in all_tasks:
            # Check if task is related to this VMID
            task_description = task.get("type", "").lower()
            task_id = task.get("id", "")

            # Match tasks that contain the VMID or are VM-related operations
            if (
                vmid in task_id
                or f":{vmid}:" in task_id
                or task_id.endswith(f":{vmid}")
                or task_id.startswith(f"{vmid}:")
                or f"VMID {vmid}" in task.get("status", "")
                or (
                    task.get("type")
                    in [
                        "qmstart",
                        "qmstop",
                        "qmshutdown",
                        "qmreset",
                        "qmigrate",
                        "qmclone",
                        "qmcreate",
                        "qmdestroy",
                        "qmrestore",
                        "vzstart",
                        "vzstop",
                        "vzshutdown",
                        "vzmigrate",
                        "vzclone",
                        "vzcreate",
                        "vzdestroy",
                        "vzrestore",
                    ]
                    and vmid in str(task.get("id", ""))
                )
            ):

                # Add human-readable timestamps
                if task.get("starttime"):
                    task["start_time_formatted"] = datetime.fromtimestamp(
                        task["starttime"]
                    ).strftime("%Y-%m-%d %H:%M:%S")
                if task.get("endtime"):
                    task["end_time_formatted"] = datetime.fromtimestamp(
                        task["endtime"]
                    ).strftime("%Y-%m-%d %H:%M:%S")

                # Add status badge class for UI
                status = task.get("status", "").lower()
                if "ok" in status or status == "stopped":
                    task["status_class"] = "success"
                elif "error" in status or "failed" in status:
                    task["status_class"] = "danger"
                elif "running" in status:
                    task["status_class"] = "primary"
                else:
                    task["status_class"] = "secondary"

                vm_tasks.append(task)

        # Sort by start time (most recent first)
        vm_tasks.sort(key=lambda x: x.get("starttime", 0), reverse=True)

        # Limit to last 10 tasks
        vm_tasks = vm_tasks[:10]

        return jsonify(vm_tasks)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/tasks")
def api_cluster_tasks():
    """API endpoint to get all recent tasks from the cluster using /cluster/tasks endpoint"""
    if not proxmox_nodes:
        return jsonify({"error": "No Proxmox connections available"}), 500

    try:
        # Get any working connection to access cluster endpoint with auto-renewal
        node_name = next(iter(proxmox_nodes.keys()))
        proxmox = get_proxmox_connection(node_name, auto_renew=True)

        if not proxmox:
            return jsonify({"error": "No valid Proxmox connection available"}), 500

        # Get limit from query parameter, default to 50
        limit = request.args.get("limit", 50, type=int)

        # Use Proxmox cluster tasks endpoint which includes all tasks (including running ones)
        cluster_tasks = proxmox.cluster.tasks.get()

        processed_tasks = []
        for task in cluster_tasks[:limit]:
            # Add human-readable timestamps
            if task.get("starttime"):
                task["start_time_formatted"] = datetime.fromtimestamp(
                    task["starttime"]
                ).strftime("%Y-%m-%d %H:%M:%S")
            if task.get("endtime"):
                task["end_time_formatted"] = datetime.fromtimestamp(
                    task["endtime"]
                ).strftime("%Y-%m-%d %H:%M:%S")

            # Add status badge class for UI
            status = task.get("status", "running").lower()
            has_endtime = task.get("endtime") is not None

            if "ok" in status or status == "stopped":
                task["status_class"] = "success"
            elif "error" in status or "failed" in status:
                task["status_class"] = "danger"
            elif "running" in status or not has_endtime:
                # Task is explicitly running or has no end time (still in progress)
                task["status_class"] = "primary"
            else:
                task["status_class"] = "secondary"

            # Extract VMID from task UPID if possible
            upid = task.get("upid", "")
            task_type = task.get("type", "")

            # Parse UPID format: UPID:node:pid:starttime:type:id:user@realm:status
            if upid and task_type in [
                "qmstart",
                "qmstop",
                "qmshutdown",
                "qmreset",
                "qmreboot",
                "qmigrate",
                "qmclone",
                "qmcreate",
                "qmdestroy",
                "qmtemplate",
                "qmdisk",
                "qmrestore",
                "vzstart",
                "vzstop",
                "vzshutdown",
                "vzmigrate",
                "vzclone",
                "vzcreate",
                "vzdestroy",
                "vzdump",
                "vzrestore",
            ]:
                try:
                    upid_parts = upid.split(":")
                    if len(upid_parts) >= 6:
                        # The 6th part (index 5) should be the VMID for VM/CT operations
                        potential_vmid = upid_parts[5]
                        if potential_vmid.isdigit():
                            task["vmid"] = potential_vmid
                except:
                    pass  # Ignore parsing errors

            processed_tasks.append(task)

        # Sort by start time (most recent first)
        processed_tasks.sort(key=lambda x: x.get("starttime", 0), reverse=True)

        return jsonify(processed_tasks)

    except Exception as e:
        print(f"Error getting cluster tasks: {e}")
        return jsonify({"error": f"Failed to retrieve tasks: {str(e)}"}), 500


@app.route("/api/vm/<node>/<vmid>/metrics")
def api_vm_metrics(node, vmid):
    """API endpoint to get historical metrics for a specific VM/container"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    # Get timeframe from query parameter, default to 'day'
    timeframe = request.args.get("timeframe", "day")

    # Map timeframes to Proxmox RRD timeframes
    timeframe_mapping = {
        "hour": "hour",
        "day": "day",
        "week": "week",
        "month": "month",
        "year": "year",
    }

    proxmox_timeframe = timeframe_mapping.get(timeframe, "day")

    try:
        # Determine VM type
        vm_type = "qemu"
        try:
            proxmox.nodes(node).qemu(vmid).config.get()
        except:
            vm_type = "lxc"

        # Get current status for current values
        if vm_type == "qemu":
            status = proxmox.nodes(node).qemu(vmid).status.current.get()
            # Get historical RRD data
            try:
                rrd_data = (
                    proxmox.nodes(node)
                    .qemu(vmid)
                    .rrddata.get(timeframe=proxmox_timeframe)
                )
            except:
                rrd_data = []
        else:
            status = proxmox.nodes(node).lxc(vmid).status.current.get()
            # Get historical RRD data for containers
            try:
                rrd_data = (
                    proxmox.nodes(node)
                    .lxc(vmid)
                    .rrddata.get(timeframe=proxmox_timeframe)
                )
            except:
                rrd_data = []

        # Process historical data for charts
        chart_data = {
            "labels": [],
            "cpu": [],
            "memory": [],
            "network_in": [],
            "network_out": [],
            "disk_read": [],
            "disk_write": [],
        }

        max_memory = status.get("maxmem", 1)

        for entry in rrd_data:
            timestamp = entry.get("time", 0)
            if timestamp:
                # Send the raw Unix timestamp (seconds) — the browser formats
                # it in the viewer's own local timezone, so this is correct
                # everywhere regardless of what timezone the server runs in.
                chart_data["labels"].append(timestamp)
                chart_data["cpu"].append(
                    (entry.get("cpu", 0) * 100) if entry.get("cpu") is not None else 0
                )
                chart_data["memory"].append(
                    (entry.get("mem", 0) / max_memory * 100)
                    if entry.get("mem") and max_memory
                    else 0
                )
                chart_data["network_in"].append(
                    entry.get("netin", 0) / (1024 * 1024) if entry.get("netin") else 0
                )  # Convert to MB
                chart_data["network_out"].append(
                    entry.get("netout", 0) / (1024 * 1024) if entry.get("netout") else 0
                )  # Convert to MB
                chart_data["disk_read"].append(
                    entry.get("diskread", 0) / (1024 * 1024)
                    if entry.get("diskread")
                    else 0
                )  # Convert to MB
                chart_data["disk_write"].append(
                    entry.get("diskwrite", 0) / (1024 * 1024)
                    if entry.get("diskwrite")
                    else 0
                )  # Convert to MB

        # Current metrics for display
        current_metrics = {
            "vm_type": vm_type,
            "status": status.get("status", "unknown"),
            "uptime": status.get("uptime", 0),
            "cpu": {
                "current": (
                    status.get("cpu", 0) * 100 if status.get("cpu") is not None else 0
                ),
                "cores": status.get("cpus", status.get("maxcpu", 1)),
            },
            "memory": {
                "used": status.get("mem", 0),
                "max": status.get("maxmem", 0),
                "usage_percent": (
                    (status.get("mem", 0) / status.get("maxmem", 1)) * 100
                    if status.get("maxmem")
                    else 0
                ),
                "used_gb": status.get("mem", 0) / (1024**3) if status.get("mem") else 0,
                "max_gb": (
                    status.get("maxmem", 0) / (1024**3) if status.get("maxmem") else 0
                ),
            },
            "disk": {
                "used": status.get("disk", 0),
                "max": status.get("maxdisk", 0),
                "usage_percent": (
                    (status.get("disk", 0) / status.get("maxdisk", 1)) * 100
                    if status.get("maxdisk")
                    else 0
                ),
                "used_gb": (
                    status.get("disk", 0) / (1024**3) if status.get("disk") else 0
                ),
                "max_gb": (
                    status.get("maxdisk", 0) / (1024**3) if status.get("maxdisk") else 0
                ),
            },
        }

        response = {
            "current": current_metrics,
            "historical": chart_data,
            "timeframe": timeframe,
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

        return jsonify(response)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/vm/<node>/<vmid>/status")
def api_vm_status(node, vmid):
    """Lightweight current-status endpoint for live polling on the detail page."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        vm_type = "qemu"
        try:
            proxmox.nodes(node).qemu(vmid).config.get()
            status = proxmox.nodes(node).qemu(vmid).status.current.get()
        except Exception:
            vm_type = "lxc"
            status = proxmox.nodes(node).lxc(vmid).status.current.get()

        return jsonify(
            {
                "status": _guest_state(status),
                "uptime": status.get("uptime", 0),
                "cpu": status.get("cpu", 0),
                "mem": status.get("mem", 0),
                "maxmem": status.get("maxmem", 0),
                # 'lock' is set on the VM being cloned/migrated/backed up/etc.
                # (Proxmox reports it on the affected VM itself, source or target.)
                "lock": status.get("lock", ""),
                "vm_type": vm_type,
            }
        )
    except Exception as e:
        return _proxmox_error_response(e)


# VM Configuration API
@app.route("/api/vm/<node>/<vmid>/config", methods=["GET", "PUT"])
def api_vm_config(node, vmid):
    """Get or update VM/Container configuration"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    # Determine if this is a QEMU VM or LXC container
    vm_type = "qemu"
    try:
        proxmox.nodes(node).qemu(vmid).status.current.get()
    except:
        vm_type = "lxc"

    try:
        if request.method == "GET":
            # Get VM/Container configuration
            if vm_type == "qemu":
                config = proxmox.nodes(node).qemu(vmid).config.get()
            else:
                config = proxmox.nodes(node).lxc(vmid).config.get()
            config["_vm_type"] = vm_type  # Include type in response
            return jsonify(config)

        elif request.method == "PUT":
            # Update VM configuration
            data = request.get_json()
            if not data:
                return jsonify({"error": "No configuration data provided"}), 400

            # Build update parameters
            params = {}

            # CPU configuration
            if "cpu" in data:
                params["cpu"] = data["cpu"]
            if "sockets" in data:
                params["sockets"] = int(data["sockets"])
            if "cores" in data:
                params["cores"] = int(data["cores"])

            # Memory configuration
            if "memory" in data:
                params["memory"] = int(data["memory"])

            # LXC-specific: Swap configuration
            if "swap" in data and vm_type == "lxc":
                params["swap"] = int(data["swap"])

            # LXC-specific: Hostname
            if "hostname" in data and vm_type == "lxc":
                params["hostname"] = data["hostname"]

            # Boot configuration
            if "onboot" in data:
                params["onboot"] = int(data["onboot"])

            if "protection" in data:
                params["protection"] = int(data["protection"])

            # Display configuration (QEMU only)
            if "vga" in data and vm_type == "qemu":
                params["vga"] = data["vga"]

            # Network interfaces (net0, net1, etc.)
            import re

            delete_params = []
            for key, value in data.items():
                if key.startswith("net") and re.match(r"^net\d+$", key):
                    if value == "" or value is None:
                        # Mark for deletion
                        delete_params.append(key)
                    else:
                        params[key] = value

            # Disk interfaces (scsi0, virtio0, ide0, sata0, etc.)
            for key, value in data.items():
                if re.match(r"^(scsi|virtio|ide|sata)\d+$", key):
                    params[key] = value

            # An empty value clears the setting.
            for key in ("description", "tags", "startup"):
                if key in data:
                    if data[key]:
                        params[key] = data[key]
                    else:
                        delete_params.append(key)

            # Add delete parameter for removing interfaces
            if delete_params:
                params["delete"] = ",".join(delete_params)

            # Update VM/Container configuration
            if vm_type == "qemu":
                proxmox.nodes(node).qemu(vmid).config.put(**params)
            else:
                proxmox.nodes(node).lxc(vmid).config.put(**params)

            return jsonify(
                {"success": True, "message": "Configuration updated successfully"}
            )

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/vm/<node>/<vmid>/pending", methods=["GET", "DELETE"])
def api_vm_pending(node, vmid):
    """List, or revert, config changes waiting for the guest to restart."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        guest = _guest_endpoint(proxmox, node, vmid, _guest_type(proxmox, node, vmid))
        if request.method == "DELETE":
            keys = (request.get_json(silent=True) or {}).get("keys") or []
            if not keys or not all(
                isinstance(k, str) and re.fullmatch(r"[a-z]+\d*", k) for k in keys
            ):
                return jsonify({"error": "No valid settings to revert"}), 400
            guest.config.put(revert=",".join(keys))
            return jsonify({"success": True})

        # PVE lists every setting; only those with a change carry these fields.
        return jsonify(
            [
                item
                for item in guest.pending.get()
                if "pending" in item or item.get("delete")
            ]
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# Snapshots API
# PVE validates snapname against the pve-configid format (max 40 chars); reject
# bad names here so the user gets a readable message instead of a 400 from PVE.
SNAPSHOT_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,39}$")


def _guest_type(proxmox, node, vmid):
    """Return 'qemu' or 'lxc' for a guest, probing QEMU first."""
    try:
        proxmox.nodes(node).qemu(vmid).status.current.get()
        return "qemu"
    except Exception:
        return "lxc"


def _guest_endpoint(proxmox, node, vmid, vm_type):
    if vm_type == "qemu":
        return proxmox.nodes(node).qemu(vmid)
    return proxmox.nodes(node).lxc(vmid)


def _validate_snapshot_name(name):
    """Return an error string for an unusable snapshot name, else None."""
    if not name:
        return "Snapshot name is required"
    if name == "current":
        return "'current' is reserved by Proxmox"
    if not SNAPSHOT_NAME_RE.match(name):
        return (
            "Invalid snapshot name: use 2-40 characters, start with a letter and "
            "use only letters, digits, underscore or hyphen"
        )
    return None


@app.route("/api/vm/<node>/<vmid>/snapshots", methods=["GET", "POST"])
def api_vm_snapshots(node, vmid):
    """List snapshots for a guest, or create a new one."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    vm_type = _guest_type(proxmox, node, vmid)
    guest = _guest_endpoint(proxmox, node, vmid, vm_type)

    if request.method == "GET":
        try:
            snapshots = guest.snapshot.get() or []
        except Exception as e:
            return _proxmox_error_response(e)

        current = None
        stored = []
        for snap in snapshots:
            entry = {
                "name": snap.get("name"),
                "description": (snap.get("description") or "").strip(),
                "parent": snap.get("parent"),
                "snaptime": snap.get("snaptime"),
                "vmstate": int(snap.get("vmstate") or 0),
            }
            if entry["name"] == "current":
                current = entry
            else:
                stored.append(entry)

        stored.sort(key=lambda s: s.get("snaptime") or 0)
        return jsonify(
            {
                "vm_type": vm_type,
                "snapshots": stored,
                "current": current,
                "count": len(stored),
            }
        )

    data = request.get_json(silent=True) or {}
    snapname = (data.get("name") or "").strip()
    error = _validate_snapshot_name(snapname)
    if error:
        return jsonify({"error": error}), 400

    params = {"snapname": snapname}
    description = (data.get("description") or "").strip()
    if description:
        params["description"] = description
    # vmstate (save RAM) only exists on the QEMU endpoint.
    if vm_type == "qemu" and data.get("vmstate"):
        params["vmstate"] = 1

    try:
        upid = guest.snapshot.post(**params)
    except Exception as e:
        return _proxmox_error_response(e)

    return jsonify(
        {
            "success": True,
            "message": f"Snapshot '{snapname}' started.",
            "upid": upid,
        }
    )


@app.route("/api/vm/<node>/<vmid>/snapshots/<snapname>", methods=["DELETE"])
def api_vm_snapshot_delete(node, vmid, snapname):
    """Delete a snapshot."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    error = _validate_snapshot_name(snapname)
    if error:
        return jsonify({"error": error}), 400

    vm_type = _guest_type(proxmox, node, vmid)
    guest = _guest_endpoint(proxmox, node, vmid, vm_type)

    try:
        upid = guest.snapshot(snapname).delete()
    except Exception as e:
        return _proxmox_error_response(e)

    return jsonify(
        {
            "success": True,
            "message": f"Deleting snapshot '{snapname}'.",
            "upid": upid,
        }
    )


@app.route("/api/vm/<node>/<vmid>/snapshots/<snapname>/rollback", methods=["POST"])
def api_vm_snapshot_rollback(node, vmid, snapname):
    """Roll the guest back to a snapshot."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    error = _validate_snapshot_name(snapname)
    if error:
        return jsonify({"error": error}), 400

    vm_type = _guest_type(proxmox, node, vmid)
    guest = _guest_endpoint(proxmox, node, vmid, vm_type)

    data = request.get_json(silent=True) or {}
    params = {}
    if data.get("start"):
        params["start"] = 1

    try:
        upid = guest.snapshot(snapname).rollback.post(**params)
    except Exception as e:
        return _proxmox_error_response(e)

    return jsonify(
        {
            "success": True,
            "message": f"Rolling back to snapshot '{snapname}'.",
            "upid": upid,
        }
    )


# ---------------------------------------------------------------------------
# Firewall (cluster / node / guest)
# ---------------------------------------------------------------------------
# PVE exposes the same rules/options API at all three levels, so one set of
# handlers serves /api/cluster/firewall, /api/node/<node>/firewall and
# /api/vm/<node>/<vmid>/firewall; the URL arguments pick the scope.

_FW_POLICIES = ("ACCEPT", "REJECT", "DROP")
_FW_OPTION_CHOICES = {
    "cluster": {
        "enable": None,
        "policy_in": _FW_POLICIES,
        "policy_out": _FW_POLICIES,
        "policy_forward": ("ACCEPT", "DROP"),
    },
    "node": {"enable": None},
    "guest": {"enable": None, "policy_in": _FW_POLICIES, "policy_out": _FW_POLICIES},
}
# What PVE applies when an option is absent from the config.
_FW_OPTION_DEFAULTS = {
    "cluster": {
        "enable": 0,
        "policy_in": "DROP",
        "policy_out": "ACCEPT",
        "policy_forward": "ACCEPT",
    },
    "node": {"enable": 1},
    "guest": {"enable": 0, "policy_in": "DROP", "policy_out": "ACCEPT"},
}
_FW_RULE_TYPES = ("in", "out", "forward", "group")
_FW_LOG_LEVELS = (
    "emerg",
    "alert",
    "crit",
    "err",
    "warning",
    "notice",
    "info",
    "debug",
    "nolog",
)
_FW_RULE_TEXT_FIELDS = (
    "macro",
    "proto",
    "source",
    "dest",
    "sport",
    "dport",
    "iface",
    "icmp-type",
    "comment",
)
_FW_GROUP_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,17}$")


def _fw_scope(node, vmid):
    if vmid is not None:
        return "guest"
    return "node" if node is not None else "cluster"


def _fw_target(node, vmid):
    """Return (scope, firewall endpoint, proxmox, guest endpoint|None, error response|None)."""
    scope = _fw_scope(node, vmid)
    if scope == "cluster":
        proxmox = _any_live_connection()
    else:
        proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return scope, None, None, None, (jsonify({"error": "Node not found"}), 404)
    if scope == "cluster":
        return scope, proxmox.cluster.firewall, proxmox, None, None
    if scope == "node":
        return scope, proxmox.nodes(node).firewall, proxmox, None, None
    guest = _guest_endpoint(proxmox, node, vmid, _guest_type(proxmox, node, vmid))
    return scope, guest.firewall, proxmox, guest, None


def _fw_rules_target(node, vmid, group):
    """Return (scope, rules endpoint, error response|None).

    A security group's rules sit at cluster/firewall/groups/<group> rather than
    under a `rules` child, but take the same list/add/edit/move/delete calls.
    """
    if group is not None:
        if not _FW_GROUP_NAME_RE.match(group):
            return "group", None, (jsonify({"error": "Invalid group name"}), 400)
        proxmox = _any_live_connection()
        if not proxmox:
            return "group", None, (jsonify({"error": "No live connection"}), 503)
        return "group", proxmox.cluster.firewall.groups(group), None
    scope, fw, _proxmox, _guest, err = _fw_target(node, vmid)
    return scope, (fw.rules if fw is not None else None), err


def _fw_rule_params(data, editing):
    """Validate a rule body into (params, delete keys, error).

    On edit, a field sent empty is cleared via PVE's `delete` list; otherwise
    PVE would keep the old value.
    """
    params, delete = {}, []
    rule_type = (data.get("type") or "").strip()
    if rule_type not in _FW_RULE_TYPES:
        return None, None, f"type must be one of {', '.join(_FW_RULE_TYPES)}"
    params["type"] = rule_type

    action = (data.get("action") or "").strip()
    if rule_type == "group":
        if not _FW_GROUP_NAME_RE.match(action):
            return None, None, "A group rule needs a security group name as action"
    elif action not in _FW_POLICIES:
        return None, None, f"action must be one of {', '.join(_FW_POLICIES)}"
    params["action"] = action

    for key in _FW_RULE_TEXT_FIELDS:
        value = data.get(key)
        value = "" if value is None else str(value).strip()
        if "\n" in value or "\r" in value or len(value) > 512:
            return None, None, f"Invalid value for {key}"
        if value:
            params[key] = value
        elif editing:
            delete.append(key)

    log = (data.get("log") or "").strip()
    if log:
        if log not in _FW_LOG_LEVELS:
            return None, None, "Invalid log level"
        params["log"] = log
    elif editing:
        delete.append("log")

    params["enable"] = 1 if data.get("enable") else 0
    digest = data.get("digest")
    if digest:
        params["digest"] = str(digest)
    return params, delete, None


@app.route("/api/cluster/firewall/options", methods=["GET", "PUT"])
@app.route("/api/node/<node>/firewall/options", methods=["GET", "PUT"])
@app.route("/api/vm/<node>/<vmid>/firewall/options", methods=["GET", "PUT"])
def api_firewall_options(node=None, vmid=None):
    """Read or change firewall options (enable flag, default policies)."""
    scope, fw, proxmox, guest, err = _fw_target(node, vmid)
    if err:
        return err
    choices = _FW_OPTION_CHOICES[scope]

    if request.method == "GET":
        try:
            raw = fw.options.get() or {}
        except Exception as e:
            return _proxmox_error_response(e)
        result = {
            "scope": scope,
            "options": {k: raw[k] for k in choices if k in raw},
            "defaults": _FW_OPTION_DEFAULTS[scope],
            "digest": raw.get("digest"),
        }
        if scope != "cluster":
            # Node and guest rules only take effect while the datacenter
            # firewall is on, so the UI needs to warn when it is off.
            try:
                cluster_opts = proxmox.cluster.firewall.options.get() or {}
                result["cluster_enabled"] = bool(int(cluster_opts.get("enable") or 0))
            except Exception:
                result["cluster_enabled"] = None
        if scope == "guest":
            # Guest rules only apply on NICs that carry firewall=1.
            try:
                config = guest.config.get() or {}
            except Exception:
                config = {}
            try:
                pending = {
                    p["key"]: p.get("pending")
                    for p in (guest.pending.get() or [])
                    if "pending" in p
                }
            except Exception:
                pending = {}

            def has_fw(v):
                return "firewall=1" in str(v).split(",")

            result["nics"] = [
                {
                    "key": k,
                    "firewall": has_fw(v),
                    "pending": k in pending and has_fw(pending[k]) != has_fw(v),
                }
                for k, v in sorted(config.items())
                if re.match(r"^net\d+$", k)
            ]
        return jsonify(result)

    data = request.get_json(silent=True) or {}
    params, delete = {}, []
    for key, allowed in choices.items():
        if key not in data:
            continue
        value = data[key]
        if key == "enable":
            params["enable"] = 1 if value else 0
        elif value in (None, ""):
            delete.append(key)
        elif value in allowed:
            params[key] = value
        else:
            return jsonify({"error": f"Invalid value for {key}"}), 400
    if not params and not delete:
        return jsonify({"error": "Nothing to change"}), 400
    if delete:
        params["delete"] = ",".join(delete)
    if data.get("digest"):
        params["digest"] = str(data["digest"])
    try:
        fw.options.put(**params)
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": "Firewall options saved."})


@app.route("/api/cluster/firewall/rules", methods=["GET", "POST"])
@app.route("/api/node/<node>/firewall/rules", methods=["GET", "POST"])
@app.route("/api/vm/<node>/<vmid>/firewall/rules", methods=["GET", "POST"])
@app.route("/api/cluster/firewall/groups/<group>/rules", methods=["GET", "POST"])
def api_firewall_rules(node=None, vmid=None, group=None):
    """List firewall rules, or add one (PVE always inserts new rules at the top)."""
    scope, rules_ep, err = _fw_rules_target(node, vmid, group)
    if err:
        return err

    if request.method == "GET":
        try:
            rules = rules_ep.get() or []
        except Exception as e:
            return _proxmox_error_response(e)
        rules.sort(key=lambda r: r.get("pos", 0))
        return jsonify({"scope": scope, "rules": rules})

    data = request.get_json(silent=True) or {}
    params, _delete, error = _fw_rule_params(data, editing=False)
    if error:
        return jsonify({"error": error}), 400
    try:
        rules_ep.post(**params)
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": "Firewall rule added."})


@app.route("/api/cluster/firewall/rules/<int:pos>", methods=["PUT", "DELETE"])
@app.route("/api/node/<node>/firewall/rules/<int:pos>", methods=["PUT", "DELETE"])
@app.route("/api/vm/<node>/<vmid>/firewall/rules/<int:pos>", methods=["PUT", "DELETE"])
@app.route(
    "/api/cluster/firewall/groups/<group>/rules/<int:pos>", methods=["PUT", "DELETE"]
)
def api_firewall_rule(pos, node=None, vmid=None, group=None):
    """Edit, move (`move: up|down`) or delete the rule at `pos`."""
    _scope, rules_ep, err = _fw_rules_target(node, vmid, group)
    if err:
        return err

    if request.method == "DELETE":
        params = {}
        if request.args.get("digest"):
            params["digest"] = request.args["digest"]
        try:
            rules_ep(pos).delete(**params)
        except Exception as e:
            return _proxmox_error_response(e)
        return jsonify({"success": True, "message": "Firewall rule deleted."})

    data = request.get_json(silent=True) or {}
    move = data.get("move")
    if move:
        if move not in ("up", "down"):
            return jsonify({"error": "move must be 'up' or 'down'"}), 400
        if move == "up" and pos == 0:
            return jsonify({"error": "Rule is already first"}), 400
        # PVE inserts the rule before the rule that is at `moveto` in the
        # original list, so one step down means skipping past pos + 1.
        params = {"moveto": pos - 1 if move == "up" else pos + 2}
        if data.get("digest"):
            params["digest"] = str(data["digest"])
        try:
            rules_ep(pos).put(**params)
        except Exception as e:
            return _proxmox_error_response(e)
        return jsonify({"success": True, "message": "Firewall rule moved."})

    if set(data) <= {"enable", "digest"} and "enable" in data:
        params = {"enable": 1 if data["enable"] else 0}
        if data.get("digest"):
            params["digest"] = str(data["digest"])
    else:
        params, delete, error = _fw_rule_params(data, editing=True)
        if error:
            return jsonify({"error": error}), 400
        if delete:
            params["delete"] = ",".join(delete)
    try:
        rules_ep(pos).put(**params)
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": "Firewall rule saved."})


@app.route("/api/vm/<node>/<vmid>/firewall/nics/<key>", methods=["PUT"])
def api_firewall_nic(node, vmid, key):
    """Set or clear the firewall=1 flag on one guest NIC, keeping its other settings."""
    if not re.match(r"^net\d+$", key):
        return jsonify({"error": "Invalid interface key"}), 400
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    guest = _guest_endpoint(proxmox, node, vmid, _guest_type(proxmox, node, vmid))
    enable = bool((request.get_json(silent=True) or {}).get("firewall"))

    try:
        config = guest.config.get() or {}
        value = config.get(key)
        if not value:
            return jsonify({"error": f"{key} not found"}), 404
        parts = [p for p in str(value).split(",") if not p.startswith("firewall=")]
        if enable:
            parts.append("firewall=1")
        params = {key: ",".join(parts)}
        if config.get("digest"):
            params["digest"] = config["digest"]
        guest.config.put(**params)
        # Without NIC hotplug on a running guest, PVE parks the change as pending.
        applied = (
            "firewall=1" in str((guest.config.get() or {}).get(key, "")).split(",")
        ) == enable
    except Exception as e:
        return _proxmox_error_response(e)

    state = "on" if enable else "off"
    if applied:
        return jsonify({"success": True, "message": f"Firewall {state} for {key}."})
    return jsonify(
        {
            "success": True,
            "pending": True,
            "message": f"Firewall {state} for {key} saved as a pending change; "
            "it applies after the guest restarts.",
        }
    )


_FW_OBJECT_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,63}$")
_FW_CIDR_RE = re.compile(r"^[A-Za-z0-9:./_-]{1,64}$")


def _fw_comment(data):
    comment = str(data.get("comment") or "").strip()
    if "\n" in comment or "\r" in comment or len(comment) > 512:
        return None
    return comment


def _fw_cluster():
    proxmox = _any_live_connection()
    return proxmox.cluster.firewall if proxmox else None


@app.route("/api/cluster/firewall/groups", methods=["GET", "POST"])
def api_firewall_groups():
    """List security groups, or create one."""
    fw = _fw_cluster()
    if fw is None:
        return jsonify({"error": "No live connection"}), 503
    if request.method == "GET":
        try:
            groups = fw.groups.get() or []
        except Exception as e:
            return _proxmox_error_response(e)
        return jsonify({"groups": sorted(groups, key=lambda g: g.get("group", ""))})

    data = request.get_json(silent=True) or {}
    name = str(data.get("group") or "").strip()
    comment = _fw_comment(data)
    if not _FW_GROUP_NAME_RE.match(name):
        return (
            jsonify(
                {
                    "error": "Group name: 2-18 chars, letter first, then letters, digits, - or _"
                }
            ),
            400,
        )
    if comment is None:
        return jsonify({"error": "Invalid comment"}), 400
    params = {"group": name}
    if comment:
        params["comment"] = comment
    try:
        fw.groups.post(**params)
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": f"Security group '{name}' created."})


@app.route("/api/cluster/firewall/groups/<group>", methods=["PUT", "DELETE"])
def api_firewall_group(group):
    """Rename / re-comment a security group, or delete it (PVE refuses non-empty ones)."""
    fw = _fw_cluster()
    if fw is None:
        return jsonify({"error": "No live connection"}), 503
    if not _FW_GROUP_NAME_RE.match(group):
        return jsonify({"error": "Invalid group name"}), 400
    if request.method == "DELETE":
        try:
            fw.groups(group).delete()
        except Exception as e:
            return _proxmox_error_response(e)
        return jsonify(
            {"success": True, "message": f"Security group '{group}' deleted."}
        )

    data = request.get_json(silent=True) or {}
    new_name = str(data.get("group") or group).strip()
    comment = _fw_comment(data)
    if not _FW_GROUP_NAME_RE.match(new_name):
        return jsonify({"error": "Invalid group name"}), 400
    if comment is None:
        return jsonify({"error": "Invalid comment"}), 400
    # PVE updates a group through POST with rename=<current name>; renaming to
    # the same name just changes the comment.
    params = {"group": new_name, "rename": group, "comment": comment}
    if data.get("digest"):
        params["digest"] = str(data["digest"])
    try:
        fw.groups.post(**params)
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": f"Security group '{new_name}' saved."})


@app.route("/api/cluster/firewall/aliases", methods=["GET", "POST"])
def api_firewall_aliases():
    """List aliases, or create one."""
    fw = _fw_cluster()
    if fw is None:
        return jsonify({"error": "No live connection"}), 503
    if request.method == "GET":
        try:
            aliases = fw.aliases.get() or []
        except Exception as e:
            return _proxmox_error_response(e)
        return jsonify({"aliases": sorted(aliases, key=lambda a: a.get("name", ""))})

    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    cidr = str(data.get("cidr") or "").strip()
    comment = _fw_comment(data)
    if not _FW_OBJECT_NAME_RE.match(name):
        return (
            jsonify(
                {"error": "Alias name: letter first, then letters, digits, - or _"}
            ),
            400,
        )
    if not _FW_CIDR_RE.match(cidr):
        return jsonify({"error": "An IP address or CIDR is required"}), 400
    if comment is None:
        return jsonify({"error": "Invalid comment"}), 400
    params = {"name": name, "cidr": cidr}
    if comment:
        params["comment"] = comment
    try:
        fw.aliases.post(**params)
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": f"Alias '{name}' created."})


@app.route("/api/cluster/firewall/aliases/<name>", methods=["PUT", "DELETE"])
def api_firewall_alias(name):
    """Edit (optionally rename) or delete an alias."""
    fw = _fw_cluster()
    if fw is None:
        return jsonify({"error": "No live connection"}), 503
    if not _FW_OBJECT_NAME_RE.match(name):
        return jsonify({"error": "Invalid alias name"}), 400
    if request.method == "DELETE":
        params = {}
        if request.args.get("digest"):
            params["digest"] = request.args["digest"]
        try:
            fw.aliases(name).delete(**params)
        except Exception as e:
            return _proxmox_error_response(e)
        return jsonify({"success": True, "message": f"Alias '{name}' deleted."})

    data = request.get_json(silent=True) or {}
    cidr = str(data.get("cidr") or "").strip()
    new_name = str(data.get("name") or name).strip()
    comment = _fw_comment(data)
    if not _FW_CIDR_RE.match(cidr):
        return jsonify({"error": "An IP address or CIDR is required"}), 400
    if not _FW_OBJECT_NAME_RE.match(new_name):
        return jsonify({"error": "Invalid alias name"}), 400
    if comment is None:
        return jsonify({"error": "Invalid comment"}), 400
    params = {"cidr": cidr, "comment": comment}
    if new_name != name:
        params["rename"] = new_name
    if data.get("digest"):
        params["digest"] = str(data["digest"])
    try:
        fw.aliases(name).put(**params)
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": f"Alias '{new_name}' saved."})


@app.route("/api/cluster/firewall/ipsets", methods=["GET", "POST"])
def api_firewall_ipsets():
    """List IP sets (with their entries), or create one."""
    fw = _fw_cluster()
    if fw is None:
        return jsonify({"error": "No live connection"}), 503
    if request.method == "GET":
        try:
            ipsets = fw.ipset.get() or []
            for s in ipsets:
                s["entries"] = sorted(
                    fw.ipset(s["name"]).get() or [], key=lambda e: e.get("cidr", "")
                )
        except Exception as e:
            return _proxmox_error_response(e)
        return jsonify({"ipsets": sorted(ipsets, key=lambda s: s.get("name", ""))})

    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    comment = _fw_comment(data)
    if not _FW_OBJECT_NAME_RE.match(name):
        return (
            jsonify(
                {"error": "IP set name: letter first, then letters, digits, - or _"}
            ),
            400,
        )
    if comment is None:
        return jsonify({"error": "Invalid comment"}), 400
    params = {"name": name}
    if comment:
        params["comment"] = comment
    try:
        fw.ipset.post(**params)
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": f"IP set '{name}' created."})


@app.route("/api/cluster/firewall/ipsets/<name>", methods=["PUT", "DELETE"])
def api_firewall_ipset(name):
    """Rename / re-comment an IP set, or delete it together with its entries."""
    fw = _fw_cluster()
    if fw is None:
        return jsonify({"error": "No live connection"}), 503
    if not _FW_OBJECT_NAME_RE.match(name):
        return jsonify({"error": "Invalid IP set name"}), 400
    if request.method == "DELETE":
        try:
            # Without force PVE refuses to delete an IP set that has entries;
            # the UI has already asked the user to confirm that.
            fw.ipset(name).delete(force=1)
        except Exception as e:
            return _proxmox_error_response(e)
        return jsonify({"success": True, "message": f"IP set '{name}' deleted."})

    data = request.get_json(silent=True) or {}
    new_name = str(data.get("name") or name).strip()
    comment = _fw_comment(data)
    if not _FW_OBJECT_NAME_RE.match(new_name):
        return jsonify({"error": "Invalid IP set name"}), 400
    if comment is None:
        return jsonify({"error": "Invalid comment"}), 400
    # Same as groups: POST with rename=<current name> updates in place.
    params = {"name": new_name, "rename": name, "comment": comment}
    if data.get("digest"):
        params["digest"] = str(data["digest"])
    try:
        fw.ipset.post(**params)
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": f"IP set '{new_name}' saved."})


@app.route("/api/cluster/firewall/ipsets/<name>/entries", methods=["POST"])
@app.route(
    "/api/cluster/firewall/ipsets/<name>/entries/<path:cidr>", methods=["PUT", "DELETE"]
)
def api_firewall_ipset_entry(name, cidr=None):
    """Add, edit (comment / nomatch) or remove one IP set entry."""
    fw = _fw_cluster()
    if fw is None:
        return jsonify({"error": "No live connection"}), 503
    if not _FW_OBJECT_NAME_RE.match(name):
        return jsonify({"error": "Invalid IP set name"}), 400
    data = request.get_json(silent=True) or {}
    if request.method == "POST":
        cidr = str(data.get("cidr") or "").strip()
    if not cidr or not _FW_CIDR_RE.match(cidr):
        return jsonify({"error": "An IP address, CIDR or alias is required"}), 400
    # PVE's own UI puts the CIDR into the path unencoded (slash included).
    entry = fw.ipset(name)(cidr)

    if request.method == "DELETE":
        params = {}
        if request.args.get("digest"):
            params["digest"] = request.args["digest"]
        try:
            entry.delete(**params)
        except Exception as e:
            return _proxmox_error_response(e)
        return jsonify({"success": True, "message": f"Removed {cidr} from '{name}'."})

    comment = _fw_comment(data)
    if comment is None:
        return jsonify({"error": "Invalid comment"}), 400
    params = {"nomatch": 1 if data.get("nomatch") else 0}
    try:
        if request.method == "POST":
            if comment:
                params["comment"] = comment
            fw.ipset(name).post(cidr=cidr, **params)
            msg = f"Added {cidr} to '{name}'."
        else:
            params["comment"] = comment
            if data.get("digest"):
                params["digest"] = str(data["digest"])
            entry.put(**params)
            msg = f"Saved {cidr} in '{name}'."
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": msg})


@app.route("/api/firewall/choices")
def api_firewall_choices():
    """Macros, security groups, aliases and IP sets for the rule editor's pickers."""
    proxmox = _any_live_connection()
    if not proxmox:
        return jsonify({"error": "No live connection"}), 503
    try:
        macros = proxmox.cluster.firewall.macros.get() or []
        groups = proxmox.cluster.firewall.groups.get() or []
        aliases = proxmox.cluster.firewall.aliases.get() or []
        ipsets = proxmox.cluster.firewall.ipset.get() or []
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify(
        {
            "macros": sorted(
                ({"name": m.get("macro"), "descr": m.get("descr", "")} for m in macros),
                key=lambda m: m["name"] or "",
            ),
            "groups": sorted(g.get("group") for g in groups if g.get("group")),
            # Rules reference these as `name` (alias) and `+name` (IP set).
            "addresses": sorted(a["name"] for a in aliases if a.get("name"))
            + sorted("+" + s["name"] for s in ipsets if s.get("name")),
        }
    )


HA_STATES = {"started", "stopped", "disabled", "ignored"}
# PVE calendar events: digits, weekday names, ranges, lists and steps.
REPLICATION_SCHEDULE = re.compile(r"[A-Za-z0-9*/,.:\- ]{1,128}")


def _guest_kind(proxmox, node, vmid):
    """Return (api_type, ha_type, running) for a VM or container."""
    for api_type, ha_type in (("qemu", "vm"), ("lxc", "ct")):
        try:
            guest = getattr(proxmox.nodes(node), api_type)(vmid)
            status = guest.status.current.get()
            return api_type, ha_type, status.get("status") == "running"
        except Exception as e:
            error = e
    raise error


@app.route("/api/vm/<node>/<vmid>/ha", methods=["GET", "PUT", "DELETE"])
def api_vm_ha(node, vmid):
    """HA membership and replication jobs of one guest."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    if not vmid.isdigit():
        return jsonify({"error": "Invalid VM ID"}), 400

    try:
        _, ha_type, running = _guest_kind(proxmox, node, vmid)
    except Exception as e:
        return _proxmox_error_response(e)
    sid = f"{ha_type}:{vmid}"

    if request.method == "GET":
        warnings = []
        resource, current, jobs = None, None, []
        try:
            resource = next(
                (r for r in proxmox.cluster.ha.resources.get() if r["sid"] == sid),
                None,
            )
            current = next(
                (
                    s.get("state")
                    for s in proxmox.cluster.ha.status.current.get()
                    if s.get("sid") == sid
                ),
                None,
            )
        except Exception as e:
            warnings.append(f"Cannot read HA: {e}")
        try:
            for job in proxmox.cluster.replication.get():
                if str(job.get("guest")) != vmid:
                    continue
                try:
                    status = proxmox.nodes(node).replication(job["id"]).status.get()
                except Exception:
                    status = {}
                jobs.append(
                    {
                        "id": job["id"],
                        "target": job.get("target"),
                        "schedule": job.get("schedule", "*/15"),
                        "disabled": bool(job.get("disable")),
                        "last_sync": status.get("last_sync"),
                        "error": status.get("error"),
                    }
                )
        except Exception as e:
            warnings.append(f"Cannot read replication: {e}")
        return jsonify(
            {
                "resource": resource,
                "current": current,
                "running": running,
                "jobs": sorted(jobs, key=lambda j: j["id"]),
                "targets": sorted(
                    {n["name"] for n in cluster_nodes if n["name"] != node}
                ),
                "warnings": warnings,
            }
        )

    try:
        if request.method == "DELETE":
            proxmox.cluster.ha.resources(sid).delete()
            return jsonify({"success": True, "message": "Removed from HA."})

        data = request.get_json(silent=True) or {}
        state = data.get("state")
        if state not in HA_STATES:
            return jsonify({"error": "Invalid HA state"}), 400
        params = {"state": state}
        for key in ("max_restart", "max_relocate"):
            value = str(data.get(key, "")).strip()
            if value:
                if not value.isdigit():
                    return jsonify({"error": f"{key} must be a number"}), 400
                params[key] = int(value)
        if any(r["sid"] == sid for r in proxmox.cluster.ha.resources.get()):
            proxmox.cluster.ha.resources(sid).put(**params)
            return jsonify({"success": True, "message": "HA settings updated."})
        proxmox.cluster.ha.resources.post(sid=sid, **params)
        return jsonify({"success": True, "message": "Added to HA."})
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/vm/<node>/<vmid>/replication", methods=["POST"])
def api_vm_replication_add(node, vmid):
    """Create a replication job for a guest."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    if not vmid.isdigit():
        return jsonify({"error": "Invalid VM ID"}), 400

    data = request.get_json(silent=True) or {}
    target = data.get("target")
    schedule = str(data.get("schedule") or "*/15").strip()
    if target == node or target not in {n["name"] for n in cluster_nodes}:
        return jsonify({"error": "Choose another node as the target"}), 400
    if not REPLICATION_SCHEDULE.fullmatch(schedule):
        return jsonify({"error": "Invalid schedule"}), 400
    try:
        used = {j["id"] for j in proxmox.cluster.replication.get()}
        job_id = next(f"{vmid}-{i}" for i in range(256) if f"{vmid}-{i}" not in used)
        proxmox.cluster.replication.post(
            id=job_id, target=target, type="local", schedule=schedule
        )
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": f"Replication job {job_id} created."})


@app.route("/api/vm/<node>/<vmid>/replication/<job_id>", methods=["PUT", "DELETE"])
@app.route(
    "/api/vm/<node>/<vmid>/replication/<job_id>/run",
    methods=["POST"],
    defaults={"run": True},
)
def api_vm_replication_job(node, vmid, job_id, run=False):
    """Run, enable, disable or remove one of a guest's replication jobs."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    if not re.fullmatch(rf"{re.escape(vmid)}-\d+", job_id):
        return jsonify({"error": "That job does not belong to this guest"}), 400

    try:
        if run:
            proxmox.nodes(node).replication(job_id).schedule_now.post()
            message = "Replication scheduled."
        elif request.method == "DELETE":
            proxmox.cluster.replication(job_id).delete()
            message = "Replication job marked for removal."
        else:
            disable = bool((request.get_json(silent=True) or {}).get("disable"))
            proxmox.cluster.replication(job_id).put(disable=int(disable))
            message = f"Replication job {'disabled' if disable else 'enabled'}."
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": message})


@app.route("/api/vm/<node>/<vmid>/resize-disk", methods=["PUT"])
def api_vm_resize_disk(node, vmid):
    """Resize VM/Container disk"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    # Determine if this is a QEMU VM or LXC container
    vm_type = "qemu"
    try:
        proxmox.nodes(node).qemu(vmid).status.current.get()
    except:
        vm_type = "lxc"

    try:
        data = request.get_json()
        if not data or "disk" not in data or "size" not in data:
            return jsonify({"error": "Missing disk or size parameter"}), 400

        disk = data["disk"]
        size = data["size"]

        # Validate size format (should be like "32G")
        if isinstance(size, int):
            size = f"{size}G"
        elif isinstance(size, str) and not size.endswith("G"):
            size = f"{size}G"

        # Use Proxmox API to resize disk
        if vm_type == "qemu":
            result = proxmox.nodes(node).qemu(vmid).resize.put(disk=disk, size=size)
        else:
            result = proxmox.nodes(node).lxc(vmid).resize.put(disk=disk, size=size)

        return jsonify(
            {
                "success": True,
                "message": f"Disk {disk} resized to {size}",
                "result": result,
            }
        )

    except Exception as e:
        return jsonify({"error": str(e)}), 500


PASSTHROUGH_SLOTS = {"pci": ("hostpci", 16), "usb": ("usb", 14)}
PASSTHROUGH_KEY = re.compile(r"(hostpci|usb)\d+")
PASSTHROUGH_ID = {
    ("pci", "device"): re.compile(
        r"([0-9a-fA-F]{4}:)?[0-9a-fA-F]{2}:[0-9a-fA-F]{2}(\.[0-7])?"
    ),
    ("usb", "device"): re.compile(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{4}"),
    ("pci", "mapping"): re.compile(r"[A-Za-z][A-Za-z0-9_-]+"),
    ("usb", "mapping"): re.compile(r"[A-Za-z][A-Za-z0-9_-]+"),
}


def _is_q35(config):
    return "q35" in str(config.get("machine", ""))


def _host_pci_devices(proxmox, node):
    devices = []
    for d in proxmox.nodes(node).hardware.pci.get():
        name = " ".join(filter(None, [d.get("vendor_name"), d.get("device_name")]))
        group = d.get("iommugroup", -1)
        label = f"{d['id']} {name}".strip()
        if group is not None and int(group) >= 0:
            label += f" (IOMMU group {group})"
        devices.append({"id": d["id"], "label": label})
    return sorted(devices, key=lambda d: d["id"])


def _host_usb_devices(proxmox, node):
    devices = {}
    for d in proxmox.nodes(node).hardware.usb.get():
        # Class 9 is a hub, which cannot be passed through.
        if str(d.get("class")) == "9" or not d.get("vendid"):
            continue
        ident = ":".join(
            str(d.get(k, "")).removeprefix("0x") for k in ("vendid", "prodid")
        )
        name = " ".join(filter(None, [d.get("manufacturer"), d.get("product")]))
        devices[ident] = {"id": ident, "label": f"{ident} {name}".strip()}
    return sorted(devices.values(), key=lambda d: d["id"])


@app.route("/api/vm/<node>/<vmid>/passthrough", methods=["GET", "POST"])
def api_vm_passthrough(node, vmid):
    """List a VM's passed-through and available host devices, or add one."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        config = proxmox.nodes(node).qemu(vmid).config.get()
    except Exception as e:
        return _proxmox_error_response(e)

    if request.method == "GET":
        result = {
            "current": [
                {"key": k, "value": config[k]}
                for k in sorted(config)
                if PASSTHROUGH_KEY.fullmatch(k)
            ],
            "q35": _is_q35(config),
            "warnings": [],
        }
        # Each list needs its own permission, so one failing must not hide the rest.
        sources = {
            "pci": lambda: _host_pci_devices(proxmox, node),
            "usb": lambda: _host_usb_devices(proxmox, node),
        }
        mappings = {}
        for kind, fetch in sources.items():
            try:
                result[kind] = fetch()
            except Exception as e:
                result[kind] = []
                result["warnings"].append(f"Cannot list {kind.upper()} devices: {e}")
            try:
                endpoint = getattr(proxmox.cluster.mapping, kind)
                mappings[kind] = [{"id": m["id"]} for m in endpoint.get()]
            except Exception:
                mappings[kind] = []
        result["mappings"] = mappings
        return jsonify(result)

    data = request.get_json(silent=True) or {}
    kind = data.get("kind")
    source = data.get("source")
    ident = str(data.get("id", ""))
    pattern = PASSTHROUGH_ID.get((str(kind), str(source)))
    if not pattern or not pattern.fullmatch(ident):
        return jsonify({"error": "Invalid device selection"}), 400

    value = f"mapping={ident}" if source == "mapping" else f"host={ident}"
    if data.get("pcie"):
        if kind != "pci" or not _is_q35(config):
            return jsonify({"error": "PCIe needs the q35 machine type"}), 400
        value += ",pcie=1"

    prefix, count = PASSTHROUGH_SLOTS[kind]
    key = next(
        (f"{prefix}{i}" for i in range(count) if f"{prefix}{i}" not in config), None
    )
    if not key:
        return jsonify({"error": f"No free {prefix} slot"}), 400
    try:
        proxmox.nodes(node).qemu(vmid).config.put(**{key: value})
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": f"Device added as {key}."})


@app.route("/api/vm/<node>/<vmid>/passthrough/<key>", methods=["DELETE"])
def api_vm_passthrough_remove(node, vmid, key):
    """Remove a passed-through device from a VM."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    if not PASSTHROUGH_KEY.fullmatch(key):
        return jsonify({"error": f"'{key}' is not a passthrough device"}), 400
    try:
        proxmox.nodes(node).qemu(vmid).config.put(delete=key)
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": f"{key} removed."})


@app.route("/api/vm/<node>/<vmid>/disks", methods=["POST"])
def api_vm_add_disk(node, vmid):
    """Allocate a new disk (QEMU) or mount point (LXC) on an existing guest."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    vm_type = "qemu"
    try:
        proxmox.nodes(node).qemu(vmid).status.current.get()
    except Exception:
        vm_type = "lxc"

    try:
        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        storage = (data.get("storage") or "").strip()
        if not storage:
            return jsonify({"error": "storage is required"}), 400

        try:
            size_gb = int(data.get("size_gb"))
        except (TypeError, ValueError):
            return jsonify({"error": "size_gb must be an integer"}), 400
        if size_gb <= 0:
            return jsonify({"error": "size_gb must be greater than 0"}), 400

        if vm_type == "qemu":
            bus = (data.get("bus") or "").strip().lower()
            if bus not in DISK_BUS_MAX_INDEX:
                return (
                    jsonify({"error": "bus must be one of: scsi, virtio, ide, sata"}),
                    400,
                )
            config = proxmox.nodes(node).qemu(vmid).config.get()
            idx = _next_key_index(config, bus)
            if idx > DISK_BUS_MAX_INDEX[bus]:
                return jsonify({"error": f"No free {bus} slots available"}), 400

            value = _build_qemu_disk_value(
                storage,
                size_gb,
                cache=data.get("cache") or None,
                discard=bool(data.get("discard")),
                ssd=bool(data.get("ssd")),
                iothread=bool(data.get("iothread")),
                backup=data.get("backup", True),
            )
            key = f"{bus}{idx}"
            proxmox.nodes(node).qemu(vmid).config.put(**{key: value})
        else:
            path = (data.get("path") or "").strip()
            if not path.startswith("/"):
                return (
                    jsonify({"error": "path must be an absolute container path"}),
                    400,
                )
            config = proxmox.nodes(node).lxc(vmid).config.get()
            idx = _next_key_index(config, "mp")
            if idx > MP_MAX_INDEX:
                return jsonify({"error": "No free mount point slots available"}), 400

            value = _build_lxc_mp_value(
                storage, size_gb, path, backup=data.get("backup", True)
            )
            key = f"mp{idx}"
            proxmox.nodes(node).lxc(vmid).config.put(**{key: value})

        return jsonify(
            {
                "success": True,
                "message": f"Disk {key} ({storage}:{size_gb}) added",
                "key": key,
            }
        )

    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/vm/<node>/<vmid>/disks/<key>", methods=["DELETE"])
def api_vm_remove_disk(node, vmid, key):
    """Detach a disk/mount point. The underlying volume is kept as unusedN."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    vm_type = "qemu"
    try:
        proxmox.nodes(node).qemu(vmid).status.current.get()
    except Exception:
        vm_type = "lxc"

    if key == "rootfs":
        return (
            jsonify({"error": "The container root filesystem cannot be removed"}),
            400,
        )

    disk_pattern = re.compile(r"^(scsi|virtio|ide|sata|mp)\d+$")
    if not disk_pattern.match(key):
        return jsonify({"error": f"'{key}' is not a removable disk key"}), 400

    try:
        if vm_type == "qemu":
            config = proxmox.nodes(node).qemu(vmid).config.get()
        else:
            config = proxmox.nodes(node).lxc(vmid).config.get()

        if key not in config:
            return jsonify({"error": f"Key '{key}' not found in guest config"}), 404

        if vm_type == "qemu":
            proxmox.nodes(node).qemu(vmid).config.put(delete=key)
        else:
            proxmox.nodes(node).lxc(vmid).config.put(delete=key)

        return jsonify(
            {
                "success": True,
                "message": (
                    f"Disk {key} detached. The underlying volume was kept as an "
                    "unused volume (unusedN) and was not erased."
                ),
            }
        )

    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/vm/<node>/<vmid>/disks/<key>/move", methods=["POST"])
def api_vm_move_disk(node, vmid, key):
    """Move a VM disk or container volume to another storage."""
    data = request.get_json(silent=True) or {}
    storage = data.get("storage")
    if not storage:
        return jsonify({"error": "Target storage is required"}), 400

    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        vm_type = _guest_type(proxmox, node, vmid)
        guest = _guest_endpoint(proxmox, node, vmid, vm_type)
        params = {"storage": storage}
        if data.get("delete_source"):
            params["delete"] = 1
        if vm_type == "qemu":
            task = guest.move_disk.post(disk=key, **params)
        else:
            task = guest.move_volume.post(volume=key, **params)
        return jsonify({"success": True, "task": task})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/vm/<node>/<vmid>/netifs", methods=["POST"])
def api_vm_add_netif(node, vmid):
    """Add a new network interface (netN) to an existing guest."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    vm_type = "qemu"
    try:
        proxmox.nodes(node).qemu(vmid).status.current.get()
    except Exception:
        vm_type = "lxc"

    try:
        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        bridge = (data.get("bridge") or "").strip()
        if not bridge:
            return jsonify({"error": "bridge is required"}), 400

        vlan = data.get("vlan") or None
        if vlan is not None:
            try:
                vlan = int(vlan)
            except (TypeError, ValueError):
                return jsonify({"error": "vlan must be an integer"}), 400
            if not (1 <= vlan <= 4094):
                return jsonify({"error": "vlan must be between 1 and 4094"}), 400

        rate = data.get("rate") or None
        if rate is not None:
            try:
                rate = float(rate)
            except (TypeError, ValueError):
                return jsonify({"error": "rate must be a number"}), 400

        mac = (data.get("mac") or "").strip() or None
        firewall = bool(data.get("firewall"))

        if vm_type == "qemu":
            config = proxmox.nodes(node).qemu(vmid).config.get()
            model = (data.get("model") or "virtio").strip().lower()
            if model not in ("virtio", "e1000", "rtl8139"):
                return (
                    jsonify({"error": "model must be one of: virtio, e1000, rtl8139"}),
                    400,
                )
            idx = _next_key_index(config, "net")
            if idx > NET_MAX_INDEX:
                return (
                    jsonify({"error": "No free network interface slots available"}),
                    400,
                )

            value = _build_qemu_net_value(
                model, bridge, vlan=vlan, firewall=firewall, mac=mac, rate=rate
            )
            key = f"net{idx}"
            proxmox.nodes(node).qemu(vmid).config.put(**{key: value})
        else:
            config = proxmox.nodes(node).lxc(vmid).config.get()
            idx = _next_key_index(config, "net")
            if idx > NET_MAX_INDEX:
                return (
                    jsonify({"error": "No free network interface slots available"}),
                    400,
                )

            name = (data.get("name") or f"eth{idx}").strip()

            value = _build_lxc_net_value(
                name, bridge, vlan=vlan, firewall=firewall, mac=mac, rate=rate
            )
            key = f"net{idx}"
            proxmox.nodes(node).lxc(vmid).config.put(**{key: value})

        return jsonify(
            {
                "success": True,
                "message": f"Network interface {key} added",
                "key": key,
            }
        )

    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/vm/<node>/<vmid>/netifs/<key>", methods=["DELETE"])
def api_vm_remove_netif(node, vmid, key):
    """Remove a network interface by config key."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    vm_type = "qemu"
    try:
        proxmox.nodes(node).qemu(vmid).status.current.get()
    except Exception:
        vm_type = "lxc"

    if not re.match(r"^net\d+$", key):
        return (
            jsonify({"error": f"'{key}' is not a removable network interface key"}),
            400,
        )

    try:
        if vm_type == "qemu":
            config = proxmox.nodes(node).qemu(vmid).config.get()
        else:
            config = proxmox.nodes(node).lxc(vmid).config.get()

        if key not in config:
            return jsonify({"error": f"Key '{key}' not found in guest config"}), 404

        if vm_type == "qemu":
            proxmox.nodes(node).qemu(vmid).config.put(delete=key)
        else:
            proxmox.nodes(node).lxc(vmid).config.put(delete=key)

        return jsonify({"success": True, "message": f"Network interface {key} removed"})

    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/vm/<node>/<vmid>/iso/attach", methods=["POST"])
def api_vm_iso_attach(node, vmid):
    """Attach ISO image to VM/Container"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        data = request.get_json()
        if not data or "iso_image" not in data:
            return jsonify({"error": "Missing iso_image parameter"}), 400

        iso_image = data["iso_image"]
        interface = data.get("interface", "ide2")  # Default to ide2 for CD-ROM

        # Determine VM type and get configuration
        vm_type = "qemu"
        try:
            config = proxmox.nodes(node).qemu(vmid).config.get()
            vm_obj = proxmox.nodes(node).qemu(vmid)
        except:
            vm_type = "lxc"
            config = proxmox.nodes(node).lxc(vmid).config.get()
            vm_obj = proxmox.nodes(node).lxc(vmid)

        # LXC containers don't support ISO attachment
        if vm_type == "lxc":
            return (
                jsonify({"error": "LXC containers do not support ISO attachment"}),
                400,
            )

        if interface in config:
            return jsonify({"error": f"Interface {interface} is already in use"}), 400

        # Attach ISO to specified interface
        update_params = {interface: f"{iso_image},media=cdrom"}

        vm_obj.config.put(**update_params)

        return jsonify(
            {
                "success": True,
                "message": f"ISO {iso_image} attached to {interface}",
                "interface": interface,
            }
        )

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/vm/<node>/<vmid>/iso/detach", methods=["POST"])
def api_vm_iso_detach(node, vmid):
    """Detach ISO image from VM/Container"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        data = request.get_json()
        if not data or "interface" not in data:
            return jsonify({"error": "Missing interface parameter"}), 400

        interface = data["interface"]

        # Determine VM type and get configuration
        vm_type = "qemu"
        try:
            config = proxmox.nodes(node).qemu(vmid).config.get()
            vm_obj = proxmox.nodes(node).qemu(vmid)
        except:
            vm_type = "lxc"
            config = proxmox.nodes(node).lxc(vmid).config.get()
            vm_obj = proxmox.nodes(node).lxc(vmid)

        # LXC containers don't support ISO attachment/detachment
        if vm_type == "lxc":
            return (
                jsonify({"error": "LXC containers do not support ISO attachment"}),
                400,
            )

        if interface not in config:
            return jsonify({"error": f"Interface {interface} not found"}), 404

        # Remove ISO by deleting the interface
        update_params = {"delete": interface}

        vm_obj.config.put(**update_params)

        return jsonify(
            {
                "success": True,
                "message": f"ISO detached from {interface}",
                "interface": interface,
            }
        )

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/vm/<node>/<vmid>/boot-order", methods=["PUT"])
def api_vm_boot_order(node, vmid):
    """Update VM boot order"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        data = request.get_json()
        if not data or "boot_devices" not in data:
            return jsonify({"error": "Missing boot_devices parameter"}), 400

        boot_devices = data["boot_devices"]
        if not isinstance(boot_devices, list):
            return jsonify({"error": "boot_devices must be an array"}), 400

        # Determine VM type and get configuration
        vm_type = "qemu"
        try:
            config = proxmox.nodes(node).qemu(vmid).config.get()
            vm_obj = proxmox.nodes(node).qemu(vmid)
        except:
            vm_type = "lxc"
            return (
                jsonify(
                    {"error": "LXC containers do not support boot order configuration"}
                ),
                400,
            )

        # Build boot order string
        if len(boot_devices) == 0:
            # No boot devices specified, use default
            boot_order = "c"
        else:
            # Use the new "order=" format for specific devices
            boot_order = "order=" + ";".join(boot_devices)

        # Update boot configuration
        update_params = {"boot": boot_order}

        vm_obj.config.put(**update_params)

        return jsonify(
            {
                "success": True,
                "message": "Boot order updated successfully",
                "boot_order": boot_order,
            }
        )

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/vm/<node>/<vmid>/clone", methods=["POST"])
def api_vm_clone(node, vmid):
    """Clone a VM"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        data = request.get_json()
        if not data or "name" not in data or "vmid" not in data:
            return jsonify({"error": "Missing name or vmid parameter"}), 400

        clone_name = data["name"]
        clone_vmid = data["vmid"]
        target_node = data.get("target_node", node)
        target_storage = data.get("target_storage", "")
        clone_type = data.get("clone_type", "full")
        description = data.get("description", "")
        agent_enabled = bool(data.get("agent", False))

        vm_type = _guest_type(proxmox, node, vmid)
        full = clone_type == "full"

        # Prepare clone parameters
        clone_params = {
            "newid": int(clone_vmid),
            "name" if vm_type == "qemu" else "hostname": clone_name,
            "full": 1 if full else 0,
        }

        # Add target node if different from source
        if target_node != node:
            clone_params["target"] = target_node

        # A linked clone always stays on the template's storage.
        if target_storage and full:
            clone_params["storage"] = target_storage

        # Add description if provided
        if description:
            clone_params["description"] = description

        # Execute clone operation (returns the task UPID, filed on the source node)
        guest = _guest_endpoint(proxmox, node, vmid, vm_type)
        result = guest.clone.post(**clone_params)

        # Update next-id if incremental VMID is enabled
        update_cluster_next_id(proxmox, clone_vmid)

        # Track the clone (disk copy → configuring → done) as a job so it shows
        # in the Jobs panel; the job also applies the guest-agent toggle once the
        # clone's lock releases.
        job_id = job_queue.create_job(
            job_type="clone",
            description=f"Clone {vmid} → {clone_vmid} ({clone_name})",
            params={
                "source_node": node,
                "target_node": target_node,
                "target_vmid": clone_vmid,
                "agent": agent_enabled,
            },
        )
        threading.Thread(
            target=run_clone_job,
            args=(job_id, node, target_node, clone_vmid, result, agent_enabled),
            kwargs={"vm_type": vm_type},
            daemon=True,
        ).start()

        return jsonify(
            {
                "success": True,
                "message": f"Clone of {vmid} as {clone_vmid} started",
                "new_vmid": clone_vmid,
                "target_node": target_node,
                "task": result,
                "job_id": job_id,
            }
        )

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/vm/<node>/<vmid>/delete", methods=["POST"])
def api_vm_delete(node, vmid):
    """API endpoint to delete a VM or container"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        # Detect if this is a QEMU VM or LXC container
        vm_type = None
        vm_status = None
        vm_name = vmid

        # Try QEMU first
        try:
            vm_status = proxmox.nodes(node).qemu(vmid).status.current.get()
            vm_type = "qemu"
            try:
                vm_config = proxmox.nodes(node).qemu(vmid).config.get()
                vm_name = vm_config.get("name", vmid)
            except Exception:
                pass
        except Exception:
            pass

        # Try LXC if QEMU failed
        if vm_type is None:
            try:
                vm_status = proxmox.nodes(node).lxc(vmid).status.current.get()
                vm_type = "lxc"
                try:
                    vm_config = proxmox.nodes(node).lxc(vmid).config.get()
                    vm_name = vm_config.get("hostname", vmid)
                except Exception:
                    pass
            except Exception:
                pass

        if vm_type is None:
            return jsonify({"error": f"VM/Container {vmid} does not exist"}), 404

        # Check if VM/container is stopped
        if vm_status.get("status") != "stopped":
            return (
                jsonify(
                    {
                        "error": f"{'Container' if vm_type == 'lxc' else 'VM'} must be stopped before deletion. Current status: {vm_status.get('status')}"
                    }
                ),
                400,
            )

        # Delete the VM or container
        if vm_type == "lxc":
            result = proxmox.nodes(node).lxc(vmid).delete(purge=1)
            type_label = "Container"
        else:
            result = proxmox.nodes(node).qemu(vmid).delete(purge=1)
            type_label = "VM"

        return jsonify(
            {
                "success": True,
                "message": f"{type_label} {vm_name} (ID: {vmid}) has been deleted successfully",
                "task": result,
            }
        )

    except Exception as e:
        error_msg = str(e)

        # Check for common error patterns
        if "does not exist" in error_msg.lower():
            return jsonify({"error": f"VM/Container {vmid} does not exist"}), 404
        elif "not stopped" in error_msg.lower() or "running" in error_msg.lower():
            return (
                jsonify({"error": "VM/Container must be stopped before deletion"}),
                400,
            )
        else:
            return jsonify({"error": f"Failed to delete: {error_msg}"}), 500


# =============================================================================
# VNC Proxy Endpoints
# =============================================================================


@app.route("/api/vm/<node>/<vmid>/vnc-ticket", methods=["POST"])
def api_vnc_ticket(node, vmid):
    """
    Get a VNC ticket from Proxmox and create a proxy session.
    Returns a session ID that can be used to connect via WebSocket.
    Supports both QEMU VMs and LXC containers.
    """
    cleanup_expired_vnc_sessions()

    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    # Determine if this is a QEMU VM or LXC container
    vm_type = "qemu"
    try:
        proxmox.nodes(node).qemu(vmid).status.current.get()
    except:
        vm_type = "lxc"

    # Get connection metadata for this node to get the host
    metadata = connection_metadata.get(node)
    if not metadata:
        # Debug: show all available metadata keys
        print(f"Available connection_metadata keys: {list(connection_metadata.keys())}")
        return (
            jsonify({"error": f"Connection metadata not found for node '{node}'"}),
            500,
        )

    try:
        # Request VNC ticket from Proxmox (both use vncproxy with websocket=1)
        if vm_type == "qemu":
            vnc_data = proxmox.nodes(node).qemu(vmid).vncproxy.post(websocket=1)
        else:
            vnc_data = proxmox.nodes(node).lxc(vmid).vncproxy.post(websocket=1)

        # Create a session for this VNC connection
        session_id = str(uuid.uuid4())

        # Prepare auth info for WebSocket connection
        auth_token = None
        auth_ticket = None

        if metadata.get("token_name") and metadata.get("token_value"):
            # API token authentication
            auth_token = f"PVEAPIToken={metadata['user']}!{metadata['token_name']}={metadata['token_value']}"
        else:
            # Password auth - we need to get a fresh ticket or use the existing one
            # For password auth, let's request a new access ticket
            try:
                # Get auth ticket by making a direct API call to get access
                host = metadata["host"]
                user = metadata["user"]
                password = metadata.get("password")
                verify_ssl = metadata.get("verify_ssl", True)

                # Request access ticket from Proxmox
                import requests as req_lib

                ticket_url = f"https://{host}:8006/api2/json/access/ticket"
                ticket_response = req_lib.post(
                    ticket_url,
                    data={"username": user, "password": password},
                    verify=verify_ssl,
                    timeout=10,
                )
                if ticket_response.status_code == 200:
                    ticket_data = ticket_response.json().get("data", {})
                    auth_ticket = ticket_data.get("ticket")
            except Exception:
                pass  # Auth ticket retrieval failed, will try without

        with vnc_sessions_lock:
            vnc_sessions[session_id] = {
                "ticket": vnc_data["ticket"],
                "port": vnc_data["port"],
                "node": node,
                "vmid": vmid,
                "vm_type": vm_type,
                "created_at": time.time(),
                "proxmox_host": metadata["host"],
                "verify_ssl": metadata.get("verify_ssl", True),
                "auth_token": auth_token,
                "auth_ticket": auth_ticket,
            }

        return jsonify(
            {
                "success": True,
                "session_id": session_id,
                "websocket_url": f"/vnc/{session_id}",
                "password": vnc_data["ticket"],  # VNC password for noVNC
            }
        )

    except Exception as e:
        error_msg = str(e)
        if "not running" in error_msg.lower():
            return jsonify({"error": "VM must be running to access console"}), 400
        return jsonify({"error": f"Failed to get VNC ticket: {error_msg}"}), 500


@sock.route("/vnc/<session_id>")
def vnc_websocket_proxy(ws, session_id):
    """
    WebSocket proxy that relays traffic between browser (noVNC) and Proxmox VNC.
    """
    # Get session data
    with vnc_sessions_lock:
        session = vnc_sessions.get(session_id)
        if not session:
            ws.close(1008, "Invalid or expired session")
            return

    # Build Proxmox WebSocket URL
    proxmox_host = session["proxmox_host"]
    port = session["port"]
    ticket = session["ticket"]
    node = session["node"]
    vmid = session["vmid"]
    vm_type = session.get("vm_type", "qemu")
    verify_ssl = session["verify_ssl"]
    auth_ticket = session.get("auth_ticket")
    auth_token = session.get("auth_token")

    # URL-encode the VNC ticket properly
    from urllib.parse import quote

    encoded_ticket = quote(ticket, safe="")

    # Proxmox WebSocket URL format (both use vncwebsocket)
    proxmox_ws_url = f"wss://{proxmox_host}:8006/api2/json/nodes/{node}/{vm_type}/{vmid}/vncwebsocket?port={port}&vncticket={encoded_ticket}"

    # SSL context
    ssl_opts = {}
    if not verify_ssl:
        ssl_opts["sslopt"] = {
            "cert_reqs": ssl.CERT_NONE,
            "check_hostname": False,
        }

    # Build headers for authentication
    headers = {}
    if auth_token:
        # API token authentication
        headers["Authorization"] = auth_token
    elif auth_ticket:
        # Cookie-based authentication
        headers["Cookie"] = f"PVEAuthCookie={quote(auth_ticket, safe='')}"

    proxmox_ws = None
    try:
        # Connect to Proxmox WebSocket
        proxmox_ws = websocket.create_connection(
            proxmox_ws_url,
            timeout=30,
            header=headers if headers else None,
            **ssl_opts,
        )

        # Set up bidirectional relay using threads
        stop_event = threading.Event()

        def relay_to_browser():
            """Relay data from Proxmox to browser"""
            try:
                proxmox_ws.settimeout(1.0)
                while not stop_event.is_set():
                    try:
                        opcode, data = proxmox_ws.recv_data()
                        if data:
                            # Send as binary if it's binary data
                            if opcode == websocket.ABNF.OPCODE_BINARY:
                                ws.send(data)
                            else:
                                ws.send(
                                    data.decode("utf-8")
                                    if isinstance(data, bytes)
                                    else data
                                )
                        else:
                            break
                    except websocket.WebSocketTimeoutException:
                        continue
                    except Exception:
                        break
            finally:
                stop_event.set()

        def relay_to_proxmox():
            """Relay data from browser to Proxmox"""
            from simple_websocket import ConnectionClosed

            try:
                while not stop_event.is_set():
                    try:
                        # flask-sock's receive() - use longer timeout
                        data = ws.receive(timeout=30)
                        if data is not None:
                            # Send binary data as binary
                            if isinstance(data, bytes):
                                proxmox_ws.send_binary(data)
                            else:
                                proxmox_ws.send(data)
                        # None on timeout is OK, just continue
                    except ConnectionClosed:
                        break
                    except TimeoutError:
                        # Timeout is normal, just continue waiting
                        continue
                    except Exception as e:
                        error_str = str(e).lower()
                        if "timed out" in error_str or "timeout" in error_str:
                            continue
                        # Check for connection closed
                        if "closed" in error_str or "disconnect" in error_str:
                            break
                        break
            finally:
                stop_event.set()

        # Start relay threads
        browser_thread = threading.Thread(target=relay_to_browser, daemon=True)
        proxmox_thread = threading.Thread(target=relay_to_proxmox, daemon=True)

        browser_thread.start()
        proxmox_thread.start()

        # Wait for either thread to finish
        while not stop_event.is_set():
            time.sleep(0.1)

    except Exception:
        pass  # Connection error, silently close
    finally:
        if proxmox_ws:
            try:
                proxmox_ws.close()
            except Exception:
                pass

        # Clean up session
        with vnc_sessions_lock:
            vnc_sessions.pop(session_id, None)


@app.route("/vm/<node>/<vmid>/console")
def vm_console(node, vmid):
    """VNC console page for a VM or Container"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        flash("Proxmox connection not available")
        return redirect(url_for("index"))

    try:
        # Determine if this is a QEMU VM or LXC container
        vm_type = "qemu"
        try:
            vm_status = proxmox.nodes(node).qemu(vmid).status.current.get()
            vm_config = proxmox.nodes(node).qemu(vmid).config.get()
        except:
            vm_type = "lxc"
            vm_status = proxmox.nodes(node).lxc(vmid).status.current.get()
            vm_config = proxmox.nodes(node).lxc(vmid).config.get()

        vm_name = vm_config.get("name") or vm_config.get("hostname") or f"VM {vmid}"

        return render_template(
            "vm_console.html",
            node=node,
            vmid=vmid,
            vm_name=vm_name,
            vm_status=vm_status.get("status", "unknown"),
            vm_type=vm_type,
        )
    except Exception as e:
        flash(f"Error loading console: {str(e)}")
        return redirect(url_for("vm_detail", node=node, vmid=vmid))


# =============================================================================
# Terminal (termproxy) Endpoints
#
# Same shape as the VNC proxy above: a POST mints a short-lived session and the
# browser opens a websocket against ProxUI, which relays to the PVE node. The
# browser never gets the PVE ticket — the relay performs the termproxy
# handshake itself, so tickets stay server-side.
# =============================================================================

SHELL_TOKEN_AUTH_MESSAGE = (
    "This node's connection uses an API token. Proxmox only issues console "
    "(termproxy) tickets to username/password logins, so the terminal is not "
    "available. Reconnect this cluster with a username and password to use it."
)


def cleanup_expired_shell_sessions():
    """Remove shell sessions that were never redeemed."""
    now = time.time()
    with shell_sessions_lock:
        expired = [
            sid
            for sid, data in shell_sessions.items()
            if now - data["created_at"] > SHELL_SESSION_TIMEOUT
        ]
        for sid in expired:
            del shell_sessions[sid]


def _shell_uses_token_auth(node):
    """True if this node's connection can't open a console (API token auth)."""
    meta = connection_metadata.get(node) or {}
    return bool(meta.get("token_name")) and not meta.get("password")


def _create_shell_session(node, term_path, ws_path, params=None, timeout=20):
    """Mint a termproxy ticket and stash it as a single-use shell session.

    Returns the session id. Never log or return the ticket itself.
    """
    host, login_ticket, csrf, verify = _pve_login_ticket(node)
    r = requests.post(
        f"https://{host}:8006/api2/json{term_path}",
        headers={
            "CSRFPreventionToken": csrf,
            "Cookie": f"PVEAuthCookie={login_ticket}",
        },
        data=params or {},
        verify=verify,
        timeout=timeout,
    )
    if r.status_code == 403:
        raise SnippetWriteError(
            "Proxmox denied the console session — the API user needs the "
            "'Sys.Console' privilege on the node (or 'VM.Console' on the guest)."
        )
    r.raise_for_status()
    d = r.json()["data"]

    cleanup_expired_shell_sessions()
    session_id = str(uuid.uuid4())
    with shell_sessions_lock:
        shell_sessions[session_id] = {
            "host": host,
            "verify_ssl": verify,
            "auth_ticket": login_ticket,
            "ticket": d["ticket"],
            "port": d["port"],
            "user": d["user"],
            "ws_path": ws_path,
            "created_at": time.time(),
        }
    return session_id


def _shell_session_response(node, term_path, ws_path, params=None):
    """Shared body for the shell-ticket endpoints."""
    if _shell_uses_token_auth(node):
        return jsonify({"error": SHELL_TOKEN_AUTH_MESSAGE, "token_auth": True}), 400
    try:
        session_id = _create_shell_session(node, term_path, ws_path, params)
    except SnippetWriteError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"Failed to open terminal session: {e}"}), 500
    return jsonify(
        {
            "success": True,
            "session_id": session_id,
            "websocket_url": f"/shell-ws/{session_id}",
        }
    )


@app.route("/api/node/<node>/shell-ticket", methods=["POST"])
def api_node_shell_ticket(node):
    """Open a root shell session on a node via termproxy."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    return _shell_session_response(
        node,
        f"/nodes/{node}/termproxy",
        f"/nodes/{node}/vncwebsocket",
    )


@app.route("/api/vm/<node>/<vmid>/shell-ticket", methods=["POST"])
def api_vm_shell_ticket(node, vmid):
    """Open a guest terminal: LXC console, or a QEMU serial terminal."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    vm_type = "qemu"
    try:
        proxmox.nodes(node).qemu(vmid).status.current.get()
    except Exception:
        vm_type = "lxc"

    params = None
    if vm_type == "qemu":
        try:
            config = proxmox.nodes(node).qemu(vmid).config.get()
        except Exception as e:
            return jsonify({"error": f"Failed to read VM config: {e}"}), 500
        serial = next(
            (p for p in ("serial0", "serial1", "serial2", "serial3") if config.get(p)),
            None,
        )
        if not serial:
            return (
                jsonify(
                    {
                        "error": (
                            "This VM has no serial port, so it has no serial "
                            "terminal. Add a serial port (e.g. serial0: socket) "
                            "to the VM and configure a getty inside the guest, "
                            "or use the graphical console instead."
                        ),
                        "no_serial": True,
                    }
                ),
                400,
            )
        params = {"serial": serial}

    return _shell_session_response(
        node,
        f"/nodes/{node}/{vm_type}/{vmid}/termproxy",
        f"/nodes/{node}/{vm_type}/{vmid}/vncwebsocket",
        params,
    )


@sock.route("/shell-ws/<session_id>")
def shell_websocket_proxy(ws, session_id):
    """Relay xterm.js traffic between the browser and a PVE termproxy socket."""
    from urllib.parse import quote

    with shell_sessions_lock:
        session = shell_sessions.pop(session_id, None)
    if not session:
        ws.close(1008, "Invalid or expired session")
        return

    if time.time() - session["created_at"] > SHELL_SESSION_TIMEOUT:
        ws.close(1008, "Invalid or expired session")
        return

    url = (
        f"wss://{session['host']}:8006/api2/json{session['ws_path']}"
        f"?port={session['port']}&vncticket={quote(session['ticket'], safe='')}"
    )
    sslopt = (
        {}
        if session["verify_ssl"]
        else {"sslopt": {"cert_reqs": ssl.CERT_NONE, "check_hostname": False}}
    )

    proxmox_ws = None
    try:
        proxmox_ws = websocket.create_connection(
            url,
            timeout=30,
            header=[f"Cookie: PVEAuthCookie={session['auth_ticket']}"],
            **sslopt,
        )
        # termproxy's own handshake, done here so the ticket never reaches the
        # browser. The node replies "OK" once the PTY is attached.
        proxmox_ws.send(f"{session['user']}:{session['ticket']}\n")
        first = proxmox_ws.recv()
        if isinstance(first, (bytes, bytearray)):
            first = first.decode("utf-8", errors="replace")
        if not str(first).startswith("OK"):
            ws.close(1011, "Terminal handshake rejected")
            return

        stop_event = threading.Event()

        def relay_to_browser():
            try:
                proxmox_ws.settimeout(1.0)
                while not stop_event.is_set():
                    try:
                        data = proxmox_ws.recv()
                    except websocket.WebSocketTimeoutException:
                        continue
                    except Exception:
                        break
                    if not data:
                        break
                    if isinstance(data, (bytes, bytearray)):
                        data = data.decode("utf-8", errors="replace")
                    ws.send(data)
            finally:
                stop_event.set()

        def relay_to_proxmox():
            from simple_websocket import ConnectionClosed

            try:
                while not stop_event.is_set():
                    try:
                        data = ws.receive(timeout=30)
                    except ConnectionClosed:
                        break
                    except TimeoutError:
                        continue
                    except Exception:
                        break
                    if data is None:
                        continue
                    if isinstance(data, (bytes, bytearray)):
                        data = data.decode("utf-8", errors="replace")
                    proxmox_ws.send(data)
            finally:
                stop_event.set()

        browser_thread = threading.Thread(target=relay_to_browser, daemon=True)
        proxmox_thread = threading.Thread(target=relay_to_proxmox, daemon=True)
        browser_thread.start()
        proxmox_thread.start()

        while not stop_event.is_set():
            time.sleep(0.1)

    except Exception:
        pass  # Connection error, silently close
    finally:
        if proxmox_ws:
            try:
                proxmox_ws.close()
            except Exception:
                pass


@app.route("/node/<node>/shell")
def node_shell(node):
    """Terminal page for a node's root shell."""
    if not get_proxmox_connection(node, auto_renew=True):
        flash("Proxmox connection not available")
        return redirect(url_for("index"))

    return render_template(
        "shell.html",
        node=node,
        vmid=None,
        target_name=node,
        subtitle="Node shell",
        ticket_url=url_for("api_node_shell_ticket", node=node),
        back_url=url_for("node_detail", node=node),
        token_auth=_shell_uses_token_auth(node),
        token_auth_message=SHELL_TOKEN_AUTH_MESSAGE,
    )


@app.route("/vm/<node>/<vmid>/shell")
def vm_shell(node, vmid):
    """Terminal page for an LXC console or a QEMU serial console."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        flash("Proxmox connection not available")
        return redirect(url_for("index"))

    vm_type = "qemu"
    try:
        config = proxmox.nodes(node).qemu(vmid).config.get()
    except Exception:
        vm_type = "lxc"
        try:
            config = proxmox.nodes(node).lxc(vmid).config.get()
        except Exception as e:
            flash(f"Error loading terminal: {e}")
            return redirect(url_for("vm_detail", node=node, vmid=vmid))

    name = config.get("name") or config.get("hostname") or f"VM {vmid}"
    return render_template(
        "shell.html",
        node=node,
        vmid=vmid,
        target_name=name,
        subtitle="Serial console" if vm_type == "qemu" else "Container console",
        ticket_url=url_for("api_vm_shell_ticket", node=node, vmid=vmid),
        back_url=url_for("vm_detail", node=node, vmid=vmid),
        console_url=url_for("vm_console", node=node, vmid=vmid),
        token_auth=_shell_uses_token_auth(node),
        token_auth_message=SHELL_TOKEN_AUTH_MESSAGE,
    )


@app.route("/api/cloud-images")
def api_cloud_images():
    """API endpoint to get available cloud images for template creation"""
    images = []
    for image_id, image_info in CLOUD_IMAGES.items():
        images.append(
            {
                "id": image_id,
                "name": image_info["name"],
                "description": image_info["description"],
                "url": image_info["url"],
                "firmware": cloud_image_firmware(image_info),
            }
        )
    return jsonify(images)


# =============================================================================
# Job Queue API Endpoints
# =============================================================================


@app.route("/api/jobs")
def api_get_jobs():
    """Get all jobs"""
    jobs = job_queue.get_all_jobs()
    return jsonify(jobs)


@app.route("/api/jobs/<job_id>")
def api_get_job(job_id):
    """Get a specific job"""
    job = job_queue.get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify(job)


@app.route("/api/jobs/<job_id>", methods=["DELETE"])
def api_delete_job(job_id):
    """Delete a job"""
    job = job_queue.get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    if job["status"] == "running":
        return jsonify({"error": "Cannot delete a running job"}), 400
    job_queue.delete_job(job_id)
    return jsonify({"success": True})


# =============================================================================
# Activity feed: native Proxmox tasks and ProxUI jobs in one list
# =============================================================================

# UPID:node:pid:pstart:starttime:type:id:user:
_UPID_RE = re.compile(
    r"^UPID:([^:/]+):[0-9A-Fa-f]+:[0-9A-Fa-f]+:([0-9A-Fa-f]+):([^:/]+):([^:/]*):([^:/]+):$"
)

TASK_PROGRESS_PATTERNS = [
    # migrate / move disk / full clone / import:
    # "mirror-scsi0: transferred 1.4 GiB of 60.0 GiB (2.41%) in 5s"
    re.compile(
        r"(?:(?P<label>[\w.-]+): )?transferred (?P<done>.+?) of (?P<total>.+?)"
        r" \((?P<pct>\d+(?:\.\d+)?)%\)"
    ),
    # vzdump: "INFO:  45% (18.0 GiB of 40.0 GiB) in 2m 3s, read: ..."
    re.compile(r"INFO:\s+(?P<pct>\d+(?:\.\d+)?)% \((?P<done>.+?) of (?P<total>.+?)\)"),
    # qmrestore (vma): "progress 45% (read 123 bytes, duration 10 sec)"
    re.compile(r"progress (?P<pct>\d+(?:\.\d+)?)% \("),
]

# Running tasks whose logs are tailed for progress. An allowlist, because
# long-lived tasks such as console proxies would otherwise cost a log read
# on every poll for nothing.
PROGRESS_TASK_TYPES = {
    "qmigrate",
    "vzmigrate",
    "qmclone",
    "vzclone",
    "qmmove",
    "move_volume",
    "qmcreate",
    "qmconfig",
    "vzdump",
    "qmrestore",
    "vzrestore",
    "download",
    "imgcopy",
}

_task_progress_cache = {}  # upid -> {"offset": int, "progress": dict | None}
_task_progress_lock = threading.Lock()

_JOB_STATUS = {
    "queued": "queued",
    "running": "running",
    "completed": "ok",
    "failed": "failed",
}


def parse_task_progress(line):
    """Return {"percent", "text"} for a progress line of a task log, else None."""
    for pattern in TASK_PROGRESS_PATTERNS:
        m = pattern.search(line)
        if not m:
            continue
        g = m.groupdict()
        pct = float(g["pct"])
        text = f"{pct:.2f}%"
        if g.get("done"):
            text = f"{g['done']} of {g['total']} ({text})"
        if g.get("label"):
            text = f"{g['label']}: {text}"
        return {"percent": pct, "text": text}
    return None


def _last_progress(lines):
    for line in reversed(lines):
        progress = parse_task_progress(line)
        if progress:
            return progress
    return None


def running_task_progress(proxmox, node, upid, page=5000, max_pages=10):
    """Read the log lines added since the last call and return the latest progress.

    Offsets are cached per UPID so a long migration log is read once, not on
    every poll.
    """
    with _task_progress_lock:
        entry = _task_progress_cache.setdefault(upid, {"offset": 0, "progress": None})
        offset = entry["offset"]
    progress = None
    for _ in range(max_pages):
        lines = proxmox.nodes(node).tasks(upid).log.get(start=offset, limit=page)
        new = [l for l in (lines or []) if l.get("n", 0) > offset]
        for item in new:
            offset = item["n"]
            parsed = parse_task_progress(item.get("t") or "")
            if parsed:
                progress = parsed
        if len(lines or []) < page:
            break
    with _task_progress_lock:
        entry["offset"] = offset
        if progress:
            entry["progress"] = progress
        return entry["progress"]


def _prune_progress_cache(keep):
    with _task_progress_lock:
        for upid in list(_task_progress_cache):
            if upid not in keep:
                del _task_progress_cache[upid]


def _parse_upid(upid):
    m = _UPID_RE.match(upid or "")
    if not m:
        return None
    node, start_hex, task_type, task_id, user = m.groups()
    return {
        "upid": upid,
        "node": node,
        "starttime": int(start_hex, 16),
        "type": task_type,
        "id": task_id,
        "user": user,
    }


def _exit_state(exitstatus):
    exitstatus = exitstatus or ""
    if exitstatus == "OK":
        return "ok"
    if exitstatus.startswith("WARNINGS"):
        return "warning"
    return "failed"


def _pve_status(task):
    if not task.get("endtime"):
        return "running"
    return _exit_state(task.get("status"))


def _pve_item(task, progress=None, status=None):
    task_id = str(task.get("id") or "")
    task_type = task.get("type") or ""
    is_guest = task_type.startswith(("qm", "vz"))
    return {
        "id": task.get("upid"),
        "source": "pve",
        "type": task_type,
        "title": None,
        "node": task.get("node"),
        "vmid": task_id if is_guest and task_id.isdigit() else None,
        "target": task_id or None,
        "user": task.get("user"),
        "status": status or _pve_status(task),
        "status_text": task.get("status") or ("" if task.get("endtime") else "running"),
        "progress": round(progress["percent"]) if progress else None,
        "current_step": progress["text"] if progress else "",
        "started_at": task.get("starttime"),
        "ended_at": task.get("endtime"),
        "children": [],
    }


def _iso_to_epoch(value):
    if not value:
        return None
    try:
        return int(datetime.fromisoformat(value).timestamp())
    except (TypeError, ValueError):
        return None


def _job_item(job, children):
    result = job.get("result") if isinstance(job.get("result"), dict) else {}
    params = job.get("params") if isinstance(job.get("params"), dict) else {}
    vmid = result.get("vmid") or params.get("target_vmid") or params.get("vmid")
    return {
        "id": job["id"],
        "source": "proxui",
        "type": job["type"],
        "title": job["description"],
        "node": result.get("node") or params.get("node") or params.get("target_node"),
        "vmid": str(vmid) if vmid else None,
        "target": None,
        "user": None,
        "status": _JOB_STATUS.get(job["status"], job["status"]),
        "status_text": job["status"],
        "progress": job.get("progress"),
        "current_step": job.get("current_step") or "",
        "started_at": _iso_to_epoch(job.get("started_at"))
        or _iso_to_epoch(job.get("created_at")),
        "ended_at": _iso_to_epoch(job.get("completed_at")),
        "children": children,
    }


def _child_item(ref, pve_by_upid):
    task = pve_by_upid.get(ref["upid"])
    if task:
        return _pve_item(task)
    parsed = _parse_upid(ref["upid"]) or {"upid": ref["upid"], "node": ref["node"]}
    # Not in the recent cluster list: status is only known on the detail page.
    return _pve_item(parsed, status="unknown")


def _activity_connection():
    if not proxmox_nodes:
        return None
    return get_proxmox_connection(next(iter(proxmox_nodes)), auto_renew=True)


@app.route("/api/activity")
def api_activity():
    """Native Proxmox tasks and ProxUI jobs as one list, newest first.

    Tasks a job started are nested under it rather than listed twice.
    """
    limit = max(1, min(request.args.get("limit", 50, type=int), 500))
    jobs = job_queue.get_all_jobs(limit=limit)

    pve_tasks, error = [], None
    proxmox = _activity_connection()
    if proxmox:
        try:
            pve_tasks = proxmox.cluster.tasks.get() or []
        except Exception as e:
            error = f"Failed to retrieve Proxmox tasks: {e}"
    else:
        error = "No Proxmox connections available"

    pve_by_upid = {t["upid"]: t for t in pve_tasks if t.get("upid")}
    child_upids = {ref["upid"] for job in jobs for ref in job.get("upids", [])}

    items = [
        _job_item(job, [_child_item(ref, pve_by_upid) for ref in job["upids"]])
        for job in jobs
    ]
    tailed = set()
    for task in pve_tasks:
        upid = task.get("upid")
        if not upid or upid in child_upids:
            continue
        progress = None
        if not task.get("endtime") and task.get("type") in PROGRESS_TASK_TYPES:
            tailed.add(upid)
            try:
                progress = running_task_progress(proxmox, task.get("node"), upid)
            except Exception as e:
                print(f"Error reading task log {upid}: {e}")
        items.append(_pve_item(task, progress))
    _prune_progress_cache(tailed)

    items.sort(key=lambda i: i["started_at"] or 0, reverse=True)
    return jsonify({"items": items[:limit], "error": error})


def _read_task_log(proxmox, node, upid, page=5000, max_lines=20000):
    lines, offset = [], 0
    while True:
        chunk = proxmox.nodes(node).tasks(upid).log.get(start=offset, limit=page)
        chunk = [l for l in (chunk or []) if l.get("n", 0) > offset]
        if not chunk:
            break
        lines.extend(l.get("t", "") for l in chunk)
        offset = chunk[-1]["n"]
        if len(chunk) < page:
            break
    truncated = len(lines) > max_lines
    return lines[-max_lines:], truncated


def _task_detail(upid):
    parsed = _parse_upid(upid)
    if not parsed:
        return None
    node = parsed["node"]
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        raise RuntimeError("No Proxmox connection available")

    status = proxmox.nodes(node).tasks(upid).status.get()
    task = dict(parsed)
    task.update({k: v for k, v in status.items() if k in ("type", "id", "user")})
    # tasks/{upid}/status has no end time; the cluster list does for recent tasks.
    try:
        listed = next(
            (t for t in proxmox.cluster.tasks.get() if t.get("upid") == upid), None
        )
    except Exception:
        listed = None
    running = status.get("status") == "running"
    if listed:
        task.update(listed)
        state = None
    elif running:
        state = "running"
    else:
        task["status"] = status.get("exitstatus") or ""
        state = _exit_state(task["status"])

    log, truncated = _read_task_log(proxmox, node, upid)
    item = _pve_item(task, _last_progress(log) if running else None, status=state)
    item["log"] = log
    item["log_truncated"] = truncated
    return item


@app.route("/api/activity/<path:item_id>")
def api_activity_item(item_id):
    """One activity item: a Proxmox task with its full log, or a ProxUI job
    with its steps and child tasks."""
    if item_id.startswith("UPID:"):
        try:
            item = _task_detail(item_id)
        except Exception as e:
            return jsonify({"error": f"Failed to load task: {e}"}), 500
        if not item:
            return jsonify({"error": "Invalid task ID"}), 400
        return jsonify(item)

    job = job_queue.get_job(item_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    pve_by_upid = {}
    if job["upids"]:
        proxmox = _activity_connection()
        try:
            if proxmox:
                pve_by_upid = {
                    t["upid"]: t for t in proxmox.cluster.tasks.get() if t.get("upid")
                }
        except Exception as e:
            print(f"Error getting cluster tasks: {e}")
    item = _job_item(job, [_child_item(ref, pve_by_upid) for ref in job["upids"]])
    item.update(
        steps=job["steps"],
        error=job["error"],
        result=job["result"],
        created_at=_iso_to_epoch(job.get("created_at")),
    )
    return jsonify(item)


@app.route("/api/activity/<path:item_id>", methods=["DELETE"])
def api_stop_task(item_id):
    """Ask Proxmox to stop a running task. ProxUI jobs can't be stopped."""
    parsed = _parse_upid(item_id)
    if not parsed:
        return jsonify({"error": "Only Proxmox tasks can be stopped"}), 400
    node = parsed["node"]
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "No Proxmox connection available"}), 404
    try:
        proxmox.nodes(node).tasks(item_id).delete()
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({"success": True, "message": "Stop requested"})


@app.route("/tasks/<path:item_id>")
def task_detail(item_id):
    """Detail page for a Proxmox task (UPID) or a ProxUI job (job ID)."""
    return render_template("task_detail.html", item_id=item_id)


# =============================================================================
# Cloud Template Creation with Background Jobs
# =============================================================================


def wait_for_task(proxmox, node, task_upid, job_id, timeout=600, poll_interval=3):
    """Wait for a Proxmox task to complete, updating job progress"""
    if job_id and isinstance(task_upid, str):
        job_queue.add_upid(job_id, node, task_upid)
    waited = 0
    while waited < timeout:
        try:
            task_status = proxmox.nodes(node).tasks(task_upid).status.get()
            status = task_status.get("status")
            if status == "stopped":
                exitstatus = task_status.get("exitstatus", "")
                if exitstatus == "OK":
                    return {"success": True}
                else:
                    return {"success": False, "error": f"Task failed: {exitstatus}"}
        except Exception as e:
            job_queue.add_step(job_id, f"Error checking task status: {e}")

        time.sleep(poll_interval)
        waited += poll_interval

    return {"success": False, "error": "Task timed out"}


def wait_for_vm_unlock(proxmox, node, vmid, job_id, timeout=120, poll_interval=2):
    """Wait until a VM carries no ``lock`` in its status.

    Proxmox holds a 'create' lock for a moment after the create task returns, and
    the next config write is rejected with "VM is locked (create)" while it does.
    """
    waited = 0
    last_lock = None
    while waited < timeout:
        try:
            status = proxmox.nodes(node).qemu(vmid).status.current.get()
            lock = status.get("lock", "")
            if not lock:
                return {"success": True}
            if lock != last_lock:
                last_lock = lock
                job_queue.add_step(job_id, f"Waiting for VM lock to clear ({lock})...")
        except Exception as e:
            job_queue.add_step(job_id, f"Error checking VM lock: {e}")

        time.sleep(poll_interval)
        waited += poll_interval

    return {
        "success": False,
        "error": f"VM {vmid} still locked ({last_lock}) after {timeout}s",
    }


def _boot_disk_key(config):
    """Key of the disk a guest boots from, or None."""
    disks = [
        key
        for key, value in config.items()
        if re.match(r"^(scsi|virtio|sata|ide)\d+$", key)
        and "media=cdrom" not in str(value)
        and "cloudinit" not in str(value)
    ]
    boot = str(config.get("boot", ""))
    order = boot[len("order=") :].split(";") if boot.startswith("order=") else []
    for key in order + [config.get("bootdisk")]:
        if key in disks:
            return key
    return min(disks, default=None)


def _disk_size_gb(value):
    """Size in GiB from a disk config string such as 'tank:vm-1-disk-0,size=2252M'."""
    match = re.search(r"(?:^|,)size=(\d+(?:\.\d+)?)([KMGT]?)", str(value))
    if not match:
        return None
    divisor = {"": 1024**3, "K": 1024**2, "M": 1024, "G": 1, "T": 1 / 1024}
    return float(match.group(1)) / divisor[match.group(2)]


def _clone_override_params(config, overrides):
    """Config changes that apply the Create form's overrides to a clone."""
    keys = ("cores", "sockets", "memory", "cpu")
    params = {k: overrides[k] for k in keys if k in overrides}
    bridge, vlan = overrides.get("bridge"), overrides.get("vlan")
    if bridge or vlan:
        # Keep the model, MAC and options; only change what was asked for.
        net0 = config.get("net0") or f"virtio,bridge={bridge or 'vmbr0'}"
        if bridge:
            net0 = re.sub(r"bridge=[^,]+", f"bridge={bridge}", net0)
        if vlan:
            net0 = re.sub(r",tag=\d+", "", net0) + f",tag={vlan}"
        params["net0"] = net0
    return params


def run_clone_job(
    job_id,
    source_node,
    target_node,
    target_vmid,
    task_upid,
    agent_enabled,
    overrides=None,
    vm_type="qemu",
):
    """Background job tracking a VM clone: wait for the disk clone task (which
    Proxmox files under the source node), then apply post-clone configuration
    (the guest-agent toggle) on the target once its lock is released.
    """
    job_queue.set_running(job_id)
    job_queue.add_step(job_id, "Cloning disk…")
    job_queue.update_job(job_id, progress=10)

    try:
        proxmox = get_proxmox_connection(source_node, auto_renew=True)
        if not proxmox:
            job_queue.set_failed(job_id, "Failed to connect to source node")
            return

        # The clone task lives on the source node.
        result = wait_for_task(
            proxmox, source_node, task_upid, job_id, timeout=7200, poll_interval=5
        )
        if not result.get("success"):
            job_queue.set_failed(job_id, result.get("error", "Clone task failed"))
            return

        job_queue.add_step(job_id, "Disk clone finished")
        job_queue.update_job(job_id, progress=80)

        # Containers have no guest agent to configure.
        if vm_type == "lxc":
            job_queue.set_completed(
                job_id, result={"vmid": target_vmid, "node": target_node}
            )
            return

        # Configuring phase: apply the guest-agent toggle and any overrides on
        # the target, preserving extra agent options the clone inherited.
        job_queue.add_step(job_id, "Applying configuration…")
        conn = get_proxmox_connection(target_node, auto_renew=True) or proxmox
        unlocked = wait_for_vm_unlock(conn, target_node, target_vmid, job_id)
        if not unlocked["success"]:
            job_queue.set_failed(job_id, unlocked["error"])
            return
        guest = conn.nodes(target_node).qemu(target_vmid)
        try:
            cfg = guest.config.get()
        except Exception:
            # Without the config, overrides would rewrite net0 blindly.
            if overrides:
                raise
            cfg = {}
        extra = [p for p in str(cfg.get("agent", "")).split(",")[1:] if p.strip()]
        flag = "1" if agent_enabled else "0"
        agent_val = ",".join([flag] + extra) if extra else flag
        guest.config.put(
            agent=agent_val, **_clone_override_params(cfg, overrides or {})
        )

        disk_size = (overrides or {}).get("disk_size")
        if disk_size:
            disk = _boot_disk_key(cfg)
            current = _disk_size_gb(cfg[disk]) if disk else None
            if not disk:
                job_queue.add_step(job_id, "No disk found to resize")
            elif current and disk_size <= current:
                job_queue.add_step(
                    job_id, f"Disk {disk} is already {current:g} GB, not resized"
                )
            else:
                job_queue.add_step(job_id, f"Resizing {disk} to {disk_size} GB…")
                task = guest.resize.put(disk=disk, size=f"{disk_size}G")
                # Newer PVE runs the resize as a task; starting must wait for it.
                if isinstance(task, str) and task.startswith("UPID:"):
                    wait_for_task(conn, target_node, task, job_id)

        if (overrides or {}).get("start"):
            job_queue.add_step(job_id, "Starting VM…")
            guest.status.start.post()

        job_queue.set_completed(
            job_id, result={"vmid": target_vmid, "node": target_node}
        )
    except Exception as e:
        job_queue.set_failed(job_id, str(e))


# LVM/ZFS/RBD can't hold 'import' volumes; only file-based storages can.
IMPORT_CAPABLE_STORAGE_TYPES = {"dir", "nfs", "cifs", "cephfs", "btrfs"}


def _enable_import_content(proxmox, node, storages, preferred, job_id):
    """Add 'import' to the content types of a file-based storage on `node`.

    Tries the target storage first, then 'local', then any other candidate.
    Returns the storage name it enabled, or None.
    """
    candidates = [
        s
        for s in storages
        if s.get("active", 0) == 1 and s.get("type") in IMPORT_CAPABLE_STORAGE_TYPES
    ]
    candidates.sort(
        key=lambda s: (s.get("storage") != preferred, s.get("storage") != "local")
    )
    for s in candidates:
        name = s.get("storage")
        content = [c for c in (s.get("content") or "").split(",") if c]
        joined = ",".join(content + ["import"])
        try:
            proxmox.storage(name).put(content=joined)
        except Exception as api_err:
            try:
                rc, out, err = _ssh_run_root(
                    node,
                    f"pvesm set {shlex.quote(name)} --content {shlex.quote(joined)}",
                )
            except Exception:
                rc, out, err = 1, "", ""
            if rc != 0:
                job_queue.add_step(
                    job_id,
                    f"Could not enable 'import' on '{name}': {(err or out or str(api_err))[-200:].strip()}",
                )
                continue
        job_queue.add_step(job_id, f"Enabled 'import' content type on storage '{name}'")
        return name
    return None


def run_cloud_template_job(job_id, node, params):
    """Background job to create a cloud template via Proxmox API"""
    job_queue.set_running(job_id)

    try:
        # Get connection
        proxmox = get_proxmox_connection(node, auto_renew=True)
        if not proxmox:
            job_queue.set_failed(job_id, "Failed to connect to node")
            return

        image_id = params["image_id"]
        image_info = CLOUD_IMAGES[image_id]
        image_url = image_info["url"]
        if not is_allowed_download_url(image_url):
            job_queue.set_failed(job_id, "Cloud image URL must be http:// or https://")
            return

        image_filename_original = filename_from_url(image_url)

        # Normalize filename extension for Proxmox import
        # Cloud images with .img extension are typically qcow2 format
        # Proxmox download-url API requires proper extension for 'import' content type
        if image_filename_original.endswith(".img"):
            image_filename = image_filename_original[:-4] + ".qcow2"
        elif not any(
            image_filename_original.endswith(ext) for ext in [".qcow2", ".raw", ".vmdk"]
        ):
            # Add .qcow2 extension if no recognized extension
            image_filename = image_filename_original + ".qcow2"
        else:
            image_filename = image_filename_original

        if not is_safe_download_filename(
            image_filename, (".img", ".qcow2", ".raw", ".vmdk")
        ):
            job_queue.set_failed(job_id, "Cloud image filename is invalid")
            return

        storage = params["storage"]
        vmid = params["vmid"]
        name = params["name"]
        cores = params["cores"]
        memory = params["memory"]
        disk_size = params["disk_size"]
        bridge = params["bridge"]
        ci_user = params.get("ci_user", "")
        ci_password = params.get("ci_password", "")
        ci_sshkeys = params.get("ci_sshkeys", "")
        ip_config = params.get("ip_config", "ip=dhcp,ip6=auto")

        # Step 1: Find storage for downloading (needs 'import' or 'images' content type)
        job_queue.add_step(job_id, "Finding storage for image download...")
        job_queue.update_job(job_id, progress=5)

        storages = proxmox.nodes(node).storage.get()
        download_storage = None
        download_content_type = None

        # Priority: 1) storage with 'import' content, 2) target storage if it supports images
        for s in storages:
            if s.get("active", 0) != 1:
                continue
            content = s.get("content", "").split(",")

            # Check for 'import' content type (Proxmox 8.1+)
            if "import" in content:
                download_storage = s.get("storage")
                download_content_type = "import"
                break

        if not download_storage:
            job_queue.add_step(
                job_id,
                "No storage has the 'import' content type; trying to enable it...",
            )
            download_storage = _enable_import_content(
                proxmox, node, storages, storage, job_id
            )
            download_content_type = "import"

        if not download_storage:
            job_queue.set_failed(
                job_id,
                "No storage with the 'import' content type, and it could not be enabled "
                "on any file-based storage (dir/nfs/cifs/cephfs/btrfs). Enable it under "
                "Datacenter > Storage > <storage> > Content, or run "
                "'pvesm set local --content <existing>,import'. Proxmox 8.2+ required.",
            )
            return

        job_queue.add_step(
            job_id,
            f"Using storage '{download_storage}' for download (content type: {download_content_type})",
        )

        # Step 2: Check if image already exists and handle according to cache mode
        job_queue.add_step(job_id, f"Checking for existing image: {image_filename}...")
        job_queue.update_job(job_id, progress=10)

        image_volid = f"{download_storage}:{download_content_type}/{image_filename}"
        image_exists = False
        skip_download = False

        try:
            # Check if image already exists in storage
            storage_content = (
                proxmox.nodes(node).storage(download_storage).content.get()
            )
            for item in storage_content:
                if item.get("volid") == image_volid:
                    image_exists = True
                    break
        except Exception as e:
            job_queue.add_step(
                job_id, f"Warning: Could not check existing content: {e}"
            )

        if image_exists:
            if CLOUD_IMAGE_CACHE_MODE == "REUSE":
                job_queue.add_step(
                    job_id,
                    "Image already exists, reusing cached file (CLOUD_IMAGE_CACHE=REUSE)",
                )
                skip_download = True
            else:
                # OVERWRITE mode - delete existing file first
                job_queue.add_step(
                    job_id,
                    "Image exists, deleting for fresh download (CLOUD_IMAGE_CACHE=OVERWRITE)",
                )
                try:
                    proxmox.nodes(node).storage(download_storage).content(
                        image_volid
                    ).delete()
                    job_queue.add_step(job_id, "Existing image deleted")
                except Exception as e:
                    job_queue.set_failed(
                        job_id,
                        f"Failed to delete existing image: {e}. Try setting CLOUD_IMAGE_CACHE=REUSE",
                    )
                    return

        if not skip_download:
            # Download cloud image to the storage
            job_queue.add_step(job_id, f"Downloading cloud image: {image_filename}...")

            try:
                download_task = (
                    proxmox.nodes(node)
                    .storage(download_storage)("download-url")
                    .post(
                        content=download_content_type,
                        filename=image_filename,
                        url=image_url,
                    )
                )
                job_queue.add_step(job_id, f"Download task started: {download_task}")
            except Exception as e:
                error_str = str(e).lower()
                if "import" in error_str or "content" in error_str:
                    job_queue.set_failed(
                        job_id,
                        f"Storage does not support 'import' content type. Proxmox 8.1+ required. Error: {e}",
                    )
                else:
                    job_queue.set_failed(job_id, f"Failed to start download: {e}")
                return

            # Wait for download to complete
            job_queue.add_step(
                job_id,
                "Waiting for download to complete (this may take several minutes)...",
            )
            result = wait_for_task(
                proxmox, node, download_task, job_id, timeout=900
            )  # 15 min timeout
            if not result["success"]:
                job_queue.set_failed(job_id, result["error"])
                return

        job_queue.add_step(job_id, "Download completed successfully")
        job_queue.update_job(job_id, progress=40)

        # Step 3: Create VM
        job_queue.add_step(job_id, f"Creating VM {vmid}...")

        vm_config = {
            "vmid": vmid,
            "name": name,
            "memory": memory,
            "cores": cores,
            "ostype": image_info.get("os_type", "l26"),
            "scsihw": "virtio-scsi-pci",
            "net0": f"virtio,bridge={bridge}",
            "serial0": "socket",  # Keep serial console for troubleshooting
            "vga": "qxl",  # SPICE display
            "agent": "enabled=1",
        }
        if params.get("bios") == "ovmf":
            vm_config["bios"] = "ovmf"
            vm_config["machine"] = OVMF_MACHINE
            vm_config["efidisk0"] = efidisk_spec(storage, params.get("secure_boot"))

        try:
            create_task = proxmox.nodes(node).qemu.create(**vm_config)
            if create_task:
                result = wait_for_task(
                    proxmox, node, create_task, job_id, timeout=300, poll_interval=2
                )
                if not result["success"]:
                    job_queue.set_failed(job_id, f"VM create failed: {result['error']}")
                    return
            job_queue.add_step(job_id, f"VM {vmid} created")
        except Exception as e:
            job_queue.set_failed(job_id, f"Failed to create VM: {e}")
            return

        # The 'create' lock can outlive the create task; the disk import below is
        # rejected with "VM is locked (create)" while it is held.
        result = wait_for_vm_unlock(proxmox, node, vmid, job_id)
        if not result["success"]:
            job_queue.set_failed(job_id, result["error"])
            return

        job_queue.update_job(job_id, progress=50)

        # Step 4: Import disk using import-from parameter
        job_queue.add_step(job_id, "Importing disk from cloud image...")

        # The downloaded image is at: {storage}:import/{filename}
        import_path = f"{download_storage}:{download_content_type}/{image_filename}"
        job_queue.add_step(job_id, f"Import path: {import_path}")

        try:
            # Use POST (async) instead of PUT (sync) for disk import - this is a slow operation
            import_task = (
                proxmox.nodes(node)
                .qemu(vmid)
                .config.post(scsi0=f"{storage}:0,import-from={import_path}")
            )
            job_queue.add_step(job_id, f"Disk import task started: {import_task}")

            # Wait for import task to complete (can take several minutes for large images)
            if import_task:
                result = wait_for_task(proxmox, node, import_task, job_id, timeout=600)
                if not result["success"]:
                    job_queue.set_failed(
                        job_id, f"Disk import failed: {result['error']}"
                    )
                    return
            else:
                result = wait_for_vm_unlock(proxmox, node, vmid, job_id, timeout=600)
                if not result["success"]:
                    job_queue.set_failed(job_id, result["error"])
                    return
            job_queue.add_step(job_id, "Disk imported successfully")
        except Exception as e:
            job_queue.set_failed(job_id, f"Failed to import disk: {e}")
            return

        job_queue.update_job(job_id, progress=65)

        # Step 5: Configure boot disk (simple config change, PUT is fine)
        job_queue.add_step(job_id, "Configuring boot settings...")
        try:
            proxmox.nodes(node).qemu(vmid).config.put(
                boot="order=scsi0", bootdisk="scsi0"
            )
        except Exception as e:
            job_queue.add_step(job_id, f"Boot config warning: {e}")

        job_queue.update_job(job_id, progress=70)

        # Step 6: Add cloud-init drive (uses storage allocation, use async POST)
        job_queue.add_step(job_id, "Adding cloud-init drive...")
        try:
            cloudinit_task = (
                proxmox.nodes(node).qemu(vmid).config.post(ide2=f"{storage}:cloudinit")
            )
            job_queue.add_step(job_id, f"Cloud-init drive task: {cloudinit_task}")
            result = wait_for_task(proxmox, node, cloudinit_task, job_id, timeout=120)
            if not result["success"]:
                job_queue.add_step(
                    job_id, f"Cloud-init drive warning: {result['error']}"
                )
        except Exception as e:
            job_queue.add_step(job_id, f"Cloud-init drive warning: {e}")

        job_queue.update_job(job_id, progress=75)

        # Step 7: Configure cloud-init settings
        job_queue.add_step(job_id, "Configuring cloud-init...")
        ci_config = {"ipconfig0": ip_config}
        if ci_user:
            ci_config["ciuser"] = ci_user
        if ci_password:
            ci_config["cipassword"] = ci_password
        if ci_sshkeys:
            # SSH keys need to be URL-encoded
            import urllib.parse

            ci_config["sshkeys"] = urllib.parse.quote(ci_sshkeys, safe="")

        try:
            proxmox.nodes(node).qemu(vmid).config.put(**ci_config)
        except Exception as e:
            job_queue.add_step(job_id, f"Cloud-init config warning: {e}")

        job_queue.update_job(job_id, progress=80)

        # Step 8: Resize disk (storage operation, but resize endpoint only supports PUT)
        # Using retry mechanism since this can be slow
        job_queue.add_step(job_id, f"Resizing disk to {disk_size}...")
        try:

            def do_disk_resize():
                return (
                    proxmox.nodes(node)
                    .qemu(vmid)
                    .resize.put(disk="scsi0", size=disk_size)
                )

            retry_on_timeout(
                do_disk_resize,
                max_attempts=5,
                base_delay=3,
                job_id=job_id,
                job_queue_ref=job_queue,
                operation_name="disk resize",
            )
            job_queue.add_step(job_id, "Disk resized successfully")
        except Exception as e:
            job_queue.add_step(job_id, f"Disk resize warning: {e}")

        job_queue.update_job(job_id, progress=90)

        # Step 9: Convert to template (already async POST)
        job_queue.add_step(job_id, "Converting VM to template...")
        try:
            template_task = proxmox.nodes(node).qemu(vmid).template.post()
            if template_task:
                job_queue.add_step(job_id, f"Template conversion task: {template_task}")
                result = wait_for_task(
                    proxmox, node, template_task, job_id, timeout=120
                )
                if not result["success"]:
                    job_queue.add_step(
                        job_id, f"Template conversion warning: {result['error']}"
                    )
                else:
                    job_queue.add_step(job_id, "VM converted to template")
            else:
                job_queue.add_step(job_id, "VM converted to template")
        except Exception as e:
            job_queue.add_step(job_id, f"Template conversion warning: {e}")

        job_queue.update_job(job_id, progress=95)

        # Step 10: Cleanup - delete the downloaded image (unless using cached image in REUSE mode)
        if skip_download and CLOUD_IMAGE_CACHE_MODE == "REUSE":
            job_queue.add_step(
                job_id,
                "Keeping cached image for future use (CLOUD_IMAGE_CACHE=REUSE)",
            )
        else:
            job_queue.add_step(job_id, "Cleaning up temporary files...")
            try:
                # Delete the downloaded image file
                content_id = (
                    f"{download_storage}:{download_content_type}/{image_filename}"
                )

                def do_cleanup():
                    proxmox.nodes(node).storage(download_storage).content(
                        content_id
                    ).delete()

                retry_on_timeout(
                    do_cleanup,
                    job_id=job_id,
                    job_queue_ref=job_queue,
                    operation_name="cleanup",
                )
                job_queue.add_step(job_id, "Temporary image deleted")
            except Exception as e:
                job_queue.add_step(
                    job_id,
                    f"Cleanup warning: {e} (you may want to manually delete {image_filename} from {download_storage})",
                )

        # Done!
        job_queue.set_completed(
            job_id,
            {
                "vmid": vmid,
                "name": name,
                "node": node,
            },
        )

    except Exception as e:
        job_queue.set_failed(job_id, str(e))


@app.route("/api/node/<node>/create-cloud-template", methods=["POST"])
def api_create_cloud_template(node):
    """API endpoint to create a VM template from a cloud image (background job)"""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        # Required parameters
        image_id = data.get("image_id")
        storage = data.get("storage")

        if not image_id or not storage:
            return (
                jsonify({"error": "Missing required parameters: image_id, storage"}),
                400,
            )

        if image_id not in CLOUD_IMAGES:
            return jsonify({"error": f"Unknown cloud image: {image_id}"}), 400

        # Get next VMID if not provided
        vmid = data.get("vmid")
        if not vmid:
            try:
                vmid = proxmox.cluster.nextid.get()
            except Exception:
                return jsonify({"error": "Failed to get next available VMID"}), 500

        vmid = int(vmid)

        bios = data.get("bios", "seabios")
        if bios not in VM_BIOS_TYPES:
            return jsonify({"error": f"Invalid BIOS type: {bios}"}), 400
        if bios not in cloud_image_firmware(CLOUD_IMAGES[image_id]):
            return (
                jsonify({"error": f"Cloud image {image_id} cannot boot with {bios}"}),
                400,
            )

        # Prepare job parameters
        params = {
            "image_id": image_id,
            "storage": storage,
            "vmid": vmid,
            "name": data.get("name", f"{image_id}-template"),
            "cores": int(data.get("cores", 2)),
            "memory": int(data.get("memory", 2048)),
            "disk_size": data.get("disk_size", "10G"),
            "bridge": data.get("bridge", "vmbr0"),
            "ci_user": data.get("ci_user", ""),
            "ci_password": data.get("ci_password", ""),
            "ci_sshkeys": data.get("ci_sshkeys", ""),
            "ip_config": data.get("ip_config", "ip=dhcp,ip6=auto"),
            "bios": bios,
            "secure_boot": bool(data.get("secure_boot")),
        }

        # Create job
        job_id = job_queue.create_job(
            job_type="create_cloud_template",
            description=f"Create template '{params['name']}' on {node}",
            params=params,
        )

        # Start background thread
        thread = threading.Thread(
            target=run_cloud_template_job, args=(job_id, node, params), daemon=True
        )
        thread.start()

        return jsonify(
            {
                "success": True,
                "message": "Template creation job started",
                "job_id": job_id,
                "vmid": vmid,
            }
        )

    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─── LXC Advanced Configuration Routes ───────────────────────────────────────


@app.route("/api/vm/<node>/<vmid>/lxc/features", methods=["GET", "PUT"])
def api_lxc_features(node, vmid):
    """Get or update LXC container feature flags (nesting, keyctl, fuse, mount, mknod)."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        config = proxmox.nodes(node).lxc(vmid).config.get()
        status = proxmox.nodes(node).lxc(vmid).status.current.get()
        is_running = status.get("status") == "running"

        if request.method == "GET":
            features_str = config.get("features", "")
            can_write = check_lxc_write_permission(proxmox, vmid, node)
            backup_key = f"{node}:{vmid}"
            backup = lxc_config_backups.get(backup_key)
            return jsonify(
                {
                    "features": parse_lxc_features(features_str),
                    "features_raw": features_str,
                    "running": is_running,
                    "can_write": can_write,
                    "has_backup": backup is not None,
                    "backup_timestamp": backup["timestamp"] if backup else None,
                }
            )

        # PUT — update features
        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        _backup_lxc_config(node, vmid, config)

        new_features_str = serialize_lxc_features(data.get("features", {}))
        params = {}
        if new_features_str:
            params["features"] = new_features_str
        else:
            params["delete"] = "features"

        proxmox.nodes(node).lxc(vmid).config.put(**params)

        msg = "Features updated."
        if is_running:
            msg += " Restart the container for changes to take effect."

        return jsonify(
            {
                "success": True,
                "message": msg,
                "features_raw": new_features_str,
                "restart_required": is_running,
            }
        )

    except Exception as e:
        traceback.print_exc()
        return _proxmox_error_response(e)


@app.route("/api/vm/<node>/<vmid>/lxc/config-snapshot", methods=["GET"])
def api_lxc_config_snapshot(node, vmid):
    """Return the last config snapshot taken before a write for this container."""
    backup_key = f"{node}:{vmid}"
    backup = lxc_config_backups.get(backup_key)
    if not backup:
        return jsonify({"error": "No snapshot available"}), 404
    return jsonify(
        {
            "timestamp": backup["timestamp"],
            "features": backup.get("features", ""),
        }
    )


@app.route("/api/vm/<node>/<vmid>/lxc/config-restore", methods=["POST"])
def api_lxc_config_restore(node, vmid):
    """Restore all LXC advanced config keys from the pre-write snapshot."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    backup_key = f"{node}:{vmid}"
    backup = lxc_config_backups.get(backup_key)
    if not backup:
        return jsonify({"error": "No snapshot available"}), 404

    try:
        current_config = proxmox.nodes(node).lxc(vmid).config.get()
        backup_config = backup["config"]
        _restore_advanced_keys(proxmox, node, vmid, backup_config, current_config)
        del lxc_config_backups[backup_key]

        return jsonify(
            {
                "success": True,
                "message": f"Config restored to snapshot from {backup['timestamp']}.",
                "features_raw": backup_config.get("features", ""),
            }
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/vm/<node>/<vmid>/lxc/devices", methods=["GET", "POST"])
def api_lxc_devices(node, vmid):
    """List or add device passthrough entries for an LXC container."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        config = proxmox.nodes(node).lxc(vmid).config.get()
        status = proxmox.nodes(node).lxc(vmid).status.current.get()
        is_running = status.get("status") == "running"
        pve_ver = get_pve_version_tuple(node)
        supports_dev_n = pve_ver >= (8, 2, 0)

        if request.method == "GET":
            # Enumerate dev[n] entries (PVE 8.2+)
            devices = []
            dev_pattern = re.compile(r"^dev(\d+)$")
            for key in sorted(config):
                m = dev_pattern.match(key)
                if m:
                    parsed = parse_lxc_dev(config[key])
                    parsed["key"] = key
                    parsed["type"] = "dev_n"
                    devices.append(parsed)

            # Enumerate lxc[n] raw entries (PVE < 8.2 or manual)
            legacy = []
            lxc_pattern = re.compile(r"^lxc(\d+)$")
            for key in sorted(config):
                if lxc_pattern.match(key):
                    raw = str(config[key])
                    if "lxc.cgroup2.devices.allow" in raw or "lxc.mount.entry" in raw:
                        legacy.append({"key": key, "raw": raw})

            can_write = check_lxc_write_permission(proxmox, vmid, node)
            return jsonify(
                {
                    "devices": devices,
                    "legacy_devices": legacy,
                    "pve_version": ".".join(str(x) for x in pve_ver),
                    "pve_supports_dev_n": supports_dev_n,
                    "running": is_running,
                    "can_write": can_write,
                }
            )

        # POST — add a device
        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        if is_running:
            return (
                jsonify(
                    {
                        "error": "Container must be stopped before adding devices.",
                        "stop_required": True,
                    }
                ),
                409,
            )

        device_path = (data.get("path") or "").strip()
        if not device_path:
            return jsonify({"error": "Device path is required"}), 400

        _backup_lxc_config(node, vmid, config)

        if supports_dev_n:
            idx = _next_key_index(config, "dev")
            dev_value = serialize_lxc_dev(
                {
                    "path": device_path,
                    "uid": data.get("uid") or None,
                    "gid": data.get("gid") or None,
                    "mode": data.get("mode") or None,
                }
            )
            proxmox.nodes(node).lxc(vmid).config.put(**{f"dev{idx}": dev_value})
            return jsonify(
                {
                    "success": True,
                    "message": f"Device {device_path} added as dev{idx}.",
                    "key": f"dev{idx}",
                }
            )
        else:
            # PVE < 8.2: write cgroup2 allow + mount.entry via lxc[n] raw keys
            cgroup_info = KNOWN_LXC_DEVICE_CGROUPS.get(device_path)
            major = data.get("major")
            minor = data.get("minor")
            dev_type = data.get("dev_type", "c")

            if cgroup_info:
                dev_type, major, minor = cgroup_info
            elif major is None or minor is None:
                return (
                    jsonify(
                        {
                            "error": (
                                "PVE < 8.2 requires cgroup major:minor for unknown devices. "
                                "Provide major, minor, dev_type fields."
                            )
                        }
                    ),
                    400,
                )

            idx0 = _next_key_index(config, "lxc")
            # Container path strips leading /dev/ prefix
            ct_path = device_path.lstrip("/")
            params = {
                f"lxc{idx0}": f"lxc.cgroup2.devices.allow = {dev_type} {major}:{minor} rwm",
                f"lxc{idx0 + 1}": (
                    f"lxc.mount.entry = {device_path} {ct_path} "
                    "none bind,optional,create=file"
                ),
            }
            proxmox.nodes(node).lxc(vmid).config.put(**params)
            return jsonify(
                {
                    "success": True,
                    "message": f"Device {device_path} added via cgroup2 (PVE < 8.2 mode).",
                    "key": f"lxc{idx0}",
                }
            )

    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/vm/<node>/<vmid>/lxc/devices/<key>", methods=["DELETE"])
def api_lxc_device_delete(node, vmid, key):
    """Remove a device passthrough entry by config key."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        config = proxmox.nodes(node).lxc(vmid).config.get()
        status = proxmox.nodes(node).lxc(vmid).status.current.get()

        if status.get("status") == "running":
            return (
                jsonify(
                    {
                        "error": "Container must be stopped before removing devices.",
                        "stop_required": True,
                    }
                ),
                409,
            )

        if key not in config:
            return jsonify({"error": f"Key '{key}' not found in container config"}), 404

        _backup_lxc_config(node, vmid, config)

        # For lxc[n] mount.entry lines, also remove the paired cgroup2 allow line
        delete_keys = [key]
        lxc_pattern = re.compile(r"^lxc\d+$")
        if lxc_pattern.match(key) and "lxc.mount.entry" in str(config.get(key, "")):
            mount_val = str(config[key])
            # Find the cgroup2 allow line that was written alongside this entry
            for k, v in config.items():
                if (
                    k != key
                    and lxc_pattern.match(k)
                    and "lxc.cgroup2.devices.allow" in str(v)
                ):
                    # Heuristic: assume cgroup2 allow directly precedes this mount.entry
                    # (they are always written as a pair)
                    # A more robust check would track pairs by index proximity
                    try:
                        if abs(int(key[3:]) - int(k[3:])) == 1:
                            delete_keys.append(k)
                    except ValueError:
                        pass

        proxmox.nodes(node).lxc(vmid).config.put(delete=",".join(delete_keys))
        return jsonify({"success": True, "message": f"Device entry {key} removed."})

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/vm/<node>/<vmid>/lxc/mounts", methods=["GET", "POST"])
def api_lxc_mounts(node, vmid):
    """List or add bind mount entries (mp[n]) for an LXC container."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        config = proxmox.nodes(node).lxc(vmid).config.get()
        status = proxmox.nodes(node).lxc(vmid).status.current.get()
        is_running = status.get("status") == "running"

        if request.method == "GET":
            mounts = []
            mp_pattern = re.compile(r"^mp(\d+)$")
            for key in sorted(config):
                if mp_pattern.match(key) and is_lxc_bind_mount(config[key]):
                    parsed = parse_lxc_mp(config[key])
                    parsed["key"] = key
                    mounts.append(parsed)
            can_write = check_lxc_write_permission(proxmox, vmid, node)
            is_root = _check_is_root(node)
            return jsonify(
                {
                    "mounts": mounts,
                    "running": is_running,
                    "can_write": can_write,
                    "is_root": is_root,
                }
            )

        # POST — add a bind mount
        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        if is_running:
            return (
                jsonify(
                    {
                        "error": "Container must be stopped before adding mounts.",
                        "stop_required": True,
                    }
                ),
                409,
            )

        host_path = (data.get("host_path") or "").strip()
        mp = (data.get("mp") or "").strip()
        if not host_path or not mp:
            return (
                jsonify({"error": "host_path and mp (container path) are required"}),
                400,
            )
        if not host_path.startswith("/"):
            return (
                jsonify(
                    {"error": "host_path must be an absolute path starting with /"}
                ),
                400,
            )

        _backup_lxc_config(node, vmid, config)

        idx = _next_key_index(config, "mp")
        mp_value = serialize_lxc_mp(
            {
                "host_path": host_path,
                "mp": mp,
                "ro": "1" if data.get("ro") else "0",
                "backup": "1" if data.get("backup") else "0",
            }
        )
        if not _check_is_root(node):
            return (
                jsonify(
                    {
                        "error": "Proxmox only allows root@pam to add bind mounts via API. "
                        "Connect as root@pam to use this feature."
                    }
                ),
                403,
            )

        proxmox.nodes(node).lxc(vmid).config.put(**{f"mp{idx}": mp_value})
        return jsonify(
            {
                "success": True,
                "message": f"Mount {host_path} → {mp} added as mp{idx}.",
                "key": f"mp{idx}",
            }
        )

    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/vm/<node>/<vmid>/lxc/mounts/<key>", methods=["DELETE"])
def api_lxc_mount_delete(node, vmid, key):
    """Remove a bind mount entry by config key."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        config = proxmox.nodes(node).lxc(vmid).config.get()
        status = proxmox.nodes(node).lxc(vmid).status.current.get()

        if status.get("status") == "running":
            return (
                jsonify(
                    {
                        "error": "Container must be stopped before removing mounts.",
                        "stop_required": True,
                    }
                ),
                409,
            )

        if key not in config:
            return jsonify({"error": f"Key '{key}' not found in container config"}), 404

        _backup_lxc_config(node, vmid, config)
        proxmox.nodes(node).lxc(vmid).config.put(delete=key)
        return jsonify({"success": True, "message": f"Mount {key} removed."})

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/vm/<node>/<vmid>/lxc/idmap", methods=["GET", "POST"])
def api_lxc_idmap(node, vmid):
    """List or add lxc.idmap entries for an LXC container."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        config = proxmox.nodes(node).lxc(vmid).config.get()
        status = proxmox.nodes(node).lxc(vmid).status.current.get()
        is_running = status.get("status") == "running"

        if request.method == "GET":
            idmaps = collect_lxc_idmaps(config)
            can_write = check_lxc_write_permission(proxmox, vmid, node)
            backup = lxc_config_backups.get(f"{node}:{vmid}")
            return jsonify(
                {
                    "idmaps": idmaps,
                    "running": is_running,
                    "can_write": can_write,
                    "has_backup": backup is not None,
                }
            )

        # POST — add an idmap entry
        data = request.get_json()
        if not data:
            return jsonify({"error": "No data provided"}), 400

        if is_running:
            return (
                jsonify(
                    {
                        "error": "Container must be stopped before modifying idmap.",
                        "stop_required": True,
                    }
                ),
                409,
            )

        id_type = data.get("type", "").strip()
        if id_type not in ("u", "g"):
            return jsonify({"error": "type must be 'u' (UID) or 'g' (GID)"}), 400

        try:
            ct_id = int(data["ct_id"])
            host_id = int(data["host_id"])
            count = int(data["count"])
        except (KeyError, ValueError, TypeError):
            return jsonify({"error": "ct_id, host_id, count must be integers"}), 400

        _backup_lxc_config(node, vmid, config)

        idx = _next_key_index(config, "lxc")
        raw_value = serialize_lxc_idmap_line(
            {"type": id_type, "ct_id": ct_id, "host_id": host_id, "count": count}
        )
        proxmox.nodes(node).lxc(vmid).config.put(**{f"lxc{idx}": raw_value})

        return jsonify(
            {
                "success": True,
                "message": f"idmap entry added: {raw_value}",
                "key": f"lxc{idx}",
                "raw": raw_value,
            }
        )

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/vm/<node>/<vmid>/lxc/idmap/<key>", methods=["DELETE"])
def api_lxc_idmap_delete(node, vmid, key):
    """Remove a specific lxc.idmap entry by config key."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        config = proxmox.nodes(node).lxc(vmid).config.get()
        status = proxmox.nodes(node).lxc(vmid).status.current.get()

        if status.get("status") == "running":
            return (
                jsonify(
                    {
                        "error": "Container must be stopped before removing idmap.",
                        "stop_required": True,
                    }
                ),
                409,
            )

        if key not in config:
            return jsonify({"error": f"Key '{key}' not found in container config"}), 404
        if "lxc.idmap" not in str(config[key]):
            return jsonify({"error": f"Key '{key}' is not an idmap entry"}), 400

        _backup_lxc_config(node, vmid, config)
        proxmox.nodes(node).lxc(vmid).config.put(delete=key)
        return jsonify({"success": True, "message": f"idmap entry {key} removed."})

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/lxc-profiles", methods=["GET"])
def api_lxc_profiles():
    """Return all available LXC config profiles."""
    profiles = [
        {"id": pid, **{k: v for k, v in p.items()}} for pid, p in LXC_PROFILES.items()
    ]
    return jsonify({"profiles": profiles})


@app.route("/api/vm/<node>/<vmid>/lxc/profile-diff/<profile_id>", methods=["GET"])
def api_lxc_profile_diff(node, vmid, profile_id):
    """Compute the diff of applying a profile to the current container config."""
    if profile_id not in LXC_PROFILES:
        return jsonify({"error": f"Profile '{profile_id}' not found"}), 404

    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        config = proxmox.nodes(node).lxc(vmid).config.get()
        status = proxmox.nodes(node).lxc(vmid).status.current.get()
        profile = LXC_PROFILES[profile_id]
        diff = compute_profile_diff(profile, config)
        diff["running"] = status.get("status") == "running"
        diff["profile"] = {"id": profile_id, **profile}
        diff["pve_supports_dev_n"] = get_pve_version_tuple(node) >= (8, 2, 0)
        return jsonify(diff)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/vm/<node>/<vmid>/lxc/profile-apply/<profile_id>", methods=["POST"])
def api_lxc_profile_apply(node, vmid, profile_id):
    """Apply a profile to an LXC container (additive — never removes existing config)."""
    if profile_id not in LXC_PROFILES:
        return jsonify({"error": f"Profile '{profile_id}' not found"}), 404

    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        config = proxmox.nodes(node).lxc(vmid).config.get()
        status = proxmox.nodes(node).lxc(vmid).status.current.get()
        is_running = status.get("status") == "running"
        profile = LXC_PROFILES[profile_id]
        diff = compute_profile_diff(profile, config)

        if not diff["changes_needed"]:
            return jsonify(
                {
                    "success": True,
                    "message": "Profile already fully applied — nothing to change.",
                }
            )

        if is_running and diff["devices_require_stop"]:
            return (
                jsonify(
                    {
                        "error": "Container must be stopped before applying device passthrough from this profile.",
                        "stop_required": True,
                    }
                ),
                409,
            )

        _backup_lxc_config(node, vmid, config)

        params = {}
        applied = []

        # Merge features (additive)
        if diff["features_to_add"]:
            current_features = parse_lxc_features(config.get("features", ""))
            for f in diff["features_to_add"]:
                k = f.split("=")[0]
                current_features[k] = "1"
            params["features"] = serialize_lxc_features(current_features)
            applied.append(f"features: {', '.join(diff['features_to_add'])}")

        # Add devices (additive, PVE 8.2+ only)
        pve_ver = get_pve_version_tuple(node)
        if diff["devices_to_add"]:
            if pve_ver < (8, 2, 0):
                return (
                    jsonify(
                        {"error": "Device passthrough requires PVE 8.2+ (dev[n] API)."}
                    ),
                    400,
                )
            working_config = dict(config)
            working_config.update(params)
            for dev in diff["devices_to_add"]:
                idx = _next_key_index(working_config, "dev")
                dev_val = serialize_lxc_dev(
                    {
                        "path": dev["path"],
                        "uid": dev.get("uid") or None,
                        "gid": dev.get("gid") or None,
                    }
                )
                key = f"dev{idx}"
                params[key] = dev_val
                working_config[key] = dev_val
                applied.append(f"{key}: {dev_val}")

        if params:
            proxmox.nodes(node).lxc(vmid).config.put(**params)

        msg = f"Profile '{profile['name']}' applied: {'; '.join(applied)}."
        if is_running and diff["features_to_add"]:
            msg += " Restart to activate feature changes."

        return jsonify({"success": True, "message": msg, "applied": applied})

    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─── End LXC Advanced Routes ──────────────────────────────────────────────────


@app.errorhandler(404)
def not_found(error):
    return render_template("404.html"), 404


# ---------------------------------------------------------------------------
# Cloud-init helpers
# ---------------------------------------------------------------------------

# ───────────────────────────────────────────────────────────────────────────
# SSH / key management for snippet writes
#
# Proxmox has no API to upload snippets, so writing a custom cloud-init snippet
# to a node requires filesystem access. When ProxUI runs remotely we reach the
# node over SSH (Tier 2) or, if port 22 is blocked, the node Shell / termproxy
# over 8006 (Tier 3). ProxUI uses its own generated ed25519 key, installed once
# into root's cluster-shared authorized_keys.
# ───────────────────────────────────────────────────────────────────────────

_SSH_DIR = os.path.join(os.path.dirname(CONFIG_FILE_PATH), "ssh")
_SSH_KEY_PATH = os.path.join(_SSH_DIR, "proxui_ed25519")
_SSH_KEY_PUB_PATH = _SSH_KEY_PATH + ".pub"


class SnippetWriteError(Exception):
    """Raised when a snippet cannot be written to the node's storage."""


def _get_paramiko():
    """Lazy paramiko import; returns the module or None if not installed."""
    try:
        import paramiko

        return paramiko
    except ImportError:
        return None


def _ssh_key_comment() -> str:
    """Identifiable comment for ProxUI's public key, e.g. proxui-snippet@host-2026-07-11."""
    try:
        host = socket.gethostname() or "proxui"
    except Exception:
        host = "proxui"
    return f"proxui-snippet@{host}-{datetime.now().strftime('%Y-%m-%d')}"


def _ensure_ssh_key() -> tuple[str, str]:
    """Generate ProxUI's ed25519 keypair if missing. Returns (private_path, public_line).

    Uses the `cryptography` backend (a paramiko dependency) since
    paramiko.Ed25519Key has no generate() helper.
    """
    os.makedirs(_SSH_DIR, exist_ok=True)
    try:
        os.chmod(_SSH_DIR, 0o700)
    except OSError:
        pass
    if not os.path.exists(_SSH_KEY_PATH):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519

        priv = ed25519.Ed25519PrivateKey.generate()
        priv_bytes = priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.OpenSSH,
            encryption_algorithm=serialization.NoEncryption(),
        )
        pub_b64 = (
            priv.public_key()
            .public_bytes(
                encoding=serialization.Encoding.OpenSSH,
                format=serialization.PublicFormat.OpenSSH,
            )
            .decode()
        )
        pub_line = f"{pub_b64} {_ssh_key_comment()}"
        # Write private key with restrictive perms before writing anything else.
        fd = os.open(_SSH_KEY_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(priv_bytes)
        with open(_SSH_KEY_PUB_PATH, "w") as f:
            f.write(pub_line + "\n")

    with open(_SSH_KEY_PUB_PATH) as f:
        return _SSH_KEY_PATH, f.read().strip()


def _ssh_public_key() -> str | None:
    """Return the public key line if the key exists, else None (without generating)."""
    try:
        with open(_SSH_KEY_PUB_PATH) as f:
            return f.read().strip()
    except OSError:
        return None


def _ssh_target_for_node(node: str) -> tuple[str | None, bool]:
    """Return (host, verify_ssl) to reach a node. Uses the configured API host.

    Writing to the cluster-shared pmxcfs storage only requires reaching any one
    node, so the configured host is sufficient even with a single API endpoint.
    """
    meta = connection_metadata.get(node) or {}
    return meta.get("host"), meta.get("verify_ssl", True)


def _ssh_connect_root(node: str, timeout: int = 20, host: str | None = None):
    """Open a paramiko SSHClient to `node` as root using ProxUI's key.

    `host` overrides the address to connect to — needed for node-specific
    commands (e.g. `pct exec`) since connection_metadata maps discovered nodes
    to the configured API endpoint, not their own address. Caller must close it.
    """
    paramiko = _get_paramiko()
    if not paramiko:
        raise SnippetWriteError("paramiko is not installed (pip install paramiko).")
    if host is None:
        host, _ = _ssh_target_for_node(node)
    if not host:
        raise SnippetWriteError(f"No connection host known for node '{node}'.")
    if not os.path.exists(_SSH_KEY_PATH):
        raise SnippetWriteError("ProxUI SSH key is not set up yet.")

    pkey = paramiko.Ed25519Key.from_private_key_file(_SSH_KEY_PATH)
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.WarningPolicy())
    client.connect(
        hostname=host,
        port=22,
        username="root",
        pkey=pkey,
        timeout=timeout,
        banner_timeout=timeout,
        auth_timeout=timeout,
        allow_agent=False,
        look_for_keys=False,
    )
    return client


def _ssh_connect_root_password(node: str, password: str, timeout: int = 20):
    """Open a paramiko SSHClient to `node` as root using a password (for provisioning)."""
    paramiko = _get_paramiko()
    if not paramiko:
        raise SnippetWriteError("paramiko is not installed (pip install paramiko).")
    host, _ = _ssh_target_for_node(node)
    if not host:
        raise SnippetWriteError(f"No connection host known for node '{node}'.")
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.WarningPolicy())
    try:
        client.connect(
            hostname=host,
            port=22,
            username="root",
            password=password,
            timeout=timeout,
            banner_timeout=timeout,
            auth_timeout=timeout,
            allow_agent=False,
            look_for_keys=False,
        )
    except paramiko.AuthenticationException:
        raise SnippetWriteError("SSH login as root failed — check root's password.")
    return client


def _sftp_write_file(node: str, remote_path: str, content: str) -> None:
    """Write `content` to `remote_path` on `node` via SFTP as root, creating parent dirs."""
    client = _ssh_connect_root(node)
    try:
        sftp = client.open_sftp()
        # Ensure parent directories exist (mkdir -p semantics).
        parent = os.path.dirname(remote_path)
        parts = [p for p in parent.split("/") if p]
        cur = ""
        for p in parts:
            cur += "/" + p
            try:
                sftp.stat(cur)
            except IOError:
                try:
                    sftp.mkdir(cur)
                except IOError:
                    pass  # concurrent create or perms handled by the write below
        with sftp.open(remote_path, "w") as wf:
            wf.write(content)
    finally:
        client.close()


def _sftp_read_file(node: str, remote_path: str) -> str:
    """Read a file from `node` via SFTP as root. Raises on failure."""
    client = _ssh_connect_root(node)
    try:
        sftp = client.open_sftp()
        with sftp.open(remote_path, "r") as rf:
            return rf.read().decode("utf-8", errors="replace")
    finally:
        client.close()


def _ssh_run_root(
    node: str,
    command: str,
    timeout: int = 30,
    stdin_data: str | None = None,
    host: str | None = None,
) -> tuple[int, str, str]:
    """Run a command on `node` as root via SSH. Returns (exit_code, stdout, stderr).

    If stdin_data is given it is written to the command's stdin (e.g. to feed
    `chpasswd`) so secrets never appear on the command line. `host` overrides the
    address (needed for node-specific commands — see _ssh_connect_root).
    """
    client = _ssh_connect_root(node, timeout=timeout, host=host)
    try:
        stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
        if stdin_data is not None:
            stdin.write(stdin_data)
            stdin.flush()
            try:
                stdin.channel.shutdown_write()
            except Exception:
                pass
        rc = stdout.channel.recv_exit_status()
        out = stdout.read().decode("utf-8", errors="replace")
        err = stderr.read().decode("utf-8", errors="replace")
        return rc, out, err
    finally:
        client.close()


def _ssh_port_open(node: str, timeout: float = 4.0, host: str | None = None) -> bool:
    """Quick TCP check for SSH (port 22) reachability. `host` overrides the address."""
    if host is None:
        host, _ = _ssh_target_for_node(node)
    if not host:
        return False
    try:
        with socket.create_connection((host, 22), timeout=timeout):
            return True
    except OSError:
        return False


# ───────────────────────────────────────────────────────────────────────────
# termproxy (node Shell over 8006) — Tier-3 fallback and key provisioning.
#
# The node Shell gives a root PTY over the API port, so it works even when SSH
# (port 22) is blocked. It requires the Sys.Console privilege and password auth
# (an API token cannot open a console session). We drive the PTY by base64ing
# the payload and echoing a unique sentinel with the exit code, so we can tell
# when a command finished and whether it succeeded despite the noisy terminal.
# ───────────────────────────────────────────────────────────────────────────


def _pve_login_ticket(node: str) -> tuple[str, str, str, bool]:
    """Return (host, PVEAuthCookie ticket, CSRF token, verify_ssl) for a node.

    Requires username/password auth; raises SnippetWriteError otherwise.
    """
    meta = connection_metadata.get(node) or {}
    host = meta.get("host")
    user = meta.get("user")
    password = meta.get("password")
    verify = meta.get("verify_ssl", True)
    if not host:
        raise SnippetWriteError(f"No connection host known for node '{node}'.")
    if not password:
        raise SnippetWriteError(
            "The node Shell (termproxy) needs username/password auth — an API "
            "token can't open a console session."
        )
    r = requests.post(
        f"https://{host}:8006/api2/json/access/ticket",
        data={"username": user, "password": password},
        verify=verify,
        timeout=15,
    )
    r.raise_for_status()
    d = r.json()["data"]
    return host, d["ticket"], d["CSRFPreventionToken"], verify


class _TermSession:
    """A driven root PTY over a Proxmox termproxy websocket."""

    def __init__(self, ws):
        self.ws = ws

    def _send_input(self, data: str) -> None:
        self.ws.send(f"0:{len(data.encode('utf-8'))}:{data}")

    def _drain_until(self, patterns: list, timeout: int = 8) -> tuple[int, str]:
        """Read until any regex in `patterns` matches. Returns (index, buffer); -1 if none."""
        compiled = [re.compile(p) for p in patterns]
        buf = ""
        deadline = time.time() + timeout
        try:
            self.ws.settimeout(min(timeout, 4))
        except Exception:
            pass
        while time.time() < deadline:
            try:
                c = self.ws.recv()
            except websocket.WebSocketTimeoutException:
                for i, rx in enumerate(compiled):
                    if rx.search(buf):
                        return i, buf
                continue
            except Exception:
                break
            if isinstance(c, (bytes, bytearray)):
                c = c.decode("utf-8", errors="replace")
            buf += c
            for i, rx in enumerate(compiled):
                if rx.search(buf):
                    return i, buf
        return -1, buf

    def _login(self, os_user: str, os_password: str) -> None:
        """Drive an interactive `login:` prompt with OS credentials."""
        self._send_input(f"{os_user}\n")
        idx, _ = self._drain_until([r"[Pp]assword:\s*$"], timeout=8)
        if idx != 0:
            raise SnippetWriteError(
                "termproxy: no password prompt after sending username."
            )
        self._send_input(f"{os_password}\n")
        # Success → shell prompt; failure → 'Login incorrect' then another 'login:'.
        idx, buf = self._drain_until(
            [r"[#$]\s*$", r"[Ll]ogin incorrect", r"login:\s*$"], timeout=12
        )
        if idx != 0:
            raise SnippetWriteError(
                "termproxy: OS login failed (check the root password)."
            )

    def run(self, command: str, timeout: int = 45) -> tuple[int, str]:
        """Run a shell command, return (exit_code, captured_output)."""
        marker = f"__PROXUI_{uuid.uuid4().hex}__"
        # The echoed command contains `marker "$?"`; only the real output line
        # contains `marker:<digits>`, so the regex won't match the echo.
        self._send_input(f"{command}; printf '%s:%s\\n' {marker} \"$?\"\n")
        pat = re.compile(re.escape(marker) + r":(\d+)")
        buf = ""
        deadline = time.time() + timeout
        try:
            self.ws.settimeout(min(timeout, 10))
        except Exception:
            pass
        while time.time() < deadline:
            try:
                chunk = self.ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            except Exception:
                break
            if isinstance(chunk, (bytes, bytearray)):
                chunk = chunk.decode("utf-8", errors="replace")
            if not chunk:
                continue
            buf += chunk
            m = pat.search(buf)
            if m:
                return int(m.group(1)), buf
        raise SnippetWriteError("termproxy: command timed out")

    def write_file(self, remote_path: str, content: str) -> None:
        """Write content to remote_path by streaming base64 through the PTY."""
        b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
        tmp = f"/tmp/proxui-snip-{uuid.uuid4().hex}.b64"
        qdir = shlex.quote(os.path.dirname(remote_path) or "/")
        qfile = shlex.quote(remote_path)
        qtmp = shlex.quote(tmp)
        rc, out = self.run(f"mkdir -p {qdir} && : > {qtmp}")
        if rc != 0:
            raise SnippetWriteError(
                f"termproxy: could not prepare {qdir} ({out[-200:].strip()})"
            )
        # Append base64 in PTY-safe chunks (well under the ~4 KB line limit).
        for i in range(0, len(b64), 1024):
            chunk = b64[i : i + 1024]
            rc, out = self.run(f"printf '%s' {shlex.quote(chunk)} >> {qtmp}")
            if rc != 0:
                raise SnippetWriteError(
                    f"termproxy: chunk write failed ({out[-200:].strip()})"
                )
        rc, out = self.run(f"base64 -d {qtmp} > {qfile} && rm -f {qtmp}")
        if rc != 0:
            raise SnippetWriteError(
                f"termproxy: writing {remote_path} failed ({out[-200:].strip()})"
            )

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


def _is_root_pam(node: str) -> bool:
    """True if the API connection for this node authenticates as root@pam."""
    meta = connection_metadata.get(node) or {}
    return (meta.get("user") or "") == "root@pam"


def _termproxy_open(
    node: str, os_password: str | None = None, timeout: int = 20
) -> _TermSession:
    """Open a root shell on `node` via termproxy over 8006.

    root@pam gets a passwordless root shell. Any other API user hits an
    interactive OS `login:` prompt, which we drive as root using `os_password`
    (root's OS password). Raises SnippetWriteError with an actionable message.
    """
    from urllib.parse import quote_plus

    host, login_ticket, csrf, verify = _pve_login_ticket(node)
    r = requests.post(
        f"https://{host}:8006/api2/json/nodes/{node}/termproxy",
        headers={
            "CSRFPreventionToken": csrf,
            "Cookie": f"PVEAuthCookie={login_ticket}",
        },
        verify=verify,
        timeout=timeout,
    )
    if r.status_code == 403:
        raise SnippetWriteError(
            "The node Shell was denied — the API user needs the 'Sys.Console' "
            "privilege on this node to open a console session."
        )
    r.raise_for_status()
    d = r.json()["data"]
    port, vncticket, tuser = d["port"], d["ticket"], d["user"]

    url = (
        f"wss://{host}:8006/api2/json/nodes/{node}/vncwebsocket"
        f"?port={port}&vncticket={quote_plus(vncticket)}"
    )
    sslopt = {} if verify else {"cert_reqs": ssl.CERT_NONE, "check_hostname": False}
    ws = websocket.create_connection(
        url,
        header=[f"Cookie: PVEAuthCookie={login_ticket}"],
        sslopt=sslopt,
        timeout=timeout,
    )
    ws.send(f"{tuser}:{vncticket}\n")
    first = ws.recv()
    if isinstance(first, (bytes, bytearray)):
        first = first.decode("utf-8", errors="replace")
    if not str(first).startswith("OK"):
        ws.close()
        raise SnippetWriteError(f"termproxy handshake rejected: {str(first)[:80]!r}")

    sess = _TermSession(ws)
    # Either a passwordless root shell (root@pam) or an interactive login prompt.
    idx, _buf = sess._drain_until([r"login:\s*$", r"[#$]\s*$"], timeout=8)
    if idx == 1:
        return sess  # already at a shell
    if idx == 0:
        pw = os_password
        if pw is None and _is_root_pam(node):
            pw = (connection_metadata.get(node) or {}).get("password")
        if not pw:
            sess.close()
            raise SnippetWriteError(
                "The node Shell opened an OS login prompt (your API user is not "
                "root@pam). Provide root's OS password to set up snippet access, "
                "or install ProxUI's key manually."
            )
        try:
            sess._login("root", pw)
        except SnippetWriteError:
            sess.close()
            raise
        return sess
    sess.close()
    raise SnippetWriteError(
        "termproxy: unexpected shell state (no login or shell prompt)."
    )


def _install_key_command(pub_line: str, replace: bool = False) -> str:
    """Idempotent shell to put ProxUI's pubkey in root's authorized_keys.

    replace=False (default): remove only *this* instance's own key (matched by
    its key material) before appending it, so re-running is idempotent while
    leaving other ProxUI instances' keys in place — multiple instances coexist.

    replace=True: remove every prior proxui-snippet@ key (all ProxUI instances)
    before adding this one, e.g. to clean up keys from decommissioned instances.
    """
    q = shlex.quote(pub_line)
    if replace:
        # Drop every ProxUI key regardless of which instance installed it.
        filter_cmd = "grep -v 'proxui-snippet@' /root/.ssh/authorized_keys"
    else:
        # Drop only our own key (by its unique key material), keep the rest.
        parts = pub_line.split()
        key_material = parts[1] if len(parts) >= 2 else pub_line
        filter_cmd = f"grep -vF {shlex.quote(key_material)} /root/.ssh/authorized_keys"
    return (
        "mkdir -p /root/.ssh && chmod 700 /root/.ssh && "
        "touch /root/.ssh/authorized_keys && "
        f"{filter_cmd} > /root/.ssh/.proxui_ak.tmp 2>/dev/null || true && "
        f"printf '%s\\n' {q} >> /root/.ssh/.proxui_ak.tmp && "
        "cat /root/.ssh/.proxui_ak.tmp > /root/.ssh/authorized_keys && "
        "rm -f /root/.ssh/.proxui_ak.tmp && chmod 600 /root/.ssh/authorized_keys && "
        "echo PROXUI_INSTALLED"
    )


def _provision_ssh_key(
    node: str, root_password: str | None = None, replace: bool = False
) -> dict:
    """Install ProxUI's public key into root's authorized_keys on `node`.

    Prefers SSH-as-root-with-password when port 22 is open; otherwise drives the
    node Shell (termproxy). Then verifies key-based SFTP works and detects whether
    root's authorized_keys is cluster-shared (pmxcfs). Returns a status dict.

    replace=True removes other ProxUI instances' keys too (see
    _install_key_command); the default preserves them.
    """
    _priv, pub = _ensure_ssh_key()
    install_cmd = _install_key_command(pub, replace=replace)

    if _ssh_port_open(node) and root_password:
        client = _ssh_connect_root_password(node, root_password)
        try:
            _in, out_s, err_s = client.exec_command(install_cmd, timeout=30)
            rc = out_s.channel.recv_exit_status()
            out = out_s.read().decode("utf-8", errors="replace")
            if rc != 0 or "PROXUI_INSTALLED" not in out:
                err = err_s.read().decode("utf-8", errors="replace")
                raise SnippetWriteError(
                    f"Key install failed: {(err or out)[-200:].strip()}"
                )
        finally:
            client.close()
        channel = "ssh-password"
    else:
        sess = _termproxy_open(node, os_password=root_password)
        try:
            rc, out = sess.run(install_cmd)
            if rc != 0 or "PROXUI_INSTALLED" not in out:
                raise SnippetWriteError(
                    f"Key install failed via node Shell: {out[-200:].strip()}"
                )
        finally:
            sess.close()
        channel = "termproxy"

    result = {
        "channel": channel,
        "sftp_ok": False,
        "shared_authorized_keys": False,
        "authorized_keys_path": "",
        "pubkey": pub,
    }
    # Verify key-based access works and inspect the authorized_keys target.
    if _ssh_port_open(node):
        try:
            rc, out, _err = _ssh_run_root(
                node, "readlink -f /root/.ssh/authorized_keys; echo PROXUI_SFTP_OK"
            )
            result["sftp_ok"] = "PROXUI_SFTP_OK" in out
            ak_path = next(
                (ln.strip() for ln in out.splitlines() if ln.startswith("/")), ""
            )
            result["authorized_keys_path"] = ak_path
            result["shared_authorized_keys"] = "/etc/pve/" in ak_path
        except Exception as e:
            result["verify_error"] = str(e)
    return result


# In-memory cache for snippet content (keyed by "node/vmid/type").
# Populated when ProxUI saves a snippet; used as fallback if filesystem
# access is unavailable.
_snippet_cache: dict = {}

# Persistent local store for snippet content. Proxmox has no REST endpoint to
# read snippet file contents back, and ProxUI usually runs on a different host
# than the nodes (so it can't read the storage path directly). We keep a copy
# of every snippet we write here so it can always be shown again after a
# restart, independent of node filesystem access or the in-memory cache.
_SNIPPET_STORE_DIR = os.path.join(os.path.dirname(CONFIG_FILE_PATH), "snippets")


def _snippet_store_path(node: str, storage: str, filename: str) -> str:
    safe = f"{node}__{storage}__{filename}".replace("/", "_").replace("..", "_")
    return os.path.join(_SNIPPET_STORE_DIR, safe)


def _store_snippet_local(node: str, storage: str, filename: str, content: str) -> None:
    try:
        os.makedirs(_SNIPPET_STORE_DIR, exist_ok=True)
        with open(_snippet_store_path(node, storage, filename), "w") as f:
            f.write(content)
    except OSError as exc:
        print(f"Warning: could not persist snippet locally: {exc}")


def _read_snippet_local(node: str, storage: str, filename: str) -> str | None:
    try:
        with open(_snippet_store_path(node, storage, filename)) as f:
            return f.read()
    except OSError:
        return None


_CLOUD_INIT_LIST_KEYS = frozenset(
    {
        "users",
        "packages",
        "runcmd",
        "bootcmd",
        "write_files",
        "ssh_authorized_keys",
        "groups",
        "fs_setup",
        "mounts",
        "cloud_config_modules",
        "cloud_final_modules",
        "cloud_init_modules",
    }
)
_CLOUD_INIT_BOOL_KEYS = frozenset(
    {
        "package_update",
        "package_upgrade",
        "package_reboot_if_required",
        "disable_root",
        "ssh_pwauth",
        "resize_rootfs",
        "manage_resolv_conf",
    }
)
_CLOUD_INIT_STR_KEYS = frozenset(
    {
        "hostname",
        "fqdn",
        "timezone",
        "locale",
        "final_message",
        "locale_configfile",
        "byobu_by_default",
        "merge_how",
    }
)
_CLOUD_INIT_DICT_KEYS = frozenset(
    {
        "apt",
        "yum_repos",
        "ntp",
        "power_state",
        "resolv_conf",
        "network",
        "ca_certs",
        "chpasswd",
        "puppet",
        "chef",
        "ansible",
        "datasource",
        "ssh_keys",
        "disk_setup",
        "snap",
        "keyboard",
        "growpart",
        "swap",
        "phone_home",
        "random_seed",
        "reporting",
        "output",
        "wireguard",
        "ubuntu_advantage",
        "landscape",
    }
)
_CLOUD_INIT_KNOWN = (
    _CLOUD_INIT_LIST_KEYS
    | _CLOUD_INIT_BOOL_KEYS
    | _CLOUD_INIT_STR_KEYS
    | _CLOUD_INIT_DICT_KEYS
    | {"manage_etc_hosts"}
)


_CRYPT_B64 = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def _sha512_crypt(password: str, salt: str | None = None, rounds: int = 5000) -> str:
    """Return a glibc-compatible SHA-512 crypt ($6$) hash.

    Implemented on hashlib because the stdlib `crypt` module is gone in
    Python 3.13; the format is what cloud-init's chpasswd `type: hash` expects.
    """
    if salt is None:
        salt = "".join(secrets.choice(_CRYPT_B64) for _ in range(16))
    pw = password.encode()
    s = salt.encode()[:16]

    b = hashlib.sha512(pw + s + pw).digest()
    ctx = hashlib.sha512(pw + s)
    ctx.update((b * (len(pw) // 64 + 1))[: len(pw)])
    n = len(pw)
    while n:
        ctx.update(b if n & 1 else pw)
        n >>= 1
    a = ctx.digest()

    dp = hashlib.sha512(pw * len(pw)).digest()
    p = (dp * (len(pw) // 64 + 1))[: len(pw)]
    ds = hashlib.sha512(s * (16 + a[0])).digest()
    sb = ds[: len(s)]

    c = a
    for i in range(rounds):
        h = hashlib.sha512(p if i & 1 else c)
        if i % 3:
            h.update(sb)
        if i % 7:
            h.update(p)
        h.update(c if i & 1 else p)
        c = h.digest()

    order = [(i * 22 % 63, (i * 22 + 21) % 63, (i * 22 + 42) % 63) for i in range(21)]
    out: list[str] = []
    for x, y, z in order:
        v = (c[x] << 16) | (c[y] << 8) | c[z]
        out.extend(_CRYPT_B64[(v >> (6 * k)) & 0x3F] for k in range(4))
    out.extend(_CRYPT_B64[(c[63] >> (6 * k)) & 0x3F] for k in range(2))

    prefix = "$6$" if rounds == 5000 else f"$6$rounds={rounds}$"
    return f"{prefix}{s.decode()}${''.join(out)}"


def _validate_cloud_init_yaml(content: str) -> tuple[list, list]:
    """Return (errors, warnings) for cloud-init YAML content."""
    errors: list = []
    warnings: list = []

    content = content.strip()
    if not content:
        errors.append("Content is empty.")
        return errors, warnings

    lines = content.splitlines()
    first = lines[0].strip()
    if first != "#cloud-config":
        if first.startswith("#"):
            warnings.append(f"First line is '{first}', expected '#cloud-config'.")
        else:
            errors.append("First line must be '#cloud-config'.")

    try:
        data = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        errors.append(f"YAML syntax error: {exc}")
        return errors, warnings

    if data is None:
        warnings.append("Config is effectively empty (only comment lines).")
        return errors, warnings

    if not isinstance(data, dict):
        errors.append(f"Top-level value must be a mapping, got {type(data).__name__}.")
        return errors, warnings

    for key, value in data.items():
        if key in _CLOUD_INIT_LIST_KEYS and not isinstance(value, list):
            errors.append(f"'{key}' must be a list, got {type(value).__name__}.")
        elif key in _CLOUD_INIT_BOOL_KEYS and not isinstance(value, bool):
            errors.append(f"'{key}' must be true/false, got {type(value).__name__}.")
        elif key in _CLOUD_INIT_STR_KEYS and not isinstance(value, str):
            errors.append(f"'{key}' must be a string, got {type(value).__name__}.")
        elif key in _CLOUD_INIT_DICT_KEYS and not isinstance(value, dict):
            errors.append(f"'{key}' must be a mapping, got {type(value).__name__}.")
        elif key not in _CLOUD_INIT_KNOWN:
            warnings.append(
                f"Unknown key '{key}' (may be valid for your cloud-init version)."
            )

    if "users" in data and isinstance(data["users"], list):
        for i, u in enumerate(data["users"]):
            if u == "default":
                continue
            if not isinstance(u, dict):
                errors.append(f"users[{i}] must be a mapping.")
            else:
                if "name" not in u:
                    errors.append(f"users[{i}] missing required 'name' field.")
                sk = u.get("ssh_authorized_keys")
                if sk is not None and not isinstance(sk, list):
                    errors.append(f"users[{i}].ssh_authorized_keys must be a list.")

    if "write_files" in data and isinstance(data["write_files"], list):
        for i, f in enumerate(data["write_files"]):
            if not isinstance(f, dict):
                errors.append(f"write_files[{i}] must be a mapping.")
            elif "path" not in f:
                errors.append(f"write_files[{i}] missing required 'path' field.")

    if "runcmd" in data and isinstance(data["runcmd"], list):
        for i, cmd in enumerate(data["runcmd"]):
            if not isinstance(cmd, (str, list)):
                errors.append(f"runcmd[{i}] must be a string or list of strings.")

    return errors, warnings


def _get_storage_path(node: str, storage: str) -> str | None:
    """Return the filesystem base path of a Proxmox storage, or None.

    Uses the configured `path` (dir storage) and falls back to the /mnt/pve/<name>
    convention for the network filesystem types that mount there.
    """
    try:
        proxmox = get_proxmox_connection(node, auto_renew=True)
        cfg = next(
            (s for s in proxmox.storage.get() if s.get("storage") == storage), {}
        )
        path = cfg.get("path", "")
        if path:
            return path
        if cfg.get("type") in ("nfs", "cifs", "cephfs", "glusterfs"):
            return f"/mnt/pve/{storage}"
        return None
    except Exception:
        return None


def _snippet_remote_path(node: str, storage: str, filename: str) -> str | None:
    """Return {storage_path}/snippets/{filename} for a node, or None if unknown."""
    base = _get_storage_path(node, storage)
    return os.path.join(base, "snippets", filename) if base else None


def _read_snippet(
    node: str, storage: str, filename: str, snippet_type: str = "user"
) -> str | None:
    """Read snippet content: node filesystem, SFTP, local store, then cache.

    SFTP is the authoritative remote source once ProxUI's key is installed; the
    local store is the fallback when the node is unreachable or after a restart
    (which clears the in-memory cache).
    """
    path = _get_storage_path(node, storage)
    if path:
        try:
            with open(os.path.join(path, "snippets", filename)) as f:
                return f.read()
        except OSError:
            pass
    # Remote read via SFTP (authoritative — reflects the file actually on the node).
    if os.path.exists(_SSH_KEY_PATH) and _ssh_port_open(node):
        remote = _snippet_remote_path(node, storage, filename)
        if remote:
            try:
                return _sftp_read_file(node, remote)
            except Exception:
                pass
    local = _read_snippet_local(node, storage, filename)
    if local is not None:
        return local
    return _snippet_cache.get(f"{node}/{storage}/{snippet_type}")


def _write_snippet(
    node: str, storage: str, filename: str, content: str, snippet_type: str = "user"
) -> str:
    """Write a snippet file to the storage's snippets/ directory. Returns the tier used.

    Proxmox has no REST API to upload snippets, so we place the file directly, in
    order of preference:
      1. local filesystem  — ProxUI runs on the node / storage is mounted
      2. SFTP as root       — remote, port 22 open, ProxUI key installed
      3. node Shell (root@pam) — remote, port 22 blocked, passwordless console
    The content is always kept in the local store first so nothing is lost, and a
    clear SnippetWriteError explains what to do if no channel works.
    """
    # Keep a copy no matter what happens next.
    _snippet_cache[f"{node}/{storage}/{snippet_type}"] = content
    _store_snippet_local(node, storage, filename, content)

    path = _get_storage_path(node, storage)
    remote_path = os.path.join(path, "snippets", filename) if path else None

    # Tier 1: local filesystem.
    if path:
        try:
            snippets_dir = os.path.join(path, "snippets")
            os.makedirs(snippets_dir, exist_ok=True)
            with open(os.path.join(snippets_dir, filename), "w") as f:
                f.write(content)
            return "local"
        except OSError:
            pass

    if not remote_path:
        raise SnippetWriteError(
            f"Storage '{storage}' on node '{node}' has no resolvable filesystem "
            f"path, so the snippet can't be written. Pick a directory/NFS/CephFS "
            f"storage. Your content is saved in ProxUI."
        )

    errors = []

    # Tier 2: SFTP as root with ProxUI's key.
    if os.path.exists(_SSH_KEY_PATH) and _ssh_port_open(node):
        try:
            _sftp_write_file(node, remote_path, content)
            return "sftp"
        except Exception as e:
            errors.append(f"SFTP: {e}")

    # Tier 3: node Shell (only usable without a prompt for root@pam here, since a
    # normal save has no OS password to offer).
    if _is_root_pam(node):
        try:
            sess = _termproxy_open(node)
            try:
                sess.write_file(remote_path, content)
            finally:
                sess.close()
            return "termproxy"
        except Exception as e:
            errors.append(f"node Shell: {e}")

    hint = (
        "Set up snippet access (install ProxUI's SSH key) from the Cloud-Init tab, "
        "or run ProxUI where it can reach the storage. Your content is saved in ProxUI."
    )
    detail = (" [" + "; ".join(errors) + "]") if errors else ""
    raise SnippetWriteError(
        f"Couldn't write the snippet to {remote_path} on node '{node}'.{detail} {hint}"
    )


def _parse_cicustom(cicustom: str) -> dict:
    """Parse 'user=local:snippets/f.yaml,network=...' into a dict."""
    result: dict = {}
    for part in (cicustom or "").split(","):
        part = part.strip()
        if "=" in part:
            k, _, v = part.partition("=")
            result[k.strip()] = v.strip()
    return result


def _build_cicustom(parts: dict) -> str:
    return ",".join(f"{k}={v}" for k, v in parts.items() if v)


# ---------------------------------------------------------------------------
# Cloud-init API routes
# ---------------------------------------------------------------------------


@app.route("/api/snippets/ssh/status")
def api_snippets_ssh_status():
    """Report ProxUI's SSH-key state for snippet writes."""
    pub = _ssh_public_key()
    node = request.args.get("node")
    resp = {
        "paramiko_available": _get_paramiko() is not None,
        "key_exists": pub is not None,
        "pubkey": pub or "",
        "comment": (pub.split()[-1] if pub and len(pub.split()) >= 3 else ""),
    }
    if node:
        resp["ssh_port_open"] = _ssh_port_open(node)
        resp["root_pam"] = _is_root_pam(node)
        # Does key-based SFTP already work?
        resp["sftp_ok"] = False
        if pub and resp["ssh_port_open"]:
            try:
                rc, out, _ = _ssh_run_root(node, "echo PROXUI_SFTP_OK")
                resp["sftp_ok"] = "PROXUI_SFTP_OK" in out
            except Exception:
                resp["sftp_ok"] = False
    return jsonify(resp)


@app.route("/api/snippets/ssh/setup", methods=["POST"])
def api_snippets_ssh_setup():
    """Generate (if needed) and install ProxUI's public key into root's authorized_keys.

    Body: { node, root_password?, replace? }. root_password is required unless
    the API user is root@pam (passwordless node Shell). replace=true also removes
    other ProxUI instances' keys; the default keeps them.
    """
    data = request.get_json() or {}
    node = data.get("node")
    root_password = data.get("root_password") or None
    replace = bool(data.get("replace"))
    if not node:
        return jsonify({"error": "node is required"}), 400
    if not get_proxmox_connection(node, auto_renew=True):
        return jsonify({"error": "Node not found"}), 404
    try:
        result = _provision_ssh_key(node, root_password=root_password, replace=replace)
        result["success"] = True
        result["message"] = (
            "SSH key installed. Snippet writes will use SFTP as root."
            if result.get("sftp_ok")
            else "SSH key installed (verification limited — port 22 may be closed)."
        )
        return jsonify(result)
    except SnippetWriteError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return _proxmox_error_response(e)


def _wait_apt_task(proxmox, node, upid, timeout=90, poll_interval=2):
    """Poll a Proxmox task (e.g. an apt index refresh) until it stops. Returns True on success."""
    waited = 0
    while waited < timeout:
        try:
            status = proxmox.nodes(node).tasks(upid).status.get()
            if status.get("status") == "stopped":
                return status.get("exitstatus") == "OK"
        except Exception:
            pass
        time.sleep(poll_interval)
        waited += poll_interval
    return False


def _node_address_from_connection(proxmox, node: str) -> str | None:
    """Return ``node``'s management address using a connection pinned by caller."""
    try:
        for entry in proxmox.cluster.status.get():
            if (
                entry.get("type") == "node"
                and entry.get("name") == node
                and entry.get("ip")
            ):
                return entry["ip"]
    except Exception:
        return None
    return None


@app.route("/api/node/<node>/apt/updates")
def api_node_apt_updates(node):
    """List pending apt updates for a node, optionally refreshing the index first."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    try:
        if request.args.get("refresh") == "1":
            upid = proxmox.nodes(node).apt.update.post()
            _wait_apt_task(proxmox, node, upid)
        updates = _dedupe_apt_updates(proxmox.nodes(node).apt.update.get())
        return jsonify({"updates": updates})
    except Exception as e:
        return _proxmox_error_response(e)


def _ssh_stream_command(client, job_id, cmd):
    """Run `cmd` on an open SSH client, streaming each stdout/stderr line into the
    job log as it arrives. Returns the command's exit status."""
    stdin, stdout, stderr = client.exec_command(f"bash -lc {shlex.quote(cmd)} 2>&1")
    stdin.close()
    for line in iter(stdout.readline, ""):
        line = line.rstrip("\n")
        if line:
            job_queue.add_step(job_id, line)
    return stdout.channel.recv_exit_status()


def _check_reboot_required(client):
    """Check an open-root SSH client's node for whether a reboot is needed.

    /var/run/reboot-required is only ever written by update-notifier-common's
    hook, which Proxmox hosts don't normally have installed — so a kernel
    upgrade there never creates the file. Cross-check the running kernel
    against the newest one actually installed (via /lib/modules), which works
    regardless of that package's presence. Returns (reboot_required, packages).
    """
    _, check_stdout, _ = client.exec_command(
        "test -f /var/run/reboot-required && echo YES || echo NO"
    )
    reboot_flag_file = (
        check_stdout.read().decode("utf-8", errors="replace").strip() == "YES"
    )

    _, kernel_stdout, _ = client.exec_command("uname -r")
    running_kernel = kernel_stdout.read().decode("utf-8", errors="replace").strip()

    _, latest_stdout, _ = client.exec_command(
        "ls -1 /lib/modules 2>/dev/null | sort -V | tail -n1"
    )
    latest_kernel = latest_stdout.read().decode("utf-8", errors="replace").strip()
    kernel_mismatch = bool(latest_kernel) and latest_kernel != running_kernel

    reboot_packages = []
    if reboot_flag_file:
        _, pkgs_stdout, _ = client.exec_command(
            "cat /var/run/reboot-required.pkgs 2>/dev/null"
        )
        reboot_packages = [
            p.strip()
            for p in pkgs_stdout.read().decode("utf-8", errors="replace").splitlines()
            if p.strip()
        ]
    if kernel_mismatch:
        reboot_packages.append(f"kernel ({running_kernel} -> {latest_kernel})")

    return (reboot_flag_file or kernel_mismatch), reboot_packages


# Last-known reboot-required status per node, so a full page reload of
# /maintenance reflects the result of the last check/upgrade instead of
# always coming up blank (the per-node SSH check is too slow to run on every
# page render, so it's only refreshed by an upgrade job or an explicit check).
_node_reboot_status = {}
_node_reboot_status_lock = threading.Lock()


def _set_node_reboot_status(node, reboot_required, reboot_packages):
    with _node_reboot_status_lock:
        _node_reboot_status[node] = {
            "reboot_required": reboot_required,
            "reboot_packages": reboot_packages,
        }


def _get_node_reboot_status(node):
    with _node_reboot_status_lock:
        return _node_reboot_status.get(
            node, {"reboot_required": False, "reboot_packages": []}
        )


@app.route("/api/node/<node>/reboot-status")
def api_node_reboot_status(node):
    """Return the last-known reboot-required status, or run a fresh SSH check with ?refresh=1."""
    if request.args.get("refresh") != "1":
        return jsonify(_get_node_reboot_status(node))
    try:
        host = _node_address(node)
        if not host:
            return (
                jsonify(
                    {
                        "error": f"Could not resolve {node}'s own address via cluster status."
                    }
                ),
                502,
            )
        client = _ssh_connect_root(node, timeout=20, host=host)
    except Exception as e:
        return jsonify({"error": f"SSH connection failed: {e}"}), 502
    try:
        reboot_required, reboot_packages = _check_reboot_required(client)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        client.close()
    _set_node_reboot_status(node, reboot_required, reboot_packages)
    return jsonify(
        {"reboot_required": reboot_required, "reboot_packages": reboot_packages}
    )


def run_node_upgrade_job(job_id, node, host, proxmox):
    """Background job: apt-get update && apt-get dist-upgrade on `node` over SSH,
    streaming output into the job log, then autoremove/autoclean unused packages
    (old kernels etc.), refresh Proxmox's own apt cache so the UI stops showing
    stale counts, and check whether a reboot is required (e.g. new kernel)."""
    job_queue.set_running(job_id)
    try:
        # ``host`` and ``proxmox`` are captured while the request is on the
        # selected cluster. Do not re-read process-global cluster state here:
        # users can switch clusters while this background job is starting.
        job_queue.add_step(job_id, f"Connecting to {node} ({host}) via SSH...")
        client = _ssh_connect_root(node, timeout=20, host=host)
    except Exception as e:
        job_queue.set_failed(job_id, f"SSH connection failed: {e}")
        return

    try:
        # dist-upgrade (not plain upgrade) matches what Proxmox's own pveupgrade
        # and PVE upgrade docs use — plain "upgrade" refuses to pull in the new
        # dependencies a kernel/zfs/pve-stack bump needs and silently keeps
        # those packages back instead of installing them.
        upgrade_cmd = (
            "export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a; "
            "apt-get update && "
            "apt-get -y "
            "-o Dpkg::Options::=--force-confdef "
            "-o Dpkg::Options::=--force-confold "
            "dist-upgrade"
        )
        job_queue.add_step(
            job_id,
            "Running apt-get update && apt-get dist-upgrade (non-interactive)...",
        )
        rc = _ssh_stream_command(client, job_id, upgrade_cmd)
        if rc != 0:
            job_queue.set_failed(job_id, f"apt-get exited with status {rc}")
            return

        job_queue.add_step(job_id, "Removing unused packages (apt-get autoremove)...")
        autoremove_cmd = (
            "export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a; "
            "apt-get -y autoremove"
        )
        rc_autoremove = _ssh_stream_command(client, job_id, autoremove_cmd)
        if rc_autoremove != 0:
            job_queue.add_step(
                job_id,
                f"apt-get autoremove exited with status {rc_autoremove} (continuing)",
            )

        job_queue.add_step(
            job_id, "Cleaning downloaded package files (apt-get autoclean)..."
        )
        autoclean_cmd = (
            "export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a; "
            "apt-get -y autoclean"
        )
        rc_autoclean = _ssh_stream_command(client, job_id, autoclean_cmd)
        if rc_autoclean != 0:
            job_queue.add_step(
                job_id,
                f"apt-get autoclean exited with status {rc_autoclean} (continuing)",
            )

        job_queue.add_step(job_id, "Refreshing Proxmox's package index cache...")
        try:
            refresh_upid = proxmox.nodes(node).apt.update.post()
            _wait_apt_task(proxmox, node, refresh_upid)
        except Exception as e:
            job_queue.add_step(job_id, f"Could not refresh Proxmox's apt cache: {e}")

        job_queue.add_step(job_id, "Checking whether a reboot is required...")
        reboot_required, reboot_packages = _check_reboot_required(client)
        _set_node_reboot_status(node, reboot_required, reboot_packages)

        if reboot_required:
            job_queue.add_step(job_id, "Reboot required to apply installed updates.")
        else:
            job_queue.add_step(job_id, "No reboot required.")

        job_queue.set_completed(
            job_id,
            result={
                "node": node,
                "reboot_required": reboot_required,
                "reboot_packages": reboot_packages,
            },
        )
    except Exception as e:
        job_queue.set_failed(job_id, str(e))
    finally:
        client.close()


@app.route("/api/node/<node>/apt/upgrade", methods=["POST"])
def api_node_apt_upgrade(node):
    """Start a background job that non-interactively applies pending apt updates on a node."""
    if DEMO_MODE:
        return jsonify({"error": "Applying updates is disabled in demo mode"}), 403
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    host = _node_address_from_connection(proxmox, node)
    if not host:
        return (
            jsonify(
                {"error": f"Could not resolve {node}'s own address via cluster status."}
            ),
            502,
        )

    job_params = {"node": node, "cluster_id": current_cluster_id}
    job_id, created = job_queue.create_unique_job(
        job_type="node_apt_upgrade",
        description=f"Apply updates on {node}",
        params=job_params,
    )
    if not created:
        return jsonify({"success": True, "job_id": job_id, "existing": True})
    thread = threading.Thread(
        target=run_node_upgrade_job, args=(job_id, node, host, proxmox), daemon=True
    )
    thread.start()
    return jsonify({"success": True, "job_id": job_id})


@app.route("/api/node/<node>/reboot", methods=["POST"])
def api_node_reboot(node):
    """Reboot a node's host (not a guest) via the Proxmox API."""
    if DEMO_MODE:
        return jsonify({"error": "Node reboot is disabled in demo mode"}), 403
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    try:
        proxmox.nodes(node).status.post(command="reboot")
        return jsonify({"success": True, "message": f"Reboot command sent to {node}."})
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/backups")
def api_backups():
    """Re-read backup jobs, storages and stored backups without a page reload."""
    proxmox = _any_proxmox()
    if not proxmox:
        return jsonify({"error": "No Proxmox connection"}), 404
    try:
        jobs = sorted(proxmox.cluster.backup.get(), key=lambda j: j.get("id", ""))
        resources = [
            r for r in proxmox.cluster.resources.get(type="vm") if r.get("vmid")
        ]
    except Exception as e:
        return _proxmox_error_response(e)

    storages = _backup_storages(proxmox)
    backup_items = _apply_real_sizes(storages, _collect_backups(storages))
    return jsonify(
        {
            "jobs": jobs,
            "storages": storages,
            "guests": _group_backups_by_guest(backup_items, resources),
        }
    )


def _job_vmids(proxmox, job):
    """Resolve a backup job's guest selection (explicit list, pool, or all) to VMIDs."""
    excluded = {
        int(v) for v in str(job.get("exclude", "")).split(",") if v.strip().isdigit()
    }
    if job.get("vmid"):
        return [
            int(v)
            for v in str(job["vmid"]).split(",")
            if v.strip().isdigit() and int(v) not in excluded
        ]
    if job.get("pool"):
        members = proxmox.pools(job["pool"]).get().get("members", [])
        return [
            int(m["vmid"])
            for m in members
            if m.get("vmid") and int(m["vmid"]) not in excluded
        ]
    if job.get("all"):
        return [
            int(r["vmid"])
            for r in proxmox.cluster.resources.get(type="vm")
            if r.get("vmid")
            and not r.get("template")
            and int(r["vmid"]) not in excluded
        ]
    return []


def _vzdump_params(storage, mode, compress, extra=None):
    """Build vzdump POST parameters, dropping any the caller left unset."""
    params = {"storage": storage, "mode": mode or "snapshot"}
    if compress:
        params["compress"] = compress
    params.update(extra or {})
    return params


@app.route("/api/backups/job/<job_id>/toggle", methods=["POST"])
def api_backup_job_toggle(job_id):
    """Enable or disable a scheduled backup job."""
    if DEMO_MODE:
        return jsonify({"error": "Changing backup jobs is disabled in demo mode"}), 403
    proxmox = _any_proxmox()
    if not proxmox:
        return jsonify({"error": "No Proxmox connection"}), 404
    enabled = 1 if (request.get_json(silent=True) or {}).get("enabled") else 0
    try:
        proxmox.cluster.backup(job_id).put(enabled=enabled)
        return jsonify(
            {
                "success": True,
                "enabled": enabled,
                "message": f"Backup job {job_id} {'enabled' if enabled else 'disabled'}.",
            }
        )
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/backups/job/<job_id>/run", methods=["POST"])
def api_backup_job_run(job_id):
    """Run a scheduled backup job immediately.

    Proxmox has no "run this job now" API, so the job's settings are replayed as
    a vzdump per node that actually owns the selected guests.
    """
    if DEMO_MODE:
        return jsonify({"error": "Running backups is disabled in demo mode"}), 403
    proxmox = _any_proxmox()
    if not proxmox:
        return jsonify({"error": "No Proxmox connection"}), 404

    try:
        job = next(
            (j for j in proxmox.cluster.backup.get() if j.get("id") == job_id), None
        )
        if not job:
            return jsonify({"error": f"Backup job {job_id} not found"}), 404
        vmids = set(_job_vmids(proxmox, job))
        if not vmids:
            return jsonify({"error": "Job selects no guests"}), 400

        by_node = defaultdict(list)
        for r in proxmox.cluster.resources.get(type="vm"):
            if r.get("vmid") and int(r["vmid"]) in vmids:
                by_node[r["node"]].append(int(r["vmid"]))
        if not by_node:
            return jsonify({"error": "None of the job's guests exist"}), 400
    except Exception as e:
        return _proxmox_error_response(e)

    started, failed = [], []
    for node, node_vmids in sorted(by_node.items()):
        node_proxmox = get_proxmox_connection(node, auto_renew=True)
        if not node_proxmox:
            failed.append(f"{node}: no connection")
            continue
        params = _vzdump_params(
            job.get("storage"),
            job.get("mode"),
            job.get("compress"),
            {"vmid": ",".join(str(v) for v in sorted(node_vmids))},
        )
        if job.get("notes-template"):
            params["notes-template"] = job["notes-template"]
        try:
            upid = node_proxmox.nodes(node).vzdump.post(**params)
            started.append({"node": node, "upid": upid, "vmids": sorted(node_vmids)})
        except Exception as e:
            failed.append(f"{node}: {e}")

    if not started:
        return jsonify({"error": "; ".join(failed) or "Failed to start backup"}), 500
    return jsonify(
        {
            "success": True,
            "started": started,
            "failed": failed,
            "message": f"Backup started for {len(vmids)} guest(s) on "
            f"{len(started)} node(s).",
        }
    )


@app.route("/api/backups/storages")
def api_backup_storages():
    """Storages that can take a backup, without listing what's on them."""
    proxmox = _any_proxmox()
    if not proxmox:
        return jsonify({"error": "No Proxmox connection"}), 404
    try:
        return jsonify(_backup_storages(proxmox))
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/backups/guest/<int:vmid>/run", methods=["POST"])
def api_backup_guest_run(vmid):
    """Back up a single guest now."""
    if DEMO_MODE:
        return jsonify({"error": "Running backups is disabled in demo mode"}), 403
    data = request.get_json(silent=True) or {}
    storage = data.get("storage")
    if not storage:
        return jsonify({"error": "storage is required"}), 400

    proxmox = _any_proxmox()
    if not proxmox:
        return jsonify({"error": "No Proxmox connection"}), 404
    try:
        guest = next(
            (
                r
                for r in proxmox.cluster.resources.get(type="vm")
                if r.get("vmid") and int(r["vmid"]) == vmid
            ),
            None,
        )
    except Exception as e:
        return _proxmox_error_response(e)
    if not guest:
        return jsonify({"error": f"Guest {vmid} not found"}), 404

    node = guest["node"]
    node_proxmox = get_proxmox_connection(node, auto_renew=True)
    if not node_proxmox:
        return jsonify({"error": f"No connection to {node}"}), 404
    # remove=0 so a one-off backup never triggers the storage's prune rules.
    params = _vzdump_params(
        storage,
        data.get("mode"),
        data.get("compress"),
        {"vmid": vmid, "remove": 0},
    )
    try:
        upid = node_proxmox.nodes(node).vzdump.post(**params)
        return jsonify(
            {
                "success": True,
                "upid": upid,
                "node": node,
                "message": f"Backup of {vmid} started on {node}.",
            }
        )
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/backups/content", methods=["DELETE"])
def api_backup_delete():
    """Delete one stored backup volume."""
    if DEMO_MODE:
        return jsonify({"error": "Deleting backups is disabled in demo mode"}), 403
    data = request.get_json(silent=True) or {}
    volid, node = data.get("volid"), data.get("node")
    if not volid or not node:
        return jsonify({"error": "volid and node are required"}), 400

    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    storage = volid.split(":", 1)[0]
    try:
        proxmox.nodes(node).storage(storage).content(volid).delete()
        return jsonify({"success": True, "message": f"Deleted {volid}."})
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/backups/content/config")
def api_backup_content_config():
    """Return the guest configuration captured inside one backup."""
    volid = request.args.get("volid")
    node = request.args.get("node")
    if not volid or not node:
        return jsonify({"error": "volid and node are required"}), 400

    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": f"No connection to {node}"}), 404
    try:
        config = proxmox.nodes(node).vzdump.extractconfig.get(volume=volid)
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"volid": volid, "config": config or ""})


_VZDUMP_ARCHIVE_RE = re.compile(r"vzdump-(qemu|lxc|openvz)-(\d+)-")
_PBS_SNAPSHOT_RE = re.compile(r"^backup/(vm|ct)/(\d+)/")


def _parse_backup_volid(volid):
    """Split a backup volume id into (storage, guest type, source VMID).

    Two shapes reach here. A file archive carries the guest type in the vzdump
    filename (``local:backup/vzdump-qemu-100-...vma.zst``); a Proxmox Backup
    Server snapshot has no such filename and encodes it in the path instead
    (``lan-pbs:backup/ct/201/2026-07-12T06:00:09Z``).
    """
    if not isinstance(volid, str) or ":" not in volid:
        raise ValueError(f"'{volid}' is not a backup volume id")
    storage, path = volid.split(":", 1)
    if not storage or not path:
        raise ValueError(f"'{volid}' is not a backup volume id")

    match = _VZDUMP_ARCHIVE_RE.search(path)
    if match:
        kind, vmid = match.group(1), match.group(2)
        return storage, "qemu" if kind == "qemu" else "lxc", int(vmid)

    match = _PBS_SNAPSHOT_RE.match(path)
    if match:
        return storage, "qemu" if match.group(1) == "vm" else "lxc", int(match.group(2))

    raise ValueError(f"Cannot determine the guest type of '{volid}'")


def _restore_params(
    guest_type, volid, vmid, storage=None, force=False, start=False, unique=False
):
    """Build the create-from-archive parameters for one guest type.

    A restore is a create call, and the two guest types disagree on how the
    archive is named: POST /nodes/{node}/qemu takes it as ``archive``, while
    POST /nodes/{node}/lxc has no ``archive`` parameter at all and reuses the
    required ``ostemplate`` together with ``restore=1``.
    """
    params = {"vmid": int(vmid)}
    if guest_type == "qemu":
        params["archive"] = volid
    else:
        params["ostemplate"] = volid
        params["restore"] = 1
    if storage:
        params["storage"] = storage
    if force:
        params["force"] = 1
    if unique:
        params["unique"] = 1
    if start:
        params["start"] = 1
    return params


@app.route("/api/backups/restore", methods=["POST"])
def api_backup_restore():
    """Restore a stored backup into a guest, optionally overwriting an existing one."""
    if DEMO_MODE:
        return jsonify({"error": "Restoring backups is disabled in demo mode"}), 403
    data = request.get_json(silent=True) or {}
    volid = (data.get("volid") or "").strip()
    node = (data.get("node") or "").strip()
    if not volid or not node:
        return jsonify({"error": "volid and node are required"}), 400

    try:
        _, guest_type, source_vmid = _parse_backup_volid(volid)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    try:
        vmid = int(data["vmid"]) if str(data.get("vmid", "")).strip() else source_vmid
    except (TypeError, ValueError):
        return jsonify({"error": "vmid must be a number"}), 400
    if vmid < 100:
        return jsonify({"error": "VMID must be >= 100"}), 400

    # Overwriting is destructive, so it is never inferred: the caller has to ask
    # for it *and* name the VMID it expects to lose.
    force = data.get("force") is True
    if force and str(data.get("confirm_vmid", "")).strip() != str(vmid):
        return (
            jsonify({"error": f"Overwriting VMID {vmid} must be confirmed explicitly"}),
            400,
        )

    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    params = _restore_params(
        guest_type,
        volid,
        vmid,
        storage=(data.get("storage") or "").strip() or None,
        force=force,
        start=data.get("start") is True,
        unique=data.get("unique") is True,
    )
    endpoint = (
        proxmox.nodes(node).qemu if guest_type == "qemu" else proxmox.nodes(node).lxc
    )
    try:
        upid = endpoint.post(**params)
    except Exception as e:
        return _proxmox_error_response(e)

    return jsonify(
        {
            "success": True,
            "upid": upid,
            "node": node,
            "vmid": vmid,
            "type": guest_type,
            "message": f"Restore into {vmid} started on {node}.",
        }
    )


@app.route("/api/backups/guest/<int:vmid>")
def api_backup_guest(vmid):
    """Backups stored for a single guest, for the VM/container detail page."""
    proxmox = _any_proxmox()
    if not proxmox:
        return jsonify({"error": "No Proxmox connection"}), 404

    storages = _backup_storages(proxmox)
    items = []
    for s in storages:
        node_proxmox = get_proxmox_connection(s["node"], auto_renew=True)
        if not node_proxmox:
            s["error"] = f"No connection to {s['node']}"
            continue
        try:
            found = (
                node_proxmox.nodes(s["node"])
                .storage(s["storage"])
                .content.get(content="backup", vmid=vmid)
            )
        except Exception as e:
            s["error"] = str(e)
            continue
        items.extend(_backup_item(i, s["storage"], s["node"]) for i in found)
    items.sort(key=lambda b: b.get("ctime") or 0, reverse=True)

    # Per-storage rollup: a guest is often backed up to more than one target and
    # "when was it last backed up" has a different answer on each.
    by_storage = {}
    for b in items:
        row = by_storage.setdefault(
            b["storage"], {"storage": b["storage"], "count": 0, "size": 0, "latest": 0}
        )
        row["count"] += 1
        row["size"] += b["size"] or 0
        row["latest"] = max(row["latest"], b["ctime"] or 0)

    return jsonify(
        {
            "vmid": vmid,
            "backups": items,
            "by_storage": sorted(by_storage.values(), key=lambda r: r["storage"]),
            "count": len(items),
            "latest": max((b["ctime"] or 0 for b in items), default=0),
            "storages": [
                {"storage": s["storage"], "node": s["node"], "type": s["type"]}
                for s in storages
                if not s.get("error")
            ],
        }
    )


def _csv_vmids(value):
    """Normalise a VMID selection (list or comma string) to a sorted csv string."""
    if isinstance(value, (list, tuple, set)):
        parts = [str(v) for v in value]
    else:
        parts = str(value or "").replace(" ", "").split(",")
    vmids = sorted({int(x) for x in parts if x.strip()})
    return ",".join(str(v) for v in vmids)


def _job_payload(data):
    """Translate the job form into vzdump job parameters.

    The guest selection is mutually exclusive in Proxmox: a job selects either
    an explicit VMID list, a pool, or everything — and only the last form
    accepts an exclusion list.
    """
    schedule = (data.get("schedule") or "").strip()
    storage = (data.get("storage") or "").strip()
    if not schedule:
        raise ValueError("schedule is required")
    if not storage:
        raise ValueError("storage is required")

    params = {
        "schedule": schedule,
        "storage": storage,
        "mode": data.get("mode") or "snapshot",
        "enabled": 1 if data.get("enabled", True) else 0,
    }

    selection = data.get("selection") or "vmid"
    if selection == "all":
        params["all"] = 1
        exclude = _csv_vmids(data.get("exclude"))
        if exclude:
            params["exclude"] = exclude
    elif selection == "pool":
        if not data.get("pool"):
            raise ValueError("pool is required")
        params["pool"] = data["pool"]
    else:
        vmids = _csv_vmids(data.get("vmid"))
        if not vmids:
            raise ValueError("select at least one guest")
        params["vmid"] = vmids

    for key in ("compress", "notes-template", "mailnotification", "mailto"):
        if data.get(key):
            params[key] = data[key]

    keep = str(data.get("keep-last") or "").strip()
    if keep:
        try:
            params["prune-backups"] = f"keep-last={int(keep)}"
        except ValueError:
            raise ValueError("keep-last must be a number")
    return params


# Properties a job may carry that the form can clear again; on an update they
# have to be deleted explicitly, since a PUT without them leaves them in place.
_JOB_CLEARABLE = (
    "vmid",
    "pool",
    "all",
    "exclude",
    "compress",
    "notes-template",
    "mailto",
    "prune-backups",
)


@app.route("/api/backups/job", methods=["POST"])
def api_backup_job_create():
    """Create a scheduled backup job."""
    if DEMO_MODE:
        return jsonify({"error": "Creating backup jobs is disabled in demo mode"}), 403
    proxmox = _any_proxmox()
    if not proxmox:
        return jsonify({"error": "No Proxmox connection"}), 404
    try:
        params = _job_payload(request.get_json(silent=True) or {})
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    try:
        proxmox.cluster.backup.post(**params)
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": "Backup job created."})


@app.route("/api/backups/job/<job_id>", methods=["PUT"])
def api_backup_job_update(job_id):
    """Replace a scheduled backup job's settings."""
    if DEMO_MODE:
        return jsonify({"error": "Changing backup jobs is disabled in demo mode"}), 403
    proxmox = _any_proxmox()
    if not proxmox:
        return jsonify({"error": "No Proxmox connection"}), 404
    try:
        params = _job_payload(request.get_json(silent=True) or {})
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    try:
        job = next(
            (j for j in proxmox.cluster.backup.get() if j.get("id") == job_id), None
        )
    except Exception as e:
        return _proxmox_error_response(e)
    if not job:
        return jsonify({"error": f"Backup job {job_id} not found"}), 404

    stale = [k for k in _JOB_CLEARABLE if k in job and k not in params]
    if stale:
        params["delete"] = ",".join(stale)
    try:
        proxmox.cluster.backup(job_id).put(**params)
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": f"Backup job {job_id} updated."})


@app.route("/api/backups/job/<job_id>", methods=["DELETE"])
def api_backup_job_delete(job_id):
    """Delete a scheduled backup job. Stored backups are left untouched."""
    if DEMO_MODE:
        return jsonify({"error": "Deleting backup jobs is disabled in demo mode"}), 403
    proxmox = _any_proxmox()
    if not proxmox:
        return jsonify({"error": "No Proxmox connection"}), 404
    try:
        proxmox.cluster.backup(job_id).delete()
    except Exception as e:
        return _proxmox_error_response(e)
    return jsonify({"success": True, "message": f"Backup job {job_id} deleted."})


def _any_proxmox():
    """Return any working Proxmox connection, or None."""
    if not proxmox_nodes:
        return None
    return get_proxmox_connection(next(iter(proxmox_nodes)), auto_renew=True)


@app.route("/api/snippets/storages")
def api_snippets_storages():
    """List cluster storages for snippet placement, flagged shared / snippets-enabled.

    Returns filesystem-type storages (only those can hold snippets), so the UI can
    prefer shared ones and offer to enable snippets on a chosen storage.
    """
    node = request.args.get("node")
    proxmox = get_proxmox_connection(node, auto_renew=True) if node else _any_proxmox()
    if not proxmox:
        return jsonify({"error": "No Proxmox connection"}), 404
    try:
        out = []
        for s in proxmox.storage.get():
            stype = s.get("type", "")
            content = [c for c in (s.get("content") or "").split(",") if c]
            out.append(
                {
                    "storage": s.get("storage"),
                    "type": stype,
                    "shared": bool(s.get("shared", 0)),
                    "snippets_enabled": "snippets" in content,
                    "filesystem": stype
                    in ("dir", "nfs", "cifs", "cephfs", "glusterfs"),
                    "path": s.get("path", ""),
                }
            )
        return jsonify(out)
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/snippets/storage/create", methods=["POST"])
def api_snippets_storage_create():
    """Create a cluster-shared snippet storage on pmxcfs (/etc/pve/<name>).

    Files written there replicate to all nodes, so snippets survive VM migration.
    Uses the Proxmox API, falling back to `pvesm` over root SSH.
    """
    data = request.get_json() or {}
    node = data.get("node")
    name = (data.get("name") or "proxui-snippets").strip()
    path = data.get("path") or f"/etc/pve/{name}"
    proxmox = get_proxmox_connection(node, auto_renew=True) if node else _any_proxmox()
    if not proxmox:
        return jsonify({"error": "No Proxmox connection"}), 404
    try:
        existing = {s.get("storage") for s in proxmox.storage.get()}
        if name in existing:
            return jsonify(
                {
                    "success": True,
                    "message": f"Storage '{name}' already exists.",
                    "storage": name,
                }
            )
        try:
            proxmox.storage.post(
                storage=name,
                type="dir",
                path=path,
                content="snippets",
                shared=1,
                mkdir=1,
            )
        except Exception as api_err:
            # Fall back to root SSH (e.g. API user lacks Datastore.Allocate).
            if not node:
                raise api_err
            cmd = (
                f"mkdir -p {shlex.quote(path)} && "
                f"pvesm add dir {shlex.quote(name)} --path {shlex.quote(path)} "
                f"--content snippets --shared 1"
            )
            rc, out, err = _ssh_run_root(node, cmd)
            if rc != 0:
                return (
                    jsonify(
                        {
                            "error": f"Could not create storage: {(err or out)[-200:].strip()}"
                        }
                    ),
                    400,
                )
        return jsonify(
            {
                "success": True,
                "message": f"Created shared snippet storage '{name}' at {path} (replicated across the cluster).",
                "storage": name,
            }
        )
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/snippets/storage/enable-snippets", methods=["POST"])
def api_snippets_storage_enable():
    """Add the 'snippets' content type to an existing storage (API, or pvesm via SSH)."""
    data = request.get_json() or {}
    node = data.get("node")
    storage = data.get("storage")
    if not storage:
        return jsonify({"error": "storage is required"}), 400
    proxmox = get_proxmox_connection(node, auto_renew=True) if node else _any_proxmox()
    if not proxmox:
        return jsonify({"error": "No Proxmox connection"}), 404
    try:
        cur = next(
            (s for s in proxmox.storage.get() if s.get("storage") == storage), None
        )
        if not cur:
            return jsonify({"error": f"Storage '{storage}' not found"}), 404
        content = [c for c in (cur.get("content") or "").split(",") if c]
        if "snippets" in content:
            return jsonify(
                {
                    "success": True,
                    "message": "snippets already enabled.",
                    "storage": storage,
                }
            )
        content.append("snippets")
        joined = ",".join(content)
        try:
            proxmox.storage(storage).put(content=joined)
        except Exception as api_err:
            if not node:
                raise api_err
            rc, out, err = _ssh_run_root(
                node,
                f"pvesm set {shlex.quote(storage)} --content {shlex.quote(joined)}",
            )
            if rc != 0:
                return (
                    jsonify(
                        {
                            "error": f"Could not enable snippets: {(err or out)[-200:].strip()}"
                        }
                    ),
                    400,
                )
        return jsonify(
            {
                "success": True,
                "message": f"Enabled snippets on '{storage}'.",
                "storage": storage,
            }
        )
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/node/<node>/storages/snippets")
def api_node_snippet_storages(node):
    """List storages on this node that have the snippets content type enabled."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    try:
        storages = proxmox.nodes(node).storage.get()
        result = [
            {
                "storage": s["storage"],
                "type": s.get("type", ""),
                "active": s.get("active", 1),
            }
            for s in storages
            if "snippets" in s.get("content", "").split(",")
            and s.get("enabled", 1) != 0
        ]
        return jsonify(result)
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/vm/<node>/<vmid>/cloudinit")
def api_vm_cloudinit_get(node, vmid):
    """Return all cloud-init related config for a QEMU VM."""
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    try:
        config = proxmox.nodes(node).qemu(vmid).config.get()
        sshkeys_raw = config.get("sshkeys", "")
        cicustom = config.get("cicustom", "")
        ci_parts = _parse_cicustom(cicustom)

        # Try to read user snippet content if attached
        snippet_content = None
        snippet_storage = ""
        snippet_filename = ""
        user_val = ci_parts.get("user", "")
        if user_val and ":" in user_val:
            snippet_storage, _, snippet_path = user_val.partition(":")
            snippet_filename = snippet_path.split("/")[-1]
            snippet_content = _read_snippet(
                node, snippet_storage, snippet_filename, "user"
            )

        return jsonify(
            {
                "ciuser": config.get("ciuser", ""),
                "sshkeys": unquote(sshkeys_raw) if sshkeys_raw else "",
                "nameserver": config.get("nameserver", ""),
                "searchdomain": config.get("searchdomain", ""),
                "ipconfig0": config.get("ipconfig0", ""),
                "cicustom": cicustom,
                "ci_parts": ci_parts,
                "snippet_content": snippet_content,
                "snippet_storage": snippet_storage,
                "snippet_filename": snippet_filename,
            }
        )
    except Exception as e:
        return _proxmox_error_response(e)


def _regenerate_cloudinit_drive(proxmox, node, vmid) -> bool:
    """Best-effort regenerate of the cloud-init drive (qm cloudinit update).

    Returns True on success. Non-fatal: a VM may have no cloud-init disk, or the
    node may be momentarily busy — callers surface the flag rather than failing
    the whole operation, since the config change itself already succeeded.
    """
    try:
        proxmox.nodes(node).qemu(vmid).cloudinit.put()
        return True
    except Exception as e:
        app.logger.warning("cloud-init drive regen failed for %s/%s: %s", node, vmid, e)
        return False


@app.route("/api/vm/<node>/<vmid>/cloudinit/regenerate", methods=["POST"])
def api_vm_cloudinit_regenerate(node, vmid):
    """Regenerate the VM's cloud-init drive from its current config (qm cloudinit update).

    Refreshes the small cidata disk without a stop/start. Note: an
    already-provisioned guest still won't re-run per-instance modules until
    'cloud-init clean' + reboot inside the guest.
    """
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    try:
        proxmox.nodes(node).qemu(vmid).cloudinit.put()
        return jsonify(
            {
                "success": True,
                "message": "Cloud-init drive regenerated. Reboot the VM to apply; an "
                "already-provisioned guest may also need 'cloud-init clean' first.",
            }
        )
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/vm/<node>/<vmid>/cloudinit/native", methods=["PUT"])
def api_vm_cloudinit_native(node, vmid):
    """Update native Proxmox cloud-init fields (ciuser, sshkeys, nameserver, etc.)."""
    data = request.get_json() or {}
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    try:
        params: dict = {}
        if "ciuser" in data:
            params["ciuser"] = data["ciuser"] or ""
        if "sshkeys" in data:
            raw = (data["sshkeys"] or "").strip()
            params["sshkeys"] = quote(raw, safe="") if raw else ""
        if "nameserver" in data:
            params["nameserver"] = data["nameserver"] or ""
        if "searchdomain" in data:
            params["searchdomain"] = data["searchdomain"] or ""
        if "ipconfig0" in data:
            params["ipconfig0"] = data["ipconfig0"] or ""
        if not params:
            return jsonify({"error": "No fields to update"}), 400
        proxmox.nodes(node).qemu(vmid).config.put(**params)
        return jsonify({"success": True, "message": "Cloud-init settings saved."})
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/vm/<node>/<vmid>/cloudinit/validate", methods=["POST"])
def api_vm_cloudinit_validate(node, vmid):
    """Validate cloud-init YAML content."""
    data = request.get_json() or {}
    content = data.get("content", "")
    if not content:
        return jsonify(
            {"valid": False, "errors": ["Content is empty."], "warnings": []}
        )
    errors, warnings = _validate_cloud_init_yaml(content)
    return jsonify({"valid": len(errors) == 0, "errors": errors, "warnings": warnings})


@app.route("/api/cloudinit/hash-password", methods=["POST"])
def api_cloudinit_hash_password():
    """Hash a password for a cloud-init chpasswd `type: hash` entry."""
    data = request.get_json() or {}
    password = data.get("password") or ""
    if not password:
        return jsonify({"error": "password is required"}), 400
    return jsonify({"hash": _sha512_crypt(password)})


@app.route("/api/vm/<node>/<vmid>/cloudinit/snippet", methods=["POST"])
def api_vm_cloudinit_snippet_save(node, vmid):
    """Save a cloud-init snippet to storage and attach it to the VM via cicustom."""
    data = request.get_json() or {}
    storage = data.get("storage", "")
    filename = (data.get("filename") or f"{vmid}-user-data.yaml").strip()
    content = data.get("content", "")
    snippet_type = data.get("type", "user")

    if not storage:
        return jsonify({"error": "storage is required"}), 400
    if not content:
        return jsonify({"error": "content is required"}), 400
    if not filename.endswith((".yaml", ".yml", ".cfg")):
        filename += ".yaml"

    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        tier = _write_snippet(node, storage, filename, content, snippet_type)
    except SnippetWriteError as e:
        # File couldn't be placed on the node — don't attach a dangling cicustom.
        return jsonify({"error": str(e)}), 400

    try:
        volid = f"{storage}:snippets/{filename}"

        # Merge into existing cicustom
        config = proxmox.nodes(node).qemu(vmid).config.get()
        ci_parts = _parse_cicustom(config.get("cicustom", ""))
        ci_parts[snippet_type] = volid
        proxmox.nodes(node).qemu(vmid).config.put(cicustom=_build_cicustom(ci_parts))

        # Regenerate the cloud-init drive so the new snippet is on the disk the
        # guest reads at next boot. Changing cicustom alone leaves a running VM
        # serving its old (stale) drive until it's regenerated or cold-booted.
        # Proxmox derives instance-id from the user-data, so a content change
        # bumps the instance-id and cloud-init re-runs per-instance modules.
        regenerated = _regenerate_cloudinit_drive(proxmox, node, vmid)

        via = {
            "local": "local filesystem",
            "sftp": "SFTP",
            "termproxy": "node Shell",
        }.get(tier, tier)
        if regenerated:
            msg = (
                f"Snippet saved (via {via}) and attached as {snippet_type} ({volid}). "
                "Cloud-init drive regenerated — reboot the VM to apply."
            )
        else:
            msg = (
                f"Snippet saved (via {via}) and attached as {snippet_type} ({volid}). "
                'Could not regenerate the drive automatically — use "Regenerate drive", '
                "then reboot the VM to apply."
            )
        return jsonify(
            {
                "success": True,
                "message": msg,
                "volid": volid,
                "cicustom": _build_cicustom(ci_parts),
                "tier": tier,
                "regenerated": regenerated,
            }
        )
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/vm/<node>/<vmid>/cloudinit/snippet", methods=["DELETE"])
def api_vm_cloudinit_snippet_detach(node, vmid):
    """Detach a cloud-init snippet type from the VM's cicustom config."""
    data = request.get_json() or {}
    snippet_type = data.get("type", "user")

    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404
    try:
        config = proxmox.nodes(node).qemu(vmid).config.get()
        ci_parts = _parse_cicustom(config.get("cicustom", ""))
        if snippet_type not in ci_parts:
            return jsonify({"error": f"No {snippet_type} snippet attached"}), 400
        del ci_parts[snippet_type]
        new_cicustom = _build_cicustom(ci_parts)
        if new_cicustom:
            proxmox.nodes(node).qemu(vmid).config.put(cicustom=new_cicustom)
        else:
            proxmox.nodes(node).qemu(vmid).config.put(delete="cicustom")
        _snippet_cache.pop(f"{node}/{data.get('storage', '')}/user", None)
        # Regenerate so the drive reflects the detach (back to native ci* config
        # when nothing custom remains) on next reboot.
        regenerated = _regenerate_cloudinit_drive(proxmox, node, vmid)
        msg = f"{snippet_type} snippet detached."
        if regenerated:
            msg += " Cloud-init drive regenerated — reboot the VM to apply."
        return jsonify({"success": True, "message": msg, "regenerated": regenerated})
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/vm/<node>/<vmid>/agent", methods=["PUT"])
def api_vm_agent(node, vmid):
    """Enable or disable the QEMU guest agent, preserving any existing agent options."""
    data = request.get_json()
    if data is None or "enabled" not in data:
        return jsonify({"error": "enabled field is required"}), 400

    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        config = proxmox.nodes(node).qemu(vmid).config.get()
        current = str(config.get("agent", "0"))
        # Preserve any key=value options that follow the enabled flag
        parts = current.split(",")
        extra = [p for p in parts[1:] if p.strip()]
        flag = "1" if data["enabled"] else "0"
        agent_val = ",".join([flag] + extra) if extra else flag
        proxmox.nodes(node).qemu(vmid).config.put(agent=agent_val)
        state = "enabled" if data["enabled"] else "disabled"
        return jsonify(
            {
                "success": True,
                "message": f"Guest agent {state}. Takes effect on next VM start.",
            }
        )
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/vm/<node>/<vmid>/bios", methods=["PUT"])
def api_vm_bios(node, vmid):
    """Switch a VM or template between SeaBIOS and OVMF.

    Requires a stopped guest: firmware only changes on a cold boot, and on a
    running VM the efidisk0 changes would be left pending.
    """
    data = request.get_json(silent=True) or {}
    bios = data.get("bios")
    if bios not in VM_BIOS_TYPES:
        return (
            jsonify({"error": f"bios must be one of {', '.join(VM_BIOS_TYPES)}"}),
            400,
        )

    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        vm = proxmox.nodes(node).qemu(vmid)
        if vm.status.current.get().get("status") != "stopped":
            return jsonify({"error": "Stop the VM before changing its BIOS"}), 409
        config = vm.config.get()
        efidisk = config.get("efidisk0")

        if bios == "ovmf":
            params = {"bios": "ovmf"}
            if not efidisk:
                storage = data.get("storage")
                if not storage:
                    return (
                        jsonify(
                            {"error": "storage is required to create the EFI disk"}
                        ),
                        400,
                    )
                params["efidisk0"] = efidisk_spec(
                    storage, bool(data.get("secure_boot"))
                )
            vm.config.put(**params)
            return jsonify(
                {
                    "success": True,
                    "message": "BIOS set to OVMF (UEFI)"
                    + ("." if efidisk else " and EFI disk created."),
                }
            )

        if not efidisk or not data.get("remove_efidisk"):
            vm.config.put(delete="bios")
            note = " The EFI disk was kept." if efidisk else ""
            return jsonify({"success": True, "message": f"BIOS set to SeaBIOS.{note}"})

        # Deleting efidisk0 only detaches it to unusedN; deleting that entry
        # frees the volume (PVE refuses if a snapshot or linked clone uses it).
        volid = efidisk.split(",", 1)[0]
        vm.config.put(delete="bios,efidisk0")
        config = vm.config.get()
        unused = next(
            (
                k
                for k, v in config.items()
                if re.match(r"^unused\d+$", k) and str(v).split(",", 1)[0] == volid
            ),
            None,
        )
        if not unused:
            return jsonify(
                {
                    "success": True,
                    "message": (
                        "BIOS set to SeaBIOS and the EFI disk detached. Its volume "
                        f"{volid} is still referenced (snapshot?) and was kept."
                    ),
                }
            )
        try:
            vm.config.put(delete=unused)
        except Exception as e:
            return jsonify(
                {
                    "success": True,
                    "message": (
                        "BIOS set to SeaBIOS and the EFI disk detached, but deleting "
                        f"{volid} failed; it is kept as {unused}: {e}"
                    ),
                }
            )
        return jsonify(
            {"success": True, "message": "BIOS set to SeaBIOS and EFI disk deleted."}
        )
    except Exception as e:
        return _proxmox_error_response(e)


@app.route("/api/vm/<node>/<vmid>/machine", methods=["PUT"])
def api_vm_machine(node, vmid):
    """Switch a VM or template between the i440fx and q35 machine types.

    A pinned version (pc-q35-9.2+pve0) is dropped so the guest gets the latest
    one; other options (viommu, enable-s3, ...) are kept.
    """
    data = request.get_json(silent=True) or {}
    family = data.get("machine")
    if family not in VM_MACHINE_TYPES:
        return (
            jsonify({"error": f"machine must be one of {', '.join(VM_MACHINE_TYPES)}"}),
            400,
        )

    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        vm = proxmox.nodes(node).qemu(vmid)
        if vm.status.current.get().get("status") != "stopped":
            return (
                jsonify({"error": "Stop the VM before changing its machine type"}),
                409,
            )
        current = vm.config.get().get("machine")
        if machine_family(current) == family:
            return jsonify(
                {"success": True, "message": f"Machine type is already {family}."}
            )

        opts = split_machine(current)[1]
        if family == "q35":
            vm.config.put(machine=",".join(["q35"] + opts))
        elif opts:
            vm.config.put(machine=",".join(["pc"] + opts))
        else:
            vm.config.put(delete="machine")
        return jsonify({"success": True, "message": f"Machine type set to {family}."})
    except Exception as e:
        return _proxmox_error_response(e)


def _node_address(node: str) -> str | None:
    """Real management address of a specific cluster node, for node-local commands.

    connection_metadata maps discovered nodes to the configured API endpoint, so
    it can't reach a *specific* node (e.g. to run `pct exec`, which must run on
    the node that owns the container). Look the node's IP up via cluster status.
    """
    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return None
    return _node_address_from_connection(proxmox, node)


def _reset_lxc_root_password(node: str, vmid: str, password: str) -> str:
    """Set an LXC container's root password by running chpasswd via `pct exec`.

    Proxmox has no REST API to exec inside a container (unlike QEMU's guest
    agent), so we run `pct exec <vmid> -- chpasswd` on the node over the same
    channels the snippet writer uses, feeding `root:<password>` on stdin so the
    secret never lands in the process list or shell history:
      1. SSH as root  — ProxUI's key installed and port 22 open (stdin pipe)
      2. node Shell    — root@pam console, via a short-lived temp file
    Returns the channel used, or raises SnippetWriteError with what to fix.
    """
    payload = f"root:{password}\n"
    qvmid = shlex.quote(str(vmid))
    errors = []

    # `pct exec` must run ON the node that owns the container. connection_metadata
    # points discovered nodes at the configured API endpoint, so resolve the
    # owning node's real address for the SSH tier. (The termproxy tier already
    # reaches the right node — /nodes/<node>/termproxy is proxied there.)
    host = _node_address(node)

    # Tier 1: SSH as root with ProxUI's key — password stays on the stdin pipe.
    if os.path.exists(_SSH_KEY_PATH) and host and _ssh_port_open(node, host=host):
        try:
            rc, out, err = _ssh_run_root(
                node,
                f"pct exec {qvmid} -- chpasswd",
                stdin_data=payload,
                host=host,
            )
            if rc == 0:
                return "ssh"
            errors.append(f"SSH: {(err or out)[-200:].strip()}")
        except Exception as e:
            errors.append(f"SSH: {e}")

    # Tier 2: node Shell (root@pam) — write the payload to a temp file, feed it to
    # chpasswd, then remove it.
    if _is_root_pam(node):
        try:
            sess = _termproxy_open(node)
            try:
                tmp = f"/tmp/proxui-pw-{uuid.uuid4().hex}"
                qtmp = shlex.quote(tmp)
                sess.write_file(tmp, payload)
                rc, out = sess.run(
                    f"pct exec {qvmid} -- chpasswd < {qtmp}; "
                    f"rc=$?; rm -f {qtmp}; exit $rc"
                )
                if rc == 0:
                    return "termproxy"
                errors.append(f"node Shell: {out[-200:].strip()}")
            finally:
                sess.close()
        except Exception as e:
            errors.append(f"node Shell: {e}")

    detail = (
        "; ".join(errors)
        if errors
        else (
            "no usable channel — set up ProxUI SSH access to the node "
            "(Cloud-Init → Custom Snippet → Set up access), or connect as root@pam."
        )
    )
    raise SnippetWriteError(f"Could not reset the container password: {detail}")


@app.route("/api/vm/<node>/<vmid>/reset-password", methods=["POST"])
def api_vm_reset_password(node, vmid):
    """Reset root password: LXC via pct exec, QEMU via guest agent with cipassword fallback."""
    data = request.get_json()
    if not data or not data.get("password"):
        return jsonify({"error": "Password is required"}), 400

    password = data["password"]
    vm_type = data.get("vm_type", "qemu")

    proxmox = get_proxmox_connection(node, auto_renew=True)
    if not proxmox:
        return jsonify({"error": "Node not found"}), 404

    try:
        if vm_type == "lxc":
            status = proxmox.nodes(node).lxc(vmid).status.current.get()
            if status.get("status") != "running":
                return (
                    jsonify({"error": "Container must be running to reset password"}),
                    400,
                )
            try:
                channel = _reset_lxc_root_password(node, vmid, password)
            except SnippetWriteError as e:
                return jsonify({"error": str(e)}), 400
            return jsonify(
                {
                    "success": True,
                    "message": f"Root password updated successfully (via {channel}).",
                }
            )
        else:
            # Try guest agent first (immediate effect), fall back to cipassword (next reboot)
            status = proxmox.nodes(node).qemu(vmid).status.current.get()
            is_running = status.get("status") == "running"
            if is_running:
                try:
                    proxmox.nodes(node).qemu(vmid).agent.exec.post(
                        command=["chpasswd"],
                        **{"input-data": f"root:{password}\n"},
                    )
                    return jsonify(
                        {
                            "success": True,
                            "message": "Root password updated successfully via guest agent",
                        }
                    )
                except Exception:
                    pass  # agent not available — fall through to cipassword

            proxmox.nodes(node).qemu(vmid).config.put(cipassword=password)
            return jsonify(
                {
                    "success": True,
                    "message": "Password set via cloud-init (cipassword). It will apply on next reboot or cloud-init run.",
                    "reboot_required": True,
                }
            )
    except Exception as e:
        return _proxmox_error_response(e)


@app.errorhandler(500)
def internal_error(error):
    return render_template("500.html"), 500


if __name__ == "__main__":
    print("Initializing cluster configurations...")
    init_all_clusters()

    print("Initializing Proxmox connections...")
    success = init_proxmox_connections()

    if not success or not proxmox_nodes:
        print("WARNING: No Proxmox connections established!")
    else:
        print(f"Successfully connected to {len(proxmox_nodes)} Proxmox nodes")
        print(
            f"Current cluster '{current_cluster_id}' contains {len(cluster_nodes)} total nodes"
        )

    debug_enabled = os.environ.get("PROXUI_DEBUG", "").lower() in (
        "1",
        "true",
        "yes",
    )
    host = os.environ.get("PROXUI_HOST", "0.0.0.0")
    port = int(os.environ.get("PROXUI_PORT", "8080"))
    app.run(debug=debug_enabled, host=host, port=port)
