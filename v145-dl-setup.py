#!/usr/bin/env python3
"""MPsStudio v145: set up deep-learning tools in your own NFS home (run by the Farm22 session job).

Builds, once and privately (mode 700), ~/mpsstudio-models:
  bin/micromamba          conda-forge package manager, checked against its published SHA-256
  envs/spotiflow          Spotiflow (conda-forge), CPU PyTorch
  envs/microsam           micro-sam (conda-forge), CPU PyTorch
  envs/postcode           PoSTcode at commit 7356910e, pyro-ppl, CPU PyTorch
  weights/                pretrained weights for Cellpose, StarDist, Spotiflow and micro-sam
  manifest.json           versions and each tool's self-test
Cellpose 3.0.3 and StarDist 0.9.2 run from the CellGenIT Apptainer images (read only). Each tool is checked on a
synthetic image with a known answer (v139-dl-smoke.py) before it is marked ready. Finished steps are skipped.
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

IMAGES = {"cellpose": "/nfs/cellgeni/singularity/images/cellpose-3.0.3.sif",
          "stardist": "/nfs/cellgeni/singularity/images/stardist-0.9.2.sif"}
MICROMAMBA = "https://github.com/mamba-org/micromamba-releases/releases/latest/download/micromamba-linux-64"
POSTCODE_COMMIT = "7356910e9f2a79e2761245de5b77526c34ca7b95"
POSTCODE = "https://github.com/gerstung-lab/postcode/archive/" + POSTCODE_COMMIT + ".tar.gz"
ENVS = {
    "spotiflow": ["python=3.11", "pytorch=*=cpu*", "spotiflow", "tifffile"],
    "microsam": ["python=3.11", "pytorch=*=cpu*", "micro_sam", "tifffile"],
    "postcode": ["python=3.11", "pytorch=*=cpu*", "pyro-ppl", "pandas", "tqdm", "numpy", "pip", "setuptools"],
}
TOOLS = ("cellpose", "stardist", "spotiflow", "microsam", "postcode")
APPTAINER_MODULES = ("ISG/apptainer/1.4.0", "cellgen/apptainer")


class Step(Exception):
    pass


def write_json(path, value):
    path = Path(path)
    temporary = path.with_name("." + path.name + ".tmp")
    temporary.write_text(json.dumps(value, indent=1, sort_keys=True))
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def run(command, timeout, env=None, cwd=None):
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=timeout, env=env, cwd=cwd,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise Step("timed out after " + str(timeout) + " s: " + Path(command[0]).name) from None
    except OSError as error:
        raise Step(str(error)) from None
    if done.returncode:
        tail = (done.stderr or done.stdout or "").strip().splitlines()[-6:]
        raise Step(Path(command[0]).name + " failed (" + str(done.returncode) + "): " + " | ".join(tail)[-900:])
    return done.stdout


def reachable(url, timeout=20):
    request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "MPsStudio-v139"})
    try:
        urllib.request.urlopen(request, timeout=timeout).close()
        return True
    except urllib.error.HTTPError:
        return True          # the server answered
    except (urllib.error.URLError, OSError):
        return False


def download(url, path, timeout=300):
    request = urllib.request.Request(url, headers={"User-Agent": "MPsStudio-v139"})
    with urllib.request.urlopen(request, timeout=timeout) as response, open(path, "wb") as out:
        shutil.copyfileobj(response, out)


class Setup:
    def __init__(self, target, report_path, smoke):
        self.target, self.report_path, self.smoke = Path(target), Path(report_path), Path(smoke).resolve()
        self.report = {"version": 145, "target": str(self.target), "started": int(time.time()), "state": "running",
                       "step": "", "network": None, "tools": {name: {"state": "waiting"} for name in TOOLS}}

    def save(self, step=None):
        if step is not None:
            self.report["step"] = step
        self.report["updated"] = int(time.time())
        write_json(self.report_path, self.report)

    def tool(self, name, **fields):
        self.report["tools"][name].update(fields)
        self.save()

    # 1. Private folder.
    def folder(self):
        for sub in ("", "bin", "envs", "weights", "weights/keras", "weights/cellpose", "weights/microsam", "mamba", "logs"):
            path = self.target / sub
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(path, 0o700)

    # 2. micromamba.
    def micromamba(self):
        binary = self.target / "bin" / "micromamba"
        if binary.is_file():
            try:
                self.report["micromamba"] = run([str(binary), "--version"], 60).strip()
                return binary
            except Step:
                binary.unlink()
        partial = binary.with_name("micromamba.part")
        download(MICROMAMBA, partial)
        download(MICROMAMBA + ".sha256", binary.with_name("micromamba.sha256"))
        expected = binary.with_name("micromamba.sha256").read_text().split()[0].strip().lower()
        actual = hashlib.sha256(partial.read_bytes()).hexdigest()
        if len(expected) != 64 or actual != expected:
            partial.unlink()
            raise Step("micromamba download does not match its published SHA-256")
        os.chmod(partial, 0o700)
        os.replace(partial, binary)
        self.report["micromamba"] = run([str(binary), "--version"], 60).strip()
        return binary

    # 3. Environments.
    def environment(self, mamba, name):
        prefix = self.target / "envs" / name
        marker = prefix / ".mpsstudio-ready.json"
        spec = {"packages": ENVS[name], "postcode": POSTCODE_COMMIT if name == "postcode" else None}
        if marker.is_file():
            try:
                if json.loads(marker.read_text()).get("spec") == spec:
                    return prefix
            except ValueError:
                pass
        if prefix.exists():
            shutil.rmtree(prefix)
        env = {**os.environ, "MAMBA_ROOT_PREFIX": str(self.target / "mamba"), "CONDA_PKGS_DIRS": str(self.target / "mamba" / "pkgs")}
        run([str(mamba), "create", "-y", "-q", "-p", str(prefix), "-c", "conda-forge", "--override-channels", *ENVS[name]],
            5400, env=env)
        if name == "postcode":
            run([str(prefix / "bin" / "python"), "-m", "pip", "install", "--no-deps", "--no-input", POSTCODE], 1200, env=env)
        write_json(marker, {"spec": spec, "at": int(time.time())})
        return prefix

    # 4. Apptainer.
    def apptainer(self):
        found = shutil.which("apptainer")
        if found:
            return found
        for module in APPTAINER_MODULES:
            try:
                out = run(["bash", "-lc", "module load " + module + " >/dev/null 2>&1; command -v apptainer"], 120)
            except Step:
                continue
            path = out.strip().splitlines()[-1] if out.strip() else ""
            if path and os.access(path, os.X_OK):
                return path
        raise Step("Apptainer not found (tried PATH and modules " + ", ".join(APPTAINER_MODULES) + ")")

    # 5. Self-tests (and weight downloads).
    def self_test(self, name, command, env):
        started = time.time()
        out = run(command, 3600, env=env, cwd=str(self.smoke.parent))
        lines = [line for line in out.splitlines() if line.startswith("MPS_SMOKE ")]
        if not lines:
            raise Step("the self-test printed no result")
        result = json.loads(lines[-1][len("MPS_SMOKE "):])
        result["seconds"] = round(time.time() - started, 1)
        return result

    def weights_env(self):
        weights = self.target / "weights"
        return {"CELLPOSE_LOCAL_MODELS_PATH": str(weights / "cellpose"), "KERAS_HOME": str(weights / "keras"),
                "MICROSAM_CACHEDIR": str(weights / "microsam"), "MPS_WEIGHTS": str(weights),
                "OMP_NUM_THREADS": os.environ.get("OMP_NUM_THREADS", "4"), "MPLBACKEND": "Agg"}

    def container_test(self, apptainer, name):
        image = IMAGES[name]
        if not os.access(image, os.R_OK):
            raise Step("cannot read " + image)
        extra = self.weights_env()
        env = {**os.environ, **{"APPTAINERENV_" + key: value for key, value in extra.items()}}
        binds = ",".join([str(self.target), str(self.smoke.parent)])
        last = None
        for python in ("python3", "python"):
            try:
                return self.self_test(name, [apptainer, "exec", "--cleanenv", "--bind", binds, image, python,
                                             str(self.smoke), name], env)
            except Step as error:
                last = error
        raise last

    def env_test(self, prefix, name):
        env = {**os.environ, **self.weights_env()}
        return self.self_test(name, [str(prefix / "bin" / "python"), "-B", str(self.smoke), name], env)

    def main(self):
        self.save("Preparing ~/mpsstudio-models")
        self.folder()
        self.save("Checking the connection to conda-forge and GitHub")
        self.report["network"] = reachable("https://conda.anaconda.org/conda-forge/") and reachable("https://github.com/")
        if not self.report["network"]:
            self.report["state"] = "failed"
            self.report["reason"] = "no-internet"
            self.save("This node cannot reach conda-forge or GitHub")
            return 3
        apptainer = None
        try:
            apptainer = self.apptainer()
            self.report["apptainer"] = run([apptainer, "--version"], 60).strip()
        except Step as error:
            self.report["apptainerError"] = str(error)
        for name in ("cellpose", "stardist"):
            self.tool(name, state="testing", source=IMAGES[name])
            self.save("Testing " + name + " (CellGenIT image)")
            try:
                if not apptainer:
                    raise Step(self.report.get("apptainerError", "Apptainer not found"))
                result = self.container_test(apptainer, name)
                self.tool(name, state="ready" if result.get("ok") else "check", **result)
            except Step as error:
                self.tool(name, state="failed", detail=str(error))
        mamba = None
        try:
            self.save("Downloading micromamba")
            mamba = self.micromamba()
        except (Step, OSError, urllib.error.URLError) as error:
            self.report["micromambaError"] = str(error)
        for name in ("spotiflow", "microsam", "postcode"):
            try:
                if not mamba:
                    raise Step(self.report.get("micromambaError", "micromamba unavailable"))
                self.tool(name, state="building")
                self.save("Building the " + name + " environment (this can take 10 to 20 minutes)")
                prefix = self.environment(mamba, name)
                self.tool(name, state="testing", source=str(prefix))
                self.save("Testing " + name)
                r = self.env_test(prefix, name)
                self.tool(name, state="ready" if r.get("ok") else "check", **r)
            except (Step, OSError) as error:
                self.tool(name, state="failed", detail=str(error)[-900:])
        ready = [name for name in TOOLS if self.report["tools"][name]["state"] == "ready"]
        self.report["state"] = "completed" if len(ready) == len(TOOLS) else "partial"
        self.report["ready"] = ready
        write_json(self.target / "manifest.json", self.report)
        self.save("Done: " + str(len(ready)) + " of " + str(len(TOOLS)) + " tools ready")
        return 0 if ready else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", required=True)
    parser.add_argument("--smoke", required=True)
    args, _ = parser.parse_known_args()
    os.umask(0o077)
    setup = Setup(Path.home() / "mpsstudio-models", args.report, args.smoke)
    try:
        return setup.main()
    except Exception as error:   # report any unexpected failure in the panel
        setup.report["state"] = "failed"
        setup.report["reason"] = type(error).__name__ + ": " + str(error)[-600:]
        setup.save("Stopped")
        return 1


if __name__ == "__main__":
    sys.exit(main())
