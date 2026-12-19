#!/usr/bin/env python3
"""Run the pinned MPsStudio Protein Code Decoder on native 2D TIFF pixels."""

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
import tempfile
import xml.etree.ElementTree as ET

import numpy as np
from PIL import Image, ImageDraw
import tifffile


MAX_PIXELS = 8_000_000


def channel_key(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Use an explicit saved OME channel name for each mapped role.")
    return " ".join(value.lower().split())


def method_parameters(document):
    if not isinstance(document, dict) or document.get("kind") != "mpsstudio-codetrace-method" or document.get("version") != 1:
        raise ValueError("Choose a version 1 MPsStudio Protein Code Decoder method.")
    settings = document.get("settings")
    allowed = {"nuclear", "anchor", "anchorName", "traceChannel", "match", "markers", "codebook", "teachRecovery", "z", "t"}
    if not isinstance(settings, dict) or settings.keys() - allowed:
        raise ValueError("The saved method includes unsupported parameters.")
    if settings.get("teachRecovery", False) is not False:
        raise ValueError("This runner cannot read the browser Teaching library. Save a method with Teach-informed tracing off.")
    if any(type(settings.get(axis, 0)) is not int or settings.get(axis, 0) != 0 for axis in ("z", "t")):
        raise ValueError("Use a single-Z, single-time native 2D TIFF.")
    channel_key(settings.get("nuclear"))
    markers = settings.get("markers")
    if not isinstance(markers, list) or not 1 <= len(markers) <= 8:
        raise ValueError("Save between one and eight marker positions.")
    allowed_marker = {"label", "channel", "threshold", "absentMax", "presentMin"}
    if any(not isinstance(row, dict) or row.keys() - allowed_marker for row in markers):
        raise ValueError("The saved marker calibration has unsupported parameters.")
    match = settings.get("match")
    if match is not None and (not isinstance(match, dict) or match.keys() - {"channel", "threshold", "name"}):
        raise ValueError("The saved match calibration has unsupported parameters.")
    if match is not None:
        channel_key(match.get("channel"))
    codes = settings.get("codebook")
    if not isinstance(codes, list) or len(codes) > 256:
        raise ValueError("Save a codebook list with up to 256 entries.")
    channels = [settings.get(key) for key in ("nuclear", "anchor", "traceChannel")]
    channels.extend(marker.get("channel") for marker in markers)
    if match is not None:
        channels.append(match.get("channel"))
    return settings, {channel_key(name) for name in channels if name not in (None, "")}


def physical_size(pixels, axis):
    key = "PhysicalSize" + axis
    unit = pixels.get(key + "Unit", "µm").replace("μ", "µ")
    try:
        number = float(pixels.get(key, "")) * {"µm": 1, "um": 1, "nm": .001, "mm": 1000}[unit]
    except (KeyError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def locate_field(tiff, source, companion, required):
    if companion and companion.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("Choose a matching OME companion under 64 MiB.")
    document = companion.read_bytes() if companion else tiff.ome_metadata
    if not document or len(document) > 64 * 1024 * 1024:
        raise ValueError("Embedded OME metadata or a matching OME companion is required.")
    matches = []
    for image in ET.fromstring(document).findall("{*}Image"):
        pixels = image.find("{*}Pixels")
        if pixels is None or pixels.get("SizeZ", "1") != "1" or pixels.get("SizeT", "1") != "1":
            continue
        channels = pixels.findall("{*}Channel")
        if not channels or any(channel.get("SamplesPerPixel", "1") != "1" for channel in channels):
            continue
        names = [channel.get("Name", "").strip() or f"Channel {i+1}" for i, channel in enumerate(channels)]
        keys = list(map(channel_key, names))
        if any(keys.count(key) != 1 for key in required):
            continue
        mapped = {}
        for data in pixels.findall("{*}TiffData"):
            identifier = data.find("{*}UUID")
            linked = identifier.get("FileName", "") if identifier is not None else ""
            if linked and Path(linked.replace("\\", "/")).name != source.name:
                continue
            if companion and not linked:
                continue
            first = int(data.get("FirstC", "0"))
            start = int(data.get("IFD", "0"))
            count = int(data.get("PlaneCount", "1" if data.get("IFD") is not None else str(len(channels))))
            if first < 0 or start < 0 or count < 1 or first + count > len(channels) or start + count > len(tiff.pages):
                raise ValueError("OME has an invalid mapping from a channel to a TIFF page.")
            for i in range(count):
                if first + i in mapped and mapped[first+i] != start+i:
                    raise ValueError("OME maps one channel to multiple TIFF pages.")
                mapped[first+i] = start+i
        if not {keys.index(key) for key in required}.issubset(mapped):
            continue
        if len(set(mapped.values())) != len(mapped):
            raise ValueError("OME maps multiple channels to one TIFF page.")
        entries = [{"label": names[i], "ifd": mapped[i]} for i in sorted(mapped)]
        size = (int(pixels.get("SizeX", "0")), int(pixels.get("SizeY", "0")))
        scale = [physical_size(pixels, axis) for axis in ("X", "Y")]
        matches.append((entries, size, scale if all(scale) else None))
    if len(matches) != 1:
        raise ValueError("The saved channels do not uniquely identify a single-Z, single-time OME field.")
    return matches[0]


def map_channels(settings, channels, field):
    names = {channel_key(entry["label"]): str(i) for i, entry in enumerate(channels)}
    def index(name):
        return names[channel_key(name)] if name not in (None, "") else None
    match = settings.get("match")
    return {
        **settings, "fieldId": field,
        **{key: index(settings.get(key)) for key in ("nuclear", "anchor", "traceChannel")},
        "match": {**match, "channel": index(match["channel"])} if match else None,
        "markers": [{**marker, "channel": index(marker.get("channel"))} for marker in settings["markers"]],
    }


def read_crop(page, roi):
    """Decode the intersecting native TIFF segments instead of expanding the full field."""
    x, y, width, height = roi
    right, bottom = x + width, y + height
    field_h, field_w = page.shape
    tile_h = page.tilelength if page.is_tiled else page.rowsperstrip
    tile_w = page.tilewidth if page.is_tiled else field_w
    columns = math.ceil(field_w / tile_w)
    offsets, counts = page.dataoffsets, page.databytecounts
    if len(offsets) != columns * math.ceil(field_h / tile_h) or len(counts) != len(offsets):
        raise ValueError("TIFF segments do not match the native field geometry.")
    output = np.full((height, width), getattr(page, "nodata", None) or 0, dtype="<u2")
    handle = page.parent.filehandle
    options = {name: value for name in ("jpegtables", "jpegheader") if (value := getattr(page, name, None)) is not None}
    for row in range(y // tile_h, math.ceil(bottom / tile_h)):
        native_y = row * tile_h
        a, b = max(y, native_y), min(bottom, native_y + tile_h)
        for column in range(x // tile_w, math.ceil(right / tile_w)):
            native_x = column * tile_w
            l, r = max(x, native_x), min(right, native_x + tile_w)
            index = row * columns + column
            if not offsets[index] or not counts[index]:
                continue
            handle.seek(offsets[index])
            encoded = handle.read(counts[index])
            if len(encoded) != counts[index]:
                raise ValueError(f"TIFF segment {index} is incomplete.")
            pixels, position, _ = page.decode(encoded, index, **options)
            if pixels is None or tuple(position) != (0, 0, native_y, native_x, 0):
                raise ValueError(f"TIFF segment {index} decoded at an unexpected position.")
            output[a-y:b-y, l-x:r-x] = pixels[0, a-native_y:b-native_y, l-native_x:r-native_x, 0]
    return output


def write_outputs(folder, scratch, summary, size, scale):
    width, height = size
    for leaf, filename, dtype in (
        ("cells.i32", "cell-labels.ome.tif", "<u4"),
        ("neurites.u8", "neurite-mask.ome.tif", "u1"),
        ("matched.u8", "matched-mask.ome.tif", "u1"),
        ("matched-cells.u8", "matched-cell-mask.ome.tif", "u1"),
    ):
        raw = scratch / leaf
        if raw.exists():
            mask = np.memmap(raw, dtype=dtype, mode="r", shape=(height, width))
            calibration = {"PhysicalSizeX": scale[0], "PhysicalSizeY": scale[1]} if scale else {}
            tifffile.imwrite(folder / filename, mask, metadata={"axes": "YX", **calibration},
                             photometric="minisblack", compression="zlib", rowsperstrip=64)
    dw, dh = (summary["preview"][key] for key in ("width", "height"))
    offset = 36
    image = Image.new("RGB", (max(420, 2*dw+16), dh+offset+8), (17, 27, 30))
    for i, name in enumerate(("raw", "overlay")):
        rgba = Image.frombytes("RGBA", (dw, dh), (scratch / (name+".rgba")).read_bytes())
        image.paste(rgba.convert("RGB"), (4+i*(dw+8), offset))
    draw = ImageDraw.Draw(image)
    draw.text((8, 7), "Raw | CodeTrace overlay", fill="white")
    draw.text((8, 21), "Blue cell boundaries | Green neurites | Pink matched signal", fill="white")
    image.save(folder / "overview.png", optimize=True)



# ---- v140: deep-learning tools set up by MPsStudio v139 in ~/mpsstudio-models (private) ----
DL_MODELS = {"cellpose": ("nuclei", "cyto3"), "stardist": ("2D_versatile_fluo",), "microsam": ("vit_b_lm",),
             "spotiflow": ("general",), "postcode": ("default",)}
APPTAINER_MODULES = ("ISG/apptainer/1.4.0", "cellgen/apptainer")


def models_home():
    return Path.home() / "mpsstudio-models"


def models_manifest(required=True):
    try:
        return json.loads((models_home() / "manifest.json").read_text())
    except (OSError, ValueError):
        if required:
            raise ValueError("Deep-learning models are not set up. Open Deep-learning models and build on Farm22.") from None
        return None


def find_apptainer():
    found = shutil.which("apptainer")
    if found:
        return found
    for module in APPTAINER_MODULES:
        done = subprocess.run(["bash", "-lc", "module load " + module + " >/dev/null 2>&1; command -v apptainer"],
                              capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        path = done.stdout.strip().splitlines()[-1] if done.stdout.strip() else ""
        if done.returncode == 0 and path and os.access(path, os.X_OK):
            return path
    raise ValueError("Apptainer is not available on this node.")


def tool_command(manifest, tool, script, arguments, binds):
    """The command and environment that run script inside the tool's environment or container."""
    info = manifest.get("tools", {}).get(tool, {})
    if info.get("state") != "ready":
        raise ValueError(tool + " is not ready. Open Deep-learning models and build on Farm22.")
    weights = models_home() / "weights"
    extra = {"CELLPOSE_LOCAL_MODELS_PATH": str(weights / "cellpose"), "KERAS_HOME": str(weights / "keras"),
             "MICROSAM_CACHEDIR": str(weights / "microsam"), "MPLBACKEND": "Agg"}
    if tool in ("cellpose", "stardist"):
        apptainer = find_apptainer()
        image = info["source"]
        python = "python3"
        if subprocess.run([apptainer, "exec", image, python, "-c", "pass"], capture_output=True, timeout=300,
                          stdin=subprocess.DEVNULL).returncode:
            python = "python"
        env = {**os.environ, **{"APPTAINERENV_" + key: value for key, value in extra.items()}}
        return [apptainer, "exec", "--cleanenv", "--bind", ",".join([str(models_home()), *map(str, binds)]), image,
                python, str(script), *arguments], env
    return [str(Path(info["source"]) / "bin" / "python"), "-B", str(script), *arguments], {**os.environ, **extra}


POSTCODE_SCRIPT = r"""
import csv, json, sys
import numpy as np
from postcode.decoding_functions import decoding_function
cells_csv, settings_json, out_csv, out_json = sys.argv[1:5]
settings = json.load(open(settings_json))
labels = [m["label"] for m in settings["markers"]]
book = [row for row in settings.get("codebook") or [] if len(row.get("code", "")) == len(labels)]
rows = list(csv.DictReader(open(cells_csv, newline="")))
if not rows or len(book) < 2:
    json.dump({"state": "skipped", "reason": "needs cells and at least two codebook lines"}, open(out_json, "w")); sys.exit(0)
def value(row, label):
    try: return float(row[label + " mean raw"])
    except (KeyError, ValueError, TypeError): return np.nan
spots = np.array([[value(row, label) for label in labels] for row in rows], np.float64)
keep = np.all(np.isfinite(spots), axis=1)
scale = np.nanpercentile(spots[keep], 99, axis=0); scale[scale <= 0] = 1
data = (np.clip(spots[keep], 0, None) / scale)[:, :, None].astype(np.float32)
codes = np.array([[int(bit) for bit in row["code"]] for row in book], np.float32)[:, :, None]
out = decoding_function(data, codes, print_training_progress=False)
probs = np.asarray(out["class_probs"])
best = probs.argmax(1)
names = [row["name"] for row in book] + ["infeasible", "background", "nan"]
results, agree, exact = [], 0, 0
k = 0
for i, row in enumerate(rows):
    if keep[i]:
        name = names[best[k]] if best[k] < len(names) else "class " + str(best[k]); p = float(probs[k, best[k]]); k += 1
    else:
        name, p = "", None
    call = row.get("line") or ""
    if row.get("call") == "exact" and call:
        exact += 1; agree += int(call == name)
    results.append({"cell id": row.get("cell id"), "codetrace call": row.get("call"), "codetrace line": call,
                    "postcode line": name, "postcode probability": p})
with open(out_csv, "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=list(results[0])); w.writeheader(); w.writerows(results)
json.dump({"state": "completed", "cells": len(rows), "decoded": int(keep.sum()), "codebookLines": len(book),
           "exactCodeTraceCalls": exact, "agreeOnExact": agree,
           "agreement": round(agree / exact, 4) if exact else None,
           "note": "PoSTcode (ISS decoder) applied to per-cell mean marker intensities, one round. Untested for ProCode."},
          open(out_json, "w"), indent=1)
"""


def run_postcode(folder, settings, scratch):
    """v140: PoSTcode comparison next to the CodeTrace calls, when set up. Never changes the CodeTrace results."""
    manifest = models_manifest(required=False)
    if not manifest or manifest.get("tools", {}).get("postcode", {}).get("state") != "ready":
        return
    try:
        script, spec = scratch / "mps_postcode.py", scratch / "postcode-settings.json"
        script.write_text(POSTCODE_SCRIPT)
        spec.write_text(json.dumps({"markers": settings["markers"], "codebook": settings.get("codebook") or []}))
        command, env = tool_command(manifest, "postcode", script, [str(folder / "cells.csv"), str(spec),
                                    str(folder / "postcode-cells.csv"), str(folder / "postcode-summary.json")], [scratch, folder])
        print("Decoding cells with PoSTcode for comparison.", flush=True)
        subprocess.run(command, check=True, env=env, stdin=subprocess.DEVNULL, timeout=3600)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        (folder / "postcode-summary.json").write_text(json.dumps({"state": "failed", "reason": str(error)[-600:]}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tiff", type=Path)
    parser.add_argument("--setup", type=Path, required=True, help="Saved MPsStudio Protein Code Decoder method")
    parser.add_argument("--workspace", type=Path, required=True, help="Pinned MPsStudio release HTML")
    parser.add_argument("--workspace-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True, help="New private result folder")
    parser.add_argument("--companion", type=Path, help="Matching external .ome companion")
    parser.add_argument("--roi", type=int, nargs=4, metavar=("X", "Y", "W", "H"), help="Point and dimensions in native source pixels")
    parser.add_argument("--method-signature", metavar="HEX64")
    parser.add_argument("--node", default="node", help="Node.js executable on the compute node")
    args = parser.parse_args()
    os.umask(0o077)
    for signature in (args.workspace_sha256, args.method_signature):
        if signature is not None and not re.fullmatch("[a-fA-F0-9]{64}", signature):
            parser.error("A SHA-256 fingerprint must contain 64 hexadecimal digits.")
    if not shutil.which(args.node):
        parser.error("Node.js is unavailable on this compute node.")
    if args.setup.stat().st_size > 64 * 1024:
        parser.error("Choose a saved Protein Code Decoder method under 64 KiB.")
    setup_bytes = args.setup.read_bytes()
    settings, required = method_parameters(json.loads(setup_bytes))
    source = args.tiff.resolve(strict=True)
    workspace = args.workspace.resolve(strict=True)
    companion = args.companion.resolve(strict=True) if args.companion else None
    folder = args.output.resolve()
    if folder == source.parent or source.parent in folder.parents:
        parser.error("Create the new result folder outside the TIFF input folder.")
    stamp = datetime.now(timezone.utc).isoformat()
    digest = hashlib.sha256(workspace.read_bytes()).hexdigest()
    if digest != args.workspace_sha256.lower():
        parser.error("The workspace fingerprint does not match the pinned HTML.")
    worker = Path(__file__).with_name("v86-code-decoder-runner.cjs").resolve(strict=True)
    with tifffile.TiffFile(source) as tiff:
        channels, (field_w, field_h), scale = locate_field(tiff, source, companion, required)
        pages = {entry["ifd"]: tiff.pages[entry["ifd"]] for entry in channels}
        if field_w < 1 or field_h < 1 or any(page.shape != (field_h, field_w) or page.dtype != np.dtype("uint16") for page in pages.values()):
            raise ValueError("The source must contain congruent 2D uint16 TIFF planes that match OME dimensions.")
        roi = args.roi or [0, 0, field_w, field_h]
        x, y, width, height = roi
        if x < 0 or y < 0 or width < 1 or height < 1 or x+width > field_w or y+height > field_h:
            raise ValueError("The region must fit inside the source field.")
        if width * height > MAX_PIXELS:
            raise ValueError("The pinned CodeTrace method supports up to 8,000,000 native pixels. Choose a smaller region.")
        field = source.stem
        config = map_channels(settings, channels, field)
        folder.mkdir(parents=True, exist_ok=False, mode=0o700)
        with tempfile.TemporaryDirectory(prefix="native-", dir=folder) as tmp:
            scratch = Path(tmp)
            for i, entry in enumerate(channels):
                if channel_key(entry["label"]) not in required:
                    continue
                page = pages[entry["ifd"]]
                values = read_crop(page, roi) if args.roi else page.asarray()
                filename = scratch / f"channel-{i}.u16"
                np.asarray(values, dtype="<u2").tofile(filename)
                entry["pixels"] = str(filename)
                print(f"Staged the {entry['label']} detector pixels.", flush=True)
            job = {"width": width, "height": height, "pixelSize": scale, "fieldId": field, "channels": channels,
                   "workspaceSha256": digest,
                   "config": config, "output": str(folder), "scratch": str(scratch)}
            specification = scratch / "job.json"
            specification.write_text(json.dumps(job, allow_nan=False), encoding="utf-8")
            subprocess.run([args.node, str(worker), str(workspace), str(specification)], check=True)
            summary = json.loads((scratch / "summary.json").read_text(encoding="utf-8"))
            write_outputs(folder, scratch, summary, (width, height), scale)
            run_postcode(folder, settings, scratch)  # v140: comparison only

    provenance = {
        "kind": "mpsstudio-hpc-codetrace", "version": 1,
        "algorithm": "pinned-MPsStudio-CodeTrace", "input": str(source), "field": field,
        "companion": str(companion) if companion else None,
        "workspace_sha256": digest, "setup_sha256": hashlib.sha256(setup_bytes).hexdigest(),
        "started_utc": stamp, "completed_utc": datetime.now(timezone.utc).isoformat(),
        "scheduler_job_id": os.environ.get("LSB_JOBID") or os.environ.get("SLURM_JOB_ID"),
        "width": width, "height": height, "crop_origin_xy": [x, y], "source_dimensions": [field_w, field_h],
        "pixel_size_um_xy": scale,
        "channels": [{key: value for key, value in entry.items() if key != "pixels"} for entry in channels],
        "settings": summary["settings"], "geometry": summary["geometry"], "totals": summary["totals"],
        "morphology": summary["morphology"], "match_threshold": summary["matchThreshold"],
        "warning": summary["warning"],
    }
    if args.roi is not None:
        provenance["preview_roi"] = args.roi
    if args.method_signature is not None:
        provenance["workspace_method_signature"] = args.method_signature.lower()
    temporary = folder / "provenance.partial"
    temporary.write_text(json.dumps(provenance, indent=2, ensure_ascii=False)+"\n", encoding="utf-8")
    temporary.replace(folder / "provenance.json")
    print("COMPLETE: " + str(folder), flush=True)


if __name__ == "__main__":
    main()
