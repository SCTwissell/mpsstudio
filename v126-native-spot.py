#!/usr/bin/env python3
"""Run a saved MPsStudio analysis method on a single uint16 OME-TIFF field."""
import argparse
import csv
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


MASKS = ("nuclei", "cell", "cytoplasm", "estimated-membrane", "puncta")


def physical_size(pixels, axis):
    key = "PhysicalSize" + axis
    unit = pixels.get(key + "Unit", "µm").replace("μ", "µ")
    try:
        value = float(pixels.get(key, "")) * {"µm": 1, "um": 1, "nm": .001, "mm": 1000}[unit]
    except (KeyError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def channel_key(name):
    return " ".join(name.lower().split())


def recipe_channels(recipe):
    if recipe.get("format") == "mpsstudio-spot-to-cell-setup" and recipe.get("version") == 1:
        roles = {role: recipe["channels"][role] for role in ("nuclear", "spot")}
        mode = recipe["boundary"]["method"]
        if mode == "guided":
            roles["guidance"] = recipe["channels"]["guidance"]
        elif mode != "inferred":
            raise ValueError("Use a saved image-guided or fixed-distance Spot-to-cell setup.")
        return roles, "spots", True
    if recipe.get("format") == "MPsStudio workflow" and recipe.get("version") == 1 and recipe.get("tool") in ("analysis", "spots"):
        method = recipe["parameters"]
        slots = method["slots"]
        if not isinstance(slots, list) or not 1 <= len(slots) <= 12:
            raise ValueError("Choose between one and twelve saved masks.")
        if method.get("t", 1) != 1 or method.get("z", 1) != 1:
            raise ValueError("Choose time 1 and a single 2D projection.")
        titles = {}
        for slot in slots:
            for title in (slot["channel"], slot.get("guidanceChannel")):
                if title:
                    titles.setdefault(channel_key(title), title)
        if not titles:
            raise ValueError("Choose a source channel for the saved masks.")
        return {f"channel-{i}": name for i, name in enumerate(titles.values())}, recipe["tool"], False
    raise ValueError("Choose an MPsStudio Spot-to-cell setup or an Image Analysis workflow job.")


def channel_mapping(tiff, path, companion, roles):
    if companion and companion.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("Choose an OME companion file under 64 MiB.")
    document = companion.read_bytes() if companion else tiff.ome_metadata
    if not document or len(document) > 64 * 1024 * 1024:
        raise ValueError("Provide embedded OME metadata or a matching OME companion file under 64 MiB.")
    if not all(isinstance(name, str) and channel_key(name) for name in roles.values()):
        raise ValueError("The saved setup has a missing channel name.")
    matches = []
    for image in ET.fromstring(document).findall("{*}Image"):
        px = image.find("{*}Pixels")
        if px is None or px.get("SizeZ", "1") != "1" or px.get("SizeT", "1") != "1":
            continue
        names = [item.get("Name", "") for item in px.findall("{*}Channel")]
        if any(item.get("SamplesPerPixel", "1") != "1" for item in px.findall("{*}Channel")):
            continue
        indexes = {}
        for data in px.findall("{*}TiffData"):
            uuid = data.find("{*}UUID")
            linked = uuid.get("FileName", "") if uuid is not None else ""
            if linked and Path(linked.replace("\\", "/")).name != path.name:
                continue
            if companion and not linked:
                continue
            first = int(data.get("FirstC", "0"))
            start = int(data.get("IFD", "0"))
            count = int(data.get("PlaneCount", "1" if data.get("IFD") is not None else str(len(names))))
            if first < 0 or start < 0 or count < 1 or first + count > len(names) or start + count > len(tiff.pages):
                raise ValueError("OME metadata contains an invalid TIFF plane mapping.")
            for offset in range(count):
                channel, ifd = first + offset, start + offset
                if channel in indexes and indexes[channel] != ifd:
                    raise ValueError("OME metadata maps a channel to multiple TIFF pages.")
                indexes[channel] = ifd
        if len(set(indexes.values())) != len(indexes):
            raise ValueError("OME metadata maps multiple channels to one TIFF page.")
        match = {}
        for role, name in roles.items():
            choices = [index for index, candidate in enumerate(names) if channel_key(candidate) == channel_key(name)]
            if len(choices) == 1 and choices[0] in indexes:
                index = choices[0]
                match[role] = {"name": names[index], "ifd": indexes[index]}
        if len(match) == len(roles):
            matches.append((match, [physical_size(px, "X"), physical_size(px, "Y")]))
    if len(matches) != 1:
        raise ValueError("Could not uniquely map the saved channel names to a single-Z, single-time OME field.")
    return matches[0]


def stage_plane(page, output, roi, workers, scratch):
    x, y, width, height = roi
    array = page.asarray(out=f"memmap:{scratch}", maxworkers=workers)
    raster = np.memmap(output, dtype="<u2", mode="w+", shape=(height, width))
    for start in range(0, height, 160):
        end = min(height, start + 160)
        raster[start:end] = array[y + start:y + end, x:x + width]
    raster.flush()
    del raster, array


def dump(path, values):
    path.write_text(json.dumps(values, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def stage(message):
    print(message, flush=True)


def overview(folder, output, native_masks, channels, report, shape, mode):
    height, width = shape
    step = max(1, math.ceil(max(width, height) / 900))
    primary = "spot" if "spot" in channels else next(iter(channels))
    if mode == "spots" and "selectedMasks" in report:
        spot_id = report["selectedMasks"]["spot"]
        spot_name = next(slot["channel"] for slot in report["setup"]["slots"] if slot["id"] == spot_id)
        primary = next(key for key, channel in channels.items() if channel_key(channel["name"]) == channel_key(spot_name))
    intensity = np.memmap(folder / (primary + ".u16"), mode="r", dtype="<u2", shape=shape)[::step, ::step]
    lo, hi = np.quantile(intensity, (.02, .997))
    signal = np.uint8(np.clip((intensity.astype(np.float32) - lo) / max(1, hi - lo), 0, 1) ** .72 * 180)
    pixels = np.repeat(signal[..., None], 3, axis=-1)
    if mode == "spots":
        setup = report["setup"]
        if "selectedMasks" in report:
            selection = report["selectedMasks"]["parent"]
            region = next(slot.get("inferredRegion") for slot in setup["slots"] if slot["id"] == selection)
        else:
            region = setup["boundary"]["region"]
        parent = region if region in ("cell", "cytoplasm") else "parent"
        masks = [(parent, (41, 225, 202))] if parent in native_masks else []
        if "nuclei" in native_masks:
            masks.append(("nuclei", (172, 150, 248)))
    else:
        masks = zip(native_masks[:3], [(41, 225, 202), (172, 150, 248), (255, 186, 75)])
    for name, color in masks:
        labels = np.memmap(folder / (name + ".i32"), mode="r", dtype="<i4", shape=shape)[::step, ::step]
        edges = np.zeros(labels.shape, dtype=bool)
        edges[1:, :] |= labels[1:, :] != labels[:-1, :]
        edges[:, 1:] |= labels[:, 1:] != labels[:, :-1]
        edges[:-1, :] |= labels[:-1, :] != labels[1:, :]
        edges[:, :-1] |= labels[:, :-1] != labels[:, 1:]
        pixels[edges & (labels > 0)] = color
    preview = Image.fromarray(pixels)
    top = 35
    image = Image.new("RGB", (max(425, preview.width), preview.height + top), (17, 27, 30))
    image.paste(preview, (0, top))
    draw = ImageDraw.Draw(image)
    if mode == "spots":
        draw.text((8, 6), "Source spot channel | Cyan parent | Lilac nuclei", fill="white")
        draw.text((8, 19), "Gold assigned spots | Pink other detections", fill="white")
        with (output / "spots.csv").open(encoding="utf-8", newline="") as file:
            for row in csv.DictReader(file):
                x = (float(row["roiPeakX"] or row["x"]) - .5) / step
                y = (float(row["roiPeakY"] or row["y"]) - .5) / step + top
                color = (255, 196, 73) if row["status"] == "assigned" else (237, 118, 181)
                draw.ellipse((x - 1.8, y - 1.8, x + 1.8, y + 1.8), outline=color)
    else:
        draw.text((8, 10), "First three completed mask outlines in result order", fill="white")
    image.save(output / "overview.png", optimize=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tiff", type=Path)
    parser.add_argument("--setup", type=Path, required=True, help="Saved .spot-setup.json or .mpsjob from the workspace")
    parser.add_argument("--workspace", type=Path, required=True, help="Pinned released MPsStudio HTML asset")
    parser.add_argument("--workspace-sha256", required=True)
    parser.add_argument("--companion", type=Path, help="Matching .companion.ome if OME metadata is external")
    parser.add_argument("--output", type=Path, required=True, help="New private result folder")
    parser.add_argument("--roi", type=int, nargs=4, metavar=("X", "Y", "W", "H"), help="Native pixel crop")
    parser.add_argument("--large-field", action="store_true", help="Allow 300 million pixels with identical masks and standard object limits")
    parser.add_argument("--workers", type=int, default=4, help="TIFF reader workers, one to twelve")
    parser.add_argument("--node", default="node", help="Node.js executable")
    args = parser.parse_args()
    if not 1 <= args.workers <= 12 or not re.fullmatch("[0-9a-f]{64}", args.workspace_sha256):
        parser.error("Choose one to twelve reader workers and the released workspace's SHA-256.")
    if args.setup.stat().st_size > 4 * 1024 * 1024:
        parser.error("Choose a saved setup under 4 MiB.")
    setup_bytes = args.setup.read_bytes()
    setup = json.loads(setup_bytes)
    roles, mode, starter = recipe_channels(setup)
    if starter and len(setup_bytes) > 16384:
        parser.error("Choose a saved *.spot-setup.json under 16 KB.")
    if not shutil.which(args.node):
        parser.error("Node.js is unavailable on this compute node.")
    worker = Path(__file__).with_name("v126-native-spot-worker.cjs").resolve(strict=True)
    source = args.tiff.resolve(strict=True)
    workspace = args.workspace.resolve(strict=True)
    with workspace.open("rb") as asset:
        if hashlib.file_digest(asset, "sha256").hexdigest() != args.workspace_sha256:
            parser.error("The workspace does not match the expected SHA-256.")
    started = datetime.now(timezone.utc).isoformat()
    with tifffile.TiffFile(source) as tiff:
        channels, physical = channel_mapping(tiff, source, args.companion, roles)
        page = tiff.pages[next(iter(channels.values()))["ifd"]]
        if len(page.shape) != 2:
            raise ValueError("Choose a 2D XY field.")
        source_height, source_width = page.shape
        x, y, width, height = args.roi or (0, 0, source_width, source_height)
        maximum = 300_000_000 if args.large_field else 8_000_000
        if min(x, y) < 0 or min(width, height) <= 0 or x + width > source_width or y + height > source_height or width * height > maximum:
            raise ValueError("Choose a valid native ROI within the analysis size limit.")
        for role, channel in channels.items():
            page = tiff.pages[channel["ifd"]]
            dtype = np.dtype(page.dtype)
            if page.shape != (source_height, source_width) or dtype.kind != "u" or dtype.itemsize != 2 or page.axes != "YX":
                raise ValueError(f"{role} must be a uint16 XY plane on the same native grid.")
        if starter and not all(physical) and (setup["boundary"]["unit"] == "um" or setup["assignment"]["areaUnit"] == "um2"):
            raise ValueError("The setup requires OME X and Y pixel sizes.")
        args.output.mkdir(mode=0o700)
        output = args.output.resolve()
        with tempfile.TemporaryDirectory(prefix=".native-", dir=output) as temp_dir:
            temp = Path(temp_dir)
            stamped_setup = temp / "setup.json"
            stamped_setup.write_bytes(setup_bytes)
            input_data = {"width": width, "height": height, "pixelSizeUm": physical, "channels": channels, "origin": [x, y], "sourceName": source.name}
            dump(temp / "input.json", input_data)
            for role, channel in channels.items():
                stage(f"Decoding TIFF page {channel['ifd']} for {role}.")
                stage_plane(tiff.pages[channel["ifd"]], temp / (role + ".u16"), (x, y, width, height), args.workers, temp)
            subprocess.run([args.node, "--expose-gc", str(worker), str(workspace), args.workspace_sha256, str(temp),
                            str(stamped_setup), str(output), "large" if args.large_field else "standard"], check=True)
            report = json.loads((temp / "report.json").read_text())
            native_masks = list(MASKS) if starter else report.pop("masks")
            masks = []
            calibration = {}
            if all(physical):
                calibration = {"PhysicalSizeX": physical[0], "PhysicalSizeY": physical[1],
                               "PhysicalSizeXUnit": "µm", "PhysicalSizeYUnit": "µm"}
            for name in native_masks:
                stage("Writing native " + name + " labels.")
                raster = np.memmap(temp / (name + ".i32"), mode="r", dtype="<u4", shape=(height, width))
                label_path = f"{name}-labels.ome.tif"
                tifffile.imwrite(output / label_path, raster, tile=(256, 256), photometric="minisblack",
                                 metadata={"axes": "YX", **calibration}, compression="deflate", maxworkers=args.workers)
                masks.append(label_path)
            stage("Writing the result overview.")
            overview(temp, output, native_masks, channels, report, (height, width), mode)
    stat = source.stat()
    tables = ({"cells": "cells.csv", "spots": "spots.csv"} if mode == "spots" else
              {"measurements": "measurements.csv", "regions": sorted(file.name for file in output.glob("mask-*-regions.csv"))})
    provenance = {"kind": "mpsstudio-hpc-spot-to-cell" if mode == "spots" else "mpsstudio-hpc-image-analysis",
                  "version": 1, "started_utc": started,
                  "completed_utc": datetime.now(timezone.utc).isoformat(), "input": str(source),
                  "input_size_bytes": stat.st_size, "input_modified_ns": stat.st_mtime_ns,
                  "scheduler_job_id": os.environ.get("LSB_JOBID") or os.environ.get("SLURM_JOB_ID"),
                  "crop_origin_xy": [x, y], "dimensions_xy": [width, height],
                  "source_dimensions_xy": [source_width, source_height], "large_field": args.large_field,
                  "limits": {"pixels": maximum, "default_workspace_pixels": 8_000_000},
                  "channels": channels, "pixel_size_um_xy": physical,
                  "setup_sha256": hashlib.sha256(setup_bytes).hexdigest(),
                  "artifacts": {"masks": masks, "overview": "overview.png", **tables},
                  "membrane": "Estimated outer soma boundary band from the workspace primitive.",
                  **report}
    dump(output / "provenance.partial", provenance)
    (output / "provenance.partial").replace(output / "provenance.json")
    stage(f"COMPLETE {output}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, TypeError, ET.ParseError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error))
