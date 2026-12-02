#!/usr/bin/env python3
"""Read-only MPsStudio folder connector over the user's existing SSH login."""

import argparse
import base64
import hmac
import html
import json
import re
import secrets
import shlex
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock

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

try:
    root = Path(sys.argv[1]).expanduser().resolve(strict=True)
    root_fd = os.open(root, DIR)
    summary = describe(root_fd, root.name or "/")
    handshake = {"ok": True, "folder": summary}
except (OSError, ValueError) as error:
    handshake = {"ok": False, "error": str(error)}
print("MPS_HPC_READY " + json.dumps(handshake), flush=True)
if not handshake["ok"]:
    sys.exit(1)

def open_entry(relative):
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

def handle(request):
    relative = Path(request.get("path", ""))
    fd = open_entry(relative)
    try:
        action = request["action"]
        if action == "list":
            return {"entries": list_entries(fd)}, b""
        if action == "stat":
            return {"entry": describe(fd, relative.name)}, b""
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
        self.folder = None

    def connect(self):
        for line in self.process.stdout:
            if line.startswith(READY_LINE.encode()):
                message = json.loads(line[len(READY_LINE):])
                if not message["ok"]:
                    raise RuntimeError(message["error"])
                self.folder = message["folder"]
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
                if request["action"] != "read" or "error" in reply:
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
        if self.headers.get("Origin") == ORIGIN:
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
                                "host": args.host, "folder": args.folder, "port": args.port}).replace("<", "\\u003c")
        folder = html.escape(args.folder)
        content = f"""<!doctype html><meta charset="utf-8"><title>Pair HPC folder</title>
        <style>body{{max-width:32rem;margin:2rem auto;padding:0 1rem;font:16px system-ui;color-scheme:light dark}}
        code{{overflow-wrap:anywhere}}button{{font:inherit;padding:.65rem 1rem;margin-right:.5rem}}</style>
        <h1>Pair HPC folder</h1><p>Allow MPsStudio to browse and read files in <code>{folder}</code> on {html.escape(args.host)}.</p>
        <button id="allow" type="button">Allow MPsStudio</button><button id="cancel" type="button">Cancel</button>
        <script>
        const allow=document.getElementById('allow');
        if(!window.opener)allow.disabled=true;
        allow.onclick=()=>{{window.opener.postMessage({bootstrap},{json.dumps(ORIGIN)});window.close();}};
        document.getElementById('cancel').onclick=()=>window.close();
        </script>"""
        self.answer(200, "text/html; charset=utf-8", content.encode())

    def do_POST(self):
        if not self.local_host() or self.path != "/hpc" or self.headers.get("Origin") != ORIGIN:
            self.reply(403, {"error": "This request is outside MPsStudio."})
            return
        try:
            count = int(self.headers.get("Content-Length", "0"))
            if not 1 <= count <= 8192 or self.headers.get_content_type() != "application/json":
                raise ValueError
            request = json.loads(self.rfile.read(count))
            if not isinstance(request, dict):
                raise ValueError
        except (ValueError, TypeError):
            self.reply(400, {"error": "Invalid folder request."})
            return
        if request.get("action") == "status":
            self.reply(200, {"connector": "mps-hpc", "ready": self.server.remote.process.poll() is None})
            return
        supplied = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(supplied, f"Bearer {self.server.token}".encode()):
            self.reply(403, {"error": "Pair the HPC connector to read this folder."})
            return
        if request.get("action") == "root":
            self.reply(200, {"folder": self.server.remote.folder})
            return
        try:
            reply, payload = self.server.remote.request(request)
        except ConnectionError as error:
            self.reply(502, {"error": str(error)})
            return
        if "error" in reply:
            self.reply(404 if reply.get("missing") else 400, reply)
        elif request.get("action") == "read":
            self.answer(200, "application/octet-stream", payload)
        else:
            self.reply(200, reply)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="SSH login, for example user@login.cluster.edu")
    parser.add_argument("--folder", required=True, help="HPC folder to share for this session")
    parser.add_argument("--port", type=int, help="SSH port if your facility specifies one")
    args = parser.parse_args()
    if not DESTINATION.fullmatch(args.host) or not args.folder.strip():
        parser.error("Enter an SSH host and a folder path.")
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error("The SSH port must be from 1 to 65535.")

    try:
        server = ThreadingHTTPServer((LOCAL_HOST, PORT), FolderHandler)
    except OSError:
        parser.exit(1, "The local HPC connector is already running or its port is in use. Close the earlier connector and retry.\n")
    with server:
        payload = base64.b64encode(READER.encode()).decode()
        reader = f'import base64; exec(base64.b64decode("{payload}"))'
        remote_command = f"python3 -u -c {shlex.quote(reader)} {shlex.quote(args.folder)}"
        ssh = ["ssh", "-T", "-a", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15",
               "-o", "ServerAliveCountMax=2", "-o", "ClearAllForwardings=yes"]
        if args.port:
            ssh.extend(["-p", str(args.port)])
        print(f"Signing in to {args.host}. Use your cluster's SSH login when Terminal prompts.", flush=True)
        try:
            process = subprocess.Popen([*ssh, "--", args.host, remote_command], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        except OSError as error:
            parser.exit(1, f"Could not start SSH. {error}\n")
        try:
            server.remote = RemoteFolder(process)
            server.remote.connect()
            server.connection_args = args
            server.token = secrets.token_urlsafe(32)
            print("HPC connector running. Return to MPsStudio and select Pair HPC connector. Press Ctrl+C here to close.", flush=True)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        except (OSError, RuntimeError) as error:
            parser.exit(1, f"Could not open the HPC folder. {error}\n")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


if __name__ == "__main__":
    main()
