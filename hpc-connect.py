#!/usr/bin/env python3
"""MPsStudio SSH terminal and read-only image-folder connector."""

import argparse
import base64
import errno
import fcntl
import hmac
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
import termios
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock, Thread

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
        if not 1 <= count <= 8192 or self.headers.get_content_type() != "application/json":
            raise ValueError
        request = json.loads(self.rfile.read(count))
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
        elif request.get("action") == "read":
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
                             "manualPairing": terminal})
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
        if action not in ("root", "list", "stat", "read"):
            self.reply(400, {"error": "Choose a supported folder operation."})
            return
        self.send_result(request)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="SSH login, for example user@login.cluster.edu")
    location = parser.add_mutually_exclusive_group(required=True)
    location.add_argument("--terminal", action="store_true", help="Pair a browser terminal, then sign in there")
    location.add_argument("--browse", action="store_true", help="Choose a folder after signing in to SSH")
    location.add_argument("--folder", help="HPC folder to share for this session")
    parser.add_argument("--port", type=int, help="SSH port if your facility specifies one")
    args = parser.parse_args()
    if not DESTINATION.fullmatch(args.host):
        parser.error("Enter an SSH login or host.")
    if not (args.browse or args.terminal) and not args.folder.strip():
        parser.error("Enter a folder path.")
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error("The SSH port must be from 1 to 65535.")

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
