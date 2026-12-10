#!/usr/bin/env python3
"""MPsStudio SSH terminal and read-only image-folder connector."""

import argparse
import base64
import errno
import fcntl
import hmac
import hashlib
import html
import json
import os
import pty
import re
import secrets
import shlex
import struct
import subprocess
import sys
import tempfile
import time
import termios
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock, Thread
from pathlib import Path

ORIGIN = "https://sctwissell.github.io"
LOCAL_HOST = "127.0.0.1"
PORT = 18733
DESTINATION = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
MAX_REPLY = 4 * 1024 * 1024
READY_LINE = "MPS_HPC_READY "

# Run this reader with the user's normal SSH permissions on the cluster.
READER = r"""
import json
import os
import secrets
import stat
import sys
from pathlib import Path

output = sys.stdout.buffer
def send(message):
    output.write(json.dumps(message).encode() + b'\n')
    output.flush()

def has_metadata(fd):
    for name in (".zattrs", "zarr.json"):
        try:
            if stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                return True
        except FileNotFoundError:
            pass
    return False

DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
IMAGE_SUFFIXES = {".nd2", ".tif", ".tiff", ".tf2", ".tf8", ".btf", ".png", ".jpg", ".jpeg", ".ome"}

def describe(fd, name):
    st = os.fstat(fd)
    if stat.S_ISDIR(st.st_mode):
        return {"name": name, "kind": "zarr" if has_metadata(fd) else "folder"}
    if stat.S_ISREG(st.st_mode):
        return {"name": name, "kind": "file", "size": st.st_size, "modified": int(st.st_mtime * 1000)}
    return None

browse = sys.argv[1] == "browse"
approved = {}

try:
    root = (Path.cwd() if browse else Path(sys.argv[2]).expanduser()).resolve(strict=True)
    if not browse:
        root_fd = os.open(root, DIR)
    handshake = {"ok": True}
except (OSError, ValueError) as error:
    handshake = {"ok": False, "error": str(error)}
print("MPS_HPC_READY " + json.dumps(handshake), flush=True)
if not handshake["ok"]:
    sys.exit(1)

def open_entry(root_fd, relative):
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("Choose a path within the connected folder.")
    fd = os.open(".", DIR, dir_fd=root_fd)
    try:
        for index, part in enumerate(relative.parts):
            flags = READ if index == len(relative.parts) - 1 else DIR
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise

def list_entries(fd):
    entries = []
    with os.scandir(fd) as directory:
        for item in directory:
            if item.name.startswith(".") or item.is_symlink():
                continue
            if not item.is_dir() and Path(item.name).suffix.lower() not in IMAGE_SUFFIXES:
                continue
            try:
                child = os.open(item.name, READ, dir_fd=fd)
                try:
                    entry = describe(child, item.name)
                finally:
                    os.close(child)
            except OSError:
                continue
            if entry:
                entries.append(entry)
            if len(entries) > 4000:
                raise ValueError("This folder contains more than 4,000 items. Connect to a smaller folder.")
    return entries

def pick_directory(request):
    path = Path(request.get("path") or root)
    if not path.is_absolute():
        raise ValueError("Choose a folder from the picker.")
    path = path.resolve(strict=True)
    action = request["action"]
    if action == "navigate":
        folders = []
        truncated = False
        with os.scandir(path) as directory:
            for item in directory:
                if item.name.startswith("."):
                    continue
                try:
                    if not item.is_dir():
                        continue
                except OSError:
                    continue
                if len(folders) == 4000:
                    truncated = True
                    break
                folders.append(item.name)
        return {"path": str(path), "parent": str(path.parent) if path.parent != path else None,
                "folders": sorted(folders, key=str.casefold), "truncated": truncated}, b""
    fd = os.open(path, DIR)
    identity = os.fstat(fd)
    for scope, (folder, existing_fd) in approved.items():
        if folder == path and os.path.samestat(identity, os.fstat(existing_fd)):
            os.close(fd)
            return {"scope": scope}, b""
    if len(approved) >= 64:
        os.close(fd)
        raise ValueError("Close and restart the connector to choose more folders.")
    scope = secrets.token_urlsafe(24)
    approved[scope] = (path, fd)
    return {"scope": scope}, b""

def handle(request):
    action = request["action"]
    if action in ("navigate", "approve"):
        if not browse:
            raise ValueError("This connector is already limited to a folder.")
        return pick_directory(request)
    if browse:
        selected = approved.get(request.get("scope"))
        if not selected:
            raise ValueError("Choose a folder in the picker first.")
        directory, selected_fd = selected
    else:
        directory, selected_fd = root, root_fd
    if action == "root":
        return {"folder": describe(selected_fd, directory.name or "/"), "path": str(directory)}, b""
    relative = Path(request.get("path", ""))
    fd = open_entry(selected_fd, relative)
    try:
        if action == "list":
            return {"entries": list_entries(fd)}, b""
        if action == "stat":
            return {"entry": describe(fd, relative.name)}, b""
        if action == "read_ranges":
            ranges = request["ranges"]
            if not isinstance(ranges, list) or not 2 <= len(ranges) <= 16:
                raise ValueError("Invalid byte ranges.")
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Choose a regular file.")
            total = 0
            for part in ranges:
                if not isinstance(part, list) or len(part) != 2:
                    raise ValueError("Invalid byte ranges.")
                offset, length = part
                if type(offset) is not int or type(length) is not int or offset < 0 or length < 1 or offset + length > info.st_size:
                    raise ValueError("Invalid byte ranges.")
                total += length
            if total > 4 * 1024 * 1024:
                raise ValueError("Invalid byte ranges.")
            chunks = []
            with os.fdopen(fd, "rb", closefd=False) as reader:
                for offset, length in ranges:
                    reader.seek(offset)
                    data = reader.read(length)
                    if len(data) != length:
                        raise OSError("The file changed during the read.")
                    chunks.append(data)
            after = os.fstat(fd)
            if info.st_mtime_ns != after.st_mtime_ns or info.st_size != after.st_size:
                raise OSError("The file changed during the read.")
            return {"length": total}, b"".join(chunks)
        if action == "read":
            offset, length = request["offset"], request["length"]
            if type(offset) is not int or type(length) is not int or offset < 0 or not 1 <= length <= 4 * 1024 * 1024:
                raise ValueError("Invalid byte range.")
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("Choose a regular file.")
            with os.fdopen(fd, "rb", closefd=False) as reader:
                reader.seek(offset)
                data = reader.read(length)
            return {"length": len(data)}, data
        raise ValueError("Choose a supported folder operation.")
    finally:
        os.close(fd)

for line in sys.stdin.buffer:
    try:
        reply, payload = handle(json.loads(line))
    except FileNotFoundError:
        reply, payload = {"missing": True, "error": "This file or folder no longer exists."}, b""
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
        reply, payload = {"error": str(error)}, b""
    send(reply)
    if payload:
        output.write(payload)
        output.flush()
"""


class RemoteFolder:
    def __init__(self, process):
        self.process = process
        self.lock = Lock()

    def connect(self):
        for line in self.process.stdout:
            if line.startswith(READY_LINE.encode()):
                message = json.loads(line[len(READY_LINE):])
                if not message["ok"]:
                    raise RuntimeError(message["error"])
                return
        raise RuntimeError("SSH could not open the folder. Check your login and path. The cluster needs Python 3.")

    def request(self, request):
        with self.lock:
            if self.process.poll() is not None:
                raise ConnectionError("The SSH session closed. Restart the connector in Terminal.")
            try:
                self.process.stdin.write(json.dumps(request).encode() + b"\n")
                self.process.stdin.flush()
                header = self.process.stdout.readline()
                if not header:
                    raise ConnectionError("The SSH session closed. Restart the connector in Terminal.")
                reply = json.loads(header)
                if request["action"] not in ("read", "read_ranges") or "error" in reply:
                    return reply, b""
                count = reply["length"]
                if type(count) is not int or not 0 <= count <= MAX_REPLY:
                    raise ConnectionError("Invalid reply from the cluster.")
                data = self.process.stdout.read(count)
                if len(data) != count:
                    raise ConnectionError("The SSH session closed during a read.")
                return reply, data
            except (BrokenPipeError, json.JSONDecodeError) as error:
                raise ConnectionError("The SSH connection was interrupted. Restart the connector in Terminal.") from error


def ssh_options(args):
    options = ["ssh", "-a", "-x", "-e", "none", "-o", "PermitLocalCommand=no", "-o", "ConnectTimeout=15",
               "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2", "-o", "ClearAllForwardings=yes"]
    if args.port:
        options.extend(["-p", str(args.port)])
    return options


def reader_command(args, location):
    payload = base64.b64encode(READER.encode()).decode()
    command = f'import base64; exec(base64.b64decode("{payload}"))'
    return [args.host, f"python3 -u -c {shlex.quote(command)} {location}"]


def stop_process(process):
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass


def clean_terminal(master, processes, socket):
    if master is not None:
        os.close(master)
    for process in processes:
        stop_process(process)
    if socket:
        try:
            os.unlink(socket)
        except FileNotFoundError:
            pass


FARM22_HOST = re.compile(r"farm22(?:\.internal)?\.sanger\.ac\.uk\Z", re.IGNORECASE)
PREVIEW_TAG = re.compile(r"mps-(?:analysis|spots|codetrace)-(?:preview-)?[0-9a-f]{8}-[0-9a-f]{3}\Z")
SSH_ACCOUNT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}\Z")
SCHEDULER_REPLY = re.compile(r"MPS_JOB_STATE (queued|running|suspended|unknown|completed|failed|not-found|unverified)(?: ([1-9][0-9]{0,19}))?\Z")

# Fixed query. The login shell loads Farm22's LSF environment. The worker
# verifies its effective account before querying the exact job name for that user.
FARM22_QUERY = r"""
import os
import pwd
import re
import subprocess
import sys

def report(state, job_id=""):
    print("MPS_JOB_STATE " + state + (" " + job_id if job_id else ""), flush=True)

def lookup(user, tag):
    if pwd.getpwuid(os.geteuid()).pw_name != user:
        return "unverified", ""
    process = subprocess.run(
        ["bjobs", "-a", "-u", user, "-J", tag, "-noheader", "-o", "jobid stat job_name"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
        errors="replace", timeout=4, env={**os.environ, "LC_ALL": "C"},
    )
    missing = "Job <" + tag + "> is not found"
    output = (process.stdout + "\n" + process.stderr).splitlines()
    if process.returncode:
        if any(line.strip().rstrip(".") == missing for line in output):
            return "not-found", ""
        return "unverified", ""
    matches = set()
    for line in process.stdout.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[2] == tag and re.fullmatch(r"[1-9][0-9]{0,19}", parts[0]):
            matches.add((parts[0], parts[1]))
    if len(matches) == 1:
        job_id, status = matches.pop()
        state = {
            "PEND": "queued", "WAIT": "queued", "PROV": "queued", "FWD_PEND": "queued",
            "RUN": "running", "DONE": "completed", "EXIT": "failed",
            "PSUSP": "suspended", "USUSP": "suspended", "SSUSP": "suspended",
            "UNKWN": "unknown", "UNKNOWN": "unknown", "ZOMBI": "unknown",
        }.get(status)
        if state:
            return state, job_id
    if not matches and any(line.strip().rstrip(".") == missing for line in output):
        return "not-found", ""
    return "unverified", ""

try:
    report(*lookup(*sys.argv[1:]))
except (OSError, KeyError, ValueError, TypeError, subprocess.TimeoutExpired):
    report("unverified")
"""


FARM22_ACTIVE = '\nimport json\nimport os\nimport pwd\nimport re\nimport subprocess\nimport sys\n\nJOB_LIMIT = 80\nJOB_ID = re.compile(r"[1-9][0-9]{0,19}\\Z")\nWORKSPACE_TAG = re.compile(r"mps-(?:analysis|spots|codetrace)-(?:preview-)?[0-9a-f]{8}-[0-9a-f]{3}\\Z")\nACTIVE_STATES = {\n    "PEND": "queued", "WAIT": "queued", "PROV": "queued", "FWD_PEND": "queued",\n    "RUN": "running", "PSUSP": "suspended", "USUSP": "suspended", "SSUSP": "suspended",\n    "UNKWN": "unknown", "UNKNOWN": "unknown", "ZOMBI": "unknown",\n}\n\n\ndef active_workspace_jobs(user):\n    if user.lower() == "all" or pwd.getpwuid(os.geteuid()).pw_name != user:\n        return {"state": "unverified"}\n    process = subprocess.run(["bjobs", "-u", user, "-noheader", "-o", "jobid user stat job_name"],\n                             stdin=subprocess.DEVNULL, capture_output=True, text=True,\n                             errors="replace", timeout=5, env={**os.environ, "LC_ALL": "C"})\n    empty = {"No unfinished job found", "No job found"}\n    if process.returncode:\n        lines = {line.strip().rstrip(".") for line in (process.stdout + "\\n" + process.stderr).splitlines() if line.strip()}\n        if lines and lines <= empty:\n            return {"state": "ready", "jobs": [], "truncated": False}\n        return {"state": "unverified"}\n    jobs = {}\n    for line in process.stdout.splitlines():\n        parts = line.split()\n        if len(parts) != 4:\n            continue\n        job_id, owner, status, tag = parts\n        if owner == user and JOB_ID.fullmatch(job_id) and WORKSPACE_TAG.fullmatch(tag) and status in ACTIVE_STATES:\n            jobs[job_id] = {"jobId": job_id, "tag": tag, "state": ACTIVE_STATES[status]}\n    rows = sorted(jobs.values(), key=lambda job: int(job["jobId"]), reverse=True)\n    return {"state": "ready", "jobs": rows[:JOB_LIMIT], "truncated": len(rows) > JOB_LIMIT}\n\n\ntry:\n    reply = active_workspace_jobs(*sys.argv[1:])\nexcept (OSError, KeyError, ValueError, TypeError, subprocess.TimeoutExpired):\n    reply = {"state": "unverified"}\nprint("MPS_ACTIVE_JOBS " + json.dumps(reply, separators=(",", ":")), flush=True)\n'


def configured_scheduler(args):
    host = args.host.rsplit("@", 1)[-1].lower()
    return "farm22" if getattr(args, "scheduler_status", None) == "farm22" and FARM22_HOST.fullmatch(host) else None


def scheduler_account(args, identity):
    if configured_scheduler(args) != "farm22" or not isinstance(identity, dict) or set(identity) != {"host", "port", "user"}:
        return None
    login_user, _, login_host = args.host.rpartition("@")
    host, port, user = identity["host"], identity["port"], identity["user"]
    if (not isinstance(host, str) or host.lower() != login_host.lower()
            or type(port) is not int or port != (args.port or 22)
            or not isinstance(user, str) or not SSH_ACCOUNT.fullmatch(user) or user.lower() == "all"
            or login_user and user != login_user):
        return None
    return user


def active_jobs_reply(text):
    prefix = "MPS_ACTIVE_JOBS "
    lines = [line[len(prefix):] for line in text.splitlines() if line.startswith(prefix)]
    if len(lines) != 1 or len(lines[0]) > 12000:
        return {"state": "unverified"}
    try:
        reply = json.loads(lines[0])
    except (ValueError, RecursionError):
        return {"state": "unverified"}
    if not isinstance(reply, dict) or reply.get("state") != "ready":
        return {"state": "unverified"}
    jobs, truncated = reply.get("jobs"), reply.get("truncated")
    if not isinstance(jobs, list) or len(jobs) > 80 or type(truncated) is not bool:
        return {"state": "unverified"}
    seen = set()
    for job in jobs:
        if (not isinstance(job, dict) or set(job) != {"jobId", "tag", "state"}
                or not isinstance(job["jobId"], str) or not re.fullmatch(r"[1-9][0-9]{0,19}", job["jobId"])
                or job["jobId"] in seen or not isinstance(job["tag"], str) or not PREVIEW_TAG.fullmatch(job["tag"])
                or job["state"] not in ("queued", "running", "suspended", "unknown")):
            return {"state": "unverified"}
        seen.add(job["jobId"])
    return {"state": "ready", "jobs": jobs, "truncated": truncated}


def scheduler_identity(args, request):
    if set(request) != {"action", "scheduler", "tag", "identity"}:
        return None
    if configured_scheduler(args) != "farm22" or request.get("scheduler") != "farm22":
        return None
    user, tag = scheduler_account(args, request.get("identity")), request.get("tag")
    if user is None or not isinstance(tag, str) or not PREVIEW_TAG.fullmatch(tag):
        return None
    return user, tag


def scheduler_reply(text):
    # Login-shell banners can precede the marker. Never forward raw scheduler output.
    replies = [match.groups() for line in text.splitlines() if (match := SCHEDULER_REPLY.fullmatch(line))]
    if len(replies) != 1:
        return {"state": "unverified"}
    state, job_id = replies[0]
    if bool(job_id) != (state in {"queued", "running", "suspended", "unknown", "completed", "failed"}):
        return {"state": "unverified"}
    return {"state": state, **({"jobId": job_id} if job_id else {})}


DIRECT_JOB_TAG = re.compile(r"mps-(analysis|spots|codetrace|overview|models)-(preview-)?[0-9a-f]{8}-[0-9a-f]{3}\Z")
DIRECT_HASH = re.compile(r"[0-9a-f]{64}\Z")
DIRECT_LIMIT = 4 * 1024 * 1024
DIRECT_ROOT = "https://sctwissell.github.io/mpsstudio/"
DIRECT_WORKSPACE = ("MPsStudio-v85-7b680e4c21b1.html", "afc67c2630562a680418e7c4f592156d1cfee0fbfe10922bf0c46b302b5d8d58")
DIRECT_ENGINES = {
    "analysis": (("v140-native-spot.py", "718f859f3f6e4755d5e4181a1f9d2c765c83c4f95941830cac1c60a8effb8f39"),
                 ("v140-native-spot-worker.cjs", "58cf14f566233aa25ffafa7eff91055232ec81d39244767036554db4e977dc74")),
    "codetrace": (("v140-code-decoder-runner.py", "d4c083a28392124176c4d0cdc556b721dd0e2d04c99f1809e98c3f46635a8360"),
                  ("v86-code-decoder-runner.cjs", "fd70d3f768de84b081c54b34cb51dd226cc1422b75702f264b82bc31a0dd3e70")), "overview": (("v136-overview-runner.py", "ff119d31649a6104eabe1454b4263e203b76a21774c02fecd7b4e3c3839d421e"), ("v136-overview-lib.py", "4e881abeba6bbf80fa4fedcb188765ef8a2f7e40e264d2330c52528a7056c02f")), "models": (("v139-dl-setup.py", "80d1675b3e7be9ea0a3e733c7af734d9e4c288d2bc7506f1d00cdde532784924"), ("v139-dl-smoke.py", "4f050371cd1f8dac24ed55f5a121aae87e0c3727444b6dc1e36ab251147bd13d")),  
}


def direct_digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def direct_path(value):
    return (isinstance(value, str) and value.startswith("/") and len(value) <= 4096
            and all(32 <= ord(c) != 127 for c in value)
            and all(part not in {"", ".", ".."} for part in value[1:].split("/"))
            and not value.startswith("/Volumes/"))


def direct_integer(value, lo, hi):
    return type(value) is int and lo <= value <= hi


DIRECT_RUNTIME_DEFAULTS = {"python": "python3", "node": "node"}
RUNTIME_PROBLEMS = ("python", "python:numpy", "python:PIL", "python:tifffile", "node")


def direct_plan_fingerprint(plan):
    canonical = {key: value for key, value in plan.items() if key not in DIRECT_RUNTIME_DEFAULTS
                 or value != DIRECT_RUNTIME_DEFAULTS[key]}
    return direct_digest(json.dumps(canonical, sort_keys=True, ensure_ascii=False))


def check_direct_plan(plan, user):
    keys = {"tag", "tool", "phase", "scratch", "group", "queue", "workers", "memory", "wall", "method", "methodHash", "fields"}
    if not isinstance(plan, dict) or not keys <= plan.keys() <= keys | DIRECT_RUNTIME_DEFAULTS.keys():
        raise ValueError("Choose a generated workspace job plan.")
    for key, default in DIRECT_RUNTIME_DEFAULTS.items():
        path = plan.get(key, default)
        if path != default and (not direct_path(path) or len(path) > 2048):
            raise ValueError("Use " + default + " or its absolute executable path on the cluster.")
    tag = DIRECT_JOB_TAG.fullmatch(plan["tag"]) if isinstance(plan["tag"], str) else None
    if not tag or tag[1] != plan["tool"] or plan["phase"] != ("preview" if tag[2] else "full"):
        raise ValueError("The workspace job name or workflow step is invalid.")
    scratch = plan["scratch"]
    if (not direct_path(scratch) or len(scratch) > 2048 or scratch.rsplit("/", 1)[-1] != user
            or not re.fullmatch(r"/lustre/scratch\d{3}/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+", scratch)):
        raise ValueError("Use your personal Farm22 Lustre scratch directory.")
    if any(not isinstance(plan[key], str) or not SSH_ACCOUNT.fullmatch(plan[key]) or plan[key] in {".", ".."}
           for key in ("group", "queue")):
        raise ValueError("Check the Farm22 billing group and queue.")
    wall = re.fullmatch(r"(\d{1,3}):([0-5]\d)", plan["wall"]) if isinstance(plan["wall"], str) else None
    if (not wall or not (int(wall[1]) or int(wall[2])) or not direct_integer(plan["workers"], 1, 12)
            or not direct_integer(plan["memory"], 4, 1024)):
        raise ValueError("Check the requested CPU slots, memory and wall time.")
    text, signature = plan["method"], plan["methodHash"]
    if (not isinstance(text, str) or len(text.encode("utf-8")) > 512 * 1024 or not isinstance(signature, str)
            or not DIRECT_HASH.fullmatch(signature) or direct_digest(text) != signature):
        raise ValueError("The method revision does not match this job plan.")
    method = json.loads(text)
    if not isinstance(method, dict) or type(method.get("version")) is not int or method["version"] != 1:
        raise ValueError("Choose a supported workspace method.")
    if tag[1] == "codetrace":
        if method.get("kind") != "mpsstudio-codetrace-method" or not isinstance(method.get("settings"), dict):
            raise ValueError("Choose a Protein Code Decoder method.")
    elif (method.get("format") != "MPsStudio workflow" or method.get("tool") != tag[1]
          or not isinstance(method.get("parameters"), dict)):
        raise ValueError("Choose the method saved in this imaging tool.")
    fields = plan["fields"]
    preview = plan["phase"] == "preview"
    if not isinstance(fields, list) or not (0 if tag[1] == "models" else 1) <= len(fields) <= (0 if tag[1] == "models" else 1 if preview else 384):
        raise ValueError("Choose between one and 384 explicit image fields, or one preview region.")
    for field in fields:
        if not isinstance(field, dict) or set(field) != {"path", "companion", "roi", "width", "height", "size", "modified"}:
            raise ValueError("An image field is malformed.")
        path, companion, roi = field["path"], field["companion"], field["roi"]
        width, height = field["width"], field["height"]
        if (not direct_path(path) or not path.lower().endswith((".tif", ".tiff"))
                or not isinstance(companion, str) or companion and (not direct_path(companion)
                    or not companion.lower().endswith((".ome", ".xml")))
                or not direct_integer(width, 1, 2**31 - 1) or not direct_integer(height, 1, 2**31 - 1)):
            raise ValueError("An image file, companion or image dimensions are invalid.")
        if roi is not None and (not isinstance(roi, list) or len(roi) != 4
                                or any(not direct_integer(v, 0 if i < 2 else 1, 2**31 - 1) for i, v in enumerate(roi))):
            raise ValueError("The native preview region is invalid.")
        pixels = roi[2] * roi[3] if roi else width * height
        if (preview and roi is None) or pixels > (8_000_000 if preview or tag[1] == "codetrace" else 300_000_000):
            raise ValueError("Choose a native region within this method's image size limit.")
        for key in ("size", "modified"):
            if field[key] is not None and not direct_integer(field[key], 1, 2**53 - 1):
                raise ValueError("An image source stamp is invalid.")


def direct_identity(args, identity):
    if not getattr(args, "submit_jobs", False) or not isinstance(identity, dict) or set(identity) != {"host", "port", "user"}:
        return None
    user, _, host = args.host.rpartition("@")
    actual = identity.get("host"), identity.get("port"), identity.get("user")
    expected = host.lower(), args.port or 22, user
    if actual != expected or type(actual[1]) is not int or not FARM22_HOST.fullmatch(host) or not SSH_ACCOUNT.fullmatch(user):
        return None
    return user, host.lower()


DIRECT_REMOTE = 'import fcntl\nimport hashlib\nimport json\nimport os\nfrom pathlib import Path\nimport pwd\nimport re\nimport shlex\nimport stat\nimport subprocess\nimport sys\nimport tempfile\nimport time\n\nSSH_ACCOUNT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}\\Z")\nDIRECT_JOB_TAG = re.compile(r"mps-(analysis|spots|codetrace|overview|models)-(preview-)?[0-9a-f]{8}-[0-9a-f]{3}\\Z")\nDIRECT_HASH = re.compile(r"[0-9a-f]{64}\\Z")\nDIRECT_LIMIT = 4 * 1024 * 1024\nDIRECT_ROOT = "https://sctwissell.github.io/mpsstudio/"\nDIRECT_WORKSPACE = ("MPsStudio-v85-7b680e4c21b1.html", "afc67c2630562a680418e7c4f592156d1cfee0fbfe10922bf0c46b302b5d8d58")\nDIRECT_ENGINES = {\n    "analysis": (("v140-native-spot.py", "718f859f3f6e4755d5e4181a1f9d2c765c83c4f95941830cac1c60a8effb8f39"),\n                 ("v140-native-spot-worker.cjs", "58cf14f566233aa25ffafa7eff91055232ec81d39244767036554db4e977dc74")),\n    "codetrace": (("v140-code-decoder-runner.py", "d4c083a28392124176c4d0cdc556b721dd0e2d04c99f1809e98c3f46635a8360"),\n                  ("v86-code-decoder-runner.cjs", "fd70d3f768de84b081c54b34cb51dd226cc1422b75702f264b82bc31a0dd3e70")), "overview": (("v136-overview-runner.py", "ff119d31649a6104eabe1454b4263e203b76a21774c02fecd7b4e3c3839d421e"), ("v136-overview-lib.py", "4e881abeba6bbf80fa4fedcb188765ef8a2f7e40e264d2330c52528a7056c02f")), "models": (("v139-dl-setup.py", "80d1675b3e7be9ea0a3e733c7af734d9e4c288d2bc7506f1d00cdde532784924"), ("v139-dl-smoke.py", "4f050371cd1f8dac24ed55f5a121aae87e0c3727444b6dc1e36ab251147bd13d")),  \n}\n\n\ndef direct_digest(text):\n    return hashlib.sha256(text.encode("utf-8")).hexdigest()\n\n\ndef direct_path(value):\n    return (isinstance(value, str) and value.startswith("/") and len(value) <= 4096\n            and all(32 <= ord(c) != 127 for c in value)\n            and all(part not in {"", ".", ".."} for part in value[1:].split("/"))\n            and not value.startswith("/Volumes/"))\n\n\ndef direct_integer(value, lo, hi):\n    return type(value) is int and lo <= value <= hi\n\n\nDIRECT_RUNTIME_DEFAULTS = {"python": "python3", "node": "node"}\nRUNTIME_PROBLEMS = ("python", "python:numpy", "python:PIL", "python:tifffile", "node")\n\n\ndef direct_plan_fingerprint(plan):\n    canonical = {key: value for key, value in plan.items() if key not in DIRECT_RUNTIME_DEFAULTS\n                 or value != DIRECT_RUNTIME_DEFAULTS[key]}\n    return direct_digest(json.dumps(canonical, sort_keys=True, ensure_ascii=False))\n\n\ndef check_direct_plan(plan, user):\n    keys = {"tag", "tool", "phase", "scratch", "group", "queue", "workers", "memory", "wall", "method", "methodHash", "fields"}\n    if not isinstance(plan, dict) or not keys <= plan.keys() <= keys | DIRECT_RUNTIME_DEFAULTS.keys():\n        raise ValueError("Choose a generated workspace job plan.")\n    for key, default in DIRECT_RUNTIME_DEFAULTS.items():\n        path = plan.get(key, default)\n        if path != default and (not direct_path(path) or len(path) > 2048):\n            raise ValueError("Use " + default + " or its absolute executable path on the cluster.")\n    tag = DIRECT_JOB_TAG.fullmatch(plan["tag"]) if isinstance(plan["tag"], str) else None\n    if not tag or tag[1] != plan["tool"] or plan["phase"] != ("preview" if tag[2] else "full"):\n        raise ValueError("The workspace job name or workflow step is invalid.")\n    scratch = plan["scratch"]\n    if (not direct_path(scratch) or len(scratch) > 2048 or scratch.rsplit("/", 1)[-1] != user\n            or not re.fullmatch(r"/lustre/scratch\\d{3}/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+", scratch)):\n        raise ValueError("Use your personal Farm22 Lustre scratch directory.")\n    if any(not isinstance(plan[key], str) or not SSH_ACCOUNT.fullmatch(plan[key]) or plan[key] in {".", ".."}\n           for key in ("group", "queue")):\n        raise ValueError("Check the Farm22 billing group and queue.")\n    wall = re.fullmatch(r"(\\d{1,3}):([0-5]\\d)", plan["wall"]) if isinstance(plan["wall"], str) else None\n    if (not wall or not (int(wall[1]) or int(wall[2])) or not direct_integer(plan["workers"], 1, 12)\n            or not direct_integer(plan["memory"], 4, 1024)):\n        raise ValueError("Check the requested CPU slots, memory and wall time.")\n    text, signature = plan["method"], plan["methodHash"]\n    if (not isinstance(text, str) or len(text.encode("utf-8")) > 512 * 1024 or not isinstance(signature, str)\n            or not DIRECT_HASH.fullmatch(signature) or direct_digest(text) != signature):\n        raise ValueError("The method revision does not match this job plan.")\n    method = json.loads(text)\n    if not isinstance(method, dict) or type(method.get("version")) is not int or method["version"] != 1:\n        raise ValueError("Choose a supported workspace method.")\n    if tag[1] == "codetrace":\n        if method.get("kind") != "mpsstudio-codetrace-method" or not isinstance(method.get("settings"), dict):\n            raise ValueError("Choose a Protein Code Decoder method.")\n    elif (method.get("format") != "MPsStudio workflow" or method.get("tool") != tag[1]\n          or not isinstance(method.get("parameters"), dict)):\n        raise ValueError("Choose the method saved in this imaging tool.")\n    fields = plan["fields"]\n    preview = plan["phase"] == "preview"\n    if not isinstance(fields, list) or not (0 if tag[1] == "models" else 1) <= len(fields) <= (0 if tag[1] == "models" else 1 if preview else 384):\n        raise ValueError("Choose between one and 384 explicit image fields, or one preview region.")\n    for field in fields:\n        if not isinstance(field, dict) or set(field) != {"path", "companion", "roi", "width", "height", "size", "modified"}:\n            raise ValueError("An image field is malformed.")\n        path, companion, roi = field["path"], field["companion"], field["roi"]\n        width, height = field["width"], field["height"]\n        if (not direct_path(path) or not path.lower().endswith((".tif", ".tiff"))\n                or not isinstance(companion, str) or companion and (not direct_path(companion)\n                    or not companion.lower().endswith((".ome", ".xml")))\n                or not direct_integer(width, 1, 2**31 - 1) or not direct_integer(height, 1, 2**31 - 1)):\n            raise ValueError("An image file, companion or image dimensions are invalid.")\n        if roi is not None and (not isinstance(roi, list) or len(roi) != 4\n                                or any(not direct_integer(v, 0 if i < 2 else 1, 2**31 - 1) for i, v in enumerate(roi))):\n            raise ValueError("The native preview region is invalid.")\n        pixels = roi[2] * roi[3] if roi else width * height\n        if (preview and roi is None) or pixels > (8_000_000 if preview or tag[1] == "codetrace" else 300_000_000):\n            raise ValueError("Choose a native region within this method\'s image size limit.")\n        for key in ("size", "modified"):\n            if field[key] is not None and not direct_integer(field[key], 1, 2**53 - 1):\n                raise ValueError("An image source stamp is invalid.")\n\n\ndef write_state(folder, fingerprint, state, job_id=None):\n    document = {"fingerprint": fingerprint, "state": state}\n    if job_id:\n        document["jobId"] = job_id\n    temp = folder / ".mps-direct-temporary"\n    with temp.open("x", encoding="utf-8") as handle:\n        json.dump(document, handle)\n        handle.flush()\n        os.fsync(handle.fileno())\n    os.replace(temp, folder / ".mps-direct-submit.json")\n    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)\n    try:\n        os.fsync(fd)\n    finally:\n        os.close(fd)\n    return {key: value for key, value in document.items() if key != "fingerprint"}\n\n\ndef check_inputs(plan):\n    for field in plan["fields"]:\n        for name in ("path", "companion"):\n            if not field[name]:\n                continue\n            address = Path(field[name])\n            info = address.stat()\n            if not stat.S_ISREG(info.st_mode) or not os.access(address, os.R_OK):\n                raise OSError("Unreadable input.")\n            if name == "path" and (field["size"] and field["size"] != info.st_size or\n                                   field["modified"] and abs(field["modified"] - info.st_mtime_ns // 1_000_000) > 1):\n                raise OSError("Input revision changed.")\n\n\ndef get_asset(folder, name, checksum):\n    path = folder / name\n    subprocess.run(["curl", "-fsSL", "--proto", "=https", "--proto-redir", "=https", "--max-time", "120",\n                    "--output", str(path), DIRECT_ROOT + name], check=True, stdin=subprocess.DEVNULL,\n                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=130)\n    with path.open("rb") as source:\n        digest = hashlib.sha256()\n        while data := source.read(256 * 1024):\n            digest.update(data)\n    if digest.hexdigest() != checksum:\n        raise ValueError("Asset revision mismatch.")\n\n\ndef build_script(plan, folder, host):\n    q = shlex.quote\n    workspace, workspace_hash = DIRECT_WORKSPACE\n    tool, preview = plan["tool"], plan["phase"] == "preview"\n    (engine, _), _ = DIRECT_ENGINES[tool if tool in ("codetrace", "overview", "models") else "analysis"]\n    mem = plan["memory"] * 1000\n    lines = ["#!/bin/bash", f\'#BSUB -J {plan["tag"]}\', f\'#BSUB -G {plan["group"]}\',\n             f\'#BSUB -q {plan["queue"]}\', f\'#BSUB -n {plan["workers"]}\', f\'#BSUB -W {plan["wall"]}\',\n             f\'#BSUB -M {mem}\', f\'#BSUB -R "select[mem>{mem}] rusage[mem={mem}] span[hosts=1]"\',\n             f\'#BSUB -o {folder}/logs/%J.out\', f\'#BSUB -e {folder}/logs/%J.err\', "", "set -euo pipefail",\n             "umask 077", \'test -n "${LSB_JOBID:-}"\', "cd -- " + q(str(folder)),\n             "export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1",\n             "mkdir -m 700 -- .mps-started",\n             \'mps_finish() { rc=$?; if [ "$rc" -eq 0 ]; then touch .mps-done; else touch .mps-failed; fi; }\',\n             "trap mps_finish EXIT", "trap \'exit 130\' INT", "trap \'exit 143\' TERM", "mkdir -m 700 -- results", "failed=0"]\n    for index, field in enumerate(plan["fields"], 1):\n        name = f"field-{index:03}"\n        source, destination = "inputs/" + name, "results/" + name\n        path, companion, roi = field["path"], field["companion"], field["roi"]\n        args = [plan.get("python", DIRECT_RUNTIME_DEFAULTS["python"]), "-B", "-u", engine, source + "/" + Path(path).name, "--setup", "method.json",\n                "--workspace", workspace, "--workspace-sha256", workspace_hash, "--output", destination, "--node", plan.get("node", DIRECT_RUNTIME_DEFAULTS["node"])]\n        args += ["--method-signature", plan["methodHash"]] if tool == "codetrace" else ["--workers", str(plan["workers"])]\n        if companion:\n            args += ["--companion", source + "/" + Path(companion).name]\n        if roi:\n            args += ["--roi", *map(str, roi)]\n        if (roi[2] * roi[3] if roi else field["width"] * field["height"]) > 8_000_000:\n            args += ["--large-field"]\n        receipt = {"kind": "mpsstudio-tool-hpc-result", "version": 1, "tool": tool,\n                   "methodHash": plan["methodHash"], "phase": plan["phase"], "preview": roi if preview else None}\n        if tool == "analysis" and preview:\n            receipt.update(version=2, source={"path": path, "companion": companion, "host": host,\n                                             **{key: field[key] for key in ("size", "modified") if field[key] is not None}})\n        lines.extend(["if " + " ".join(map(q, args)) + f" > logs/{name}.out 2> logs/{name}.err; then",\n                      "  printf \'%s\\\\n\' " + q(json.dumps(receipt, ensure_ascii=False)) + " > " + q(destination + "/workspace-run.json"),\n                      "else", "  failed=1", "fi"])\n    return "\\n".join([*lines, \'exit "$failed"\', ""])\n\n\ndef lookup(user, tag):\n    if user.lower() == "all" or pwd.getpwuid(os.geteuid()).pw_name != user:\n        return "unverified", ""\n    process = subprocess.run(\n        ["bjobs", "-a", "-u", user, "-J", tag, "-noheader", "-o", "jobid user stat job_name"],\n        stdin=subprocess.DEVNULL, capture_output=True, text=True,\n        errors="replace", timeout=4, env={**os.environ, "LC_ALL": "C"},\n    )\n    missing = "Job <" + tag + "> is not found"\n    output = (process.stdout + "\\n" + process.stderr).splitlines()\n    if process.returncode:\n        if any(line.strip().rstrip(".") == missing for line in output):\n            return "not-found", ""\n        return "unverified", ""\n    matches = set()\n    for line in process.stdout.splitlines():\n        parts = line.split()\n        if len(parts) == 4 and parts[1] == user and parts[3] == tag and re.fullmatch(r"[1-9][0-9]{0,19}", parts[0]):\n            matches.add((parts[0], parts[2]))\n    if len(matches) == 1:\n        job_id, status = matches.pop()\n        state = {\n            "PEND": "queued", "WAIT": "queued", "PROV": "queued", "FWD_PEND": "queued",\n            "RUN": "running", "DONE": "completed", "EXIT": "failed",\n            "PSUSP": "suspended", "USUSP": "suspended", "SSUSP": "suspended",\n            "UNKWN": "unknown", "UNKNOWN": "unknown", "ZOMBI": "unknown",\n        }.get(status)\n        if state:\n            return state, job_id\n    if not matches and any(line.strip().rstrip(".") == missing for line in output):\n        return "not-found", ""\n    return "unverified", ""\n\n\ndef method_lock_path(plan, scratch):\n    method = {key: plan[key] for key in ("tool", "phase", "methodHash")}\n    method["fields"] = [{key: field[key] for key in ("path", "companion", "roi", "size", "modified")} for field in plan["fields"]]\n    digest = direct_digest(json.dumps(method, sort_keys=True, ensure_ascii=False))\n    return scratch / ".mps-active-methods" / digest\n\n\ndef verify_method_folder(folder):\n    try:\n        info = folder.lstat()\n    except FileNotFoundError:\n        return False\n    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:\n        raise ValueError("Workspace method tracking directory is not private.")\n    return True\n\n\ndef read_method_guard(path):\n    try:\n        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)\n    except FileNotFoundError:\n        return None\n    with os.fdopen(fd, encoding="utf-8") as handle:\n        info = os.fstat(handle.fileno())\n        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or not 0 < info.st_size <= 1024:\n            raise ValueError("Invalid workspace method tracking record.")\n        record = json.loads(handle.read(1025))\n    if (not isinstance(record, dict) or not DIRECT_JOB_TAG.fullmatch(str(record.get("tag", "")))\n            or record.get("state") not in ("attempted", "submitted") or type(record.get("time")) is not int):\n        raise ValueError("Invalid workspace method tracking record.")\n    return record\n\n\ndef write_method_guard(path, tag, state):\n    fd, temp = tempfile.mkstemp(prefix=".next-", dir=path.parent)\n    try:\n        with os.fdopen(fd, "w", encoding="utf-8") as handle:\n            json.dump({"tag": tag, "state": state, "time": int(time.time())}, handle)\n            handle.flush()\n            os.fsync(handle.fileno())\n        os.replace(temp, path)\n    finally:\n        try:\n            os.unlink(temp)\n        except FileNotFoundError:\n            pass\n\n\ndef check_method_job(user, tag, old=None):\n    state, job_id = lookup(user, tag)\n    if state in ("queued", "running", "suspended", "unknown"):\n        return {"state": "existing", "tag": tag, "jobId": job_id}\n    if old is None and state in ("completed", "failed"):\n        return {"state": "existing"}\n    if old is not None and (state == "unverified" or state == "not-found" and time.time() - old["time"] < 120):\n        return {"state": "uncertain", "tag": tag}\n    if state == "unverified":\n        return {"state": "queue-unverified"}\n    return None\n\n\nPYTHON_PROBE = \'import importlib\\nimport json\\nimport sys\\n\\nmissing = []\\nif sys.version_info < (3, 8):\\n    missing.append("python")\\nelse:\\n    for name, modules in (("numpy", ("numpy",)), ("PIL", ("PIL.Image", "PIL.ImageDraw")), ("tifffile", ("tifffile",))):\\n        try:\\n            for module in modules:\\n                importlib.import_module(module)\\n        except Exception:\\n            missing.append("python:" + name)\\nprint("MPS_PYTHON_RUNTIME " + json.dumps(missing))\\n\'\nNODE_PROBE = "require(\'node:fs\');\\nrequire(\'node:assert/strict\');\\nconst capabilities = typeof Object.hasOwn === \'function\' && typeof \'\'.replaceAll === \'function\';\\nprocess.exit(capabilities && ({ok:1})?.ok === (undefined ?? 1) ? 0 : 1);"\n\n\ndef runtime_problems(plan):\n    missing = ["python"]\n    try:\n        python = plan.get("python", DIRECT_RUNTIME_DEFAULTS["python"])\n        check = subprocess.run([python, "-B", "-c", PYTHON_PROBE], stdin=subprocess.DEVNULL,\n                               capture_output=True, timeout=20)\n        marker = b"MPS_PYTHON_RUNTIME "\n        replies = [line[len(marker):] for line in check.stdout.splitlines() if line.startswith(marker)]\n        if check.returncode == 0 and len(replies) == 1 and len(replies[0]) <= 128:\n            result = json.loads(replies[0])\n            if isinstance(result, list) and len(result) <= 4 and all(item in RUNTIME_PROBLEMS[:-1] for item in result):\n                missing = [item for item in RUNTIME_PROBLEMS[:-1] if item in result]\n    except (OSError, ValueError, subprocess.SubprocessError):\n        pass\n    try:\n        node = plan.get("node", DIRECT_RUNTIME_DEFAULTS["node"])\n        check = subprocess.run([node, "-e", NODE_PROBE], stdin=subprocess.DEVNULL,\n                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)\n        if check.returncode:\n            missing.append("node")\n    except (OSError, subprocess.SubprocessError):\n        missing.append("node")\n    return missing\n\n\ndef existing_plan_result(plan, user, folder, guard, recheck_exact=True):\n    if os.path.lexists(folder):\n        return existing_folder_result(folder, direct_plan_fingerprint(plan))\n    previous = read_method_guard(guard)\n    if previous is not None and previous["tag"] != plan["tag"]:\n        earlier = check_method_job(user, previous["tag"], previous)\n        if earlier is not None:\n            return earlier\n    return check_method_job(user, plan["tag"]) if recheck_exact else None\n\n\ndef submit_plan(plan, user, host):\n    check_direct_plan(plan, user)\n    if pwd.getpwuid(os.geteuid()).pw_name != user:\n        return {"state": "unverified"}\n    os.umask(0o077)\n    scratch = Path(plan["scratch"])\n    try:\n        private = scratch.resolve(strict=True) == scratch and scratch.is_dir() and scratch.stat().st_uid == os.geteuid()\n    except OSError:\n        private = False\n    if not private:\n        return {"state": "stage-failed"}\n    path = method_lock_path(plan, scratch)\n    tag = plan["tag"]\n    folder = scratch / tag\n    guard = path.with_suffix(".json")\n    verify_method_folder(path.parent)\n    existing = existing_plan_result(plan, user, folder, guard)\n    if existing is not None:\n        return existing\n    missing = runtime_problems(plan)\n    if missing:\n        return {"state": "prerequisites", "missing": missing}\n    path.parent.mkdir(mode=0o700, exist_ok=True)\n    verify_method_folder(path.parent)\n    lock_fd = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)\n    with os.fdopen(lock_fd, "rb+") as handle:\n        info = os.fstat(handle.fileno())\n        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:\n            return {"state": "stage-failed"}\n        try:\n            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n        except BlockingIOError:\n            return {"state": "busy"}\n        # Recheck the shared receipt after locking. The exact tag is checked again just before bsub.\n        existing = existing_plan_result(plan, user, folder, guard, recheck_exact=False)\n        if existing is not None:\n            return existing\n        return stage_and_submit(plan, user, host, folder, guard)\n\n\ndef existing_folder_result(folder, fingerprint):\n    if folder.is_symlink() or not folder.is_dir() or folder.stat().st_uid != os.geteuid():\n        return {"state": "existing"}\n    try:\n        fd = os.open(folder / ".mps-direct-submit.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)\n        with os.fdopen(fd, encoding="utf-8") as handle:\n            info = os.fstat(handle.fileno())\n            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or not 0 < info.st_size <= 4096:\n                return {"state": "existing"}\n            record = json.loads(handle.read(4097))\n        if not isinstance(record, dict):\n            return {"state": "existing"}\n        if record.get("fingerprint") != fingerprint:\n            return {"state": "existing"}\n        if record.get("state") == "submitted" and re.fullmatch(r"[1-9][0-9]{0,19}", str(record.get("jobId", ""))):\n            return {"state": "submitted", "jobId": record["jobId"]}\n        if record.get("state") == "stage-failed":\n            return {"state": "stage-failed"}\n        return {"state": "uncertain"}\n    except (OSError, ValueError):\n        return {"state": "existing"}\n\n\ndef stage_and_submit(plan, user, host, folder, guard):\n    fingerprint = direct_plan_fingerprint(plan)\n    try:\n        folder.mkdir(mode=0o700)\n    except FileExistsError:\n        return existing_folder_result(folder, fingerprint)\n    try:\n        write_state(folder, fingerprint, "staging")\n        check_inputs(plan)\n        (folder / "inputs").mkdir()\n        (folder / "logs").mkdir()\n        workspace = [DIRECT_WORKSPACE, *DIRECT_ENGINES[plan["tool"] if plan["tool"] in ("codetrace", "overview", "models") else "analysis"]]\n        for name, checksum in workspace:\n            get_asset(folder, name, checksum)\n        (folder / "method.json").write_text(plan["method"], encoding="utf-8")\n        for index, field in enumerate(plan["fields"], 1):\n            target = folder / "inputs" / f"field-{index:03}"\n            target.mkdir()\n            for key in ("path", "companion"):\n                if field[key]:\n                    subprocess.run(["cp", "--reflink=auto", "--preserve=timestamps", "--", field[key], str(target) + "/"],\n                                   check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n        check_inputs(plan)\n        (folder / "run.sh").write_text(build_script(plan, folder, host), encoding="utf-8")\n        subprocess.run(["bash", "-n", str(folder / "run.sh")], check=True, capture_output=True, timeout=5)\n        (folder / ".staged").touch(exist_ok=False)\n    except (OSError, ValueError, subprocess.SubprocessError):\n        return write_state(folder, fingerprint, "stage-failed")\n    exact = check_method_job(user, plan["tag"])\n    if exact is not None:\n        write_state(folder, fingerprint, "stage-failed")\n        return exact\n    # Commit the method guard before bsub. Retain it if the scheduler\'s reply is lost.\n    write_method_guard(guard, plan["tag"], "attempted")\n    write_state(folder, fingerprint, "attempted")\n    with (folder / "run.sh").open("rb") as script:\n        outcome = subprocess.run(["bsub"], stdin=script, capture_output=True, timeout=35, cwd=folder,\n                                 env={**os.environ, "LC_ALL": "C", "LSB_STDOUT_DIRECT": "Y"})\n    ids = re.findall(rb"(?m)^Job <([1-9][0-9]{0,19})> is submitted\\b", outcome.stdout)\n    if outcome.returncode == 0 and len(ids) == 1:\n        result = write_state(folder, fingerprint, "submitted", ids[0].decode("ascii"))\n        write_method_guard(guard, plan["tag"], "submitted")\n        return result\n    return {"state": "uncertain"}\n\n\nif __name__ == "__main__":\n    try:\n        request = json.loads(sys.stdin.read(DIRECT_LIMIT + 1))\n        result = submit_plan(request, *sys.argv[1:])\n    except (OSError, ValueError, KeyError, TypeError, UnicodeError, RecursionError, subprocess.SubprocessError):\n        result = {"state": "uncertain"}\n    print("MPS_DIRECT_JOB " + json.dumps(result), flush=True)\n'


SOURCE_CHECK_WORKER = '\nimport json\nimport os\nimport pwd\nimport re\nimport subprocess\nimport sys\n\nJOB_LIMIT = 80\nJOB_ID = re.compile(r"[1-9][0-9]{0,19}\\Z")\nWORKSPACE_TAG = re.compile(r"mps-(?:analysis|spots|codetrace)-(?:preview-)?[0-9a-f]{8}-[0-9a-f]{3}\\Z")\nACTIVE_STATES = {\n    "PEND": "queued", "WAIT": "queued", "PROV": "queued", "FWD_PEND": "queued",\n    "RUN": "running", "PSUSP": "suspended", "USUSP": "suspended", "SSUSP": "suspended",\n    "UNKWN": "unknown", "UNKNOWN": "unknown", "ZOMBI": "unknown",\n}\n\n\ndef active_workspace_jobs(user):\n    if user.lower() == "all" or pwd.getpwuid(os.geteuid()).pw_name != user:\n        return {"state": "unverified"}\n    process = subprocess.run(["bjobs", "-u", user, "-noheader", "-o", "jobid user stat job_name"],\n                             stdin=subprocess.DEVNULL, capture_output=True, text=True,\n                             errors="replace", timeout=5, env={**os.environ, "LC_ALL": "C"})\n    empty = {"No unfinished job found", "No job found"}\n    if process.returncode:\n        lines = {line.strip().rstrip(".") for line in (process.stdout + "\\n" + process.stderr).splitlines() if line.strip()}\n        if lines and lines <= empty:\n            return {"state": "ready", "jobs": [], "truncated": False}\n        return {"state": "unverified"}\n    jobs = {}\n    for line in process.stdout.splitlines():\n        parts = line.split()\n        if len(parts) != 4:\n            continue\n        job_id, owner, status, tag = parts\n        if owner == user and JOB_ID.fullmatch(job_id) and WORKSPACE_TAG.fullmatch(tag) and status in ACTIVE_STATES:\n            jobs[job_id] = {"jobId": job_id, "tag": tag, "state": ACTIVE_STATES[status]}\n    rows = sorted(jobs.values(), key=lambda job: int(job["jobId"]), reverse=True)\n    return {"state": "ready", "jobs": rows[:JOB_LIMIT], "truncated": len(rows) > JOB_LIMIT}\n\n\n\nDIRECT_RUNTIME_DEFAULTS = {"python": "python3", "node": "node"}\nRUNTIME_PROBLEMS = ("python", "python:numpy", "python:PIL", "python:tifffile", "node")\nPYTHON_PROBE = \'import importlib\\nimport json\\nimport sys\\n\\nmissing = []\\nif sys.version_info < (3, 8):\\n    missing.append("python")\\nelse:\\n    for name, modules in (("numpy", ("numpy",)), ("PIL", ("PIL.Image", "PIL.ImageDraw")), ("tifffile", ("tifffile",))):\\n        try:\\n            for module in modules:\\n                importlib.import_module(module)\\n        except Exception:\\n            missing.append("python:" + name)\\nprint("MPS_PYTHON_RUNTIME " + json.dumps(missing))\\n\'\nNODE_PROBE = "require(\'node:fs\');\\nrequire(\'node:assert/strict\');\\nconst capabilities = typeof Object.hasOwn === \'function\' && typeof \'\'.replaceAll === \'function\';\\nprocess.exit(capabilities && ({ok:1})?.ok === (undefined ?? 1) ? 0 : 1);"\n\n\ndef runtime_problems(plan):\n    missing = ["python"]\n    try:\n        python = plan.get("python", DIRECT_RUNTIME_DEFAULTS["python"])\n        check = subprocess.run([python, "-B", "-c", PYTHON_PROBE], stdin=subprocess.DEVNULL,\n                               capture_output=True, timeout=20)\n        marker = b"MPS_PYTHON_RUNTIME "\n        replies = [line[len(marker):] for line in check.stdout.splitlines() if line.startswith(marker)]\n        if check.returncode == 0 and len(replies) == 1 and len(replies[0]) <= 128:\n            result = json.loads(replies[0])\n            if isinstance(result, list) and len(result) <= 4 and all(item in RUNTIME_PROBLEMS[:-1] for item in result):\n                missing = [item for item in RUNTIME_PROBLEMS[:-1] if item in result]\n    except (OSError, ValueError, subprocess.SubprocessError):\n        pass\n    try:\n        node = plan.get("node", DIRECT_RUNTIME_DEFAULTS["node"])\n        check = subprocess.run([node, "-e", NODE_PROBE], stdin=subprocess.DEVNULL,\n                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)\n        if check.returncode:\n            missing.append("node")\n    except (OSError, subprocess.SubprocessError):\n        missing.append("node")\n    return missing\n\n\n\nimport stat\nimport time\n\n\ndef source_scratch(path, farm):\n    if path is None:\n        return {"state": "skipped"}\n    if not path:\n        return {"state": "invalid"}\n    try:\n        entry = os.stat(path, follow_symlinks=False)\n        if not stat.S_ISDIR(entry.st_mode) or not os.access(path, os.R_OK | os.X_OK):\n            return {"state": "unavailable"}\n        writable = os.access(path, os.W_OK | os.X_OK) and (not farm or (\n            entry.st_uid == os.geteuid() and os.path.realpath(path) == path))\n        return {"state": "ready", "writable": writable}\n    except FileNotFoundError:\n        return {"state": "missing"}\n    except OSError:\n        return {"state": "unavailable"}\n\n\ndef inspect_source(path):\n    if path is None:\n        return {"state": "skipped"}\n    if not path:\n        return {"state": "invalid"}\n    try:\n        entry = os.stat(path, follow_symlinks=False)\n        if stat.S_ISDIR(entry.st_mode):\n            return {"state": "ready", "kind": "folder"} if os.access(path, os.R_OK | os.X_OK) else {"state": "unavailable"}\n        if not stat.S_ISREG(entry.st_mode):\n            return {"state": "unavailable"}\n        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)\n        try:\n            entry = os.fstat(fd)\n            if not stat.S_ISREG(entry.st_mode):\n                return {"state": "unavailable"}\n            result = {"state": "ready", "kind": "file", "bytes": entry.st_size, "modified": entry.st_mtime_ns // 1000000}\n            if entry.st_size:\n                started = time.perf_counter()\n                sample = os.read(fd, min(1024 * 1024, entry.st_size))\n                if sample:\n                    result.update(sampleBytes=len(sample), sampleMs=(time.perf_counter() - started) * 1000)\n            return result\n        finally:\n            os.close(fd)\n    except FileNotFoundError:\n        return {"state": "missing"}\n    except OSError:\n        return {"state": "unavailable"}\n\n\ndef queue_limits(name):\n    result = subprocess.run(["bqueues", "-l", name], stdin=subprocess.DEVNULL, capture_output=True,\n                            text=True, errors="replace", timeout=4, env={**os.environ, "LC_ALL": "C"})\n    if result.returncode or len(result.stdout) > 96 * 1024:\n        return {}\n    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]\n    if [line.partition(":")[2].strip() for line in lines if line.startswith("QUEUE:")] != [name]:\n        return {}\n    limits = {}\n    for index, line in enumerate(lines):\n        if line.startswith("MAXIMUM LIMITS:"):\n            columns = line.partition(":")[2].strip()\n            value_index = index + 1\n            if not columns and value_index < len(lines):\n                columns = lines[value_index]\n                value_index += 1\n            if columns == "RUNLIMIT" and value_index < len(lines):\n                minutes = re.fullmatch(r"([0-9]{1,7}(?:\\.[0-9]{1,3})?)\\s+min", lines[value_index])\n                if minutes and 0 < float(minutes[1]) <= 1_000_000:\n                    limits["runLimitMinutes"] = float(minutes[1])\n        if re.match(r"PRIO\\s+NICE\\s+STATUS(?:\\s|$)", line) and index + 1 < len(lines):\n            status = re.match(r"[0-9]+\\s+-?[0-9]+\\s+(Open|Closed):(Active|Inactive)(?:\\s|$)", lines[index + 1])\n            if status:\n                limits["open"] = status.groups() == ("Open", "Active")\n    return limits\n\n\ndef check_source(user, options):\n    if user.lower() == "all" or pwd.getpwuid(os.geteuid()).pw_name != user:\n        return {"state": "unverified"}\n    config = json.loads(options)\n    queue = {"state": "unsupported"}\n    if config["queue"]:\n        started = time.perf_counter()\n        try:\n            queue = {"state": active_workspace_jobs(user)["state"], "ms": (time.perf_counter() - started) * 1000}\n        except (OSError, ValueError, subprocess.TimeoutExpired):\n            queue = {"state": "unverified"}\n    if config["queueName"]:\n        try:\n            queue.update(queue_limits(config["queueName"]))\n        except (OSError, ValueError, subprocess.TimeoutExpired):\n            pass\n    runtime = {"state": "unsupported"}\n    if config["farm"]:\n        if config["invalidRuntime"]:\n            runtime = {"state": "missing", "missing": config["invalidRuntime"]}\n        else:\n            started = time.perf_counter()\n            missing = runtime_problems(config)\n            runtime = {"state": "missing" if missing else "ready", "missing": missing,\n                       "ms": (time.perf_counter() - started) * 1000}\n    return {"state": "ready", "queue": queue, "runtime": runtime,\n            "scratch": source_scratch(config["scratch"], config["farm"]), "source": inspect_source(config["sourcePath"])}\n\n\ntry:\n    result = check_source(*sys.argv[1:])\nexcept (OSError, KeyError, ValueError, TypeError, RecursionError):\n    result = {"state": "unverified"}\nprint("MPS_SOURCE_CHECK " + json.dumps(result, separators=(",", ":")), flush=True)\n'


def source_check_account(args, identity):
    if not isinstance(identity, dict) or set(identity) != {"host", "port", "user"}:
        return None
    user, _, host = args.host.rpartition("@")
    if (not SSH_ACCOUNT.fullmatch(user) or user.lower() == "all" or identity["user"] != user
            or type(identity["port"]) is not int or identity["port"] != (args.port or 22)
            or identity["host"] != host.lower()):
        return None
    return user, host


def source_check_options(args, request):
    account = source_check_account(args, request.get("identity"))
    if not account or set(request) != {"action", "identity", "settings", "sourcePath"}:
        return None
    user, host = account
    settings = request["settings"]
    if not isinstance(settings, dict) or not settings.keys() <= {"scheduler", "queue", "scratch", "python", "node"}:
        return None
    if any(not isinstance(value, str) or len(value) > 2048 for value in settings.values()):
        return None
    source = request["sourcePath"]
    if not isinstance(source, str) or len(source) > 2048:
        return None
    farm = bool(FARM22_HOST.fullmatch(host)) and settings.get("scheduler") in (None, "", "farm22")
    scratch = settings.get("scratch", "")
    if scratch and (not direct_path(scratch) or farm and (scratch.rsplit("/", 1)[-1] != user or not re.fullmatch(
            r"/lustre/scratch\d{3}/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+", scratch))):
        scratch = ""
    else:
        scratch = scratch or None
    query_queue = farm and configured_scheduler(args) == "farm22"
    queue_name = settings.get("queue", "")
    if not query_queue or queue_name.lower() == "all" or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", queue_name):
        queue_name = ""
    config = {"farm": farm, "queue": query_queue, "queueName": queue_name,
              "scratch": scratch, "sourcePath": (source if direct_path(source) else "") if source else None,
              "invalidRuntime": []}
    for key, default in DIRECT_RUNTIME_DEFAULTS.items():
        runtime = settings.get(key) or default
        # This read-only probe will run only recognized runtime executable names, with fixed argv.
        name = runtime.rsplit("/", 1)[-1]
        binary = re.fullmatch(r"python(?:3(?:\.\d{1,2})?)?", name) if key == "python" else name in ("node", "nodejs")
        if runtime != default and (not direct_path(runtime) or not binary):
            config["invalidRuntime"].append(key)
        else:
            config[key] = runtime
    return user, json.dumps(config, ensure_ascii=False, separators=(",", ":"))


def source_check_reply(text):
    prefix = "MPS_SOURCE_CHECK "
    replies = [line[len(prefix):] for line in text.splitlines() if line.startswith(prefix)]
    if len(replies) != 1 or len(replies[0]) > 2048:
        return {"state": "unverified"}
    try:
        reply = json.loads(replies[0])
    except (ValueError, RecursionError):
        return {"state": "unverified"}
    if not isinstance(reply, dict) or reply.get("state") != "ready":
        return {"state": "unverified"}
    result = {"state": "ready"}
    for key in ("queue", "runtime", "scratch", "source"):
        slot = reply.get(key)
        if not isinstance(slot, dict):
            return {"state": "unverified"}
        states = ("ready", "unsupported", "unverified", "missing") if key in ("queue", "runtime") else (
            "ready", "missing", "unavailable", "skipped", "invalid")
        if slot.get("state") not in states:
            return {"state": "unverified"}
        result[key] = {"state": slot["state"]}
    for key in ("queue", "runtime"):
        ms = reply[key].get("ms")
        if type(ms) in (int, float) and 0 <= ms <= 40000:
            result[key]["ms"] = ms
    minutes = reply["queue"].get("runLimitMinutes")
    if type(minutes) in (int, float) and 0 < minutes <= 1_000_000:
        result["queue"]["runLimitMinutes"] = minutes
    open_for_jobs = reply["queue"].get("open")
    if type(open_for_jobs) is bool:
        result["queue"]["open"] = open_for_jobs
    missing = reply["runtime"].get("missing")
    if isinstance(missing, list) and len(missing) <= len(RUNTIME_PROBLEMS) and all(item in RUNTIME_PROBLEMS for item in missing):
        result["runtime"]["missing"] = [item for item in RUNTIME_PROBLEMS if item in missing]
    writable = reply["scratch"].get("writable")
    if type(writable) is bool and result["scratch"]["state"] == "ready":
        result["scratch"]["writable"] = writable
    source = reply["source"]
    if result["source"]["state"] == "ready" and source.get("kind") in ("file", "folder"):
        result["source"]["kind"] = source["kind"]
        if source["kind"] == "file":
            for field in ("bytes", "modified"):
                if direct_integer(source.get(field), 0, 2**53 - 1):
                    result["source"][field] = source[field]
            sample, ms = source.get("sampleBytes"), source.get("sampleMs")
            if direct_integer(sample, 1, 1024 * 1024) and type(ms) in (int, float) and 0 < ms <= 40000:
                result["source"].update(sampleBytes=sample, sampleMs=ms)
    return result


SESSION_CONTROL = 'import fcntl\n\nimport hashlib\n\nimport json\n\nimport os\n\nfrom pathlib import Path\n\nimport pwd\n\nimport re\n\nimport shlex\n\nimport stat\n\nimport subprocess\n\nimport sys\n\nimport tempfile\n\nimport time\n\nSSH_ACCOUNT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}\\Z")\n\nDIRECT_JOB_TAG = re.compile(r"mps-(analysis|spots|codetrace|overview|models)-(preview-)?[0-9a-f]{8}-[0-9a-f]{3}\\Z")\n\nDIRECT_HASH = re.compile(r"[0-9a-f]{64}\\Z")\n\nDIRECT_LIMIT = 4 * 1024 * 1024\n\nDIRECT_ROOT = "https://sctwissell.github.io/mpsstudio/"\n\nDIRECT_WORKSPACE = ("MPsStudio-v85-7b680e4c21b1.html", "afc67c2630562a680418e7c4f592156d1cfee0fbfe10922bf0c46b302b5d8d58")\n\nDIRECT_ENGINES = {\n    "analysis": (("v140-native-spot.py", "718f859f3f6e4755d5e4181a1f9d2c765c83c4f95941830cac1c60a8effb8f39"),\n                 ("v140-native-spot-worker.cjs", "58cf14f566233aa25ffafa7eff91055232ec81d39244767036554db4e977dc74")),\n    "codetrace": (("v140-code-decoder-runner.py", "d4c083a28392124176c4d0cdc556b721dd0e2d04c99f1809e98c3f46635a8360"),\n                  ("v86-code-decoder-runner.cjs", "fd70d3f768de84b081c54b34cb51dd226cc1422b75702f264b82bc31a0dd3e70")), "overview": (("v136-overview-runner.py", "ff119d31649a6104eabe1454b4263e203b76a21774c02fecd7b4e3c3839d421e"), ("v136-overview-lib.py", "4e881abeba6bbf80fa4fedcb188765ef8a2f7e40e264d2330c52528a7056c02f")), "models": (("v139-dl-setup.py", "80d1675b3e7be9ea0a3e733c7af734d9e4c288d2bc7506f1d00cdde532784924"), ("v139-dl-smoke.py", "4f050371cd1f8dac24ed55f5a121aae87e0c3727444b6dc1e36ab251147bd13d")),  \n}\n\ndef direct_digest(text):\n    return hashlib.sha256(text.encode("utf-8")).hexdigest()\n\ndef direct_path(value):\n    return (isinstance(value, str) and value.startswith("/") and len(value) <= 4096\n            and all(32 <= ord(c) != 127 for c in value)\n            and all(part not in {"", ".", ".."} for part in value[1:].split("/"))\n            and not value.startswith("/Volumes/"))\n\ndef direct_integer(value, lo, hi):\n    return type(value) is int and lo <= value <= hi\n\nDIRECT_RUNTIME_DEFAULTS = {"python": "python3", "node": "node"}\n\nRUNTIME_PROBLEMS = ("python", "python:numpy", "python:PIL", "python:tifffile", "node")\n\ndef direct_plan_fingerprint(plan):\n    canonical = {key: value for key, value in plan.items() if key not in DIRECT_RUNTIME_DEFAULTS\n                 or value != DIRECT_RUNTIME_DEFAULTS[key]}\n    return direct_digest(json.dumps(canonical, sort_keys=True, ensure_ascii=False))\n\ndef check_direct_plan(plan, user):\n    keys = {"tag", "tool", "phase", "scratch", "group", "queue", "workers", "memory", "wall", "method", "methodHash", "fields"}\n    if not isinstance(plan, dict) or not keys <= plan.keys() <= keys | DIRECT_RUNTIME_DEFAULTS.keys():\n        raise ValueError("Choose a generated workspace job plan.")\n    for key, default in DIRECT_RUNTIME_DEFAULTS.items():\n        path = plan.get(key, default)\n        if path != default and (not direct_path(path) or len(path) > 2048):\n            raise ValueError("Use " + default + " or its absolute executable path on the cluster.")\n    tag = DIRECT_JOB_TAG.fullmatch(plan["tag"]) if isinstance(plan["tag"], str) else None\n    if not tag or tag[1] != plan["tool"] or plan["phase"] != ("preview" if tag[2] else "full"):\n        raise ValueError("The workspace job name or workflow step is invalid.")\n    scratch = plan["scratch"]\n    if (not direct_path(scratch) or len(scratch) > 2048 or scratch.rsplit("/", 1)[-1] != user\n            or not re.fullmatch(r"/lustre/scratch\\d{3}/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+", scratch)):\n        raise ValueError("Use your personal Farm22 Lustre scratch directory.")\n    if any(not isinstance(plan[key], str) or not SSH_ACCOUNT.fullmatch(plan[key]) or plan[key] in {".", ".."}\n           for key in ("group", "queue")):\n        raise ValueError("Check the Farm22 billing group and queue.")\n    wall = re.fullmatch(r"(\\d{1,3}):([0-5]\\d)", plan["wall"]) if isinstance(plan["wall"], str) else None\n    if (not wall or not (int(wall[1]) or int(wall[2])) or not direct_integer(plan["workers"], 1, 12)\n            or not direct_integer(plan["memory"], 4, 1024)):\n        raise ValueError("Check the requested CPU slots, memory and wall time.")\n    text, signature = plan["method"], plan["methodHash"]\n    if (not isinstance(text, str) or len(text.encode("utf-8")) > 512 * 1024 or not isinstance(signature, str)\n            or not DIRECT_HASH.fullmatch(signature) or direct_digest(text) != signature):\n        raise ValueError("The method revision does not match this job plan.")\n    method = json.loads(text)\n    if not isinstance(method, dict) or type(method.get("version")) is not int or method["version"] != 1:\n        raise ValueError("Choose a supported workspace method.")\n    if tag[1] == "codetrace":\n        if method.get("kind") != "mpsstudio-codetrace-method" or not isinstance(method.get("settings"), dict):\n            raise ValueError("Choose a Protein Code Decoder method.")\n    elif (method.get("format") != "MPsStudio workflow" or method.get("tool") != tag[1]\n          or not isinstance(method.get("parameters"), dict)):\n        raise ValueError("Choose the method saved in this imaging tool.")\n    fields = plan["fields"]\n    preview = plan["phase"] == "preview"\n    if not isinstance(fields, list) or not (0 if tag[1] == "models" else 1) <= len(fields) <= (0 if tag[1] == "models" else 1 if preview else 384):\n        raise ValueError("Choose between one and 384 explicit image fields, or one preview region.")\n    for field in fields:\n        if not isinstance(field, dict) or set(field) != {"path", "companion", "roi", "width", "height", "size", "modified"}:\n            raise ValueError("An image field is malformed.")\n        path, companion, roi = field["path"], field["companion"], field["roi"]\n        width, height = field["width"], field["height"]\n        if (not direct_path(path) or not path.lower().endswith((".tif", ".tiff"))\n                or not isinstance(companion, str) or companion and (not direct_path(companion)\n                    or not companion.lower().endswith((".ome", ".xml")))\n                or not direct_integer(width, 1, 2**31 - 1) or not direct_integer(height, 1, 2**31 - 1)):\n            raise ValueError("An image file, companion or image dimensions are invalid.")\n        if roi is not None and (not isinstance(roi, list) or len(roi) != 4\n                                or any(not direct_integer(v, 0 if i < 2 else 1, 2**31 - 1) for i, v in enumerate(roi))):\n            raise ValueError("The native preview region is invalid.")\n        pixels = roi[2] * roi[3] if roi else width * height\n        if (preview and roi is None) or pixels > (8_000_000 if preview or tag[1] == "codetrace" else 300_000_000):\n            raise ValueError("Choose a native region within this method\'s image size limit.")\n        for key in ("size", "modified"):\n            if field[key] is not None and not direct_integer(field[key], 1, 2**53 - 1):\n                raise ValueError("An image source stamp is invalid.")\n\ndef get_asset(folder, name, checksum):\n    path = folder / name\n    subprocess.run(["curl", "-fsSL", "--proto", "=https", "--proto-redir", "=https", "--max-time", "120",\n                    "--output", str(path), DIRECT_ROOT + name], check=True, stdin=subprocess.DEVNULL,\n                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=130)\n    with path.open("rb") as source:\n        digest = hashlib.sha256()\n        while data := source.read(256 * 1024):\n            digest.update(data)\n    if digest.hexdigest() != checksum:\n        raise ValueError("Asset revision mismatch.")\n\ndef lookup(user, tag):\n    if user.lower() == "all" or pwd.getpwuid(os.geteuid()).pw_name != user:\n        return "unverified", ""\n    try:\n        process = subprocess.run(\n            ["bjobs", "-a", "-u", user, "-J", tag, "-noheader", "-o", "jobid user stat job_name"],\n            stdin=subprocess.DEVNULL, capture_output=True, text=True,\n            errors="replace", timeout=4, env={**os.environ, "LC_ALL": "C"},\n        )\n    except FileNotFoundError:\n        raise SessionSchedulerError("scheduler-command-unavailable") from None\n    except subprocess.TimeoutExpired:\n        raise SessionSchedulerError("scheduler-timeout") from None\n    except OSError:\n        raise SessionSchedulerError("scheduler-unavailable") from None\n    missing = "Job <" + tag + "> is not found"\n    output = (process.stdout + "\\n" + process.stderr).splitlines()\n    if process.returncode:\n        if any(line.strip().rstrip(".") == missing for line in output):\n            return "not-found", ""\n        return "unverified", ""\n    matches = set()\n    for line in process.stdout.splitlines():\n        parts = line.split()\n        if len(parts) == 4 and parts[1] == user and parts[3] == tag and re.fullmatch(r"[1-9][0-9]{0,19}", parts[0]):\n            matches.add((parts[0], parts[2]))\n    if len(matches) == 1:\n        job_id, status = matches.pop()\n        state = {\n            "PEND": "queued", "WAIT": "queued", "PROV": "queued", "FWD_PEND": "queued",\n            "RUN": "running", "DONE": "completed", "EXIT": "failed",\n            "PSUSP": "suspended", "USUSP": "suspended", "SSUSP": "suspended",\n            "UNKWN": "unknown", "UNKNOWN": "unknown", "ZOMBI": "unknown",\n        }.get(status)\n        if state:\n            return state, job_id\n    if not matches and any(line.strip().rstrip(".") == missing for line in output):\n        return "not-found", ""\n    return "unverified", ""\n\nPYTHON_PROBE = \'import importlib\\nimport json\\nimport sys\\n\\nmissing = []\\nif sys.version_info < (3, 8):\\n    missing.append("python")\\nelse:\\n    for name, modules in (("numpy", ("numpy",)), ("PIL", ("PIL.Image", "PIL.ImageDraw")), ("tifffile", ("tifffile",))):\\n        try:\\n            for module in modules:\\n                importlib.import_module(module)\\n        except Exception:\\n            missing.append("python:" + name)\\nprint("MPS_PYTHON_RUNTIME " + json.dumps(missing))\\n\'\n\nNODE_PROBE = "require(\'node:fs\');\\nrequire(\'node:assert/strict\');\\nconst capabilities = typeof Object.hasOwn === \'function\' && typeof \'\'.replaceAll === \'function\';\\nprocess.exit(capabilities && ({ok:1})?.ok === (undefined ?? 1) ? 0 : 1);"\n\ndef runtime_problems(plan):\n    missing = ["python"]\n    try:\n        python = plan.get("python", DIRECT_RUNTIME_DEFAULTS["python"])\n        check = subprocess.run([python, "-B", "-c", PYTHON_PROBE], stdin=subprocess.DEVNULL,\n                               capture_output=True, timeout=20)\n        marker = b"MPS_PYTHON_RUNTIME "\n        replies = [line[len(marker):] for line in check.stdout.splitlines() if line.startswith(marker)]\n        if check.returncode == 0 and len(replies) == 1 and len(replies[0]) <= 128:\n            result = json.loads(replies[0])\n            if isinstance(result, list) and len(result) <= 4 and all(item in RUNTIME_PROBLEMS[:-1] for item in result):\n                missing = [item for item in RUNTIME_PROBLEMS[:-1] if item in result]\n    except (OSError, ValueError, subprocess.SubprocessError):\n        pass\n    try:\n        node = plan.get("node", DIRECT_RUNTIME_DEFAULTS["node"])\n        check = subprocess.run([node, "-e", NODE_PROBE], stdin=subprocess.DEVNULL,\n                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)\n        if check.returncode:\n            missing.append("node")\n    except (OSError, subprocess.SubprocessError):\n        missing.append("node")\n    return missing\n\nSESSION_ID = re.compile(r"[a-f0-9]{24}\\Z")\nSESSION_JOB_ID = re.compile(r"[1-9][0-9]{0,19}\\Z")\nSESSION_PROFILE_FIELDS = {"scratch", "group", "queue", "workers", "memory", "wall"}\nSESSION_TASK_LIMIT = 512\n\n\ndef session_profile(settings, user, host):\n    if (not isinstance(settings, dict) or not SESSION_PROFILE_FIELDS <= settings.keys() <= SESSION_PROFILE_FIELDS | {"python", "node"}\n            or user.lower() == "all"):\n        raise ValueError("Check the Farm22 session settings.")\n    scratch = settings["scratch"]\n    if (not direct_path(scratch) or len(scratch) > 2048 or scratch.rsplit("/", 1)[-1] != user\n            or not re.fullmatch(r"/lustre/scratch\\d{3}/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+", scratch)):\n        raise ValueError("Use your personal Farm22 Lustre scratch folder.")\n    profile = {"user": user, "host": host, "scratch": scratch}\n    for name in ("group", "queue"):\n        value = settings[name]\n        if not isinstance(value, str) or not SSH_ACCOUNT.fullmatch(value) or value.lower() == "all":\n            raise ValueError("Enter the Farm22 billing group and queue.")\n        profile[name] = value\n    for name, low, high in (("workers", 1, 12), ("memory", 4, 1024)):\n        value = settings[name]\n        if isinstance(value, str) and re.fullmatch(r"[0-9]{1,4}", value):\n            value = int(value)\n        if not direct_integer(value, low, high):\n            raise ValueError("Check session CPU slots and memory.")\n        profile[name] = value\n    wall = settings["wall"]\n    duration = re.fullmatch(r"(\\d{1,3}):([0-5]\\d)", wall) if isinstance(wall, str) else None\n    if not duration or not any(map(int, duration.groups())):\n        raise ValueError("Enter a session wall time in hours and minutes.")\n    profile["wall"] = f"{int(duration[1])}:{duration[2]}"\n    for name, default in DIRECT_RUNTIME_DEFAULTS.items():\n        value = settings.get(name, default)\n        if value != default and (not direct_path(value) or len(value) > 2048):\n            raise ValueError("Use " + default + " or its absolute executable path on Farm22.")\n        profile[name] = value\n    return profile\n\n\ndef session_payload(request, user, host):\n    action = request.get("action")\n    extra = {"session_start": set(), "session_status": set(), "session_enqueue": {"jobId", "plan"}, "session_task_status": {"tag"},\n             "session_stop": {"jobId"}, "session_kill": {"jobId"},\n             "session_retry_source": {"failedTag", "jobId", "plan"},\n             "session_cancel_preview": {"jobId", "tag"}}\n    if action not in extra or set(request) != {"action", "identity", "settings"} | extra[action]:\n        raise ValueError("Choose a supported Farm22 session action.")\n    profile = session_profile(request["settings"], user, host)\n    message = {"action": action, "profile": profile}\n    if action in ("session_enqueue", "session_retry_source"):\n        plan, job_id = request["plan"], request["jobId"]\n        if not isinstance(job_id, str) or not SESSION_JOB_ID.fullmatch(job_id):\n            raise ValueError("Check the current Farm22 allocation before adding work.")\n        check_direct_plan(plan, user)\n        keys = SESSION_PROFILE_FIELDS | {"python", "node"}\n        settings = {key: plan[key] for key in keys if key in plan}\n        if session_profile(settings, user, host) != profile:\n            raise ValueError("Use the same compute settings as the selected session.")\n        message.update(jobId=job_id, plan=plan)\n        if action == "session_retry_source":\n            retry_source_fields(request, message)\n\n    if action in ("session_stop", "session_kill", "session_cancel_preview"):\n        job_id = request["jobId"]\n        if not isinstance(job_id, str) or not SESSION_JOB_ID.fullmatch(job_id):\n            raise ValueError("Choose a verified Farm22 allocation.")\n        message["jobId"] = job_id\n    if action in ("session_task_status", "session_cancel_preview"):\n        tag = request["tag"]\n        match = DIRECT_JOB_TAG.fullmatch(tag) if isinstance(tag, str) else None\n        if not match or action == "session_cancel_preview" and not match[2]:\n            raise ValueError("Choose a submitted workspace preview." if action == "session_cancel_preview"\n                             else "Choose a submitted workspace task.")\n        message["tag"] = tag\n    return message\n\n\n\nSESSION_WORKER_SOURCE = \'import signal\\nimport threading\\n\\nimport fcntl\\n\\nimport hashlib\\n\\nimport json\\n\\nimport os\\n\\nfrom pathlib import Path\\n\\nimport pwd\\n\\nimport re\\n\\nimport shlex\\n\\nimport stat\\n\\nimport subprocess\\n\\nimport sys\\n\\nimport tempfile\\n\\nimport time\\n\\nSSH_ACCOUNT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}\\\\Z")\\n\\nDIRECT_JOB_TAG = re.compile(r"mps-(analysis|spots|codetrace|overview|models)-(preview-)?[0-9a-f]{8}-[0-9a-f]{3}\\\\Z")\\n\\nDIRECT_HASH = re.compile(r"[0-9a-f]{64}\\\\Z")\\n\\nDIRECT_LIMIT = 4 * 1024 * 1024\\n\\nDIRECT_WORKSPACE = ("MPsStudio-v85-7b680e4c21b1.html", "afc67c2630562a680418e7c4f592156d1cfee0fbfe10922bf0c46b302b5d8d58")\\n\\nDIRECT_ENGINES = {\\n    "analysis": (("v140-native-spot.py", "718f859f3f6e4755d5e4181a1f9d2c765c83c4f95941830cac1c60a8effb8f39"),\\n                 ("v140-native-spot-worker.cjs", "58cf14f566233aa25ffafa7eff91055232ec81d39244767036554db4e977dc74")),\\n    "codetrace": (("v140-code-decoder-runner.py", "d4c083a28392124176c4d0cdc556b721dd0e2d04c99f1809e98c3f46635a8360"),\\n                  ("v86-code-decoder-runner.cjs", "fd70d3f768de84b081c54b34cb51dd226cc1422b75702f264b82bc31a0dd3e70")), "overview": (("v136-overview-runner.py", "ff119d31649a6104eabe1454b4263e203b76a21774c02fecd7b4e3c3839d421e"), ("v136-overview-lib.py", "4e881abeba6bbf80fa4fedcb188765ef8a2f7e40e264d2330c52528a7056c02f")), "models": (("v139-dl-setup.py", "80d1675b3e7be9ea0a3e733c7af734d9e4c288d2bc7506f1d00cdde532784924"), ("v139-dl-smoke.py", "4f050371cd1f8dac24ed55f5a121aae87e0c3727444b6dc1e36ab251147bd13d")),  \\n}\\n\\ndef direct_digest(text):\\n    return hashlib.sha256(text.encode("utf-8")).hexdigest()\\n\\ndef direct_path(value):\\n    return (isinstance(value, str) and value.startswith("/") and len(value) <= 4096\\n            and all(32 <= ord(c) != 127 for c in value)\\n            and all(part not in {"", ".", ".."} for part in value[1:].split("/"))\\n            and not value.startswith("/Volumes/"))\\n\\ndef direct_integer(value, lo, hi):\\n    return type(value) is int and lo <= value <= hi\\n\\nDIRECT_RUNTIME_DEFAULTS = {"python": "python3", "node": "node"}\\n\\nRUNTIME_PROBLEMS = ("python", "python:numpy", "python:PIL", "python:tifffile", "node")\\n\\ndef check_direct_plan(plan, user):\\n    keys = {"tag", "tool", "phase", "scratch", "group", "queue", "workers", "memory", "wall", "method", "methodHash", "fields"}\\n    if not isinstance(plan, dict) or not keys <= plan.keys() <= keys | DIRECT_RUNTIME_DEFAULTS.keys():\\n        raise ValueError("Choose a generated workspace job plan.")\\n    for key, default in DIRECT_RUNTIME_DEFAULTS.items():\\n        path = plan.get(key, default)\\n        if path != default and (not direct_path(path) or len(path) > 2048):\\n            raise ValueError("Use " + default + " or its absolute executable path on the cluster.")\\n    tag = DIRECT_JOB_TAG.fullmatch(plan["tag"]) if isinstance(plan["tag"], str) else None\\n    if not tag or tag[1] != plan["tool"] or plan["phase"] != ("preview" if tag[2] else "full"):\\n        raise ValueError("The workspace job name or workflow step is invalid.")\\n    scratch = plan["scratch"]\\n    if (not direct_path(scratch) or len(scratch) > 2048 or scratch.rsplit("/", 1)[-1] != user\\n            or not re.fullmatch(r"/lustre/scratch\\\\d{3}/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+", scratch)):\\n        raise ValueError("Use your personal Farm22 Lustre scratch directory.")\\n    if any(not isinstance(plan[key], str) or not SSH_ACCOUNT.fullmatch(plan[key]) or plan[key] in {".", ".."}\\n           for key in ("group", "queue")):\\n        raise ValueError("Check the Farm22 billing group and queue.")\\n    wall = re.fullmatch(r"(\\\\d{1,3}):([0-5]\\\\d)", plan["wall"]) if isinstance(plan["wall"], str) else None\\n    if (not wall or not (int(wall[1]) or int(wall[2])) or not direct_integer(plan["workers"], 1, 12)\\n            or not direct_integer(plan["memory"], 4, 1024)):\\n        raise ValueError("Check the requested CPU slots, memory and wall time.")\\n    text, signature = plan["method"], plan["methodHash"]\\n    if (not isinstance(text, str) or len(text.encode("utf-8")) > 512 * 1024 or not isinstance(signature, str)\\n            or not DIRECT_HASH.fullmatch(signature) or direct_digest(text) != signature):\\n        raise ValueError("The method revision does not match this job plan.")\\n    method = json.loads(text)\\n    if not isinstance(method, dict) or type(method.get("version")) is not int or method["version"] != 1:\\n        raise ValueError("Choose a supported workspace method.")\\n    if tag[1] == "codetrace":\\n        if method.get("kind") != "mpsstudio-codetrace-method" or not isinstance(method.get("settings"), dict):\\n            raise ValueError("Choose a Protein Code Decoder method.")\\n    elif (method.get("format") != "MPsStudio workflow" or method.get("tool") != tag[1]\\n          or not isinstance(method.get("parameters"), dict)):\\n        raise ValueError("Choose the method saved in this imaging tool.")\\n    fields = plan["fields"]\\n    preview = plan["phase"] == "preview"\\n    if not isinstance(fields, list) or not (0 if tag[1] == "models" else 1) <= len(fields) <= (0 if tag[1] == "models" else 1 if preview else 384):\\n        raise ValueError("Choose between one and 384 explicit image fields, or one preview region.")\\n    for field in fields:\\n        if not isinstance(field, dict) or set(field) != {"path", "companion", "roi", "width", "height", "size", "modified"}:\\n            raise ValueError("An image field is malformed.")\\n        path, companion, roi = field["path"], field["companion"], field["roi"]\\n        width, height = field["width"], field["height"]\\n        if (not direct_path(path) or not path.lower().endswith((".tif", ".tiff"))\\n                or not isinstance(companion, str) or companion and (not direct_path(companion)\\n                    or not companion.lower().endswith((".ome", ".xml")))\\n                or not direct_integer(width, 1, 2**31 - 1) or not direct_integer(height, 1, 2**31 - 1)):\\n            raise ValueError("An image file, companion or image dimensions are invalid.")\\n        if roi is not None and (not isinstance(roi, list) or len(roi) != 4\\n                                or any(not direct_integer(v, 0 if i < 2 else 1, 2**31 - 1) for i, v in enumerate(roi))):\\n            raise ValueError("The native preview region is invalid.")\\n        pixels = roi[2] * roi[3] if roi else width * height\\n        if (preview and roi is None) or pixels > (8_000_000 if preview or tag[1] == "codetrace" else 300_000_000):\\n            raise ValueError("Choose a native region within this method\\\'s image size limit.")\\n        for key in ("size", "modified"):\\n            if field[key] is not None and not direct_integer(field[key], 1, 2**53 - 1):\\n                raise ValueError("An image source stamp is invalid.")\\n\\nclass TaskInputError(OSError):\\n    pass\\n\\n\\ndef check_inputs(plan):\\n    for field in plan["fields"]:\\n        for kind in ("path", "companion"):\\n            address = field[kind]\\n            if not address:\\n                continue\\n            try:\\n                fd = os.open(address, os.O_RDONLY | os.O_NONBLOCK)\\n                try:\\n                    info = os.fstat(fd)\\n                finally:\\n                    os.close(fd)\\n            except (FileNotFoundError, NotADirectoryError):\\n                raise TaskInputError("source-missing") from None\\n            except OSError:\\n                raise TaskInputError("source-unreadable") from None\\n            if not stat.S_ISREG(info.st_mode):\\n                raise TaskInputError("source-unreadable")\\n            if kind == "path" and (field["size"] and field["size"] != info.st_size\\n                                  or field["modified"] and abs(field["modified"] - info.st_mtime_ns // 1_000_000) > 1):\\n                raise TaskInputError("source-revision-changed")\\n\\nANALYSIS_CROP_RUNNER = \\\'#!/usr/bin/env python3\\\\n"""Run a saved MPsStudio analysis method on a single uint16 OME-TIFF field."""\\\\nimport argparse\\\\nimport csv\\\\nfrom datetime import datetime, timezone\\\\nimport hashlib\\\\nimport json\\\\nimport math\\\\nimport os\\\\nfrom pathlib import Path\\\\nimport re\\\\nimport shutil\\\\nimport subprocess\\\\nimport tempfile\\\\nimport xml.etree.ElementTree as ET\\\\n\\\\nimport numpy as np\\\\nfrom PIL import Image, ImageDraw\\\\nimport tifffile\\\\n\\\\n\\\\nMASKS = ("nuclei", "cell", "cytoplasm", "estimated-membrane", "puncta")\\\\n\\\\n\\\\ndef physical_size(pixels, axis):\\\\n    key = "PhysicalSize" + axis\\\\n    unit = pixels.get(key + "Unit", "µm").replace("μ", "µ")\\\\n    try:\\\\n        value = float(pixels.get(key, "")) * {"µm": 1, "um": 1, "nm": .001, "mm": 1000}[unit]\\\\n    except (KeyError, ValueError):\\\\n        return None\\\\n    return value if math.isfinite(value) and value > 0 else None\\\\n\\\\n\\\\ndef channel_key(name):\\\\n    return " ".join(name.lower().split())\\\\n\\\\n\\\\ndef recipe_channels(recipe):\\\\n    if recipe.get("format") == "mpsstudio-spot-to-cell-setup" and recipe.get("version") == 1:\\\\n        roles = {role: recipe["channels"][role] for role in ("nuclear", "spot")}\\\\n        mode = recipe["boundary"]["method"]\\\\n        if mode == "guided":\\\\n            roles["guidance"] = recipe["channels"]["guidance"]\\\\n        elif mode != "inferred":\\\\n            raise ValueError("Use a saved image-guided or fixed-distance Spot-to-cell setup.")\\\\n        return roles, "spots", True\\\\n    if recipe.get("format") == "MPsStudio workflow" and recipe.get("version") == 1 and recipe.get("tool") in ("analysis", "spots"):\\\\n        method = recipe["parameters"]\\\\n        slots = method["slots"]\\\\n        if not isinstance(slots, list) or not 1 <= len(slots) <= 12:\\\\n            raise ValueError("Choose between one and twelve saved masks.")\\\\n        if method.get("t", 1) != 1 or method.get("z", 1) != 1:\\\\n            raise ValueError("Choose time 1 and a single 2D projection.")\\\\n        titles = {}\\\\n        for slot in slots:\\\\n            for title in (slot["channel"], slot.get("guidanceChannel")):\\\\n                if title:\\\\n                    titles.setdefault(channel_key(title), title)\\\\n        if not titles:\\\\n            raise ValueError("Choose a source channel for the saved masks.")\\\\n        return {f"channel-{i}": name for i, name in enumerate(titles.values())}, recipe["tool"], False\\\\n    raise ValueError("Choose an MPsStudio Spot-to-cell setup or an Image Analysis workflow job.")\\\\n\\\\n\\\\ndef channel_mapping(tiff, path, companion, roles):\\\\n    if companion and companion.stat().st_size > 64 * 1024 * 1024:\\\\n        raise ValueError("Choose an OME companion file under 64 MiB.")\\\\n    document = companion.read_bytes() if companion else tiff.ome_metadata\\\\n    if not document or len(document) > 64 * 1024 * 1024:\\\\n        raise ValueError("Provide embedded OME metadata or a matching OME companion file under 64 MiB.")\\\\n    if not all(isinstance(name, str) and channel_key(name) for name in roles.values()):\\\\n        raise ValueError("The saved setup has a missing channel name.")\\\\n    matches = []\\\\n    for image in ET.fromstring(document).findall("{*}Image"):\\\\n        px = image.find("{*}Pixels")\\\\n        if px is None or px.get("SizeZ", "1") != "1" or px.get("SizeT", "1") != "1":\\\\n            continue\\\\n        names = [item.get("Name", "") for item in px.findall("{*}Channel")]\\\\n        if any(item.get("SamplesPerPixel", "1") != "1" for item in px.findall("{*}Channel")):\\\\n            continue\\\\n        indexes = {}\\\\n        for data in px.findall("{*}TiffData"):\\\\n            uuid = data.find("{*}UUID")\\\\n            linked = uuid.get("FileName", "") if uuid is not None else ""\\\\n            if linked and Path(linked.replace("\\\\\\\\\\\\\\\\", "/")).name != path.name:\\\\n                continue\\\\n            if companion and not linked:\\\\n                continue\\\\n            first = int(data.get("FirstC", "0"))\\\\n            start = int(data.get("IFD", "0"))\\\\n            count = int(data.get("PlaneCount", "1" if data.get("IFD") is not None else str(len(names))))\\\\n            if first < 0 or start < 0 or count < 1 or first + count > len(names) or start + count > len(tiff.pages):\\\\n                raise ValueError("OME metadata contains an invalid TIFF plane mapping.")\\\\n            for offset in range(count):\\\\n                channel, ifd = first + offset, start + offset\\\\n                if channel in indexes and indexes[channel] != ifd:\\\\n                    raise ValueError("OME metadata maps a channel to multiple TIFF pages.")\\\\n                indexes[channel] = ifd\\\\n        if len(set(indexes.values())) != len(indexes):\\\\n            raise ValueError("OME metadata maps multiple channels to one TIFF page.")\\\\n        match = {}\\\\n        for role, name in roles.items():\\\\n            choices = [index for index, candidate in enumerate(names) if channel_key(candidate) == channel_key(name)]\\\\n            if len(choices) == 1 and choices[0] in indexes:\\\\n                index = choices[0]\\\\n                match[role] = {"name": names[index], "ifd": indexes[index]}\\\\n        if len(match) == len(roles):\\\\n            matches.append((match, [physical_size(px, "X"), physical_size(px, "Y")]))\\\\n    if len(matches) != 1:\\\\n        raise ValueError("Could not uniquely map the saved channel names to a single-Z, single-time OME field.")\\\\n    return matches[0]\\\\n\\\\n\\\\ndef read_crop(page, roi):\\\\n    """Decode the intersecting native TIFF segments instead of expanding the full field."""\\\\n    x, y, width, height = roi\\\\n    right, bottom = x + width, y + height\\\\n    field_h, field_w = page.shape\\\\n    tile_h = page.tilelength if page.is_tiled else page.rowsperstrip\\\\n    tile_w = page.tilewidth if page.is_tiled else field_w\\\\n    columns = math.ceil(field_w / tile_w)\\\\n    offsets, counts = page.dataoffsets, page.databytecounts\\\\n    if len(offsets) != columns * math.ceil(field_h / tile_h) or len(counts) != len(offsets):\\\\n        raise ValueError("TIFF segments do not match the native field geometry.")\\\\n    output = np.full((height, width), getattr(page, "nodata", None) or 0, dtype="<u2")\\\\n    handle = page.parent.filehandle\\\\n    options = {name: value for name in ("jpegtables", "jpegheader") if (value := getattr(page, name, None)) is not None}\\\\n    for row in range(y // tile_h, math.ceil(bottom / tile_h)):\\\\n        native_y = row * tile_h\\\\n        a, b = max(y, native_y), min(bottom, native_y + tile_h)\\\\n        for column in range(x // tile_w, math.ceil(right / tile_w)):\\\\n            native_x = column * tile_w\\\\n            l, r = max(x, native_x), min(right, native_x + tile_w)\\\\n            index = row * columns + column\\\\n            if not offsets[index] or not counts[index]:\\\\n                continue\\\\n            handle.seek(offsets[index])\\\\n            encoded = handle.read(counts[index])\\\\n            if len(encoded) != counts[index]:\\\\n                raise ValueError(f"TIFF segment {index} is incomplete.")\\\\n            pixels, position, _ = page.decode(encoded, index, **options)\\\\n            if pixels is None or tuple(position) != (0, 0, native_y, native_x, 0):\\\\n                raise ValueError(f"TIFF segment {index} decoded at an unexpected position.")\\\\n            output[a-y:b-y, l-x:r-x] = pixels[0, a-native_y:b-native_y, l-native_x:r-native_x, 0]\\\\n    return output\\\\n\\\\n\\\\ndef stage_plane(page, output, roi, workers, scratch):\\\\n    x, y, width, height = roi\\\\n    if (height, width) != page.shape:\\\\n        try:\\\\n            crop = read_crop(page, roi)\\\\n        except (NotImplementedError, ValueError):\\\\n            # Keep support for unusual layouts through the original reader.\\\\n            pass\\\\n        else:\\\\n            crop.tofile(output)\\\\n            return\\\\n    array = page.asarray(out=f"memmap:{scratch}", maxworkers=workers)\\\\n    raster = np.memmap(output, dtype="<u2", mode="w+", shape=(height, width))\\\\n    for start in range(0, height, 160):\\\\n        end = min(height, start + 160)\\\\n        raster[start:end] = array[y + start:y + end, x:x + width]\\\\n    raster.flush()\\\\n    del raster, array\\\\n\\\\n\\\\ndef dump(path, values):\\\\n    path.write_text(json.dumps(values, ensure_ascii=False, indent=2) + "\\\\\\\\n", encoding="utf-8")\\\\n\\\\n\\\\ndef stage(message):\\\\n    print(message, flush=True)\\\\n\\\\n\\\\ndef overview(folder, output, native_masks, channels, report, shape, mode):\\\\n    height, width = shape\\\\n    step = max(1, math.ceil(max(width, height) / 900))\\\\n    primary = "spot" if "spot" in channels else next(iter(channels))\\\\n    if mode == "spots" and "selectedMasks" in report:\\\\n        spot_id = report["selectedMasks"]["spot"]\\\\n        spot_name = next(slot["channel"] for slot in report["setup"]["slots"] if slot["id"] == spot_id)\\\\n        primary = next(key for key, channel in channels.items() if channel_key(channel["name"]) == channel_key(spot_name))\\\\n    intensity = np.memmap(folder / (primary + ".u16"), mode="r", dtype="<u2", shape=shape)[::step, ::step]\\\\n    lo, hi = np.quantile(intensity, (.02, .997))\\\\n    signal = np.uint8(np.clip((intensity.astype(np.float32) - lo) / max(1, hi - lo), 0, 1) ** .72 * 180)\\\\n    pixels = np.repeat(signal[..., None], 3, axis=-1)\\\\n    if mode == "spots":\\\\n        setup = report["setup"]\\\\n        if "selectedMasks" in report:\\\\n            selection = report["selectedMasks"]["parent"]\\\\n            region = next(slot.get("inferredRegion") for slot in setup["slots"] if slot["id"] == selection)\\\\n        else:\\\\n            region = setup["boundary"]["region"]\\\\n        parent = region if region in ("cell", "cytoplasm") else "parent"\\\\n        masks = [(parent, (41, 225, 202))] if parent in native_masks else []\\\\n        if "nuclei" in native_masks:\\\\n            masks.append(("nuclei", (172, 150, 248)))\\\\n    else:\\\\n        masks = zip(native_masks[:3], [(41, 225, 202), (172, 150, 248), (255, 186, 75)])\\\\n    for name, color in masks:\\\\n        labels = np.memmap(folder / (name + ".i32"), mode="r", dtype="<i4", shape=shape)[::step, ::step]\\\\n        edges = np.zeros(labels.shape, dtype=bool)\\\\n        edges[1:, :] |= labels[1:, :] != labels[:-1, :]\\\\n        edges[:, 1:] |= labels[:, 1:] != labels[:, :-1]\\\\n        edges[:-1, :] |= labels[:-1, :] != labels[1:, :]\\\\n        edges[:, :-1] |= labels[:, :-1] != labels[:, 1:]\\\\n        pixels[edges & (labels > 0)] = color\\\\n    preview = Image.fromarray(pixels)\\\\n    top = 35\\\\n    image = Image.new("RGB", (max(425, preview.width), preview.height + top), (17, 27, 30))\\\\n    image.paste(preview, (0, top))\\\\n    draw = ImageDraw.Draw(image)\\\\n    if mode == "spots":\\\\n        draw.text((8, 6), "Source spot channel | Cyan parent | Lilac nuclei", fill="white")\\\\n        draw.text((8, 19), "Gold assigned spots | Pink other detections", fill="white")\\\\n        with (output / "spots.csv").open(encoding="utf-8", newline="") as file:\\\\n            for row in csv.DictReader(file):\\\\n                x = (float(row["roiPeakX"] or row["x"]) - .5) / step\\\\n                y = (float(row["roiPeakY"] or row["y"]) - .5) / step + top\\\\n                color = (255, 196, 73) if row["status"] == "assigned" else (237, 118, 181)\\\\n                draw.ellipse((x - 1.8, y - 1.8, x + 1.8, y + 1.8), outline=color)\\\\n    else:\\\\n        draw.text((8, 10), "First three completed mask outlines in result order", fill="white")\\\\n    image.save(output / "overview.png", optimize=True)\\\\n\\\\n\\\\ndef main():\\\\n    parser = argparse.ArgumentParser(description=__doc__)\\\\n    parser.add_argument("tiff", type=Path)\\\\n    parser.add_argument("--setup", type=Path, required=True, help="Saved .spot-setup.json or .mpsjob from the workspace")\\\\n    parser.add_argument("--workspace", type=Path, required=True, help="Pinned released MPsStudio HTML asset")\\\\n    parser.add_argument("--workspace-sha256", required=True)\\\\n    parser.add_argument("--companion", type=Path, help="Matching .companion.ome if OME metadata is external")\\\\n    parser.add_argument("--output", type=Path, required=True, help="New private result folder")\\\\n    parser.add_argument("--roi", type=int, nargs=4, metavar=("X", "Y", "W", "H"), help="Native pixel crop")\\\\n    parser.add_argument("--large-field", action="store_true", help="Allow 300 million pixels with identical masks and standard object limits")\\\\n    parser.add_argument("--workers", type=int, default=4, help="TIFF reader workers, one to twelve")\\\\n    parser.add_argument("--node", default="node", help="Node.js executable")\\\\n    args = parser.parse_args()\\\\n    if not 1 <= args.workers <= 12 or not re.fullmatch("[0-9a-f]{64}", args.workspace_sha256):\\\\n        parser.error("Choose one to twelve reader workers and the released workspace\\\\\\\'s SHA-256.")\\\\n    if args.setup.stat().st_size > 4 * 1024 * 1024:\\\\n        parser.error("Choose a saved setup under 4 MiB.")\\\\n    setup_bytes = args.setup.read_bytes()\\\\n    setup = json.loads(setup_bytes)\\\\n    roles, mode, starter = recipe_channels(setup)\\\\n    if starter and len(setup_bytes) > 16384:\\\\n        parser.error("Choose a saved *.spot-setup.json under 16 KB.")\\\\n    if not shutil.which(args.node):\\\\n        parser.error("Node.js is unavailable on this compute node.")\\\\n    worker = Path(__file__).with_name("v126-native-spot-worker.cjs").resolve(strict=True)\\\\n    source = args.tiff.resolve(strict=True)\\\\n    workspace = args.workspace.resolve(strict=True)\\\\n    with workspace.open("rb") as asset:\\\\n        if hashlib.file_digest(asset, "sha256").hexdigest() != args.workspace_sha256:\\\\n            parser.error("The workspace does not match the expected SHA-256.")\\\\n    started = datetime.now(timezone.utc).isoformat()\\\\n    with tifffile.TiffFile(source) as tiff:\\\\n        channels, physical = channel_mapping(tiff, source, args.companion, roles)\\\\n        page = tiff.pages[next(iter(channels.values()))["ifd"]]\\\\n        if len(page.shape) != 2:\\\\n            raise ValueError("Choose a 2D XY field.")\\\\n        source_height, source_width = page.shape\\\\n        x, y, width, height = args.roi or (0, 0, source_width, source_height)\\\\n        maximum = 300_000_000 if args.large_field else 8_000_000\\\\n        if min(x, y) < 0 or min(width, height) <= 0 or x + width > source_width or y + height > source_height or width * height > maximum:\\\\n            raise ValueError("Choose a valid native ROI within the analysis size limit.")\\\\n        for role, channel in channels.items():\\\\n            page = tiff.pages[channel["ifd"]]\\\\n            dtype = np.dtype(page.dtype)\\\\n            if page.shape != (source_height, source_width) or dtype.kind != "u" or dtype.itemsize != 2 or page.axes != "YX":\\\\n                raise ValueError(f"{role} must be a uint16 XY plane on the same native grid.")\\\\n        if starter and not all(physical) and (setup["boundary"]["unit"] == "um" or setup["assignment"]["areaUnit"] == "um2"):\\\\n            raise ValueError("The setup requires OME X and Y pixel sizes.")\\\\n        args.output.mkdir(mode=0o700)\\\\n        output = args.output.resolve()\\\\n        with tempfile.TemporaryDirectory(prefix=".native-", dir=output) as temp_dir:\\\\n            temp = Path(temp_dir)\\\\n            stamped_setup = temp / "setup.json"\\\\n            stamped_setup.write_bytes(setup_bytes)\\\\n            input_data = {"width": width, "height": height, "pixelSizeUm": physical, "channels": channels, "origin": [x, y], "sourceName": source.name}\\\\n            dump(temp / "input.json", input_data)\\\\n            for role, channel in channels.items():\\\\n                stage(f"Decoding TIFF page {channel[\\\\\\\'ifd\\\\\\\']} for {role}.")\\\\n                stage_plane(tiff.pages[channel["ifd"]], temp / (role + ".u16"), (x, y, width, height), args.workers, temp)\\\\n            subprocess.run([args.node, "--expose-gc", str(worker), str(workspace), args.workspace_sha256, str(temp),\\\\n                            str(stamped_setup), str(output), "large" if args.large_field else "standard"], check=True)\\\\n            report = json.loads((temp / "report.json").read_text())\\\\n            native_masks = list(MASKS) if starter else report.pop("masks")\\\\n            masks = []\\\\n            calibration = {}\\\\n            if all(physical):\\\\n                calibration = {"PhysicalSizeX": physical[0], "PhysicalSizeY": physical[1],\\\\n                               "PhysicalSizeXUnit": "µm", "PhysicalSizeYUnit": "µm"}\\\\n            for name in native_masks:\\\\n                stage("Writing native " + name + " labels.")\\\\n                raster = np.memmap(temp / (name + ".i32"), mode="r", dtype="<u4", shape=(height, width))\\\\n                label_path = f"{name}-labels.ome.tif"\\\\n                tifffile.imwrite(output / label_path, raster, tile=(256, 256), photometric="minisblack",\\\\n                                 metadata={"axes": "YX", **calibration}, compression="deflate", maxworkers=args.workers)\\\\n                masks.append(label_path)\\\\n            stage("Writing the result overview.")\\\\n            overview(temp, output, native_masks, channels, report, (height, width), mode)\\\\n    stat = source.stat()\\\\n    tables = ({"cells": "cells.csv", "spots": "spots.csv"} if mode == "spots" else\\\\n              {"measurements": "measurements.csv", "regions": sorted(file.name for file in output.glob("mask-*-regions.csv"))})\\\\n    provenance = {"kind": "mpsstudio-hpc-spot-to-cell" if mode == "spots" else "mpsstudio-hpc-image-analysis",\\\\n                  "version": 1, "started_utc": started,\\\\n                  "completed_utc": datetime.now(timezone.utc).isoformat(), "input": str(source),\\\\n                  "input_size_bytes": stat.st_size, "input_modified_ns": stat.st_mtime_ns,\\\\n                  "scheduler_job_id": os.environ.get("LSB_JOBID") or os.environ.get("SLURM_JOB_ID"),\\\\n                  "crop_origin_xy": [x, y], "dimensions_xy": [width, height],\\\\n                  "source_dimensions_xy": [source_width, source_height], "large_field": args.large_field,\\\\n                  "limits": {"pixels": maximum, "default_workspace_pixels": 8_000_000},\\\\n                  "channels": channels, "pixel_size_um_xy": physical,\\\\n                  "setup_sha256": hashlib.sha256(setup_bytes).hexdigest(),\\\\n                  "artifacts": {"masks": masks, "overview": "overview.png", **tables},\\\\n                  "membrane": "Estimated outer soma boundary band from the workspace primitive.",\\\\n                  **report}\\\\n    dump(output / "provenance.partial", provenance)\\\\n    (output / "provenance.partial").replace(output / "provenance.json")\\\\n    stage(f"COMPLETE {output}")\\\\n\\\\n\\\\nif __name__ == "__main__":\\\\n    try:\\\\n        main()\\\\n    except (ValueError, OSError, KeyError, TypeError, ET.ParseError, subprocess.CalledProcessError) as error:\\\\n        raise SystemExit(str(error))\\\\n\\\'\\n\\n\\ndef build_script(plan, folder, host):\\n    q = shlex.quote\\n    workspace, workspace_hash = DIRECT_WORKSPACE\\n    tool, preview = plan["tool"], plan["phase"] == "preview"\\n    (engine, _), _ = DIRECT_ENGINES[tool if tool in ("codetrace", "overview", "models") else "analysis"]\\n    if preview and tool == "analysis":\\n        engine = "v102-native-crop.py"\\n    mem = plan["memory"] * 1000\\n    lines = ["#!/bin/bash", f\\\'#BSUB -J {plan["tag"]}\\\', f\\\'#BSUB -G {plan["group"]}\\\',\\n             f\\\'#BSUB -q {plan["queue"]}\\\', f\\\'#BSUB -n {plan["workers"]}\\\', f\\\'#BSUB -W {plan["wall"]}\\\',\\n             f\\\'#BSUB -M {mem}\\\', f\\\'#BSUB -R "select[mem>{mem}] rusage[mem={mem}] span[hosts=1]"\\\',\\n             f\\\'#BSUB -o {folder}/logs/%J.out\\\', f\\\'#BSUB -e {folder}/logs/%J.err\\\', "", "set -euo pipefail",\\n             "umask 077", \\\'test -n "${LSB_JOBID:-}"\\\', "cd -- " + q(str(folder)),\\n             "export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1",\\n             "mkdir -m 700 -- .mps-started",\\n             \\\'mps_finish() { rc=$?; if [ "$rc" -eq 0 ]; then touch .mps-done; else touch .mps-failed; fi; }\\\',\\n             "trap mps_finish EXIT", "trap \\\'exit 130\\\' INT", "trap \\\'exit 143\\\' TERM", "mkdir -m 700 -- results", "failed=0"]\\n    for index, field in enumerate(plan["fields"], 1):\\n        name = f"field-{index:03}"\\n        source, destination = "inputs/" + name, "results/" + name\\n        path, companion, roi = field["path"], field["companion"], field["roi"]\\n        args = [plan.get("python", DIRECT_RUNTIME_DEFAULTS["python"]), "-B", "-u", engine, source + "/" + Path(path).name, "--setup", "method.json",\\n                "--workspace", workspace, "--workspace-sha256", workspace_hash, "--output", destination, "--node", plan.get("node", DIRECT_RUNTIME_DEFAULTS["node"])]\\n        args += ["--method-signature", plan["methodHash"]] if tool == "codetrace" else ["--workers", str(plan["workers"])]\\n        if companion:\\n            args += ["--companion", source + "/" + Path(companion).name]\\n        if roi:\\n            args += ["--roi", *map(str, roi)]\\n        if (roi[2] * roi[3] if roi else field["width"] * field["height"]) > 8_000_000:\\n            args += ["--large-field"]\\n        receipt = {"kind": "mpsstudio-tool-hpc-result", "version": 1, "tool": tool,\\n                   "methodHash": plan["methodHash"], "phase": plan["phase"], "preview": roi if preview else None}\\n        if tool == "analysis" and preview:\\n            receipt.update(version=2, source={"path": path, "companion": companion, "host": host,\\n                                             **{key: field[key] for key in ("size", "modified") if field[key] is not None}})\\n        lines.extend(["if " + " ".join(map(q, args)) + f" > logs/{name}.out 2> logs/{name}.err; then",\\n                      "  printf \\\'%s\\\\\\\\n\\\' " + q(json.dumps(receipt, ensure_ascii=False)) + " > " + q(destination + "/workspace-run.json"),\\n                      "else", "  failed=1", "fi"])\\n    if tool == "models":\\n        # v139: one-time deep-learning setup in the account\\\'s own home; no image fields.\\n        command = [plan.get("python", DIRECT_RUNTIME_DEFAULTS["python"]), "-B", "-u", engine,\\n                   "--report", "results/models/report.json", "--smoke", "v139-dl-smoke.py"]\\n        lines.extend(["mkdir -m 700 -- results/models",\\n                      "if " + " ".join(map(q, command)) + " > logs/models.out 2> logs/models.err; then :; else failed=1; fi"])\\n    return "\\\\n".join([*lines, \\\'exit "$failed"\\\', ""])\\n\\nPYTHON_PROBE = \\\'import importlib\\\\nimport json\\\\nimport sys\\\\n\\\\nmissing = []\\\\nif sys.version_info < (3, 8):\\\\n    missing.append("python")\\\\nelse:\\\\n    for name, modules in (("numpy", ("numpy",)), ("PIL", ("PIL.Image", "PIL.ImageDraw")), ("tifffile", ("tifffile",))):\\\\n        try:\\\\n            for module in modules:\\\\n                importlib.import_module(module)\\\\n        except Exception:\\\\n            missing.append("python:" + name)\\\\nprint("MPS_PYTHON_RUNTIME " + json.dumps(missing))\\\\n\\\'\\n\\nNODE_PROBE = "require(\\\'node:fs\\\');\\\\nrequire(\\\'node:assert/strict\\\');\\\\nconst capabilities = typeof Object.hasOwn === \\\'function\\\' && typeof \\\'\\\'.replaceAll === \\\'function\\\';\\\\nprocess.exit(capabilities && ({ok:1})?.ok === (undefined ?? 1) ? 0 : 1);"\\n\\ndef runtime_problems(plan):\\n    missing = ["python"]\\n    try:\\n        python = plan.get("python", DIRECT_RUNTIME_DEFAULTS["python"])\\n        check = subprocess.run([python, "-B", "-c", PYTHON_PROBE], stdin=subprocess.DEVNULL,\\n                               capture_output=True, timeout=20)\\n        marker = b"MPS_PYTHON_RUNTIME "\\n        replies = [line[len(marker):] for line in check.stdout.splitlines() if line.startswith(marker)]\\n        if check.returncode == 0 and len(replies) == 1 and len(replies[0]) <= 128:\\n            result = json.loads(replies[0])\\n            if isinstance(result, list) and len(result) <= 4 and all(item in RUNTIME_PROBLEMS[:-1] for item in result):\\n                missing = [item for item in RUNTIME_PROBLEMS[:-1] if item in result]\\n    except (OSError, ValueError, subprocess.SubprocessError):\\n        pass\\n    try:\\n        node = plan.get("node", DIRECT_RUNTIME_DEFAULTS["node"])\\n        check = subprocess.run([node, "-e", NODE_PROBE], stdin=subprocess.DEVNULL,\\n                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)\\n        if check.returncode:\\n            missing.append("node")\\n    except (OSError, subprocess.SubprocessError):\\n        missing.append("node")\\n    return missing\\n\\nSESSION_TASK_LIMIT = 512\\n\\n\\ndef session_private_directory(folder):\\n    info = folder.lstat()\\n    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()\\n            or info.st_mode & 0o077 or folder.resolve(strict=True) != folder):\\n        raise ValueError("The session folder is not private.")\\n\\n\\ndef session_atomic_json(path, value):\\n    fd, temp = tempfile.mkstemp(prefix=".write-", dir=path.parent)\\n    try:\\n        with os.fdopen(fd, "w", encoding="utf-8") as stream:\\n            json.dump(value, stream, ensure_ascii=False, separators=(",", ":"))\\n            stream.flush()\\n            os.fsync(stream.fileno())\\n        os.replace(temp, path)\\n    finally:\\n        try:\\n            os.unlink(temp)\\n        except FileNotFoundError:\\n            pass\\n\\n\\ndef session_read_json(path, limit):\\n    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)\\n    with os.fdopen(fd, "rb") as stream:\\n        info = os.fstat(stream.fileno())\\n        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()\\n                or info.st_mode & 0o077 or not 0 < info.st_size <= limit):\\n            raise ValueError("Invalid session record.")\\n        data = stream.read(limit + 1)\\n    if len(data) > limit:\\n        raise ValueError("Invalid session record.")\\n    return json.loads(data)\\n\\n\\ndef session_task_matches(plan, profile):\\n    check_direct_plan(plan, profile["user"])\\n    exact = ("scratch", "group", "queue", "workers", "memory")\\n    wall_minutes = lambda wall: 60 * int(wall.split(":")[0]) + int(wall.split(":")[1])\\n    if (any(plan[key] != profile[key] for key in exact)\\n            or wall_minutes(plan["wall"]) != wall_minutes(profile["wall"])\\n            or any(plan.get(key, fallback) != profile.get(key, fallback) for key, fallback in DIRECT_RUNTIME_DEFAULTS.items())):\\n        raise ValueError("The task must use the active session\\\'s exact compute settings.")\\n\\n\\ndef session_task_result_paths(plan):\\n    base = Path(plan["scratch"]) / plan["tag"] / "results"\\n    return [str(base / f"field-{number:03}") for number in range(1, len(plan["fields"]) + 1)]\\n\\n\\n\\n\\ndef link_cached_input(address, target, assets):\\n    source = Path(address)\\n    login_sources = assets.parent / "login-sources"\\n    if source.parent.parent != login_sources or not re.fullmatch(r"[a-f0-9]{64}", source.parent.name):\\n        return False\\n\\n    session_private_directory(login_sources)\\n    session_private_directory(source.parent)\\n    info = source.lstat()\\n    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o400:\\n        return False\\n    destination = target / source.name\\n    try:\\n        os.link(source, destination, follow_symlinks=False)\\n    except FileExistsError:\\n        raise\\n    except OSError:\\n        # Some scratch filesystems or allocations prohibit links.\\n        return False\\n    linked = destination.lstat()\\n    if (linked.st_dev, linked.st_ino) != (info.st_dev, info.st_ino):\\n        destination.unlink()\\n        raise OSError("The cached input changed while linking.")\\n    return True\\n\\n\\ndef stage_session_task(plan, folder, host, assets, alive):\\n    (folder / "inputs").mkdir()\\n    (folder / "logs").mkdir()\\n    workspace = [DIRECT_WORKSPACE, *DIRECT_ENGINES[plan["tool"] if plan["tool"] in ("codetrace", "overview", "models") else "analysis"]]\\n    for name, checksum in workspace:\\n        session_stage_asset(assets, folder, name, checksum)\\n    if plan["phase"] == "preview" and plan["tool"] == "analysis":\\n        (folder / "v102-native-crop.py").write_text(ANALYSIS_CROP_RUNNER, encoding="utf-8")\\n    (folder / "method.json").write_text(plan["method"], encoding="utf-8")\\n    for index, field in enumerate(plan["fields"], 1):\\n        target = folder / "inputs" / f"field-{index:03}"\\n        target.mkdir()\\n        for key in ("path", "companion"):\\n            if field[key] and not (plan["tool"] == "overview" and not os.symlink(field[key], target / Path(field[key]).name)) and not link_cached_input(field[key], target, assets):\\n                session_child(["cp", "--reflink=auto", "--preserve=timestamps", "--", field[key], str(target) + "/"], folder, alive)\\n    check_inputs(plan)\\n    (folder / "run.sh").write_text(build_script(plan, folder, host), encoding="utf-8")\\n    session_child(["bash", "-n", str(folder / "run.sh")], folder, alive)\\n    (folder / ".staged").touch(exist_ok=False)\\n\\ndef session_stage_asset(source, folder, name, checksum):\\n    output = folder / name\\n    fd = os.open(source / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)\\n    with os.fdopen(fd, "rb") as stream:\\n        info = os.fstat(stream.fileno())\\n        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:\\n            raise ValueError("Invalid cached workspace asset.")\\n        digest = hashlib.sha256()\\n        with output.open("xb") as target:\\n            while data := stream.read(256 * 1024):\\n                target.write(data)\\n                digest.update(data)\\n        if digest.hexdigest() != checksum:\\n            raise ValueError("Cached workspace asset changed.")\\n\\n\\ndef session_child(argv, cwd, alive):\\n    """Track the task\\\'s children so stopping the allocation also stops the engine."""\\n    if not alive():\\n        raise InterruptedError("Session is ending.")\\n    with subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,\\n                          stderr=subprocess.DEVNULL, start_new_session=True) as process:\\n        while process.poll() is None:\\n            if not alive():\\n                for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 3)):\\n                    try:\\n                        os.killpg(process.pid, sig)\\n                    except ProcessLookupError:\\n                        break\\n                    try:\\n                        process.wait(timeout=wait)\\n                        # The shell can exit while its children are still alive.\\n                        os.killpg(process.pid, signal.SIGKILL)\\n                        break\\n                    except ProcessLookupError:\\n                        break\\n                    except subprocess.TimeoutExpired:\\n                        pass\\n                raise InterruptedError("Session ended while the task was running.")\\n            time.sleep(.25)\\n        if process.returncode:\\n            raise subprocess.CalledProcessError(process.returncode, argv)\\n\\n\\ndef session_pending_tasks(folder, done):\\n    candidates = []\\n    with os.scandir(folder) as entries:\\n        for entry in entries:\\n            if (entry.name in done or not entry.name.endswith(".json")\\n                    or not DIRECT_JOB_TAG.fullmatch(entry.name[:-5])):\\n                continue\\n            info = entry.stat(follow_symlinks=False)\\n            if stat.S_ISREG(info.st_mode):\\n                candidates.append((info.st_mtime_ns, entry.name))\\n            if len(candidates) + len(done) > SESSION_TASK_LIMIT:\\n                raise ValueError("The session mailbox is full.")\\n    for _, name in sorted(candidates):\\n        path = folder / name\\n        receipt = path.with_suffix(".status.json")\\n        try:\\n            status = session_read_json(receipt, 2 * 1024 * 1024)\\n        except (OSError, ValueError):\\n            continue\\n        if isinstance(status, dict) and status.get("state") == "queued":\\n            yield path, receipt\\n        elif isinstance(status, dict) and status.get("state") in ("running", "completed", "failed"):\\n            done.add(path.name)\\n\\n\\ndef session_execute_task(descriptor, receipt, session, profile, alive):\\n    paths = []\\n    phase = "validating"\\n    owned_folder = None\\n    try:\\n        plan = session_read_json(descriptor, DIRECT_LIMIT)\\n        session_task_matches(plan, profile)\\n        if descriptor.name != plan["tag"] + ".json":\\n            raise ValueError("The task filename does not match its plan.")\\n        paths = session_task_result_paths(plan)\\n        phase = "staging"\\n        folder = Path(plan["scratch"]) / plan["tag"]\\n        # Never modify or reuse a possibly active task\\\'s output folder.\\n        folder.mkdir(mode=0o700)\\n        owned_folder = folder\\n        phase = "checking-inputs"\\n        session_atomic_json(receipt, {"state": "running", "resultPaths": paths, "taskPhase": phase})\\n        check_inputs(plan)\\n        phase = "staging"\\n        session_atomic_json(receipt, {"state": "running", "resultPaths": paths, "taskPhase": phase})\\n        stage_session_task(plan, folder, profile["host"], session / "assets", alive)\\n        phase = "analysis"\\n        session_atomic_json(receipt, {"state": "running", "resultPaths": paths, "taskPhase": phase})\\n        session_child(["bash", str(folder / "run.sh")], folder, alive)\\n    except (OSError, ValueError, KeyError, TypeError, UnicodeError, RecursionError, subprocess.SubprocessError) as error:\\n        reason = {\\n            "validating": "invalid-task",\\n            "checking-inputs": "source-unreadable",\\n            "staging": "task-staging-failed",\\n            "analysis": "analysis-failed",\\n        }[phase]\\n        if isinstance(error, TaskInputError):\\n            reason = error.args[0]\\n        if owned_folder is not None:\\n            try:\\n                (owned_folder / ".mps-failed").touch()\\n            except OSError:\\n                pass\\n        session_atomic_json(receipt, {"state": "failed", "resultPaths": paths, "taskPhase": phase, "reason": reason})\\n    else:\\n        session_atomic_json(receipt, {"state": "completed", "resultPaths": paths})\\n\\n\\n\\ndef session_stop_requested(session, job_id):\\n    try:\\n        value = session_read_json(session / "lifecycle.json", 4096)\\n    except FileNotFoundError:\\n        return False\\n    if not isinstance(value, dict) or value.get("jobId") != job_id or value.get("mode") not in ("drain", "kill"):\\n        raise ValueError("Invalid session stop request.")\\n    return True\\n\\n\\ndef session_claim_task(session, receipt, job_id):\\n    # Claim and the stop/kill request are serialized under the controller\\\'s profile lock.\\n    fd = os.open(session.parent / ".lock", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)\\n    with os.fdopen(fd, "rb+") as lock:\\n        info = os.fstat(lock.fileno())\\n        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:\\n            raise ValueError("Invalid session controller lock.")\\n        try:\\n            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\\n        except BlockingIOError:\\n            return False\\n        if session_stop_requested(session, job_id):\\n            return False\\n        status = session_read_json(receipt, 2 * 1024 * 1024)\\n        if not isinstance(status, dict) or status.get("state") != "queued":\\n            return False\\n        session_atomic_json(receipt, {"state": "running", "resultPaths": [], "taskPhase": "validating"})\\n        return True\\n\\n\\ndef session_finish_unclaimed(tasks, done):\\n    for _, receipt in session_pending_tasks(tasks, done):\\n        session_atomic_json(receipt, {"state": "failed", "resultPaths": [], "reason": "session-stopped"})\\n\\n\\ndef session_run_worker(session, profile):\\n    os.umask(0o077)\\n    identifier = os.environ.get("LSB_JOBID", "")\\n    if not re.fullmatch(r"[1-9][0-9]{0,19}", identifier):\\n        raise ValueError("The session worker must run in a Farm22 allocation.")\\n    if profile["user"] != pwd.getpwuid(os.geteuid()).pw_name:\\n        raise ValueError("Session owner does not match the compute account.")\\n    scratch = Path(profile["scratch"])\\n    if (session.parent.parent.parent != scratch or session.parent.parent.name != ".mps-sessions"\\n            or not re.fullmatch(r"[a-f0-9]{12,64}", session.parent.name)\\n            or not re.fullmatch(r"[a-f0-9]{12,64}", session.name)\\n            or scratch.resolve(strict=True) != scratch or not scratch.is_dir() or scratch.stat().st_uid != os.geteuid()):\\n        raise ValueError("Invalid session directory.")\\n    tasks, assets = session / "tasks", session / "assets"\\n    for folder in (session.parent.parent, session.parent, session, assets, tasks):\\n        session_private_directory(folder)\\n    found = re.fullmatch(r"(\\\\d{1,3}):([0-5]\\\\d)", profile["wall"])\\n    if not found or not (int(found[1]) or int(found[2])):\\n        raise ValueError("Invalid session wall time.")\\n    seconds = 3600 * int(found[1]) + 60 * int(found[2])\\n    deadline = time.monotonic() + seconds - min(15, seconds // 8)\\n    stop_requested = False\\n\\n    def request_stop(_number, _frame):\\n        nonlocal stop_requested\\n        stop_requested = True\\n\\n    for reason in (signal.SIGINT, signal.SIGTERM):\\n        signal.signal(reason, request_stop)\\n\\n    def alive():\\n        return not stop_requested and time.monotonic() < deadline\\n\\n    lock_fd = os.open(session / "worker.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)\\n    with os.fdopen(lock_fd, "rb+") as lock:\\n        info = os.fstat(lock.fileno())\\n        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:\\n            raise ValueError("Invalid session worker lock.")\\n        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\\n        if runtime_problems(profile):\\n            raise RuntimeError("The compute node cannot run the configured Python or Node runtime.")\\n        completed = threading.Event()\\n        heartbeat = session / "heartbeat.json"\\n\\n        def pulse(state):\\n            session_atomic_json(heartbeat, {"jobId": identifier, "updated": int(time.time()), "state": state})\\n\\n        def pulse_worker():\\n            while not completed.wait(5):\\n                try:\\n                    pulse("running")\\n                except OSError:\\n                    # A stale heartbeat prevents new remote enqueues if scratch goes away.\\n                    return\\n\\n        pulse("running")\\n        ticker = threading.Thread(target=pulse_worker, daemon=True)\\n        ticker.start()\\n        done = set()\\n        try:\\n            while alive() and not session_stop_requested(session, identifier):\\n                for descriptor, receipt in session_pending_tasks(tasks, done):\\n                    if not alive() or session_stop_requested(session, identifier):\\n                        break\\n                    if not session_claim_task(session, receipt, identifier):\\n                        continue\\n                    session_execute_task(descriptor, receipt, session, profile, alive)\\n                    done.add(descriptor.name)\\n                if alive() and not session_stop_requested(session, identifier):\\n                    completed.wait(2)\\n            if session_stop_requested(session, identifier):\\n                session_finish_unclaimed(tasks, done)\\n        finally:\\n            completed.set()\\n            ticker.join(timeout=5)\\n            if not ticker.is_alive():\\n                pulse("finished")\\n\\n\\nif __name__ == "__main__":\\n    try:\\n        session_run_worker(Path(sys.argv[1]), json.loads(sys.argv[2]))\\n    except (OSError, ValueError, KeyError, TypeError, RuntimeError, IndexError, subprocess.SubprocessError) as error:\\n        sys.exit(str(error))\\n\'\nimport secrets\nimport shutil\nfrom contextlib import contextmanager, ExitStack\nfrom errno import ELOOP\n\n\ndef session_reply(state, reason=None, **fields):\n    reply = {"state": state, "canAcceptWork": False, **fields}\n    if reason:\n        reply["reason"] = reason\n    return reply\n\n\nclass SessionStorageError(ValueError):\n    pass\n\n\nclass SessionSchedulerError(ValueError):\n    pass\n\n\ndef private_directory(path, allow_missing=False):\n    try:\n        info = path.lstat()\n    except FileNotFoundError:\n        if allow_missing:\n            return False\n        raise\n    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:\n        raise SessionStorageError("scratch-not-private")\n    return True\n\n\ndef read_session_json(path, maximum=1024 * 1024):\n    try:\n        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)\n    except FileNotFoundError:\n        return None\n    except OSError as error:\n        if error.errno == ELOOP:\n            raise SessionStorageError("scratch-not-private") from None\n        raise\n    with os.fdopen(fd, encoding="utf-8") as source:\n        info = os.fstat(source.fileno())\n        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= maximum:\n            raise SessionStorageError("session-record-invalid")\n        if info.st_uid != os.geteuid() or info.st_mode & 0o077:\n            raise SessionStorageError("scratch-not-private")\n        try:\n            value = json.loads(source.read(maximum + 1))\n        except (ValueError, RecursionError):\n            raise SessionStorageError("session-record-invalid") from None\n    if not isinstance(value, dict):\n        raise SessionStorageError("session-record-invalid")\n    return value\n\n\ndef write_session_json(path, value):\n    return write_session_file(path, json.dumps(value, sort_keys=True, ensure_ascii=False))\n\n\ndef write_session_file(path, contents):\n    fd, temp = tempfile.mkstemp(prefix=".next-", dir=path.parent)\n    try:\n        with os.fdopen(fd, "w", encoding="utf-8") as handle:\n            handle.write(contents)\n            handle.flush()\n            os.fsync(handle.fileno())\n        os.replace(temp, path)\n        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)\n        try:\n            os.fsync(parent)\n        finally:\n            os.close(parent)\n    finally:\n        try:\n            os.unlink(temp)\n        except FileNotFoundError:\n            pass\n\n\ndef repair_session_storage(scratch):\n    """v121: make MPsStudio\'s own session folder private before a new session job.\n\n    Group or other read access is removed in place. If anything could have been changed by someone else, the\n    folder is set aside as .mps-sessions-unsafe-<date-time> and a new private one is created by the start."""\n    try:\n        if scratch.resolve(strict=True) != scratch or scratch.stat().st_uid != os.geteuid():\n            return\n        parent = scratch / ".mps-sessions"\n        top = parent.lstat()\n    except OSError:\n        return\n    if not stat.S_ISDIR(top.st_mode) or top.st_uid != os.geteuid():\n        return\n    loose, unsafe = [], False\n    for root, dirs, files in os.walk(parent, followlinks=False):\n        for path in [Path(root), *(Path(root) / name for name in dirs + files)]:\n            info = path.lstat()\n            if (info.st_uid != os.geteuid() or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))\n                    or info.st_mode & 0o022):\n                unsafe = True\n                break\n            if info.st_mode & 0o077:\n                loose.append(path)\n        if unsafe:\n            break\n    if unsafe:\n        aside = scratch / (".mps-sessions-unsafe-" + time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3))\n        os.rename(parent, aside)\n        os.chmod(aside, 0o700)\n        return\n    for path in loose:\n        os.chmod(path, stat.S_IMODE(path.lstat().st_mode) & 0o700)\n\n\ndef session_root(profile):\n    scratch = Path(profile["scratch"])\n    if scratch.resolve(strict=True) != scratch or not scratch.is_dir() or scratch.stat().st_uid != os.geteuid():\n        raise SessionStorageError("scratch-not-owned")\n    key = direct_digest(json.dumps(profile, sort_keys=True, ensure_ascii=False))\n    parent = scratch / ".mps-sessions"\n    private_directory(parent, allow_missing=True)\n    folder = parent / key\n    private_directory(folder, allow_missing=True)\n    return folder\n\n\ndef active_record(folder):\n    record = read_session_json(folder / "session.json", 4096)\n    if record is None:\n        return None\n    attempt, phase, written = record.get("attempt"), record.get("phase"), record.get("written")\n    job_id = record.get("jobId", "")\n    if (not isinstance(attempt, str) or not SESSION_ID.fullmatch(attempt)\n            or phase not in ("staging", "attempting", "submitted", "failed") or type(written) is not int\n            or not isinstance(job_id, str) or job_id and not SESSION_JOB_ID.fullmatch(job_id)):\n        raise SessionStorageError("session-record-invalid")\n    return record\n\n\ndef queue_name_for(folder, attempt):\n    return "mps-session-" + folder.name[:12] + "-" + attempt\n\n\ndef stage_session_assets(base):\n    """Record assets only as each pinned checksum is verified."""\n    private_directory(base)\n    assets = base / "assets"\n    assets.mkdir(mode=0o700)\n    bundles = [DIRECT_WORKSPACE, *(asset for bundle in DIRECT_ENGINES.values() for asset in bundle)]\n    progress = base / "staging.json"\n    write_session_json(progress, {"stagedAssets": 0, "totalAssets": len(bundles)})\n    for count, (name, checksum) in enumerate(bundles, 1):\n        get_asset(assets, name, checksum)\n        write_session_json(progress, {"stagedAssets": count, "totalAssets": len(bundles)})\n\n\ndef unlocked_staging_record(folder):\n    """Return the current receipt if no process is holding the submission lock."""\n    try:\n        fd = os.open(folder / ".lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)\n    except FileNotFoundError:\n        return False, None\n    with os.fdopen(fd, "rb") as lock:\n        info = os.fstat(lock.fileno())\n        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:\n            return False, None\n        try:\n            fcntl.flock(lock.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)\n        except BlockingIOError:\n            return False, None\n        return True, active_record(folder)\n\n\n\ndef can_drain_session(base):\n    record = read_session_json(base / "lifecycle-capabilities.json", 4096)\n    return bool(record and record.get("drain") is True)\n\n\ndef read_lifecycle(base, accepted=""):\n    receipt = read_session_json(base / "lifecycle.json", 4096)\n    if receipt is None:\n        return None\n    job_id = receipt.get("jobId")\n    if (not isinstance(job_id, str) or not SESSION_JOB_ID.fullmatch(job_id)\n            or accepted and accepted != job_id or receipt.get("mode") not in ("drain", "kill")\n            or type(receipt.get("requested")) is not int or type(receipt.get("sent")) is not bool):\n        raise ValueError("Invalid Farm22 lifecycle receipt.")\n    return receipt\n\n\ndef lifecycle_status(base, receipt, state, observed):\n    job_id, mode = receipt["jobId"], receipt["mode"]\n    if observed and observed != job_id:\n        return session_reply("unverified", "job-mismatch")\n    reason = "drain-requested" if mode == "drain" else "kill-requested" if receipt["sent"] else "kill-unconfirmed"\n    transition = "draining" if mode == "drain" else "stopping"\n    if observed == job_id and state in ("completed", "failed"):\n        reason = "kill-complete" if mode == "kill" else "drain-complete" if state == "completed" else "drain-interrupted"\n        return session_reply("stopped", reason, jobId=job_id)\n    if state == "not-found":\n        heartbeat = read_session_json(base / "heartbeat.json", 4096)\n        last_update = heartbeat.get("updated") if heartbeat and heartbeat.get("jobId") == job_id else None\n        if heartbeat and heartbeat.get("jobId") == job_id and heartbeat.get("state") == "finished":\n            return session_reply("stopped", "worker-finished", jobId=job_id)\n        # Allow scheduler visibility delays and avoid contradicting a still-live worker.\n        now = time.time()\n        if now - receipt["requested"] > 150 and (type(last_update) is not int or now - last_update > 25):\n            return session_reply("stopped", "allocation-gone", jobId=job_id)\n        return session_reply(transition, "awaiting-scheduler", jobId=job_id)\n    if state in ("queued", "running", "suspended") and observed == job_id:\n        return session_reply(transition, reason, jobId=job_id, canKill=mode == "drain" or not receipt["sent"])\n    return session_reply(transition, "scheduler-unavailable", jobId=job_id)\n\n\ndef control_lifecycle(folder, profile, action, expected):\n    if not isinstance(expected, str) or not SESSION_JOB_ID.fullmatch(expected):\n        return session_reply("unverified", "job-mismatch")\n    record = active_record(folder)\n    if (not record or record["phase"] not in ("attempting", "submitted")\n            or record.get("jobId") and record["jobId"] != expected):\n        return session_reply("unverified", "job-mismatch")\n    base = folder / record["attempt"]\n    if not private_directory(base, allow_missing=True):\n        return session_reply("unverified", "session-unavailable")\n    state, observed = lookup(profile["user"], queue_name_for(folder, record["attempt"]))\n    receipt = read_lifecycle(base, expected)\n    if state not in ("queued", "running", "suspended"):\n        if receipt:\n            return lifecycle_status(base, receipt, state, observed)\n        return session_reply("unverified", "scheduler-unavailable")\n    if observed != expected:\n        return session_reply("unverified", "job-mismatch")\n    path = base / "lifecycle.json"\n    if action == "session_stop":\n        if receipt:\n            return lifecycle_status(base, receipt, state, observed)\n        if not can_drain_session(base):\n            return session_reply("unverified", "drain-unavailable", jobId=expected, canKill=True)\n        receipt = {"jobId": expected, "mode": "drain", "requested": int(time.time()), "sent": False}\n        write_session_json(path, receipt)\n        return lifecycle_status(base, receipt, state, observed)\n    if receipt and receipt["mode"] == "kill" and receipt["sent"]:\n        return lifecycle_status(base, receipt, state, observed)\n    receipt = {"jobId": expected, "mode": "kill", "requested": int(time.time()), "sent": False}\n    write_session_json(path, receipt)\n    try:\n        outcome = subprocess.run(["bkill", expected], stdin=subprocess.DEVNULL, capture_output=True, timeout=8,\n                                 env={**os.environ, "LC_ALL": "C"})\n    except (OSError, subprocess.SubprocessError):\n        return session_reply("stopping", "kill-unconfirmed", jobId=expected, canKill=True)\n    if outcome.returncode:\n        return session_reply("stopping", "kill-unconfirmed", jobId=expected, canKill=True)\n    receipt["sent"] = True\n    write_session_json(path, receipt)\n    return lifecycle_status(base, receipt, state, observed)\n\n\ndef session_status(folder, profile, record=None):\n    record = active_record(folder) if record is None else record\n    if not record:\n        return session_reply("absent")\n    phase = record["phase"]\n    if phase == "staging":\n        unlocked, latest = unlocked_staging_record(folder)\n        if unlocked:\n            if latest and latest["phase"] != "staging":\n                return session_status(folder, profile, latest)\n            return session_reply("failed", "stage-interrupted") if latest else session_reply("absent")\n        elapsed = max(0, int(time.time() - record["written"]))\n        base = folder / record["attempt"]\n        progress = (read_session_json(base / "staging.json", 4096) or {}) if private_directory(base, allow_missing=True) else {}\n        count, total = progress.get("stagedAssets"), progress.get("totalAssets")\n        expected = 1 + sum(len(bundle) for bundle in DIRECT_ENGINES.values())\n        fields = {"stagedAssets": count, "totalAssets": total} if total == expected and direct_integer(count, 0, expected) else {}\n        return session_reply("unverified", "staging", elapsedSeconds=elapsed, **fields)\n    if phase == "failed":\n        return session_reply("failed", record.get("reason") or "stage-failed")\n    attempt = record["attempt"]\n    state, job_id = lookup(profile["user"], queue_name_for(folder, attempt))\n    base = folder / attempt\n    receipt = read_lifecycle(base, record.get("jobId", "")) if private_directory(base, allow_missing=True) else None\n    if receipt:\n        return lifecycle_status(base, receipt, state, job_id)\n    if state == "not-found":\n        heartbeat = read_session_json(base / "heartbeat.json", 4096) if private_directory(base, allow_missing=True) else None\n        seen = heartbeat.get("jobId") if heartbeat else None\n        if (heartbeat and isinstance(seen, str) and SESSION_JOB_ID.fullmatch(seen)\n                and record.get("jobId", seen) == seen):\n            if heartbeat.get("state") == "finished":\n                return session_reply("finished", "worker-finished", jobId=seen)\n            updated = heartbeat.get("updated")\n            if heartbeat.get("state") == "running" and type(updated) is int and 0 <= time.time() - updated <= 25:\n                # The worker still holds this exact allocation even if the scheduler query misses it.\n                return session_reply("unverified", "awaiting-scheduler", jobId=seen)\n        # Keep uncertain submission receipts through scheduler visibility delays, including reconnects.\n        grace = 150\n        if time.time() - record["written"] <= grace:\n            return session_reply("unverified", "awaiting-scheduler", elapsedSeconds=max(0, int(time.time() - record["written"])),\n                                 **({"jobId": record["jobId"]} if record.get("jobId") else {}))\n        return session_reply("finished" if phase == "submitted" else "unverified",\n                             "scheduler-history-expired" if phase == "submitted" else "submission-unconfirmed",\n                             **({"jobId": record["jobId"]} if record.get("jobId") else {}))\n    if state == "unverified" or not job_id or record.get("jobId") and record["jobId"] != job_id:\n        return session_reply("unverified", "scheduler-unavailable")\n    if state == "completed":\n        return session_reply("finished", jobId=job_id)\n    if state == "failed":\n        return session_reply("failed", "scheduler-failed", jobId=job_id)\n    if state == "unknown":\n        return session_reply("unverified", "scheduler-unavailable", jobId=job_id)\n    ready = private_directory(base, allow_missing=True) and private_directory(base / "tasks", allow_missing=True)\n    controls = {"canKill": True, "canDrain": can_drain_session(base)} if ready else {"canKill": True}\n    if state == "queued":\n        return session_reply("queued", jobId=job_id, canAcceptWork=bool(ready), **controls)\n    heartbeat = read_session_json(base / "heartbeat.json", 4096) if ready else None\n    fresh = (heartbeat and heartbeat.get("jobId") == job_id and heartbeat.get("state") == "running"\n             and type(heartbeat.get("updated")) is int and 0 <= time.time() - heartbeat["updated"] <= 25)\n    return session_reply(state, None if fresh or state == "suspended" else "awaiting-worker", jobId=job_id,\n                         canAcceptWork=bool(state == "running" and fresh), **controls)\n\n\ndef scheduler_script(attempt_folder, profile, tag):\n    memory = profile["memory"] * 1000\n    worker_profile = json.dumps(profile, sort_keys=True, ensure_ascii=False, separators=(",", ":"))\n    run = shlex.join(["python3", "-I", "-B", "-u", str(attempt_folder / "worker.py"), str(attempt_folder), worker_profile])\n    return "\\n".join([\n        "#!/bin/bash", f"#BSUB -J {tag}", f\'#BSUB -G {profile["group"]}\', f\'#BSUB -q {profile["queue"]}\',\n        f\'#BSUB -n {profile["workers"]}\', f\'#BSUB -W {profile["wall"]}\', f"#BSUB -M {memory}",\n        f\'#BSUB -R "select[mem>{memory}] rusage[mem={memory}] span[hosts=1]"\',\n        f"#BSUB -o {attempt_folder}/%J.out", f"#BSUB -e {attempt_folder}/%J.err", "",\n        "set -euo pipefail", "umask 077", "exec " + run, "",\n    ])\n\n\ndef start_session(folder, profile, prechecked=False):\n    record = active_record(folder)\n    if record and record["phase"] != "staging":\n        state = session_status(folder, profile, record)\n        if state["state"] not in ("absent", "finished", "failed", "stopped"):\n            return state\n    missing = [] if prechecked else runtime_problems(profile)\n    if missing:\n        return session_reply("failed", "prerequisites", missing=missing)\n    attempt = secrets.token_hex(12)\n    base = folder / attempt\n    try:\n        base.mkdir(mode=0o700)\n        (base / "tasks").mkdir(mode=0o700)\n        write_session_json(folder / "session.json", {"attempt": attempt, "phase": "staging", "written": int(time.time())})\n        stage_session_assets(base)\n        write_session_file(base / "worker.py", SESSION_WORKER_SOURCE)\n        write_session_json(base / "lifecycle-capabilities.json", {"drain": True})\n        tag = queue_name_for(folder, attempt)\n        script = base / "allocation.sh"\n        write_session_file(script, scheduler_script(base, profile, tag))\n        subprocess.run(["bash", "-n", str(script)], check=True, capture_output=True, timeout=6)\n    except (OSError, ValueError, NameError, subprocess.SubprocessError):\n        write_session_json(folder / "session.json", {"attempt": attempt, "phase": "failed", "written": int(time.time()), "reason": "stage-failed"})\n        return session_reply("failed", "stage-failed")\n    # Persist the unique scheduler name before bsub. A lost response reuses this exact name.\n    record = {"attempt": attempt, "phase": "attempting", "written": int(time.time())}\n    write_session_json(folder / "session.json", record)\n    try:\n        with script.open("rb") as source:\n            outcome = subprocess.run(["bsub"], stdin=source, capture_output=True, timeout=40, cwd=base,\n                                     env={**os.environ, "LC_ALL": "C", "LSB_STDOUT_DIRECT": "Y"})\n    except OSError:\n        write_session_json(folder / "session.json", {**record, "phase": "failed", "reason": "scheduler-command-unavailable"})\n        return session_reply("failed", "scheduler-command-unavailable")\n    except subprocess.SubprocessError:\n        return session_status(folder, profile, record)\n    ids = re.findall(rb"(?m)^Job <([1-9][0-9]{0,19})> is submitted\\b", outcome.stdout)\n    if outcome.returncode == 0 and len(ids) == 1:\n        job_id = ids[0].decode("ascii")\n        write_session_json(folder / "session.json", {**record, "phase": "submitted", "jobId": job_id})\n        return session_reply("queued", jobId=job_id, canAcceptWork=True, canKill=True, canDrain=True)\n    if outcome.returncode and not ids and any(line.strip().rstrip(b".") == b"Job not submitted" for line in outcome.stderr.splitlines()):\n        verified = session_status(folder, profile, record)\n        if verified.get("reason") == "awaiting-scheduler" and not verified.get("jobId"):\n            write_session_json(folder / "session.json", {**record, "phase": "failed", "reason": "scheduler-rejected"})\n            return session_reply("failed", "scheduler-rejected")\n        return verified\n    return session_status(folder, profile, record)\n\n\ndef task_key(plan):\n    data = {key: plan[key] for key in ("tool", "phase", "methodHash", "fields")}\n    return direct_digest(json.dumps(data, sort_keys=True, ensure_ascii=False))\n\n\ndef task_registry(folder):\n    tasks = read_session_json(folder / "registry.json") or {}\n    if len(tasks) > SESSION_TASK_LIMIT:\n        raise ValueError("The Farm22 task register is invalid.")\n    return tasks\n\n\ndef task_location(folder, tag, item):\n    if (not DIRECT_JOB_TAG.fullmatch(tag) or not isinstance(item, dict) or not isinstance(item.get("attempt"), str)\n            or not SESSION_ID.fullmatch(item["attempt"]) or not isinstance(item.get("jobId"), str)\n            or not SESSION_JOB_ID.fullmatch(item["jobId"]) or not direct_integer(item.get("fields"), 0 if tag.startswith("mps-models-") else 1, 384)\n            or not isinstance(item.get("key"), str) or not DIRECT_HASH.fullmatch(item["key"])):\n        raise ValueError("The Farm22 task register is invalid.")\n    base = folder / item["attempt"] / "tasks"\n    private_directory(base.parent)\n    private_directory(base)\n    return base / (tag + ".json"), base / (tag + ".status.json")\n\n\n\ndef retry_source_fields(request, message):\n    plan = message["plan"]\n    previous = request["failedTag"]\n    if (not isinstance(previous, str) or not DIRECT_JOB_TAG.fullmatch(previous)\n            or previous == plan["tag"] or plan["tool"] != "analysis"):\n        raise ValueError("Choose a failed analysis task to retry.")\n    message["failedTag"] = previous\n\n\ndef verified_source_mapping(value, profile):\n    if not isinstance(value, dict) or set(value) != {"original", "staged"}:\n        return None\n    original, staged = value["original"], value["staged"]\n    for source in (original, staged):\n        if (not isinstance(source, dict) or not {"path", "companion", "host"} <= set(source)\n                or set(source) - {"path", "companion", "host", "size", "modified"}\n                or source["host"] != profile["host"] or not direct_path(source["path"])\n                or not isinstance(source["companion"], str)\n                or source["companion"] and not direct_path(source["companion"])\n                or any(key in source and not direct_integer(source[key], 1, 2**53 - 1)\n                       for key in ("size", "modified"))):\n            return None\n    profile_key = direct_digest(json.dumps(profile, sort_keys=True, ensure_ascii=False))\n    root = profile["scratch"] + "/.mps-sessions/" + profile_key + "/"\n    pattern = re.escape(root) + r"[a-f0-9]{24}/login-sources/[a-f0-9]{64}"\n    directory = Path(staged["path"]).parent\n    if (not re.fullmatch(pattern, str(directory))\n            or Path(staged["path"]).name != Path(original["path"]).name\n            or bool(staged["companion"]) != bool(original["companion"])\n            or staged["companion"] and (Path(staged["companion"]).parent != directory\n                or Path(staged["companion"]).name != Path(original["companion"]).name)\n            or any(key in original and original[key] != staged.get(key) for key in ("size", "modified"))):\n        return None\n    return value\n\n\n\nclass LoginStageError(OSError):\n    pass\n\n\n@contextmanager\ndef retry_file_lock(path, probe=False):\n    flags = os.O_RDONLY if probe else os.O_RDWR | os.O_CREAT\n    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)\n    with os.fdopen(fd, "rb" if probe else "rb+") as lock:\n        info = os.fstat(fd)\n        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:\n            raise ValueError("Invalid source staging lock.")\n        fcntl.flock(fd, (fcntl.LOCK_SH if probe else fcntl.LOCK_EX) | fcntl.LOCK_NB)\n        yield\n\n\ndef read_login_stage(descriptor, status_path):\n    status = read_session_json(status_path, 2 * 1024 * 1024)\n    if not status:\n        return {"state": "unverified", "reason": "enqueue-unconfirmed"}\n    if status.get("state") in ("running", "queued"):\n        try:\n            with retry_file_lock(descriptor.with_suffix(".login.lock"), probe=True):\n                status = read_session_json(status_path, 2 * 1024 * 1024) or {}\n                if status.get("state") in ("running", "queued") and not descriptor.is_file():\n                    return {"state": "failed", "reason": "login-staging-interrupted", "taskPhase": "login-staging"}\n        except BlockingIOError:\n            return {"state": "running", "taskPhase": "login-staging"}\n        except FileNotFoundError:\n            return {"state": "failed", "reason": "login-staging-interrupted", "taskPhase": "login-staging"}\n    return status\n\n\ndef source_revision(info):\n    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]\n\n\ndef open_login_source(path, handles):\n    try:\n        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)\n        stream = handles.enter_context(os.fdopen(fd, "rb"))\n        info = os.fstat(fd)\n    except (FileNotFoundError, NotADirectoryError):\n        raise LoginStageError("login-source-missing") from None\n    except OSError:\n        raise LoginStageError("login-source-unreadable") from None\n    if not stat.S_ISREG(info.st_mode):\n        raise LoginStageError("login-source-unreadable")\n    return stream, info\n\n\ndef cached_login_source(directory, sources):\n    if not private_directory(directory, allow_missing=True):\n        return False\n    for path, _, info in sources:\n        cached = (directory / path.name).lstat()\n        if (not stat.S_ISREG(cached.st_mode) or cached.st_uid != os.geteuid() or cached.st_mode & 0o077\n                or cached.st_size != info.st_size or cached.st_mtime_ns != info.st_mtime_ns):\n            raise LoginStageError("login-staging-failed")\n    return True\n\n\ndef stage_login_field(folder, field, reuse_only=False, keep_copying=None):\n    with ExitStack() as handles:\n        sources = [(Path(field[key]), *open_login_source(field[key], handles))\n                   for key in ("path", "companion") if field[key]]\n        image = sources[0][2]\n        modified = image.st_mtime_ns // 1_000_000\n        if ((field["size"] is not None and image.st_size != field["size"])\n                or (field["modified"] is not None and abs(modified - field["modified"]) > 1)):\n            raise LoginStageError("source-revision-changed")\n        revisions = [(str(path), source_revision(info)) for path, _, info in sources]\n        # The NFS device number is assigned by each login node. Keep the\n        # file ID, path, size and both times, and accept v100\'s exact key too.\n        fingerprint = direct_digest(json.dumps([(path, info[1:]) for path, info in revisions], ensure_ascii=False))\n        directory = folder / fingerprint\n        available = cached_login_source(directory, sources)\n        if not available:\n            legacy = folder / direct_digest(json.dumps(revisions, ensure_ascii=False))\n            available = cached_login_source(legacy, sources)\n            if available:\n                directory = legacy\n        if not available:\n            if reuse_only:\n                return None\n            with tempfile.TemporaryDirectory(prefix=".copy-", dir=folder) as temporary:\n                copy = Path(temporary) / fingerprint\n                copy.mkdir(mode=0o700)\n                for path, stream, info in sources:\n                    destination = copy / path.name\n                    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)\n                    with os.fdopen(fd, "wb") as target:\n                        if keep_copying is None:\n                            shutil.copyfileobj(stream, target, 4 * 1024 * 1024)\n                        else:\n                            # Cooperative cancellation between buffered blocks; the partial file\n                            # remains in the temporary directory and is never made reusable.\n                            while keep_copying():\n                                block = stream.read(4 * 1024 * 1024)\n                                if not block:\n                                    break\n                                target.write(block)\n                            else:\n                                raise LoginStageError("preview-cancelled")\n                        target.flush()\n                        os.fchmod(target.fileno(), 0o400)\n                        os.fsync(target.fileno())\n                    os.utime(destination, ns=(info.st_atime_ns, info.st_mtime_ns))\n                for path, stream, info in sources:\n                    if (source_revision(os.fstat(stream.fileno())) != source_revision(info)\n                            or source_revision(path.stat()) != source_revision(info)):\n                        raise LoginStageError("source-revision-changed")\n                try:\n                    copy.rename(directory)\n                except OSError:\n                    if not cached_login_source(directory, sources):\n                        raise\n        for path, stream, info in sources:\n            if (source_revision(os.fstat(stream.fileno())) != source_revision(info)\n                    or source_revision(path.stat()) != source_revision(info)):\n                raise LoginStageError("source-revision-changed")\n        staged = {**field, "path": str(directory / sources[0][0].name),\n                  "companion": str(directory / sources[1][0].name) if len(sources) > 1 else "",\n                  "size": field["size"] if field["size"] is not None else image.st_size,\n                  "modified": field["modified"] if field["modified"] is not None else modified}\n        return staged\n\n\ndef receipt_source(field, host):\n    return {"host": host, **{key: field[key] for key in ("path", "companion", "size", "modified")\n                             if field[key] is not None}}\n\n\ndef can_retry_source(folder, profile, item, status, supplied):\n    if (item.get("loginRetry") or item.get("cacheInput") or status.get("state") != "failed" or status.get("reason") != "source-missing"):\n        return False\n    active = active_record(folder)\n    if not active or active["attempt"] != item["attempt"]:\n        return False\n    current = supplied or active_task_session(folder, profile, active)\n    return (current.get("jobId") == item["jobId"] and current.get("state") == "running"\n            and current.get("canAcceptWork") is True)\n\n\ndef failed_retry_input(folder, previous, expected, attempt, key):\n    old = task_registry(folder).get(previous)\n    if (not old or old.get("jobId") != expected or old.get("attempt") != attempt\n            or old.get("key") != key or old.get("loginRetry") or old.get("cacheInput")):\n        return None\n    descriptor, receipt = task_location(folder, previous, old)\n    plan = read_session_json(descriptor, 2 * 1024 * 1024)\n    state = read_session_json(receipt, 2 * 1024 * 1024)\n    if (plan and state and task_key(plan) == key and state.get("state") == "failed"\n            and state.get("reason") == "source-missing"):\n        return plan\n    return None\n\n\ndef retry_source(folder, profile, message):\n    plan, expected, previous = message["plan"], message["jobId"], message["failedTag"]\n    tag, key = plan["tag"], task_key(plan)\n\n    def failure(reason):\n        return {"state": "failed", "reason": reason, "jobId": expected, "tag": tag}\n\n    active = active_record(folder)\n    if not active or not private_directory(folder / active["attempt"], allow_missing=True):\n        return failure("session-ended")\n    base = folder / active["attempt"]\n    if not private_directory(base / "tasks", allow_missing=True):\n        return failure("session-ended")\n    original = failed_retry_input(folder, previous, expected, active["attempt"], key)\n    if original is None:\n        return failure("invalid-retry")\n    lock_path = base / "tasks" / (tag + ".login.lock")\n    try:\n        with retry_file_lock(lock_path):\n            with retry_file_lock(folder / ".lock"):\n                tasks = task_registry(folder)\n                if failed_retry_input(folder, previous, expected, active["attempt"], key) != original:\n                    return failure("invalid-retry")\n                current = active_record(folder)\n                if not current or current["attempt"] != active["attempt"]:\n                    return failure("session-ended")\n                state = session_status(folder, profile, current)\n                if (state.get("jobId") != expected or state.get("state") != "running"\n                        or not state.get("canAcceptWork")):\n                    return failure("session-ended")\n                item = {"attempt": active["attempt"], "jobId": expected, "key": key,\n                        "fields": len(plan["fields"]), "loginRetry": previous}\n                existing = tasks.get(tag)\n                if existing and any(existing.get(name) != value for name, value in item.items()):\n                    return failure("tag-conflict")\n                descriptor, status_path = task_location(folder, tag, item)\n                if existing and descriptor.is_file():\n                    return task_reply(folder, profile, tag, existing, state)\n                if not existing and (len(tasks) >= SESSION_TASK_LIMIT or any(\n                        task.get("loginRetry") == previous and task.get("jobId") == expected for task in tasks.values())):\n                    return failure("tag-conflict")\n                saved = read_session_json(status_path, 2 * 1024 * 1024) if existing else None\n                if saved and saved.get("state") == "failed":\n                    return task_reply(folder, profile, tag, existing, state)\n                if not existing:\n                    tasks[tag] = item\n                    write_session_json(folder / "registry.json", tasks)\n                write_session_json(status_path, {"state": "running", "taskPhase": "login-staging"})\n\n            try:\n                inputs = base / "login-sources"\n                inputs.mkdir(mode=0o700, exist_ok=True)\n                private_directory(inputs)\n                def keep_copying():\n                    status = read_session_json(status_path, 2 * 1024 * 1024)\n                    return not status or status.get("reason") != "preview-cancelled"\n\n                staged = [stage_login_field(inputs, field, keep_copying=keep_copying if plan["phase"] == "preview" else None)\n                          for field in original["fields"]]\n                changed = {**plan, "fields": staged}\n                check_direct_plan(changed, profile["user"])\n                if plan["phase"] == "preview":\n                    mapping = {"original": receipt_source(original["fields"][0], profile["host"]),\n                               "staged": receipt_source(staged[0], profile["host"])}\n                    if not verified_source_mapping(mapping, profile):\n                        raise LoginStageError("login-staging-failed")\n                    item["sourceMapping"] = mapping\n\n                # Brief mailbox contention can be caused by a worker claiming other work.\n                for tries in range(40):\n                    try:\n                        with retry_file_lock(folder / ".lock"):\n                            status = read_session_json(status_path, 2 * 1024 * 1024)\n                            if status and status.get("reason") == "preview-cancelled":\n                                return failure("preview-cancelled")\n                            current = active_record(folder)\n                            state = active_task_session(folder, profile, current)\n                            if (not current or current["attempt"] != active["attempt"] or state.get("jobId") != expected\n                                    or state.get("state") != "running" or not state.get("canAcceptWork")):\n                                raise LoginStageError("session-ended")\n                            tasks = task_registry(folder)\n                            tasks[tag] = item\n                            write_session_json(folder / "registry.json", tasks)\n                            write_session_json(status_path, {"state": "queued", "resultPaths": []})\n                            write_session_json(descriptor, changed)\n                            return task_reply(folder, profile, tag, item, state)\n                    except BlockingIOError:\n                        time.sleep(.1)\n                raise LoginStageError("login-staging-interrupted")\n            except (OSError, ValueError) as error:\n                reason = error.args[0] if isinstance(error, LoginStageError) else "login-staging-failed"\n                for tries in range(40):\n                    try:\n                        with retry_file_lock(folder / ".lock"):\n                            status = read_session_json(status_path, 2 * 1024 * 1024)\n                            if status and status.get("reason") == "preview-cancelled":\n                                return failure("preview-cancelled")\n                            write_session_json(status_path, {"state": "failed", "reason": reason, "taskPhase": "login-staging"})\n                            break\n                    except BlockingIOError:\n                        time.sleep(.1)\n                return failure(reason)\n    except BlockingIOError:\n        return failure("login-staging-interrupted")\n\n\n\ndef active_task_session(folder, profile, record):\n    """Use the exact worker\'s recent receipt for task polling; check LSF if stale."""\n    if record and record["phase"] == "submitted" and record.get("jobId"):\n        base = folder / record["attempt"]\n        try:\n            if private_directory(base, allow_missing=True) and read_lifecycle(base, record["jobId"]) is None:\n                beat = read_session_json(base / "heartbeat.json", 4096)\n                if (beat and beat.get("state") == "running" and beat.get("jobId") == record["jobId"]\n                        and type(beat.get("updated")) is int and 0 <= time.time() - beat["updated"] <= 12):\n                    return session_reply("running", jobId=record["jobId"], canAcceptWork=True)\n        except (OSError, ValueError):\n            pass\n    return session_status(folder, profile, record)\n\n\ndef cancel_preview_task(folder, profile, tag, job_id):\n    match = DIRECT_JOB_TAG.fullmatch(tag) if isinstance(tag, str) else None\n    if not match or not match[2] or not isinstance(job_id, str) or not SESSION_JOB_ID.fullmatch(job_id):\n        return session_reply("unverified", "invalid-request")\n    item = task_registry(folder).get(tag)\n    if not item:\n        return {"state": "absent", "tag": tag}\n    active = active_record(folder)\n    if (not active or active.get("jobId") != job_id or item["jobId"] != job_id\n            or active["attempt"] != item["attempt"]):\n        return session_reply("unverified", "job-mismatch")\n    descriptor, path = task_location(folder, tag, item)\n    status = read_session_json(path, 2 * 1024 * 1024)\n    if status and (status.get("state") == "queued" or status.get("state") == "running"\n                   and item.get("loginRetry") and not descriptor.is_file()):\n        # The worker and the retry publisher both claim through the same lock.\n        write_session_json(path, {"state": "failed", "reason": "preview-cancelled"})\n    reply = task_reply(folder, profile, tag, item)\n    if reply["state"] == "running":\n        reply["reason"] = "preview-already-running"\n    return reply\n\n\ndef task_reply(folder, profile, tag, item, supplied_status=None):\n    descriptor, status_path = task_location(folder, tag, item)\n    status = read_session_json(status_path, 2 * 1024 * 1024)\n    if not descriptor.is_file() and item.get("loginRetry"):\n        status = read_login_stage(descriptor, status_path)\n    elif not descriptor.is_file() or not status:\n        return {"state": "unverified", "reason": "enqueue-unconfirmed", "tag": tag, "jobId": item["jobId"]}\n    if status.get("state") == "unverified":\n        return {"state": "unverified", "reason": "enqueue-unconfirmed", "tag": tag, "jobId": item["jobId"]}\n    state = status.get("state")\n    if state not in ("queued", "running", "completed", "failed"):\n        return {"state": "unverified", "tag": tag, "jobId": item["jobId"]}\n    observed_failure = status.get("reason")\n    reason = observed_failure if state == "failed" and observed_failure in (\'invalid-task\', \'source-missing\', \'source-unreadable\', \'source-revision-changed\', \'task-staging-failed\', \'analysis-failed\', \'session-stopped\', \'preview-cancelled\') else None\n    if item.get("loginRetry") and state == "failed" and observed_failure in ("login-source-missing",\n            "login-source-unreadable", "login-staging-failed", "login-staging-interrupted", "session-ended"):\n        reason = observed_failure\n    if state in ("queued", "running"):\n        current = active_record(folder)\n        session = supplied_status or (active_task_session(folder, profile, current) if current and current["attempt"] == item["attempt"] else None)\n        if session is None or session["state"] in ("finished", "failed", "stopped") or session.get("jobId", item["jobId"]) != item["jobId"]:\n            state, reason = "failed", "session-ended"\n    paths = [f\'{profile["scratch"]}/{tag}/results/field-{index:03}\' for index in range(1, item["fields"] + 1)]\n    phase = status.get("taskPhase")\n    extra = {}\n    if tag.startswith("mps-analysis-") and can_retry_source(folder, profile, item, status, supplied_status):\n        extra["canRetrySource"] = True\n    if state == "completed":\n        mapping = verified_source_mapping(item.get("sourceMapping"), profile)\n        if mapping is not None:\n            extra["sourceMapping"] = mapping\n    return {"state": state, "tag": tag, "jobId": item["jobId"], "resultPaths": paths, **extra,\n            **({"reason": reason} if reason else {}),\n            **({"taskPhase": phase} if state in ("running", "failed") and phase in (\'validating\', \'checking-inputs\', \'staging\', \'analysis\', \'login-staging\') else {})}\n\n\n\ndef find_cached_login_plan(folder, profile, plan, expected):\n    if plan["tool"] != "analysis":\n        return None\n    active = active_record(folder)\n    if not active or active.get("jobId") != expected or active["phase"] != "submitted":\n        return None\n    base = folder / active["attempt"]\n    cache = base / "login-sources"\n    fields = []\n    try:\n        if not private_directory(base, allow_missing=True) or not private_directory(cache, allow_missing=True):\n            return None\n        for field in plan["fields"]:\n            staged = stage_login_field(cache, field, reuse_only=True)\n            if staged is None:\n                return None\n            fields.append(staged)\n        staged_plan = {**plan, "fields": fields}\n        check_direct_plan(staged_plan, profile["user"])\n        mapping = None\n        if plan["phase"] == "preview":\n            mapping = {"original": receipt_source(plan["fields"][0], profile["host"]),\n                       "staged": receipt_source(fields[0], profile["host"])}\n            if not verified_source_mapping(mapping, profile):\n                return None\n        return active["attempt"], staged_plan, mapping\n    except (OSError, ValueError):\n        # The ordinary task path still performs its own authoritative input checks.\n        return None\n\n\ndef enqueue_task(folder, profile, plan, job_id, cached=None):\n    active = active_record(folder)\n    if not active:\n        return {"state": "unverified", "reason": "job-mismatch"}\n    state = session_status(folder, profile, active)\n    if state.get("jobId") != job_id:\n        return {"state": "unverified", "reason": "job-mismatch"}\n    if not state.get("canAcceptWork"):\n        return {"state": "unverified", "reason": "session-unavailable"}\n    tasks = task_registry(folder)\n    tag, key, attempt = plan["tag"], task_key(plan), active["attempt"]\n    if tag in tasks and (tasks[tag].get("key") != key or tasks[tag].get("jobId") != job_id):\n        return {"state": "unverified", "reason": "tag-conflict"}\n    if tag not in tasks:\n        for saved_tag, saved in tasks.items():\n            if saved.get("key") == key and saved.get("jobId") == job_id and saved.get("attempt") == attempt:\n                found = task_reply(folder, profile, saved_tag, saved, state)\n                if found["state"] == "failed":\n                    continue\n                if found.get("reason") != "enqueue-unconfirmed":\n                    return found\n                tag = saved_tag\n                break\n    if tag in tasks:\n        item = tasks[tag]\n        reply = task_reply(folder, profile, tag, item, state)\n        if reply.get("reason") != "enqueue-unconfirmed":\n            return reply\n    else:\n        if len(tasks) >= SESSION_TASK_LIMIT:\n            return {"state": "unverified", "reason": "task-limit"}\n        item = {"attempt": attempt, "jobId": job_id, "key": key, "fields": len(plan["fields"])}\n        tasks[tag] = item\n        write_session_json(folder / "registry.json", tasks)\n    descriptor, status = task_location(folder, tag, item)\n    if not descriptor.is_file():\n        submitted = plan\n        mapping = None\n        if cached is not None and cached[0] == attempt:\n            _, submitted, mapping = cached\n        if submitted is not plan or item.get("cacheInput"):\n            item = {key: value for key, value in item.items() if key not in ("cacheInput", "sourceMapping")}\n            if submitted is not plan:\n                item["cacheInput"] = True\n                if mapping is not None:\n                    item["sourceMapping"] = mapping\n            tasks[tag] = item\n            write_session_json(folder / "registry.json", tasks)\n        write_session_json(status, {"state": "queued", "resultPaths": []})\n        write_session_json(descriptor, {**submitted, "tag": tag})\n    return task_reply(folder, profile, tag, item, state)\n\n\ndef run_session(message, user, host):\n    if pwd.getpwuid(os.geteuid()).pw_name != user:\n        return session_reply("unverified", "account-mismatch")\n    profile = message["profile"]\n    fields = {key: value for key, value in profile.items() if key not in ("user", "host")}\n    if session_profile(fields, user, host) != profile:\n        return session_reply("unverified", "account-mismatch")\n    if message["action"] == "session_start":\n        repair_session_storage(Path(profile["scratch"]))  # v121\n    folder = session_root(profile)\n    action = message["action"]\n    if action == "session_status":\n        return session_status(folder, profile)\n    if action == "session_task_status":\n        tag = message["tag"]\n        tasks = task_registry(folder)\n        if tag not in tasks:\n            return {"state": "absent", "tag": tag}\n        return task_reply(folder, profile, tag, tasks[tag])\n    os.umask(0o077)\n    prechecked = False\n    if action == "session_start":\n        if not private_directory(folder, allow_missing=True):\n            missing = runtime_problems(profile)\n            if missing:\n                return session_reply("failed", "prerequisites", missing=missing)\n            prechecked = True\n        folder.parent.mkdir(mode=0o700, exist_ok=True)\n        private_directory(folder.parent)\n        folder.mkdir(mode=0o700, exist_ok=True)\n    if not private_directory(folder, allow_missing=True):\n        return session_reply("unverified", "session-unavailable")\n    if action == "session_retry_source":\n        fields = {"action", "profile", "failedTag", "plan", "jobId"}\n        if set(message) != fields:\n            return session_reply("unverified", "invalid-retry")\n        check_direct_plan(message["plan"], user)\n        retry_source_fields(message, {"plan": message["plan"]})\n        settings = {key: message["plan"][key] for key in SESSION_PROFILE_FIELDS | {"python", "node"} if key in message["plan"]}\n        if (session_profile(settings, user, host) != profile or not isinstance(message["jobId"], str)\n                or not SESSION_JOB_ID.fullmatch(message["jobId"])):\n            return session_reply("unverified", "invalid-retry")\n        return retry_source(folder, profile, message)\n    cached = None\n    if action == "session_enqueue":\n        plan, job_id = message["plan"], message["jobId"]\n        check_direct_plan(plan, user)\n        settings = {key: plan[key] for key in SESSION_PROFILE_FIELDS | {"python", "node"} if key in plan}\n        if not isinstance(job_id, str) or not SESSION_JOB_ID.fullmatch(job_id) or session_profile(settings, user, host) != profile:\n            return {"state": "unverified", "reason": "invalid-request"}\n        # Cache discovery touches the original NFS path and may sleep. Do not\n        # hold the mailbox lock while the worker is claiming other tasks.\n        cached = find_cached_login_plan(folder, profile, plan, job_id)\n    fd = os.open(folder / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)\n    with os.fdopen(fd, "rb+") as handle:\n        info = os.fstat(handle.fileno())\n        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:\n            return session_reply("unverified", "scratch-unavailable")\n        try:\n            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n        except BlockingIOError:\n            return session_reply("unverified", "preparing")\n        if action == "session_start":\n            return start_session(folder, profile, prechecked)\n        if action in ("session_stop", "session_kill"):\n            return control_lifecycle(folder, profile, action, message["jobId"])\n        if action == "session_cancel_preview":\n            if set(message) != {"action", "profile", "tag", "jobId"}:\n                return session_reply("unverified", "invalid-request")\n            return cancel_preview_task(folder, profile, message["tag"], message["jobId"])\n        if action == "session_enqueue":\n            return enqueue_task(folder, profile, plan, job_id, cached)\n    return session_reply("unverified", "invalid-request")\n\n\nif __name__ == "__main__":\n    try:\n        request = json.loads(sys.stdin.read(DIRECT_LIMIT + 1))\n        result = run_session(request, *sys.argv[1:])\n    except (SessionStorageError, SessionSchedulerError) as error:\n        result = session_reply("unverified", str(error))\n    except (FileNotFoundError, PermissionError):\n        result = session_reply("unverified", "scratch-unavailable")\n    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, subprocess.SubprocessError):\n        result = session_reply("unverified", "session-unavailable")\n    print("MPS_SESSION " + json.dumps(result, separators=(",", ":")), flush=True)\n'


SESSION_ID = re.compile(r"[a-f0-9]{24}\Z")
SESSION_JOB_ID = re.compile(r"[1-9][0-9]{0,19}\Z")
SESSION_PROFILE_FIELDS = {"scratch", "group", "queue", "workers", "memory", "wall"}
SESSION_TASK_LIMIT = 512


def session_profile(settings, user, host):
    if (not isinstance(settings, dict) or not SESSION_PROFILE_FIELDS <= settings.keys() <= SESSION_PROFILE_FIELDS | {"python", "node"}
            or user.lower() == "all"):
        raise ValueError("Check the Farm22 session settings.")
    scratch = settings["scratch"]
    if (not direct_path(scratch) or len(scratch) > 2048 or scratch.rsplit("/", 1)[-1] != user
            or not re.fullmatch(r"/lustre/scratch\d{3}/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+", scratch)):
        raise ValueError("Use your personal Farm22 Lustre scratch folder.")
    profile = {"user": user, "host": host, "scratch": scratch}
    for name in ("group", "queue"):
        value = settings[name]
        if not isinstance(value, str) or not SSH_ACCOUNT.fullmatch(value) or value.lower() == "all":
            raise ValueError("Enter the Farm22 billing group and queue.")
        profile[name] = value
    for name, low, high in (("workers", 1, 12), ("memory", 4, 1024)):
        value = settings[name]
        if isinstance(value, str) and re.fullmatch(r"[0-9]{1,4}", value):
            value = int(value)
        if not direct_integer(value, low, high):
            raise ValueError("Check session CPU slots and memory.")
        profile[name] = value
    wall = settings["wall"]
    duration = re.fullmatch(r"(\d{1,3}):([0-5]\d)", wall) if isinstance(wall, str) else None
    if not duration or not any(map(int, duration.groups())):
        raise ValueError("Enter a session wall time in hours and minutes.")
    profile["wall"] = f"{int(duration[1])}:{duration[2]}"
    for name, default in DIRECT_RUNTIME_DEFAULTS.items():
        value = settings.get(name, default)
        if value != default and (not direct_path(value) or len(value) > 2048):
            raise ValueError("Use " + default + " or its absolute executable path on Farm22.")
        profile[name] = value
    return profile


def session_payload(request, user, host):
    action = request.get("action")
    extra = {"session_start": set(), "session_status": set(), "session_enqueue": {"jobId", "plan"}, "session_task_status": {"tag"},
             "session_stop": {"jobId"}, "session_kill": {"jobId"},
             "session_retry_source": {"failedTag", "jobId", "plan"},
             "session_cancel_preview": {"jobId", "tag"}}
    if action not in extra or set(request) != {"action", "identity", "settings"} | extra[action]:
        raise ValueError("Choose a supported Farm22 session action.")
    profile = session_profile(request["settings"], user, host)
    message = {"action": action, "profile": profile}
    if action in ("session_enqueue", "session_retry_source"):
        plan, job_id = request["plan"], request["jobId"]
        if not isinstance(job_id, str) or not SESSION_JOB_ID.fullmatch(job_id):
            raise ValueError("Check the current Farm22 allocation before adding work.")
        check_direct_plan(plan, user)
        keys = SESSION_PROFILE_FIELDS | {"python", "node"}
        settings = {key: plan[key] for key in keys if key in plan}
        if session_profile(settings, user, host) != profile:
            raise ValueError("Use the same compute settings as the selected session.")
        message.update(jobId=job_id, plan=plan)
        if action == "session_retry_source":
            retry_source_fields(request, message)

    if action in ("session_stop", "session_kill", "session_cancel_preview"):
        job_id = request["jobId"]
        if not isinstance(job_id, str) or not SESSION_JOB_ID.fullmatch(job_id):
            raise ValueError("Choose a verified Farm22 allocation.")
        message["jobId"] = job_id
    if action in ("session_task_status", "session_cancel_preview"):
        tag = request["tag"]
        match = DIRECT_JOB_TAG.fullmatch(tag) if isinstance(tag, str) else None
        if not match or action == "session_cancel_preview" and not match[2]:
            raise ValueError("Choose a submitted workspace preview." if action == "session_cancel_preview"
                             else "Choose a submitted workspace task.")
        message["tag"] = tag
    return message


SESSION_REASONS = {"preparing", "staging", "prerequisites", "stage-failed", "stage-interrupted", "scheduler-command-unavailable", "scheduler-rejected",
                   "awaiting-scheduler", "scheduler-history-expired", "submission-unconfirmed", "scheduler-unavailable",
                   "scheduler-failed", "awaiting-worker", "job-mismatch", "session-unavailable", "tag-conflict", "task-limit",
                   "scratch-unavailable", "account-mismatch", "invalid-request", "session-ended", "enqueue-unconfirmed", "worker-finished", "drain-unavailable", "drain-requested", "drain-complete", "drain-interrupted", "kill-requested", "kill-unconfirmed", "kill-complete", "allocation-gone", "login-source-missing", "login-source-unreadable", "login-staging-failed", "login-staging-interrupted", "invalid-retry", 'invalid-task', 'source-missing', 'source-unreadable', 'source-revision-changed', 'task-staging-failed', 'analysis-failed', 'session-stopped', 'preview-cancelled', 'preview-already-running', 'scratch-not-private', 'scratch-not-owned', 'session-record-invalid', 'scheduler-timeout'}



def retry_source_fields(request, message):
    plan = message["plan"]
    previous = request["failedTag"]
    if (not isinstance(previous, str) or not DIRECT_JOB_TAG.fullmatch(previous)
            or previous == plan["tag"] or plan["tool"] != "analysis"):
        raise ValueError("Choose a failed analysis task to retry.")
    message["failedTag"] = previous


def verified_source_mapping(value, profile):
    if not isinstance(value, dict) or set(value) != {"original", "staged"}:
        return None
    original, staged = value["original"], value["staged"]
    for source in (original, staged):
        if (not isinstance(source, dict) or not {"path", "companion", "host"} <= set(source)
                or set(source) - {"path", "companion", "host", "size", "modified"}
                or source["host"] != profile["host"] or not direct_path(source["path"])
                or not isinstance(source["companion"], str)
                or source["companion"] and not direct_path(source["companion"])
                or any(key in source and not direct_integer(source[key], 1, 2**53 - 1)
                       for key in ("size", "modified"))):
            return None
    profile_key = direct_digest(json.dumps(profile, sort_keys=True, ensure_ascii=False))
    root = profile["scratch"] + "/.mps-sessions/" + profile_key + "/"
    pattern = re.escape(root) + r"[a-f0-9]{24}/login-sources/[a-f0-9]{64}"
    directory = Path(staged["path"]).parent
    if (not re.fullmatch(pattern, str(directory))
            or Path(staged["path"]).name != Path(original["path"]).name
            or bool(staged["companion"]) != bool(original["companion"])
            or staged["companion"] and (Path(staged["companion"]).parent != directory
                or Path(staged["companion"]).name != Path(original["companion"]).name)
            or any(key in original and original[key] != staged.get(key) for key in ("size", "modified"))):
        return None
    return value


def session_wire_reply(response, message):
    invalid = {"state": "unverified", "reason": "session-response-invalid"}
    lines = [line[len(b"MPS_SESSION "):] for line in response.splitlines() if line.startswith(b"MPS_SESSION ")]
    if len(lines) != 1 or len(lines[0]) > DIRECT_LIMIT:
        return invalid
    try:
        data = json.loads(lines[0])
    except (ValueError, RecursionError):
        return invalid
    if not isinstance(data, dict):
        return invalid
    task = message["action"] in ("session_enqueue", "session_task_status", "session_retry_source", "session_cancel_preview")
    states = ("absent", "queued", "running", "completed", "failed", "unverified") if task else (
        "absent", "queued", "running", "suspended", "finished", "failed", "unverified", "draining", "stopping", "stopped")
    state, reason = data.get("state"), data.get("reason")
    if state not in states:
        return invalid
    reply = {"state": state}
    if message["action"] == "session_status" and reason != "account-mismatch":
        reply["connectionVerified"] = True
    if isinstance(reason, str) and reason in SESSION_REASONS:
        reply["reason"] = reason
    job_id = data.get("jobId")
    if isinstance(job_id, str) and SESSION_JOB_ID.fullmatch(job_id):
        reply["jobId"] = job_id
    if not task:
        for action in ("canDrain", "canKill"):
            if data.get(action) is True and "jobId" in reply:
                reply[action] = True
        reply["canAcceptWork"] = bool(state in ("queued", "running") and "jobId" in reply and data.get("canAcceptWork") is True)
        elapsed = data.get("elapsedSeconds")
        if reason in ("preparing", "staging", "awaiting-scheduler") and type(elapsed) is int and 0 <= elapsed <= 86400:
            reply["elapsedSeconds"] = elapsed
        count, total = data.get("stagedAssets"), data.get("totalAssets")
        if reason == "staging" and type(count) is int and type(total) is int and 0 <= count <= total <= 32 and total:
            reply.update(stagedAssets=count, totalAssets=total)
        missing = data.get("missing")
        if reason == "prerequisites" and isinstance(missing, list) and len(missing) <= len(RUNTIME_PROBLEMS):
            reply["missing"] = [item for item in RUNTIME_PROBLEMS if item in missing]
        return reply
    tag = data.get("tag")
    expected = message["plan"]["tag"] if message["action"] == "session_retry_source" else message.get("tag")
    if tag is None:
        return reply if state == "unverified" else {"state": "unverified"}
    if not isinstance(tag, str) or not DIRECT_JOB_TAG.fullmatch(tag) or expected is not None and tag != expected:
        return {"state": "unverified"}
    if message["action"] == "session_enqueue":
        plan = message["plan"]
        if (not tag.startswith("mps-" + plan["tool"] + "-") or ("-preview-" in tag) != (plan["phase"] == "preview")
                or "jobId" in reply and reply["jobId"] != message["jobId"]):
            return {"state": "unverified"}
    if (message["action"] in ("session_retry_source", "session_cancel_preview") and state != "absent"
            and reply.get("jobId") != message["jobId"]):
        return {"state": "unverified"}
    if state in ("queued", "running", "completed") and "jobId" not in reply:
        return {"state": "unverified"}
    reply["tag"] = tag
    phase = data.get("taskPhase")
    if state in ("running", "failed") and phase in ('validating', 'checking-inputs', 'staging', 'analysis', 'login-staging'):
        reply["taskPhase"] = phase
    if state == "failed" and reason == "source-missing" and data.get("canRetrySource") is True and "jobId" in reply:
        reply["canRetrySource"] = True
    if state == "completed" and "jobId" in reply:
        if mapping := verified_source_mapping(data.get("sourceMapping"), message["profile"]):
            reply["sourceMapping"] = mapping
    paths = data.get("resultPaths")
    if paths is not None:
        if not isinstance(paths, list) or not 1 <= len(paths) <= 384:
            return {"state": "unverified"}
        root = message["profile"]["scratch"] + "/" + tag + "/results/field-"
        if paths != [root + f"{i:03}" for i in range(1, len(paths) + 1)]:
            return {"state": "unverified"}
        if message["action"] == "session_enqueue" and len(paths) != len(message["plan"]["fields"]):
            return {"state": "unverified"}
        reply["resultPaths"] = paths
    return reply


LEARNING_REMOTE = 'import bisect\nimport fcntl\nimport json\nimport os\nfrom pathlib import Path\nimport pwd\nimport re\nimport secrets\nimport stat\nimport sys\nimport tempfile\nimport time\n\nLIMIT = 4 * 1024 * 1024\nROW_LIMIT = 64 * 1024\nMAX_ROWS = 20000\nRETRAIN_EVERY = 20\nKEY = re.compile(r"[^\\x00-\\x1f|]{0,120}\\|[^\\x00-\\x1f|]{1,80}\\Z")\nCODE = re.compile(r"[0-9a-f]{16}\\Z")\nROW_ID = re.compile(r"[0-9a-f]{16}\\Z")\nTOOLS = ("pen", "erase", "line")\nDEVELOPER = "mp44"\nINBOX_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}\\.[0-9]{1,12}\\.[0-9a-f]{12}\\.json\\Z")\nINBOX_LIMIT = 1024 * 1024\n\n\ndef reply(value):\n    print("MPS_LEARNING " + json.dumps(value, separators=(",", ":")), flush=True)\n\n\ndef private(path):\n    info = path.lstat()\n    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o066\n\n\ndef number(value, low=0, high=1e12):\n    return type(value) in (int, float) and low <= value < high\n\n\ndef numbers(values, limit):\n    return isinstance(values, list) and len(values) <= limit and all(number(v) for v in values)\n\n\ndef clean_row(row, user):\n    if not isinstance(row, dict) or not set(row) <= {"kind", "key", "image", "noise", "kept", "pixelArea", "counts", "strokes", "app"}:\n        raise ValueError("row fields")\n    kind, key, image, app = row.get("kind"), row.get("key"), row.get("image"), row.get("app")\n    if (kind not in ("noise", "edit") or not isinstance(key, str) or not KEY.fullmatch(key)\n            or not isinstance(image, str) or not CODE.fullmatch(image) or type(app) is not int or not 1 <= app <= 9999):\n        raise ValueError("row identity")\n    out = {"kind": kind, "key": key, "image": image, "user": user, "app": app,\n           "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}\n    if kind == "noise":\n        noise, kept, area = row.get("noise"), row.get("kept"), row.get("pixelArea")\n        if not numbers(noise, 5000) or not noise or not numbers(kept, 300) or not (area is None or number(area, 1e-9, 1e6)):\n            raise ValueError("noise row")\n        out.update(noise=noise, kept=kept, pixelArea=area)\n    else:\n        counts, strokes = row.get("counts"), row.get("strokes", [])\n        if (not isinstance(counts, dict) or not set(counts) <= {"pen", "erase", "line", "flag"}\n                or not all(type(v) is int and 0 <= v <= 100000 for v in counts.values())):\n            raise ValueError("edit counts")\n        if not isinstance(strokes, list) or len(strokes) > 4000:\n            raise ValueError("edit strokes")\n        for op in strokes:\n            if (not isinstance(op, dict) or set(op) != {"t", "w", "p"} or op["t"] not in TOOLS or not number(op["w"], 1e-3, 513)\n                    or not isinstance(op["p"], list) or not 1 <= len(op["p"]) <= 20000\n                    or not all(isinstance(pt, list) and len(pt) == 2 and all(number(v, -1e9, 1e9) for v in pt) for pt in op["p"])):\n                raise ValueError("edit stroke")\n        out.update(counts=counts, strokes=strokes)\n    if len(json.dumps(out)) > ROW_LIMIT:\n        raise ValueError("row size")\n    return out\n\n\ndef threshold(noise, kept):\n    # Same rule as the workspace: the cut that maximizes the mean of noise removed and other objects kept.\n    if not noise or not kept:\n        return None\n    n, k = sorted(noise), sorted(kept)\n    best = None\n    for cut in sorted(set(n) | set(k)):\n        removed = bisect.bisect_left(n, cut) / len(n)\n        kept_share = (len(k) - bisect.bisect_left(k, cut)) / len(k)\n        score = (removed + kept_share) / 2\n        if best is None or score > best["score"]:\n            best = {"cut": cut, "score": score, "removed": removed, "keptShare": kept_share}\n    return best\n\n\ndef train(rows):\n    groups = {}\n    for row in rows:\n        if row["kind"] != "noise":\n            continue\n        unit = "um2" if row.get("pixelArea") else "px2"\n        scale = row["pixelArea"] if unit == "um2" else 1\n        pool = groups.setdefault(row["key"], {}).setdefault(unit, {"noise": [], "kept": [], "images": set()})\n        pool["noise"] += [v * scale for v in row["noise"]]\n        pool["kept"] += [v * scale for v in row["kept"]]\n        pool["images"].add(row["image"])\n    model = {}\n    for key, pools in groups.items():\n        unit, pool = max(pools.items(), key=lambda item: (len(item[1]["images"]), item[0] == "um2"))\n        best = threshold(pool["noise"], pool["kept"]) if len(pool["images"]) >= 3 else None\n        if best and best["score"] >= .75 and best["cut"] > 0:\n            model[key] = {**best, "unit": unit, "images": len(pool["images"])}\n    return model\n\n\ndef atomic(path, value, lines=False):\n    fd, temp = tempfile.mkstemp(prefix=".write-", dir=path.parent)\n    try:\n        with os.fdopen(fd, "w", encoding="utf-8") as stream:\n            if lines:\n                stream.writelines(json.dumps(item, separators=(",", ":")) + "\\n" for item in value)\n            else:\n                json.dump(value, stream, separators=(",", ":"))\n            stream.flush()\n            os.fsync(stream.fileno())\n        os.replace(temp, path)\n    finally:\n        try:\n            os.unlink(temp)\n        except FileNotFoundError:\n            pass\n\n\ndef read_rows(path):\n    try:\n        with path.open(encoding="utf-8") as stream:\n            return [json.loads(line) for line in stream if line.strip()]\n    except FileNotFoundError:\n        return []\n\n\ndef read_model(path):\n    try:\n        value = json.loads(path.read_text(encoding="utf-8"))\n        return value if isinstance(value, dict) else {}\n    except (FileNotFoundError, ValueError):\n        return {}\n\n\ndef summary(rows, model):\n    images = len({row["image"] for row in rows})\n    trained = model.get("trainedImages", 0)\n    return {"rows": len(rows), "images": images, "trainedImages": trained,\n            "nextTraining": max(trained + RETRAIN_EVERY, RETRAIN_EVERY), "keys": model.get("keys", {}),\n            "trainedAt": model.get("trainedAt")}\n\n\ndef retrain(rows, path):\n    model = {"trainedImages": len({row["image"] for row in rows}), "trainedAt": int(time.time()), "keys": train(rows)}\n    atomic(path, model)\n    os.chmod(path, 0o644)  # the shared filter only; training rows stay 600\n    return model\n\n\ndef merge(rows, cleaned, model, model_path, rows_path):\n    identity = lambda row: (row["user"], row["kind"], row["key"], row["image"])\n    replaced = {identity(row) for row in cleaned}\n    rows = [row for row in rows if identity(row) not in replaced]\n    for row in cleaned:\n        row["id"] = secrets.token_hex(8)\n    rows += cleaned\n    if len(rows) > MAX_ROWS:\n        raise OverflowError\n    atomic(rows_path, rows, lines=True)\n    if len({row["image"] for row in rows}) >= model.get("trainedImages", 0) + RETRAIN_EVERY:\n        model = retrain(rows, model_path)\n    return rows, model\n\n\ndef developer_paths():\n    base = Path(pwd.getpwnam(DEVELOPER).pw_dir) / "github_cloud"\n    return base, base / "mpsstudio-learning", base / "lesson-inbox"\n\n\ndef contributor(user, request):\n    # Another account: lessons wait in the developer\'s inbox until accepted.\n    base, store, inbox = developer_paths()\n    action = request.get("action")\n    if action == "learning_model":\n        try:\n            model = json.loads((store / "model.json").read_text(encoding="utf-8"))\n        except (OSError, ValueError):\n            return reply({"state": "no-model"})\n        return reply({"state": "ok", "rows": None, "images": model.get("trainedImages", 0),\n                      "trainedImages": model.get("trainedImages", 0), "nextTraining": None,\n                      "keys": model.get("keys", {}), "trainedAt": model.get("trainedAt")})\n    if action != "learning_append":\n        return reply({"state": "developer-only"})\n    incoming = request.get("rows")\n    if not isinstance(incoming, list) or not 1 <= len(incoming) <= 50:\n        return reply({"state": "invalid"})\n    try:\n        cleaned = [clean_row(row, user) for row in incoming]\n    except (ValueError, TypeError, KeyError) as error:\n        return reply({"state": "invalid", "reason": str(error)[:80]})\n    try:\n        info = inbox.stat()\n    except OSError:\n        return reply({"state": "no-inbox"})\n    owner = pwd.getpwnam(DEVELOPER).pw_uid\n    if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or not info.st_mode & 0o1000 or info.st_mode & 0o007 != 0o003:\n        return reply({"state": "no-inbox"})\n    data = json.dumps({"format": "mpsstudio-lessons", "version": 1, "user": user, "rows": cleaned},\n                      separators=(",", ":")).encode("utf-8")\n    if len(data) > INBOX_LIMIT:\n        return reply({"state": "invalid", "reason": "too large"})\n    name = f"{user}.{int(time.time())}.{secrets.token_hex(6)}.json"\n    fd = os.open(inbox / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)\n    try:\n        os.write(fd, data)\n        os.fsync(fd)\n        os.fchmod(fd, 0o644)  # readable by the developer; others cannot list the folder\n    finally:\n        os.close(fd)\n    return reply({"state": "sent-for-review", "saved": len(cleaned)})\n\n\ndef inbox_entries(inbox):\n    entries = []\n    with os.scandir(inbox) as listing:\n        for entry in listing:\n            if not INBOX_NAME.fullmatch(entry.name):\n                continue\n            info = entry.stat(follow_symlinks=False)\n            if stat.S_ISREG(info.st_mode) and 0 < info.st_size <= INBOX_LIMIT:\n                entries.append((info.st_mtime, entry.name, info.st_uid))\n            if len(entries) >= 500:\n                break\n    return sorted(entries)\n\n\ndef inbox_rows(inbox, name, uid):\n    owner = pwd.getpwuid(uid).pw_name\n    fd = os.open(inbox / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)\n    with os.fdopen(fd, "rb") as stream:\n        document = json.loads(stream.read(INBOX_LIMIT + 1))\n    if (not isinstance(document, dict) or document.get("format") != "mpsstudio-lessons" or document.get("version") != 1\n            or not isinstance(document.get("rows"), list) or not 1 <= len(document["rows"]) <= 50):\n        raise ValueError("lesson file")\n    rows = []\n    for row in document["rows"]:\n        if not isinstance(row, dict):\n            raise ValueError("lesson row")\n        at = row.get("at")\n        cleaned = clean_row({key: value for key, value in row.items() if key not in ("user", "at", "id")}, owner)\n        if isinstance(at, str) and re.fullmatch(r"\\d{4}-\\d\\d-\\d\\dT\\d\\d:\\d\\d:\\d\\dZ", at):\n            cleaned["at"] = at\n        rows.append(cleaned)\n    return owner, rows\n\n\ndef developer_inbox(request, store, inbox, rows, model, rows_path, model_path, base):\n    action = request["action"]\n    if action == "learning_inbox_setup":\n        os.chmod(base, (base.stat().st_mode & 0o7000) | 0o711)\n        os.chmod(store, 0o711)\n        inbox.mkdir(exist_ok=True)\n        os.chmod(inbox, 0o1733)\n        if model_path.exists():\n            os.chmod(model_path, 0o644)\n        home = base.parent.stat().st_mode\n        return reply({"state": "inbox-open", "homeReachable": bool(home & 0o001)})\n    try:\n        info = inbox.lstat()\n    except FileNotFoundError:\n        return reply({"state": "inbox-closed", "items": []})\n    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():\n        return reply({"state": "inbox-closed", "items": []})\n    if action == "learning_inbox_list":\n        items = []\n        for mtime, name, uid in inbox_entries(inbox):\n            try:\n                owner, found = inbox_rows(inbox, name, uid)\n                brief = [{"kind": r["kind"], "key": r["key"], "image": r["image"], "noise": len(r.get("noise", [])),\n                            "kept": len(r.get("kept", [])), "counts": r.get("counts"), "strokes": len(r.get("strokes", [])),\n                            "unit": "um2" if r.get("pixelArea") else "px2"} for r in found]\n                items.append({"name": name, "user": owner, "at": int(mtime), "rows": brief})\n            except (OSError, ValueError, KeyError, TypeError, RecursionError):\n                items.append({"name": name, "user": None, "at": int(mtime), "rows": [], "invalid": True})\n        return reply({"state": "ok", "items": items, "homeReachable": bool(base.parent.stat().st_mode & 0o001)})\n    names = request.get("names")\n    if not isinstance(names, list) or not 1 <= len(names) <= 500 or not all(isinstance(n, str) and INBOX_NAME.fullmatch(n) for n in names):\n        return reply({"state": "invalid"})\n    accepted = declined = 0\n    for name in names:\n        path = inbox / name\n        try:\n            info = path.lstat()\n        except FileNotFoundError:\n            continue\n        if action == "learning_inbox_accept":\n            try:\n                _, found = inbox_rows(inbox, name, info.st_uid)\n            except (OSError, ValueError, KeyError, TypeError, RecursionError):\n                continue\n            try:\n                rows, model = merge(rows, found, model, model_path, rows_path)\n            except OverflowError:\n                return reply({"state": "full", "accepted": accepted})\n            accepted += 1\n        else:\n            declined += 1\n        path.unlink()\n    return reply({"state": "reviewed", "accepted": accepted, "declined": declined, **summary(rows, model)})\n\n\ndef main(user):\n    if pwd.getpwuid(os.geteuid()).pw_name != user:\n        return reply({"state": "account-mismatch"})\n    request = json.loads(sys.stdin.read(LIMIT + 1))\n    action = request.get("action")\n    if user != DEVELOPER:\n        return contributor(user, request)\n    base = Path.home() / "github_cloud"\n    try:\n        if not private(base):\n            return reply({"state": "no-folder"})\n    except FileNotFoundError:\n        return reply({"state": "no-folder"})\n    os.umask(0o077)\n    store = base / "mpsstudio-learning"\n    store.mkdir(mode=0o700, exist_ok=True)\n    if not private(store):\n        return reply({"state": "no-folder"})\n    rows_path, model_path = store / "rows.jsonl", store / "model.json"\n    fd = os.open(store / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)\n    with os.fdopen(fd, "rb+") as lock:\n        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)\n        rows, model = read_rows(rows_path), read_model(model_path)\n        if action == "learning_model":\n            return reply({"state": "ok", **summary(rows, model)})\n        if action == "learning_append":\n            incoming = request.get("rows")\n            if not isinstance(incoming, list) or not 1 <= len(incoming) <= 50:\n                return reply({"state": "invalid"})\n            try:\n                cleaned = [clean_row(row, user) for row in incoming]\n            except (ValueError, TypeError, KeyError) as error:\n                return reply({"state": "invalid", "reason": str(error)[:80]})\n            try:\n                rows, model = merge(rows, cleaned, model, model_path, rows_path)\n            except OverflowError:\n                return reply({"state": "full"})\n            return reply({"state": "saved", "saved": len(cleaned), **summary(rows, model)})\n        if action == "learning_list":\n            listed = [dict({key: row.get(key) for key in ("id", "at", "user", "kind", "key", "image", "app", "pixelArea", "counts")},\n                           noise=len(row.get("noise", [])), kept=len(row.get("kept", [])), strokes=len(row.get("strokes", [])))\n                      for row in reversed(rows[-1000:])]\n            return reply({"state": "ok", "listed": listed, **summary(rows, model)})\n        if action in ("learning_inbox_setup", "learning_inbox_list", "learning_inbox_accept", "learning_inbox_decline"):\n            return developer_inbox(request, store, base / "lesson-inbox", rows, model, rows_path, model_path, base)\n        if action == "learning_remove":\n            ids = request.get("ids")\n            if not isinstance(ids, list) or not 1 <= len(ids) <= 1000 or not all(isinstance(i, str) and ROW_ID.fullmatch(i) for i in ids):\n                return reply({"state": "invalid"})\n            drop = set(ids)\n            kept_rows = [row for row in rows if row.get("id") not in drop]\n            removed = len(rows) - len(kept_rows)\n            atomic(rows_path, kept_rows, lines=True)\n            if model:\n                model = retrain(kept_rows, model_path)\n            return reply({"state": "removed", "removed": removed, **summary(kept_rows, model)})\n    return reply({"state": "invalid"})\n\n\nif __name__ == "__main__":\n    try:\n        main(sys.argv[1])\n    except (OSError, ValueError, KeyError, TypeError, IndexError, RecursionError):\n        reply({"state": "unavailable"})\n'


def packed_session_program(source):
    payload = base64.b64encode(zlib.compress(source.encode("utf-8")))
    return ("import base64,zlib;exec(compile(zlib.decompress(base64.b64decode("
            + repr(payload) + ")), '<Farm22 session>', 'exec'))")


def session_program(identity, start=False):
    entry = SESSION_START_ENTRY if start else SESSION_POLL_ENTRY
    return "bash -lc " + shlex.quote(shlex.join(["python3", "-I", "-B", "-c", entry, *identity]))


# A preview can make several short calls on the same SSH connection. Only a
# new allocation needs a copy of the static worker; the request is JSON on stdin.
SESSION_START_ENTRY = packed_session_program(SESSION_CONTROL)
LEARNING_ENTRY = packed_session_program(LEARNING_REMOTE)
SESSION_POLL_ENTRY = packed_session_program(re.sub(r"^SESSION_WORKER_SOURCE = .+\n", "", SESSION_CONTROL, count=1, flags=re.MULTILINE))


class SSHTerminal:
    """A PTY for the configured SSH destination and a reader on the same SSH connection."""

    def __init__(self, args, directory):
        self.args = args
        self.directory = directory
        self.socket = None
        self.process = None
        self.master = None
        self.remote = None
        self.pending = b""
        self.size = None
        self.lock = Lock()
        self.scheduler_lock = Lock()
        self.source_check_lock = Lock()
        self.direct_lock = Lock()
        self.direct_jobs = {}
        self.session_lock = Lock()
        self.session_starting = {}
        self.session_source_work = {}

    @staticmethod
    def dimensions(request):
        cols, rows = request.get("cols", 80), request.get("rows", 22)
        if type(cols) is not int or type(rows) is not int or not (20 <= cols <= 350 and 6 <= rows <= 120):
            raise ValueError("Invalid terminal size.")
        return cols, rows

    def resize(self, fd, size):
        if self.size != size:
            cols, rows = size
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            self.size = size

    def start(self, request):
        size = self.dimensions(request)
        with self.lock:
            if self.process and self.process.poll() is None:
                return {"open": True}
            self.clear()
            self.socket = os.path.join(self.directory, secrets.token_hex(6))
            self.master, slave = pty.openpty()
            try:
                os.set_blocking(self.master, False)
                self.resize(slave, size)
                # The child acquires a controlling terminal for SSH's native login prompts.
                entry = ("import fcntl, os, sys, termios;"
                         "fcntl.ioctl(0,termios.TIOCSCTTY,0);"
                         "os.execvp(sys.argv[1],sys.argv[1:])")
                ssh = [*ssh_options(self.args), "-tt", "-M", "-S", self.socket,
                       "-o", "ControlPersist=no", "--", self.args.host]
                self.process = subprocess.Popen([sys.executable, "-c", entry, *ssh],
                                                stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
                                                env={**os.environ, "TERM": "xterm-256color"})
                return {"open": True}
            except OSError:
                self.clear()
                raise
            finally:
                os.close(slave)

    def poll(self, request):
        size = self.dimensions(request)
        keys = request.get("keys", "")
        if not isinstance(keys, str) or len(keys) > 1024:
            raise ValueError("Too much terminal input.")
        with self.lock:
            if self.master is None:
                return {"open": False, "ready": False, "output": ""}
            output = bytearray()
            running = self.process.poll() is None
            if running:
                self.resize(self.master, size)
                self.pending += keys.encode()
                if len(self.pending) > 16384:
                    self.pending = b""
                    raise ValueError("The remote terminal could not accept all input.")
                if self.pending:
                    try:
                        count = os.write(self.master, self.pending)
                        self.pending = self.pending[count:]
                    except BlockingIOError:
                        pass
            for _ in range(4):
                try:
                    block = os.read(self.master, 16384)
                    if not block:
                        break
                    output.extend(block)
                except BlockingIOError:
                    break
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    break
            running = self.process.poll() is None
            return {"open": running, "ready": running and os.path.exists(self.socket),
                    "output": base64.b64encode(output).decode()}

    def scheduler_state(self, request):
        identity = scheduler_identity(self.args, request)
        if identity is None:
            return {"state": "unverified"}
        return self.scheduler_query(FARM22_QUERY, identity, scheduler_reply)

    def scheduler_active_jobs(self, request):
        if set(request) != {"action", "identity"}:
            return {"state": "unverified"}
        user = scheduler_account(self.args, request.get("identity"))
        return self.scheduler_query(FARM22_ACTIVE, (user,), active_jobs_reply) if user else {"state": "unverified"}

    def workspace_source_check(self, request):
        arguments = source_check_options(self.args, request)
        if not arguments:
            return {"state": "unverified"}
        return self.scheduler_query(SOURCE_CHECK_WORKER, arguments, source_check_reply,
                                    timeout=42, isolated=True, lock=self.source_check_lock)

    def scheduler_query(self, program, arguments, parse, timeout=7, isolated=False, lock=None):
        lock = lock if lock is not None else self.scheduler_lock
        if not lock.acquire(blocking=False):
            return {"state": "unverified"}
        try:
            with self.lock:
                master, socket = self.process, self.socket
                if not master or master.poll() is not None or not socket or not os.path.exists(socket):
                    return {"state": "unverified"}
            argv = ["python3", *(["-I", "-B"] if isolated else []), "-c", program, *arguments]
            remote = "bash -lc " + shlex.quote(" ".join(shlex.quote(word) for word in argv))
            # A vanished master socket must fail closed without starting another SSH login.
            options = [*ssh_options(self.args), "-T", "-S", socket, "-o", "ControlMaster=no",
                       "-o", "BatchMode=yes", "-o", "ProxyCommand=false"]
            process = subprocess.run([*options, "--", self.args.host, remote],
                                     stdin=subprocess.DEVNULL, capture_output=True,
                                     text=True, errors="replace", timeout=timeout)
            with self.lock:
                if self.process is not master or self.socket != socket or master.poll() is not None:
                    return {"state": "unverified"}
            return parse(process.stdout) if process.returncode == 0 else {"state": "unverified"}
        except (OSError, subprocess.TimeoutExpired):
            return {"state": "unverified"}
        finally:
            lock.release()

    def session_action(self, request):
        identity = direct_identity(self.args, request.get("identity"))
        if not identity:
            return {"state": "unverified", "reason": "account-mismatch"}
        try:
            message = session_payload(request, *identity)
        except (ValueError, TypeError, UnicodeError, RecursionError, KeyError) as error:
            return {"state": "unverified", "reason": "invalid-request", "message": str(error)[:220]}
        data = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(data) > DIRECT_LIMIT:
            return {"state": "unverified", "reason": "invalid-request"}
        with self.lock:
            master, socket = self.process, self.socket
            if not master or master.poll() is not None:
                return {"state": "unverified", "reason": "ssh-disconnected"}
            if not socket or not os.path.exists(socket):
                return {"state": "unverified", "reason": "ssh-login-required"}
        key = direct_digest(json.dumps(message["profile"], sort_keys=True, ensure_ascii=False))
        action = message["action"]
        if action == "session_start":
            with self.session_lock:
                previous = self.session_starting.get(key)
                if previous and previous[1] is None:
                    return {"state": "unverified", "reason": "preparing", "canAcceptWork": False,
                            "elapsedSeconds": int(time.monotonic() - previous[0])}
                if sum(item[1] is None for item in self.session_starting.values()) >= 2:
                    return {"state": "unverified", "reason": "session-unavailable", "canAcceptWork": False}
                self.session_starting = {name: item for name, item in self.session_starting.items()
                                         if item[1] is None or item[1] + 600 > time.monotonic()}
                self.session_starting[key] = (time.monotonic(), None, None)
            Thread(target=self.session_start_background, args=(key, socket, identity, message, data), daemon=True).start()
            return {"state": "unverified", "reason": "preparing", "canAcceptWork": False, "elapsedSeconds": 0}
        if action == "session_retry_source":
            return self.launch_source_retry(key, socket, identity, message, data)
        reply = self.session_call(socket, identity, message, data, master)
        if action == "session_task_status" and reply.get("state") in ("absent", "unverified"):
            with self.session_lock:
                source_work = self.session_source_work.get((key, message["tag"]))
            if source_work and (source_work[2] is None or source_work[2] + 120 > time.monotonic()):
                return source_work[1]
        if action == "session_status" and reply.get("state") in ("absent", "failed", "finished", "stopped", "unverified") and reply.get("reason") not in {
            "scratch-not-private", "scratch-not-owned", "scratch-unavailable", "session-record-invalid",
            "ssh-disconnected", "ssh-login-required", "ssh-timeout", "ssh-command-failed", "session-response-invalid",
        }:
            with self.session_lock:
                earlier = self.session_starting.get(key)
            ongoing = reply.get("reason") in ("staging", "awaiting-scheduler", "submission-unconfirmed")
            if earlier and earlier[1] is None and not ongoing:
                return {"state": "unverified", "reason": "preparing", "canAcceptWork": False,
                        "elapsedSeconds": int(time.monotonic() - earlier[0])}
            if (earlier and earlier[1] is not None and earlier[1] + 600 > time.monotonic()
                    and not ongoing and reply.get("state") != "failed"):
                result = earlier[2]
                if result.get("state") == "failed" or reply.get("state") == "absent" and result.get("state") == "unverified":
                    return result
        return reply


    def launch_source_retry(self, key, socket, identity, message, data):
        tag, expected = message["plan"]["tag"], message["jobId"]
        cache_key = (key, tag)
        pending = {"state": "running", "taskPhase": "login-staging", "jobId": expected, "tag": tag}
        fingerprint = direct_digest(data.decode("utf-8"))
        with self.session_lock:
            self.session_source_work = {name: entry for name, entry in self.session_source_work.items()
                                        if entry[2] is None or entry[2] + 120 > time.monotonic()}
            existing = self.session_source_work.get(cache_key)
            if existing:
                if existing[0] != fingerprint:
                    return {**pending, "state": "failed", "reason": "tag-conflict"}
                return existing[1]
            if sum(item[2] is None for item in self.session_source_work.values()) >= 2:
                return {**pending, "state": "failed", "reason": "login-staging-interrupted"}
            self.session_source_work[cache_key] = (fingerprint, pending, None)
        Thread(target=self.run_source_retry, args=(cache_key, socket, identity, message, data, pending), daemon=True).start()
        return pending

    def run_source_retry(self, key, socket, identity, message, data, pending):
        reply = {**pending, "state": "failed", "reason": "login-staging-interrupted"}
        try:
            result = self.session_call(socket, identity, message, data)
            if result.get("tag") == pending["tag"] and result.get("jobId") == pending["jobId"]:
                reply = result
        finally:
            with self.session_lock:
                fingerprint, _, _ = self.session_source_work[key]
                self.session_source_work[key] = (fingerprint, reply, time.monotonic())


    def session_start_background(self, key, socket, identity, message, data):
        reply = {"state": "unverified", "reason": "session-unavailable"}
        try:
            reply = self.session_call(socket, identity, message, data)
        finally:
            with self.session_lock:
                self.session_starting[key] = (self.session_starting[key][0], time.monotonic(), reply)

    def learning_action(self, request):
        # v127: shared learning rows in ~/github_cloud on the signed-in HPC account, over the open SSH connection.
        account = source_check_account(self.args, request.get("identity"))
        action = request.get("action")
        allowed = {"learning_model": set(), "learning_list": set(), "learning_append": {"rows"}, "learning_remove": {"ids"},
                   "learning_inbox_setup": set(), "learning_inbox_list": set(),
                   "learning_inbox_accept": {"names"}, "learning_inbox_decline": {"names"}}
        if not account or action not in allowed or set(request) != {"action", "identity"} | allowed[action]:
            return {"state": "invalid"}
        message = {key: request[key] for key in request if key != "identity"}
        data = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(data) > DIRECT_LIMIT:
            return {"state": "invalid"}
        with self.lock:
            master, socket = self.process, self.socket
            if not master or master.poll() is not None or not socket or not os.path.exists(socket):
                return {"state": "offline"}
        options = [*ssh_options(self.args), "-T", "-S", socket, "-o", "ControlMaster=no",
                   "-o", "BatchMode=yes", "-o", "ProxyCommand=false"]
        program = "bash -lc " + shlex.quote(shlex.join(["python3", "-I", "-B", "-c", LEARNING_ENTRY, account[0]]))
        try:
            process = subprocess.run([*options, "--", self.args.host, program], input=data, capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return {"state": "unavailable"}
        lines = [line[len(b"MPS_LEARNING "):] for line in process.stdout.splitlines() if line.startswith(b"MPS_LEARNING ")]
        if process.returncode or len(lines) != 1 or len(lines[0]) > DIRECT_LIMIT:
            return {"state": "unavailable"}
        try:
            value = json.loads(lines[0])
        except (ValueError, RecursionError):
            return {"state": "unavailable"}
        return value if isinstance(value, dict) else {"state": "unavailable"}

    def session_call(self, socket, identity, message, data, master=None):
        options = [*ssh_options(self.args), "-T", "-S", socket, "-o", "ControlMaster=no",
                   "-o", "BatchMode=yes", "-o", "ProxyCommand=false"]
        program = session_program(identity, start=message["action"] == "session_start")
        timeout = {"session_start": 760, "session_enqueue": 18, "session_stop": 14, "session_kill": 18, "session_retry_source": 760}.get(message["action"], 9)
        try:
            process = subprocess.run([*options, "--", self.args.host, program], input=data, capture_output=True, timeout=timeout)
            if master is not None:
                with self.lock:
                    if self.process is not master or self.socket != socket or master.poll() is not None:
                        return {"state": "unverified", "reason": "ssh-disconnected"}
            if process.returncode == 0:
                return session_wire_reply(process.stdout, message)
        except subprocess.TimeoutExpired:
            return {"state": "unverified", "reason": "ssh-timeout"}
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        return {"state": "unverified", "reason": "ssh-command-failed"}

    def start_direct_job(self, request):
        identity = direct_identity(self.args, request.get("identity"))
        if not identity or set(request) != {"action", "identity", "plan"}:
            return {"state": "unsupported"}
        plan = request.get("plan")
        try:
            check_direct_plan(plan, identity[0])
        except (ValueError, UnicodeError, RecursionError) as error:
            return {"state": "rejected", "message": str(error)[:250]}
        tag = plan["tag"]
        data = json.dumps(plan, ensure_ascii=False, sort_keys=True)
        fingerprint = direct_plan_fingerprint(plan)
        with self.direct_lock:
            previous = self.direct_jobs.get(tag)
            if previous:
                if previous[0] != fingerprint and previous[1]["state"] != "prerequisites":
                    return {"state": "existing"}
                if previous[1]["state"] not in {"busy", "queue-unverified", "prerequisites"}:
                    return previous[1]
            if any(result[1]["state"] == "pending" for result in self.direct_jobs.values()):
                return {"state": "busy"}
            with self.lock:
                master, socket = self.process, self.socket
                if not master or master.poll() is not None or not socket or not os.path.exists(socket):
                    return {"state": "unsupported"}
            if len(self.direct_jobs) >= 64:
                self.direct_jobs.pop(next(iter(self.direct_jobs)))
            self.direct_jobs[tag] = fingerprint, {"state": "pending"}
            Thread(target=self.run_direct_job, args=(tag, fingerprint, data, socket, identity), daemon=True).start()
            return {"state": "pending"}

    def direct_job_state(self, request):
        tag = request.get("tag")
        if (not direct_identity(self.args, request.get("identity")) or set(request) != {"action", "identity", "tag"}
                or not isinstance(tag, str) or not DIRECT_JOB_TAG.fullmatch(tag)):
            return {"state": "unsupported"}
        with self.direct_lock:
            return self.direct_jobs.get(tag, (None, {"state": "unverified"}))[1]

    def direct_job_record(self, request):
        identity = direct_identity(self.args, request.get("identity"))
        tag, scratch = request.get("tag"), request.get("scratch")
        if (not identity or set(request) != {"action", "identity", "tag", "scratch"}
                or not isinstance(tag, str) or not DIRECT_JOB_TAG.fullmatch(tag)
                or not direct_path(scratch) or len(scratch) > 2048
                or scratch.rsplit("/", 1)[-1] != identity[0]
                or not re.fullmatch(r"/lustre/scratch\d{3}/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+", scratch)):
            return {"state": "unverified"}
        with self.direct_lock:
            prior = self.direct_jobs.get(tag)
        if prior and prior[1].get("state") not in {"uncertain", "unverified"}:
            return prior[1]
        try:
            reader = self.reader()
            approved, _ = reader.request({"action": "approve", "path": scratch + "/" + tag})
            scope = approved.get("scope")
            if not scope:
                return {"state": "unverified"}
            marker = {"scope": scope, "path": ".mps-direct-submit.json"}
            info, _ = reader.request({"action": "stat", **marker})
            entry = info.get("entry") or {}
            size = entry.get("size")
            if entry.get("kind") != "file" or not direct_integer(size, 1, 4096):
                return {"state": "unverified"}
            _, data = reader.request({"action": "read", **marker, "offset": 0, "length": size})
            if len(data) != size:
                return {"state": "unverified"}
            record = json.loads(data)
            if not isinstance(record, dict) or not DIRECT_HASH.fullmatch(str(record.get("fingerprint", ""))):
                return {"state": "unverified"}
            state, job_id = record.get("state"), record.get("jobId")
            if state == "submitted" and isinstance(job_id, str) and re.fullmatch(r"[1-9][0-9]{0,19}", job_id):
                return {"state": "submitted", "jobId": job_id}
            if state == "stage-failed":
                return {"state": "stage-failed"}
            if state in {"staging", "attempted"}:
                return {"state": "uncertain"}
        except (OSError, ValueError, KeyError, RuntimeError, TypeError, RecursionError):
            pass
        return {"state": "unverified"}

    def run_direct_job(self, tag, fingerprint, data, socket, identity):
        result = {"state": "uncertain"}
        try:
            # ControlMaster cannot open a new login or forward an arbitrary command if the socket vanishes.
            options = [*ssh_options(self.args), "-T", "-S", socket, "-o", "ControlMaster=no",
                       "-o", "BatchMode=yes", "-o", "ProxyCommand=false"]
            program = "bash -lc " + shlex.quote(shlex.join(["python3", "-I", "-c", DIRECT_REMOTE, *identity]))
            process = subprocess.run([*options, "--", self.args.host, program], input=data.encode("utf-8"),
                                     capture_output=True, timeout=1800)
            marker = b"MPS_DIRECT_JOB "
            lines = [line[len(marker):] for line in process.stdout.splitlines() if line.startswith(marker)]
            if process.returncode == 0 and len(lines) == 1:
                parsed = json.loads(lines[0])
                if parsed.get("state") in {"uncertain", "stage-failed", "existing", "unverified", "busy", "queue-unverified"}:
                    result = {"state": parsed["state"]}
                if (parsed.get("state") in ("existing", "uncertain") and isinstance(parsed.get("tag"), str)
                        and DIRECT_JOB_TAG.fullmatch(parsed["tag"])):
                    if parsed["state"] == "existing" and re.fullmatch(r"[1-9][0-9]{0,19}", str(parsed.get("jobId", ""))):
                        result.update(tag=parsed["tag"], jobId=str(parsed["jobId"]))
                    elif parsed["state"] == "uncertain":
                        result["tag"] = parsed["tag"]
                elif parsed.get("state") == "prerequisites":
                    missing = parsed.get("missing")
                    if isinstance(missing, list) and 0 < len(missing) <= len(RUNTIME_PROBLEMS) and all(
                            item in RUNTIME_PROBLEMS for item in missing):
                        result = {"state": "prerequisites", "missing": [item for item in RUNTIME_PROBLEMS if item in missing]}
                elif parsed.get("state") == "submitted" and re.fullmatch(r"[1-9][0-9]{0,19}", str(parsed.get("jobId", ""))):
                    result = {"state": "submitted", "jobId": str(parsed["jobId"])}
        except (OSError, UnicodeError, ValueError, subprocess.SubprocessError):
            pass
        finally:
            with self.direct_lock:
                self.direct_jobs[tag] = fingerprint, result

    def reader(self):
        with self.lock:
            if not self.process or self.process.poll() is not None or not os.path.exists(self.socket):
                raise ConnectionError("Finish signing in to SSH first and leave the terminal connected.")
            if self.remote and self.remote.process.poll() is None:
                return self.remote
            options = [*ssh_options(self.args), "-T", "-S", self.socket, "-o", "ControlMaster=no",
                       "-o", "BatchMode=yes", "-o", "ProxyCommand=false"]
            process = subprocess.Popen([*options, "--", *reader_command(self.args, "browse")],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                remote = RemoteFolder(process)
                remote.connect()
            except (OSError, RuntimeError):
                stop_process(process)
                raise ConnectionError("The signed-in SSH connection could not start the Python folder reader.")
            self.remote = remote
            return remote

    def clear(self):
        master, socket = self.master, self.socket
        processes = (self.process, self.remote.process if self.remote else None)
        self.master = self.socket = self.process = self.remote = None
        self.pending = b""
        self.size = None
        # Closing a multiplexed SSH child can linger on some systems. Detach its state
        # before reaping it, so a disconnect or another login can respond immediately.
        if master is not None or socket or any(processes):
            Thread(target=clean_terminal, args=(master, processes, socket), daemon=True).start()

    def close(self):
        with self.lock:
            self.clear()


class FolderHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(20)
        super().setup()

    def log_message(self, *_args):
        pass

    def answer(self, status, content_type, body=b""):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if content_type.startswith("text/html"):
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                             "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        if self.path == "/hpc" and self.headers.get("Origin") == ORIGIN:
            self.send_header("Access-Control-Allow-Origin", ORIGIN)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def reply(self, status, message):
        self.answer(status, "application/json", json.dumps(message).encode())

    def local_host(self):
        return self.headers.get("Host") == f"{LOCAL_HOST}:{PORT}"

    def do_OPTIONS(self):
        if self.local_host() and self.path == "/hpc" and self.headers.get("Origin") == ORIGIN:
            self.answer(204, "text/plain")
        else:
            self.reply(403, {"error": "This request is outside MPsStudio."})

    def do_GET(self):
        if not self.local_host() or self.path != "/pair":
            self.reply(404, {"error": "Unknown connector page."})
            return
        args = self.server.connection_args
        bootstrap = json.dumps({"type": "mps-hpc-pair", "token": self.server.token,
                                "host": args.host, "folder": args.folder, "port": args.port,
                                "terminal": args.terminal}).replace("<", "\\u003c")
        if args.browse:
            self.show_picker(bootstrap)
            return
        if args.terminal:
            title = "Allow HPC terminal"
            description = f"Allow MPsStudio to open an SSH terminal on <code>{html.escape(args.host)}</code> and read the folders you choose."
        else:
            title = "Pair HPC folder"
            description = f"Allow MPsStudio to browse and read files in <code>{html.escape(args.folder)}</code> on {html.escape(args.host)}."
        content = f"""<!doctype html><meta charset="utf-8"><title>{title}</title>
        <style>body{{max-width:32rem;margin:2rem auto;padding:0 1rem;font:16px system-ui;color-scheme:light dark}}
        code{{overflow-wrap:anywhere}}button{{font:inherit;padding:.65rem 1rem;margin-right:.5rem}}</style>
        <h1>{title}</h1><p>{description}</p>
        <button id="allow" type="button">Allow MPsStudio</button><button id="cancel" type="button">Cancel</button>
        <script>
        const allow=document.getElementById('allow');
        if(!window.opener)allow.disabled=true;
        allow.onclick=()=>{{window.opener.postMessage({bootstrap},{json.dumps(ORIGIN)});window.close();}};
        document.getElementById('cancel').onclick=()=>window.close();
        </script>"""
        self.answer(200, "text/html; charset=utf-8", content.encode())

    def show_picker(self, bootstrap):
        args = self.server.connection_args
        key = json.dumps(self.server.picker_key)
        content = f"""<!doctype html><html lang="en"><meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1"><title>Choose an HPC folder</title>
        <style>
        :root{{color-scheme:light dark}}
        body{{box-sizing:border-box;max-width:42rem;margin:auto;padding:1.25rem;font:16px/1.4 system-ui}}
        h1{{margin:0 0 .3rem;font-size:1.4rem}}p{{margin:.5rem 0}}
        code{{overflow-wrap:anywhere;font-size:.9rem}}
        .row{{display:flex;gap:.5rem;flex-wrap:wrap}}
        button{{font:inherit;color:inherit;min-height:40px;padding:.4rem .75rem;border:1px solid GrayText;border-radius:7px;background:Canvas;cursor:pointer}}
        button:hover{{border-color:Highlight}}button:focus-visible{{outline:2px solid Highlight;outline-offset:2px}}
        button:disabled{{opacity:.5;cursor:default}}
        #folders{{list-style:none;padding:0;margin:.75rem 0;max-height:44vh;overflow:auto;border:1px solid GrayText;border-radius:8px}}
        #folders:empty{{display:none}}#folders li+li{{border-top:1px solid GrayText}}
        #folders button{{display:block;text-align:start;width:100%;border:none;border-radius:0;overflow-wrap:anywhere}}
        #folders button::before{{content:"";display:inline-block;width:.4em;height:.4em;margin-right:.8em;vertical-align:.14em;border:solid GrayText;border-width:1px 1px 0 0;transform:rotate(45deg)}}
        #choose{{background:Highlight;color:HighlightText;border-color:Highlight}}
        </style>
        <h1>Choose an HPC folder</h1>
        <p>Browse folders on <strong>{html.escape(args.host)}</strong>. Choose the folder MPsStudio may read.</p>
        <p>Current folder <code id="current"></code></p>
        <div class="row"><button type="button" id="up" disabled>Up one folder</button>
        <button type="button" id="home">Login folder</button><button type="button" id="system">Server root</button></div>
        <ul id="folders" aria-label="Subfolders"></ul>
        <p id="status" role="status"></p>
        <div class="row"><button type="button" id="choose" disabled>Use this folder</button>
        <button type="button" id="cancel">Cancel</button></div>
        <script>
        const openerWindow=window.opener;
        const get=id=>document.getElementById(id);
        const current=get('current'),folders=get('folders'),status=get('status');
        const up=get('up'),home=get('home'),system=get('system'),choose=get('choose');
        const origin={json.dumps(ORIGIN)},key={key};
        let listing=null,busy=false;
        async function api(action,path){{
          const result=await fetch('/pick',{{method:'POST',headers:{{'Content-Type':'application/json','X-HPC-Picker':key}},
            body:JSON.stringify({{action,path}}),cache:'no-store',signal:AbortSignal.timeout(20000)}});
          const data=await result.json();
          if(!result.ok)throw Error(data.error||'Could not read the folder.');
          return data;
        }}
        function controls(){{
          home.disabled=system.disabled=busy||!openerWindow;
          up.disabled=busy||!listing?.parent;choose.disabled=busy||!listing;
          for(const item of folders.querySelectorAll('button'))item.disabled=busy;
        }}
        async function visit(path,focus=false){{
          if(busy||!openerWindow)return;
          busy=true;controls();status.textContent='Reading folders…';
          try{{
            const data=await api('navigate',path);
            listing=data;current.textContent=data.path;folders.replaceChildren();
            for(const name of data.folders){{
              const item=document.createElement('li'),button=document.createElement('button');
              button.type='button';button.textContent=name;
              button.onclick=()=>visit((data.path==='/'?'/':data.path+'/')+name,true);item.append(button);folders.append(item);
            }}
            folders.scrollTop=0;
            status.textContent=data.truncated?'Showing the first 4,000 subfolders.':data.folders.length?'':'This folder has no subfolders.';
            if(focus)requestAnimationFrame(()=>(folders.querySelector('button')||choose).focus());
          }}catch(error){{status.textContent=error.message;}}
          finally{{busy=false;controls();}}
        }}
        up.onclick=()=>visit(listing.parent,true);home.onclick=()=>visit('',true);system.onclick=()=>visit('/',true);
        choose.onclick=async()=>{{
          if(!listing||busy||!openerWindow)return;
          busy=true;controls();
          try{{
            const data=await api('approve',listing.path);
            openerWindow.postMessage({{...{bootstrap},scope:data.scope}},origin);window.close();
          }}catch(error){{status.textContent=error.message;}}
          finally{{busy=false;controls();}}
        }};
        get('cancel').onclick=()=>window.close();
        if(openerWindow)visit('');
        else{{controls();status.textContent='Open this picker from Connect to HPC in MPsStudio.';}}
        </script></html>"""
        self.answer(200, "text/html; charset=utf-8", content.encode())

    def read_request(self):
        count = int(self.headers.get("Content-Length", "0"))
        extended = (self.path == "/hpc" and self.headers.get("Origin") == ORIGIN and
                    getattr(self.server.connection_args, "submit_jobs", False) and
                    hmac.compare_digest(self.headers.get("Authorization", "").encode(), f"Bearer {self.server.token}".encode()))
        limit = DIRECT_LIMIT if extended else 8192
        if not 1 <= count <= limit or self.headers.get_content_type() != "application/json":
            raise ValueError
        try:
            request = json.loads(self.rfile.read(count))
        except RecursionError:
            raise ValueError from None
        if count > 8192 and (not isinstance(request, dict) or request.get("action") not in ("submit_workspace_job", "session_enqueue")):
            raise ValueError
        if not isinstance(request, dict):
            raise ValueError
        return request

    def send_result(self, request):
        try:
            remote = self.server.terminal.reader() if self.server.terminal else self.server.remote
            reply, payload = remote.request(request)
        except ConnectionError as error:
            self.reply(502, {"error": str(error)})
            return
        if "error" in reply:
            self.reply(404 if reply.get("missing") else 400, reply)
        elif request.get("action") in ("read", "read_ranges"):
            self.answer(200, "application/octet-stream", payload)
        else:
            self.reply(200, reply)

    def do_POST(self):
        if not self.local_host():
            self.reply(403, {"error": "This request is outside MPsStudio."})
            return
        if self.path == "/pick":
            key = self.headers.get("X-HPC-Picker", "").encode()
            if (self.headers.get("Origin") != f"http://{LOCAL_HOST}:{PORT}" or
                not self.server.connection_args.browse or
                not hmac.compare_digest(key, self.server.picker_key.encode())):
                self.reply(403, {"error": "Open the folder picker from MPsStudio."})
                return
            try:
                request = self.read_request()
                if request.get("action") not in ("navigate", "approve"):
                    raise ValueError
            except (ValueError, TypeError, OSError):
                self.reply(400, {"error": "Invalid folder picker request."})
                return
            self.send_result(request)
            return
        if self.path != "/hpc" or self.headers.get("Origin") != ORIGIN:
            self.reply(403, {"error": "This request is outside MPsStudio."})
            return
        try:
            request = self.read_request()
        except (ValueError, TypeError, OSError):
            self.reply(400, {"error": "Invalid folder request."})
            return
        action = request.get("action")
        if action == "status":
            terminal = self.server.terminal is not None
            self.reply(200, {"connector": "mps-hpc", "ready": terminal or self.server.remote.process.poll() is None,
                             "picker": self.server.connection_args.browse, "terminal": terminal,
                             "manualPairing": terminal, "autoStart": os.environ.get("MPS_CONNECTOR_AUTOSTART") == "1", "connectorVersion": 144,
                             "farm22Submission": bool(terminal and getattr(self.server.connection_args, "submit_jobs", False)),
                             "sessionJobs": bool(terminal and getattr(self.server.connection_args, "submit_jobs", False))})
            return
        if action == "pair_terminal" and self.server.terminal is not None:
            args = self.server.connection_args
            if request.get("host") != args.host or request.get("port") != args.port:
                self.reply(400, {"error": "The running connector uses a different SSH login. Start the connector for the login shown here."})
                return
            code = request.get("code")
            if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32}", code) or not hmac.compare_digest(code, self.server.manual_code):
                self.reply(403, {"error": "That pairing code did not match. Copy the current HPC pairing code from Terminal."})
                return
            self.reply(200, {"token": self.server.token})
            return
        supplied = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(supplied, f"Bearer {self.server.token}".encode()):
            self.reply(403, {"error": "Pair the HPC connector to read this folder."})
            return
        terminal = self.server.terminal
        if action in ("job_defaults_get", "job_defaults_set"):
            # v112: job settings for the signed-in account, kept privately on this computer.
            account = source_check_account(self.server.connection_args, request.get("identity"))
            if not account:
                self.reply(400, {"error": "Sign in with the SSH account these job settings belong to."})
                return
            user, host = account
            key = f"{user}@{host}:{request['identity']['port']}"
            folder = Path.home() / ".mpsstudio"
            store = folder / "job-defaults.json"
            try:
                saved = json.loads(store.read_text()) if store.is_file() else {}
                if not isinstance(saved, dict):
                    saved = {}
            except (OSError, ValueError):
                saved = {}
            if action == "job_defaults_get":
                entry = saved.get(key)
                self.reply(200, {"defaults": entry if isinstance(entry, dict) else None})
                return
            settings = request.get("settings")
            fields = ("scheduler", "scratch", "group", "queue", "python", "node", "workers", "memory", "wall")
            if (not isinstance(settings, dict) or not set(settings) <= set(fields) or
                    any(not isinstance(value, str) or len(value) > 2048 or "\n" in value for value in settings.values())):
                self.reply(400, {"error": "These job settings could not be saved on this computer."})
                return
            saved[key] = {name: settings[name] for name in fields if name in settings}
            try:
                folder.mkdir(mode=0o700, exist_ok=True)
                os.chmod(folder, 0o700)
                temporary = folder / ".job-defaults.tmp"
                descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(descriptor, "w") as handle:
                    json.dump(saved, handle, indent=1, sort_keys=True)
                os.replace(temporary, store)
                os.chmod(store, 0o600)
            except OSError:
                self.reply(500, {"error": "This computer could not save the job settings."})
                return
            self.reply(200, {"saved": True})
            return
        if action == "submission_capabilities":
            enabled = bool(terminal and getattr(self.server.connection_args, "submit_jobs", False))
            self.reply(200, {"version": 1, "scheduler": "farm22" if enabled else None,
                             "recordLookup": enabled, "runtimePaths": enabled, "sessionJobs": enabled, "connectorVersion": 144})
            return
        if action in ("session_start", "session_status", "session_enqueue", "session_task_status",
                      "session_stop", "session_kill", "session_retry_source", "session_cancel_preview"):
            self.reply(200, terminal.session_action(request) if terminal else {"state": "unverified"})
            return
        if action in ("learning_model", "learning_list", "learning_append", "learning_remove", "learning_inbox_setup",
                      "learning_inbox_list", "learning_inbox_accept", "learning_inbox_decline"):
            self.reply(200, terminal.learning_action(request) if terminal else {"state": "offline"})
            return
        if action == "workspace_submit_record":
            self.reply(200, terminal.direct_job_record(request) if terminal else {"state": "unverified"})
            return
        if action in ("submit_workspace_job", "workspace_submit_status"):
            response = {"state": "unsupported"}
            if terminal:
                response = terminal.start_direct_job(request) if action == "submit_workspace_job" else terminal.direct_job_state(request)
            self.reply(200, response)
            return
        if action == "scheduler_capabilities":
            scheduler = configured_scheduler(self.server.connection_args) if terminal else None
            self.reply(200, {"version": 1, "scheduler": scheduler, "fullJobs": scheduler == "farm22",
                             "activeJobs": scheduler == "farm22"})
            return
        if action == "source_check_capabilities":
            supported = terminal and set(request) == {"action", "identity"} and source_check_account(
                self.server.connection_args, request.get("identity"))
            self.reply(200, {"version": 1 if supported else 0})
            return
        if action == "workspace_source_check":
            self.reply(200, terminal.workspace_source_check(request) if terminal else {"state": "unverified"})
            return
        if action == "scheduler_active_jobs":
            state = terminal.scheduler_active_jobs(request) if terminal else {"state": "unverified"}
            self.reply(200, state)
            return
        if action == "scheduler_status":
            state = terminal.scheduler_state(request) if terminal else {"state": "unverified"}
            self.reply(200, state)
            return
        if terminal and action in ("terminal_start", "terminal_poll", "terminal_close"):
            try:
                if action == "terminal_start":
                    data = terminal.start(request)
                elif action == "terminal_poll":
                    data = terminal.poll(request)
                else:
                    terminal.close()
                    data = {"open": False}
            except (OSError, ValueError) as error:
                self.reply(400, {"error": str(error)})
                return
            self.reply(200, data)
            return
        if terminal and action == "terminal_folder":
            self.send_result({"action": "approve", "path": request.get("path")})
            return
        if action not in ("root", "list", "stat", "read", "read_ranges"):
            self.reply(400, {"error": "Choose a supported folder operation."})
            return
        self.send_result(request)


AUTOSTART_LABEL = "io.github.sctwissell.mpsstudio.connector"
AUTOSTART_URL = "https://sctwissell.github.io/mpsstudio/hpc-connect.py"


def autostart_paths():
    home = Path.home()
    return (home / "Library" / "Application Support" / "MPsStudio" / "connector",
            home / "Library" / "LaunchAgents" / (AUTOSTART_LABEL + ".plist"),
            home / "Library" / "Logs" / "MPsStudio")


def install_autostart(parser, args):
    """v117: run this connector in the background now and at each login (per-user LaunchAgent)."""
    import plistlib
    import shutil
    if sys.platform != "darwin":
        parser.exit(1, "Automatic start works on a Mac only. Use the start-each-time command instead.\n")
    if ORIGIN != "https://sctwissell.github.io" or PORT != 18733:
        parser.exit(1, "Automatic start is for the public MPsStudio site only.\n")
    if not args.terminal:
        parser.exit(1, "Automatic start needs --terminal.\n")
    folder, agent, logs = autostart_paths()
    for path in (folder, agent.parent, logs):
        path.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    script = folder / "hpc-connect.py"
    script.write_bytes(Path(__file__).read_bytes())
    os.chmod(script, 0o600)
    python = shutil.which("python3") or sys.executable
    options = ["--host", args.host, "--terminal", *(["--port", str(args.port)] if args.port else []),
               *(["--scheduler-status", args.scheduler_status] if args.scheduler_status else []),
               *(["--submit-jobs"] if args.submit_jobs else [])]
    start = folder / "start.sh"
    start.write_text(
        "#!/bin/bash\n"
        "# MPsStudio HPC connector, started at login. Turn it off in MPsStudio > Connect to HPC.\n"
        "umask 077\n"
        'folder="$HOME/Library/Application Support/MPsStudio/connector"\n'
        "# Another connector already open (for example one started in Terminal): wait and check again.\n"
        f"if /usr/bin/nc -z {LOCAL_HOST} {PORT} >/dev/null 2>&1; then sleep 60; exit 0; fi\n"
        "# Use the current public connector; keep the last good copy when offline.\n"
        f"if /usr/bin/curl -fsSL --max-time 30 {shlex.quote(AUTOSTART_URL + '?autostart=1')} -o \"$folder/hpc-connect.next\" &&\n"
        f"   {shlex.quote(python)} -c 'import sys; compile(open(sys.argv[1]).read(), sys.argv[1], \"exec\")' \"$folder/hpc-connect.next\"; then\n"
        '  mv -f "$folder/hpc-connect.next" "$folder/hpc-connect.py"\n'
        "fi\n"
        'rm -f "$folder/hpc-connect.next"\n'
        f"exec {shlex.quote(python)} \"$folder/hpc-connect.py\" {' '.join(shlex.quote(item) for item in options)}\n")
    os.chmod(start, 0o700)
    log = logs / "connector.log"
    log.touch(mode=0o600, exist_ok=True)
    os.chmod(log, 0o600)
    agent.write_bytes(plistlib.dumps({
        "Label": AUTOSTART_LABEL,
        "ProgramArguments": ["/bin/bash", str(start)],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
        "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                                 "MPS_CONNECTOR_AUTOSTART": "1"},
    }))
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{AUTOSTART_LABEL}"], capture_output=True)
    for attempt in range(6):
        result = subprocess.run(["launchctl", "bootstrap", domain, str(agent)], capture_output=True, text=True)
        if result.returncode == 0:
            break
        time.sleep(1)
    else:
        parser.exit(1, f"Could not turn on automatic start. {result.stderr.strip()}\n")
    print("Automatic start is on. The HPC connector now runs in the background and starts each time you log in "
          "to this Mac, so you can close this Terminal window.", flush=True)
    print("If an earlier connector is still open in another Terminal window, close it with Ctrl+C; "
          "the background one takes over within a minute.", flush=True)
    print("To turn it off, use Turn off automatic start in MPsStudio > Connect to HPC.", flush=True)


def remove_autostart():
    """v117: stop the background connector and remove the LaunchAgent and start script."""
    folder, agent, logs = autostart_paths()
    if sys.platform == "darwin":
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{AUTOSTART_LABEL}"], capture_output=True)
    agent.unlink(missing_ok=True)
    for name in ("start.sh", "hpc-connect.py", "hpc-connect.next"):
        (folder / name).unlink(missing_ok=True)
    for path in (folder, folder.parent):
        try:
            path.rmdir()
        except OSError:
            pass
    print("Automatic start is off. The background HPC connector has stopped and will not start at login.", flush=True)


def main():
    if sys.argv[1:] == ["--remove-autostart"]:
        remove_autostart()
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="SSH login, for example user@login.cluster.edu")
    location = parser.add_mutually_exclusive_group(required=True)
    location.add_argument("--terminal", action="store_true", help="Pair a browser terminal, then sign in there")
    location.add_argument("--browse", action="store_true", help="Choose a folder after signing in to SSH")
    location.add_argument("--folder", help="HPC folder to share for this session")
    parser.add_argument("--port", type=int, help="SSH port if your facility specifies one")
    parser.add_argument("--scheduler-status", choices=("farm22",),
                        help="Enable authenticated read-only status for workspace previews on Farm22")
    parser.add_argument("--submit-jobs", action="store_true",
                        help="Enable explicit submission of generated, validated MPsStudio jobs on Farm22")
    parser.add_argument("--install-autostart", action="store_true",
                        help="Mac: run this connector in the background now and at each login")
    args = parser.parse_args()
    if args.submit_jobs and (not args.terminal or not FARM22_HOST.fullmatch(args.host.rsplit("@", 1)[-1]) or "@" not in args.host):
        parser.error("Job submission requires --terminal and a user@Farm22 SSH destination.")
    if args.scheduler_status and (not args.terminal or not configured_scheduler(args)):
        parser.error("Scheduler status requires --terminal and a recognized Farm22 hostname.")
    if not DESTINATION.fullmatch(args.host):
        parser.error("Enter an SSH login or host.")
    if not (args.browse or args.terminal) and not args.folder.strip():
        parser.error("Enter a folder path.")
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error("The SSH port must be from 1 to 65535.")
    if args.install_autostart:
        install_autostart(parser, args)
        return

    try:
        server = ThreadingHTTPServer((LOCAL_HOST, PORT), FolderHandler)
    except OSError:
        parser.exit(1, "The local HPC connector is already running or its port is in use. Close the earlier connector and retry.\n")
    with server:
        server.connection_args = args
        server.token = secrets.token_urlsafe(32)
        server.picker_key = secrets.token_urlsafe(32)
        server.terminal = None
        if args.terminal:
            with tempfile.TemporaryDirectory(prefix="mps-", dir="/tmp") as directory:
                server.terminal = SSHTerminal(args, directory)
                server.manual_code = secrets.token_urlsafe(24)
                print("HPC connector ready. Return to MPsStudio and choose Launch SSH terminal.", flush=True)
                print(f"HPC pairing code: {server.manual_code}", flush=True)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
                finally:
                    server.terminal.close()
            return
        location = "browse" if args.browse else "fixed " + shlex.quote(args.folder)
        print(f"Signing in to {args.host}. Use your cluster's SSH login when Terminal prompts.", flush=True)
        try:
            process = subprocess.Popen([*ssh_options(args), "-T", "--", *reader_command(args, location)],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        except OSError as error:
            parser.exit(1, f"Could not start SSH. {error}\n")
        try:
            server.remote = RemoteFolder(process)
            server.remote.connect()
            print("HPC connector running. Return to MPsStudio and select Pair HPC connector. Press Ctrl+C here to close.", flush=True)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        except (OSError, RuntimeError) as error:
            parser.exit(1, f"Could not open the HPC folder. {error}\n")
        finally:
            stop_process(process)


if __name__ == "__main__":
    main()
