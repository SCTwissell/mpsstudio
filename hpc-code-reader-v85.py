#!/usr/bin/env python3
"""Native-resolution 590-guided 647 evidence for a full HPC field or a mask preview."""

import argparse
import csv
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import xml.etree.ElementTree as ET

import numpy as np
from PIL import Image, ImageDraw
import scipy
from scipy import ndimage as ndi
import skimage
from skimage.filters import threshold_otsu
from skimage.measure import label
from skimage.morphology import disk
import tifffile


ROLES = ("dapi", "anchor", "code")
ALIASES = {
    "dapi": re.compile(r"dapi|hoechst|(?<!\d)405(?!\d)", re.I),
    "anchor": re.compile(r"(?<!\d)590(?!\d)", re.I),
    "code": re.compile(r"(?<!\d)647(?!\d)", re.I),
}
STRIPE = 160
TILE = 1280
MIN_NUCLEUS = 12
MAX_PREVIEW_SIDE = 2048
VERSION = "v83-native-590-guide-647-evidence-1"


def stage(message):
    print(message, flush=True)


def strips(height):
    for y in range(0, height, STRIPE):
        yield y, min(height, y + STRIPE)


def raw_map(path, shape, dtype):
    return np.memmap(path, mode="w+", shape=shape, dtype=dtype)


def micrometres(pixels, axis):
    key = "PhysicalSize" + axis
    unit = pixels.get(key + "Unit", "µm").replace("μ", "µ")
    factors = {"µm": 1, "um": 1, "nm": .001, "mm": 1000}
    try:
        value = float(pixels.get(key, "")) * factors[unit]
    except (ValueError, KeyError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def planes_for(tiff, source, companion, given):
    document = companion.read_bytes() if companion else tiff.ome_metadata
    if not document and not all(n is not None for n in given.values()):
        raise ValueError("OME channel metadata or three explicit IFD numbers are required.")
    if not document:
        return {k: (given[k], k) for k in ROLES}, None
    matches = []
    for image in ET.fromstring(document).findall("{*}Image"):
        pixels = image.find("{*}Pixels")
        if pixels is None or pixels.get("SizeZ", "1") != "1" or pixels.get("SizeT", "1") != "1":
            continue
        names = [c.get("Name", "").strip() for c in pixels.findall("{*}Channel")]
        mapping = {}
        for data in pixels.findall("{*}TiffData"):
            uuid = data.find("{*}UUID")
            linked = uuid.get("FileName", "") if uuid is not None else ""
            if linked and Path(linked.replace("\\", "/")).name != source.name:
                continue
            if companion and not linked:
                continue
            for offset in range(int(data.get("PlaneCount", "1"))):
                channel = int(data.get("FirstC", "0")) + offset
                if channel < len(names):
                    ifd = int(data.get("IFD", "0")) + offset
                    if channel in mapping and mapping[channel] != ifd:
                        raise ValueError("OME metadata maps one channel to multiple TIFF planes.")
                    mapping[channel] = ifd
        if not mapping:
            continue
        choices = {}
        for role in ROLES:
            candidates = [(ifd, names[c]) for c, ifd in mapping.items()
                          if (ifd == given[role] if given[role] is not None else ALIASES[role].search(names[c]))]
            if len(candidates) == 1:
                choices[role] = candidates[0]
        if len(choices) == len(ROLES):
            matches.append((choices, (micrometres(pixels, "X"), micrometres(pixels, "Y"))))
    if len(matches) != 1:
        raise ValueError("Could not uniquely map DAPI, 590, and 647 to one single-plane OME field. Check the companion and IFDs.")
    return matches[0]


def validate_preview_roi(roi, shape):
    x, y, width, height = roi
    if (x < 0 or y < 0 or not 1 <= width <= MAX_PREVIEW_SIDE
            or not 1 <= height <= MAX_PREVIEW_SIDE):
        raise ValueError(f"Preview needs a nonnegative origin and dimensions between 1 and {MAX_PREVIEW_SIDE} pixels.")
    field_height, field_width = shape
    if x + width > field_width or y + height > field_height:
        raise ValueError(f"The preview must fit inside the full {field_width} × {field_height} native field.")


def read_preview_roi(page, roi):
    """Read only the native TIFF strips or tiles that intersect the preview."""
    x, y, width, height = roi
    right, bottom = x + width, y + height
    field_height, field_width = page.shape
    segment_height = page.tilelength if page.is_tiled else page.rowsperstrip
    segment_width = page.tilewidth if page.is_tiled else field_width
    columns = math.ceil(field_width / segment_width)
    rows = math.ceil(field_height / segment_height)
    offsets, bytecounts = page.dataoffsets, page.databytecounts
    if len(offsets) != rows * columns or len(bytecounts) != len(offsets):
        raise ValueError("The TIFF segment layout does not match its native field geometry.")

    preview = np.full((height, width), page.nodata or 0, dtype=np.uint16)
    handle = page.parent.filehandle
    decode = page.decode
    decode_options = {}
    if page.jpegtables is not None:
        decode_options["jpegtables"] = page.jpegtables
    jpeg_header = getattr(page, "jpegheader", None)
    if jpeg_header is not None:
        decode_options["jpegheader"] = jpeg_header
    for row in range(y // segment_height, math.ceil(bottom / segment_height)):
        segment_y = row * segment_height
        top, end_y = max(y, segment_y), min(bottom, segment_y + segment_height)
        for column in range(x // segment_width, math.ceil(right / segment_width)):
            segment_x = column * segment_width
            left, end_x = max(x, segment_x), min(right, segment_x + segment_width)
            index = row * columns + column
            offset, bytecount = offsets[index], bytecounts[index]
            if not offset or not bytecount:
                continue
            handle.seek(offset)
            encoded = handle.read(bytecount)
            if len(encoded) != bytecount:
                raise ValueError(f"TIFF segment {index} is incomplete.")
            decoded, position, _ = decode(encoded, index, **decode_options)
            if decoded is None or tuple(position) != (0, 0, segment_y, segment_x, 0):
                raise ValueError(f"TIFF segment {index} did not decode at its expected native position.")
            preview[top - y:end_y - y, left - x:end_x - x] = decoded[
                0, top - segment_y:end_y - segment_y, left - segment_x:end_x - segment_x, 0
            ]
    return preview


def raster_sample(raster, nuclei=None, extra=None):
    stride = max(1, math.ceil(raster.size / 220000))
    values = np.asarray(raster.reshape(-1)[::stride])
    keep = np.isfinite(values) & (values > 0) & (values < 65535)
    if nuclei is not None:
        keep &= nuclei.reshape(-1)[::stride] == 0
    if extra is not None:
        keep &= extra.reshape(-1)[::stride] == 0
    return values[keep]


def nuclei_from(raw, scratch, manual):
    height, width = raw.shape
    counts = np.zeros(65536, dtype=np.int64)
    for y, end in strips(height):
        counts += np.bincount(raw[y:end].reshape(-1), minlength=counts.size)
    counts[0] = 0
    counts[-1] = 0
    if not counts.any():
        raise ValueError("DAPI contains no unsaturated positive pixels.")
    cutoff = manual if manual is not None else float(threshold_otsu(hist=counts))
    binary = raw > cutoff
    binary = ndi.binary_fill_holes(ndi.binary_opening(binary, structure=disk(1)))
    seeds = raw_map(scratch / "nuclei.i32", raw.shape, np.int32)
    candidates = ndi.label(binary, structure=np.ones((3, 3), dtype=bool), output=seeds)
    sizes = np.zeros(candidates + 1, dtype=np.int64)
    for y, end in strips(height):
        sizes += np.bincount(seeds[y:end].reshape(-1), minlength=len(sizes))
    keep = np.flatnonzero(sizes[1:] >= MIN_NUCLEUS) + 1
    if not keep.size:
        raise ValueError("No DAPI nuclei survived thresholding and minimum-area cleanup.")
    lookup = np.zeros(candidates + 1, dtype=np.int32)
    lookup[keep] = np.arange(1, len(keep) + 1)
    for y, end in strips(height):
        seeds[y:end] = lookup[seeds[y:end]]
    stage(f"DAPI: {len(keep):,} nucleus anchors at raw cutoff {cutoff:g}.")
    return seeds, int(len(keep)), cutoff


def guide_support(raw, seeds, scratch, reach_px, spacing, manual):
    smooth_radius = min(3, max(1, math.floor(reach_px / 34 + .5)))
    open_radius = min(5, max(1, math.floor(reach_px / 16 + .5)))
    rx = min(7, max(1, math.floor(smooth_radius / spacing + .5)))
    raw_sample = raster_sample(raw, seeds)
    if raw_sample.size < 64:
        raise ValueError("590 has insufficient non-nuclear signal for guidance.")
    ceiling = float(np.quantile(raw_sample, .998))
    height = raw.shape[0]
    smoothed = raw_map(scratch / "guide.f32", raw.shape, np.float32)
    width = (2 * smooth_radius + 1, 2 * rx + 1)
    for a, b in strips(height):
        t, u = max(0, a - smooth_radius), min(height, b + smooth_radius)
        values = np.minimum(raw[t:u].astype(np.float32), ceiling)
        use = (seeds[t:u] == 0).astype(np.float32)
        numerator = ndi.uniform_filter(values * use, size=width, mode="constant")
        denominator = ndi.uniform_filter(use, size=width, mode="constant")
        np.divide(numerator, denominator, out=numerator, where=denominator > 0)
        smoothed[a:b] = numerator[a-t:b-t]
    sample = raster_sample(smoothed, seeds)
    if sample.size < 64:
        raise ValueError("590 guideline smoothing yielded insufficient usable signal.")
    q10, q20, q35, q90 = np.quantile(sample, (.10, .20, .35, .90))
    cutoff = manual if manual is not None else float(q20 + max(2.5 * (q35 - q10), .14 * (q90 - q20), .001))
    support = raw_map(scratch / "support.u8", raw.shape, np.uint8)
    kernel = disk(open_radius)
    for a, b in strips(height):
        t, u = max(0, a - 2 * open_radius), min(height, b + 2 * open_radius)
        opened = ndi.binary_opening(smoothed[t:u] > cutoff, structure=kernel)
        support[a:b] = opened[a-t:b-t]
    stage(f"590: broad anchor support estimated at {cutoff:.3f} raw units.")
    return support, cutoff, smooth_radius, open_radius


def connected_cytoplasm(seeds, support, scratch, reach_px, spacing):
    height, width = seeds.shape
    labels = raw_map(scratch / "cytoplasm.i32", seeds.shape, np.int32)
    halo = math.ceil(reach_px / min(1, spacing)) + 2
    tile_rows, tile_cols = math.ceil(height / TILE), math.ceil(width / TILE)
    for row, ya in enumerate(range(0, height, TILE), 1):
        yb = min(height, ya + TILE)
        t, b = max(0, ya - halo), min(height, yb + halo)
        for xa in range(0, width, TILE):
            xb = min(width, xa + TILE)
            l, r = max(0, xa - halo), min(width, xb + halo)
            nearby = seeds[t:b, l:r]
            out = labels[ya:yb, xa:xb]
            if not nearby.any():
                out[:] = 0
                continue
            distance, indices = ndi.distance_transform_edt(nearby == 0, sampling=(1, spacing), return_indices=True)
            core = np.s_[ya-t:yb-t, xa-l:xb-l]
            nearest = nearby[indices[0][core], indices[1][core]]
            central_seeds = nearby[core]
            out[:] = np.where(central_seeds > 0, central_seeds,
                              np.where((distance[core] <= reach_px) & (support[ya:yb, xa:xb] > 0), nearest, 0))
        stage(f"590 ownership: tile row {row}/{tile_rows}, {tile_cols} columns.")
    # Equal-owner components are connected over the whole field, across tile boundaries.
    components = label(labels, background=0, connectivity=1)
    anchored = np.zeros(int(components.max()) + 1, dtype=bool)
    for a, b in strips(height):
        anchored[components[a:b][seeds[a:b] > 0]] = True
    anchored[0] = False
    for a, b in strips(height):
        out = labels[a:b]
        out[~anchored[components[a:b]] | (seeds[a:b] > 0)] = 0
    return labels


def code_threshold(raw, nuclei, cells, explicit):
    if explicit is not None:
        return float(explicit), "explicit raw cutoff"
    pixels = raster_sample(raw, nuclei, cells).astype(np.float64)
    if pixels.size < 64 or pixels.max() <= pixels.min():
        return None, "automatic preview unavailable: insufficient variable background"
    median = np.median(pixels)
    mad = np.median(np.abs(pixels - median))
    cutoff = float(max(np.quantile(pixels, .995) + .5, median + 6 * 1.4826 * mad))
    if cutoff >= 65535:
        return None, "automatic preview unavailable: background cutoff reaches saturation"
    return cutoff, "automatic preview: higher of background 99.5th percentile plus 0.5 and median plus six robust deviations"


def measure(folder, raw, cells, seeds, count, cutoff, options):
    size = count + 1
    area, usable, positive, seed_area, saturated = (np.zeros(size, dtype=np.int64) for _ in range(5))
    sum_raw, sx, sy = (np.zeros(size, dtype=np.float64) for _ in range(3))
    peak = np.zeros(size, dtype=np.uint16)
    edges = np.zeros(size, dtype=bool)
    for raster in (cells, seeds):
        for border in (raster[0], raster[-1], raster[:, 0], raster[:, -1]):
            edges[np.unique(border)] = True
    for y, end in strips(raw.shape[0]):
        cc, dd, vv = cells[y:end], seeds[y:end], raw[y:end]
        area += np.bincount(cc.reshape(-1), minlength=size)
        good = (cc > 0) & (vv > 0) & (vv < 65535)
        ids, values = cc[good], vv[good]
        usable += np.bincount(ids, minlength=size)
        if cutoff is not None:
            positive += np.bincount(ids[values >= cutoff], minlength=size)
        saturated += np.bincount(cc[(cc > 0) & (vv == 65535)], minlength=size)
        sum_raw += np.bincount(ids, weights=values, minlength=size)
        np.maximum.at(peak, ids, values)
        rr, col = np.where(dd > 0)
        nn = dd[rr, col]
        seed_area += np.bincount(nn, minlength=size)
        sx += np.bincount(nn, weights=col + .5, minlength=size)
        sy += np.bincount(nn, weights=rr + y + .5, minlength=size)
    stage("647: measured raw intensity within each connected 590-guided cytoplasm.")
    states = {}
    target = folder / "F5-cell-647-evidence.csv"
    partial = target.with_suffix(".partial")
    with partial.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(("cell_id", "dapi_centroid_x_px", "dapi_centroid_y_px", "dapi_pixels",
                         "cytoplasm_pixels", "valid_647_pixels", "saturated_647_pixels", "coverage_pct",
                         "mean_raw_647", "peak_raw_647", "sum_raw_647", "above_cutoff_647_pixels",
                         "above_cutoff_647_pct_of_valid", "lower_647_area_pct", "upper_647_area_pct",
                         "touches_field_edge", "647_evidence", "reason", "pro_code_line"))
        for i in range(1, size):
            n, valid, pos = int(area[i]), int(usable[i]), int(positive[i])
            coverage = 100 * valid / n if n else None
            low = 100 * pos / n if n and cutoff is not None else None
            high = 100 * (pos + n - valid) / n if n and cutoff is not None else None
            state = "unresolved"
            if edges[i]:
                reason = "cell or nucleus touches field edge"
            elif n < MIN_NUCLEUS:
                reason = "insufficient connected 590-guided cytoplasm"
            elif coverage < 90:
                reason = "less than 90% valid 647 detector coverage"
            elif cutoff is None:
                reason = "no usable raw 647 cutoff"
            elif options.present_pct is not None and low >= options.present_pct and pos >= MIN_NUCLEUS:
                state, reason = "647-positive evidence", "passes explicit detector and conservative area cutoffs"
            elif options.absent_pct is not None and high <= options.absent_pct:
                state, reason = "647-below-cutoff evidence", "upper area bound meets explicit absence cutoff"
            elif options.cutoff_647 is None and pos >= MIN_NUCLEUS and low >= 1:
                state, reason = "647 signal candidate", "automatic background cutoff; validate before a marker call"
            else:
                reason = "647 evidence is not calibrated or does not clear the specified area cutoffs"
            states[state] = states.get(state, 0) + 1
            writer.writerow((i, sx[i] / seed_area[i], sy[i] / seed_area[i], int(seed_area[i]), n, valid, int(saturated[i]),
                             coverage, sum_raw[i] / valid if valid else None, int(peak[i]) if valid else None,
                             sum_raw[i] if valid else None, pos if cutoff is not None else None,
                             100 * pos / valid if valid and cutoff is not None else None, low, high,
                             bool(edges[i]), state, reason, "unresolved"))
    partial.replace(target)
    return states, int(area[1:].sum()), int(np.count_nonzero(area[1:]))


def paired_support(anchor, raw, cells, seeds, code_cut, scratch, options, scale, folder):
    anchor_cut, method = code_threshold(anchor, seeds, cells, options.trace_cutoff_590)
    if anchor_cut is None or code_cut is None:
        stage("Paired support unavailable: at least one channel has no usable detector cutoff.")
        return None, {"status":"no usable detector cutoff","590_raw_cutoff":anchor_cut,"method":method}
    eligible = raw_map(scratch / "paired.u8", cells.shape, np.uint8)
    conn = ndi.generate_binary_structure(2, 1)
    height = cells.shape[0]
    for a, b in strips(height):
        x, y = anchor[a:b], raw[a:b]
        eligible[a:b] = ((x >= anchor_cut) & (x < 65535) & (y >= code_cut) & (y < 65535)
                         & (cells[a:b] == 0) & (seeds[a:b] == 0))
    components = raw_map(scratch / "paired.i32", cells.shape, np.int32)
    count = ndi.label(eligible, structure=conn, output=components)
    touches = np.zeros(count + 1, dtype=bool)
    for a, b in strips(height):
        t, u = max(0, a-1), min(height, b+1)
        adjacent = ndi.binary_dilation(cells[t:u] > 0, structure=conn)[a-t:b-t]
        touches[components[a:b][adjacent]] = True
    touches[0] = False
    kept = 0
    for a, b in strips(height):
        eligible[a:b] = touches[components[a:b]]
        kept += int(eligible[a:b].sum())
    stage(f"Paired support: {kept:,} measured co-signal pixels connected to 590-guided cytoplasm.")
    write_mask(folder / "590-647-paired-support.ome.tif", eligible, scale, options.workers)
    return eligible, {"status":"measured co-signal only","590_raw_cutoff":anchor_cut,"method":method,
                      "connected_pixels":kept,"connected_components":int(touches.sum()),
                      "connectivity":"4-connected direct co-signal; no gap interpolation and no path ownership"}


def write_mask(target, raster, scale, workers):
    tifffile.imwrite(target, raster, compression="zlib", rowsperstrip=64, bigtiff=True, maxworkers=workers,
                     metadata={"axes":"YX", "PhysicalSizeX":scale[0], "PhysicalSizeY":scale[1]},
                     photometric="minisblack")


def overview(folder, anchor, raw, cells, seeds, cutoff, paired):
    step = max(1, math.ceil(max(raw.shape) / 1500))
    a, b, c, d = [r[::step, ::step] for r in (anchor, raw, cells, seeds)]
    def gray(values):
        finite = values[(values > 0) & (values < 65535)]
        lo, hi = np.quantile(finite, (.02, .997)) if finite.size else (0., 1.)
        return np.uint8(np.clip((values.astype(np.float32) - lo) / max(1, hi - lo), 0, 1) ** .75 * 230)
    ga, gb = gray(a), gray(b)
    composed = np.repeat((ga // 2)[..., None], 3, axis=-1)
    ce = (c > 0) & ((c != ndi.maximum_filter(c, size=3)) | (c != ndi.minimum_filter(c, size=3)))
    de = (d > 0) & ((d != ndi.maximum_filter(d, size=3)) | (d != ndi.minimum_filter(d, size=3)))
    if paired is not None:
        composed[paired[::step, ::step] > 0] = (249, 202, 111)
    if cutoff is not None:
        composed[(c > 0) & (b < 65535) & (b >= cutoff)] = (242, 89, 189)
    composed[ce] = (60, 231, 207)
    composed[de] = (169, 143, 248)
    w, h = ga.shape[1], ga.shape[0]
    target = Image.new("RGB", (3*w+32, h+48), (17, 27, 30))
    legend = "Cyan 590 cytoplasm | Lilac DAPI | Pink 647 above cutoff"
    if paired is not None:
        legend += " | Gold connected co-signal"
    panels = [("590 raw anchor", Image.fromarray(ga)), ("647 raw detector", Image.fromarray(gb)),
              (legend, Image.fromarray(composed))]
    draw = ImageDraw.Draw(target)
    for i, (name, panel) in enumerate(panels):
        x = 8 + i*(w+8)
        target.paste(panel, (x, 32))
        draw.text((x, 10), name, fill=(237, 246, 244))
    target.save(folder / "F5-590-647-overview.png", optimize=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--companion", type=Path)
    parser.add_argument("--output", required=True, type=Path, help="new private output directory outside the source folder")
    parser.add_argument("--expected-size", nargs=2, type=int, metavar=("WIDTH", "HEIGHT"))
    parser.add_argument("--preview-roi", nargs=4, type=int, metavar=("X", "Y", "WIDTH", "HEIGHT"),
                        help=f"preview a native-pixel region up to {MAX_PREVIEW_SIDE} × {MAX_PREVIEW_SIDE} using a zero-based origin")
    parser.add_argument("--method-signature", metavar="HEX64", help="workspace method fingerprint for result verification")
    parser.add_argument("--workers", default=4, choices=range(1, 13), type=int)
    for role in ROLES:
        parser.add_argument(f"--{role}-ifd", type=int, help="zero-based TIFF plane index overriding metadata alias")
    parser.add_argument("--pixel-size", nargs=2, type=float, metavar=("X_UM", "Y_UM"))
    parser.add_argument("--reach-um", type=float, default=14.)
    parser.add_argument("--cutoff-dapi", type=float)
    parser.add_argument("--cutoff-590", type=float)
    parser.add_argument("--cutoff-647", type=float)
    parser.add_argument("--present-pct", type=float, help="calibrated lower bound for positive 647 area")
    parser.add_argument("--absent-pct", type=float, help="calibrated upper bound for below-cutoff 647 area")
    parser.add_argument("--save-labels", action="store_true", help="also save the full native DAPI and 590-guided cytoplasm labels")
    parser.add_argument("--support-mask", action="store_true", help="save contiguous 590/647 co-signal touching cytoplasm")
    parser.add_argument("--trace-cutoff-590", type=float, help="raw 590 threshold for the optional paired support mask")
    options = parser.parse_args()
    if options.method_signature is not None and not re.fullmatch(r"[0-9a-fA-F]{64}", options.method_signature):
        parser.error("Method signature must be a 64-digit SHA-256 hexadecimal string.")
    os.umask(0o077)
    started = datetime.now(timezone.utc).isoformat()
    src, folder = options.source.resolve(strict=True), options.output.resolve()
    if folder == src.parent or src.parent in folder.parents:
        parser.error("Use a new output directory outside the source folder.")
    ifd = {role: getattr(options, role+"_ifd") for role in ROLES}
    if any(index is not None and index < 0 for index in ifd.values()):
        parser.error("Plane indices must be zero or greater.")
    for v in (options.cutoff_dapi, options.cutoff_590, options.cutoff_647, options.trace_cutoff_590):
        if v is not None and not 0 < v < 65535:
            parser.error("16-bit raw cutoffs must be greater than 0 and below saturation.")
    if not math.isfinite(options.reach_um) or not 0 < options.reach_um <= 100:
        parser.error("Reach must be between 0 and 100 µm.")
    present, absent = options.present_pct, options.absent_pct
    if (present is not None or absent is not None) and options.cutoff_647 is None:
        parser.error("Calibrated area cutoffs require an explicit raw 647 cutoff.")
    if (present is not None and not 0 < present <= 100) or (absent is not None and not 0 <= absent < 100):
        parser.error("Check the calibrated area percentages.")
    if present is not None and absent is not None and absent >= present:
        parser.error("Absence cutoff must be below presence cutoff.")

    with tifffile.TiffFile(src) as tiff:
        mapping, scale = planes_for(tiff, src, options.companion, ifd)
        indices = [mapping[role][0] for role in ROLES]
        if len(set(indices)) != len(ROLES) or any(i >= len(tiff.pages) for i in indices):
            raise ValueError("The three chosen TIFF planes must be distinct and present.")
        pages = {role:tiff.pages[i] for role, i in zip(ROLES, indices)}
        shape = pages["dapi"].shape
        if len(shape) != 2 or any(p.shape != shape or p.dtype != np.dtype("uint16") for p in pages.values()):
            raise ValueError("All three native planes must be congruent two-dimensional uint16 TIFF planes.")
        if options.expected_size and tuple(options.expected_size) != shape[::-1]:
            raise ValueError(f"Expected full field {options.expected_size}; this TIFF is {shape[::-1]}.")
        preview_roi = options.preview_roi
        if preview_roi is not None:
            validate_preview_roi(preview_roi, shape)
        scale = options.pixel_size or scale
        if not scale or not all(v is not None and math.isfinite(v) and v > 0 for v in scale):
            raise ValueError("A calibrated XY pixel size is required. Use --pixel-size X_UM Y_UM if metadata lacks it.")
        if options.reach_um/min(scale) > 512:
            raise ValueError("Reach exceeds 512 native pixels; use a smaller calibrated reach.")
        folder.mkdir(parents=True, exist_ok=False, mode=0o700)
        stage(f"Full native field: {shape[1]:,} × {shape[0]:,} ({math.prod(shape):,} pixels).")
        if preview_roi is not None:
            x, y, width, height = preview_roi
            stage(f"Native mask preview: {width:,} × {height:,} pixels at ({x:,}, {y:,}).")
        with tempfile.TemporaryDirectory(prefix="native-", dir=folder) as temp:
            scratch = Path(temp)
            def read(role):
                stage(f"Decoding {role}: TIFF IFD {mapping[role][0]} ({mapping[role][1]}).")
                if preview_roi is not None:
                    return read_preview_roi(pages[role], preview_roi)
                return pages[role].asarray(out=str(scratch / f"{role}.u16"), maxworkers=options.workers)
            nuclei, count, dapi_cut = nuclei_from(read("dapi"), scratch, options.cutoff_dapi)
            anchor = read("anchor")
            radius, spacing = options.reach_um / scale[1], scale[0] / scale[1]
            support, anchor_cut, smooth, opening = guide_support(anchor, nuclei, scratch, radius, spacing, options.cutoff_590)
            cells = connected_cytoplasm(nuclei, support, scratch, radius, spacing)
            code = read("code")
            cutoff, cutoff_method = code_threshold(code, nuclei, cells, options.cutoff_647)
            stage(f"647: {cutoff_method}. Raw cutoff: {cutoff}.")
            states, pixels, measured_cells = measure(folder, code, cells, nuclei, count, cutoff, options)
            paired, paired_info = paired_support(anchor, code, cells, nuclei, cutoff, scratch, options, scale, folder) if options.support_mask else (None, None)
            overview(folder, anchor, code, cells, nuclei, cutoff, paired)
            if options.save_labels:
                for name, raster in (("DAPI-labels", nuclei), ("590-cytoplasm-labels", cells)):
                    stage(f"Writing {'preview' if preview_roi is not None else 'full native'} {name}.")
                    write_mask(folder / (name+".ome.tif"), raster.view(np.uint32), scale, options.workers)
            provenance = {
                "algorithm": VERSION, "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "hostname": os.uname().nodename, "scheduler_job_id": os.environ.get("LSB_JOBID") or os.environ.get("SLURM_JOB_ID"),
                "started_utc": started, "completed_utc": datetime.now(timezone.utc).isoformat(),
                "input": str(src), "input_size_bytes": src.stat().st_size, "mtime_unix": src.stat().st_mtime,
                "companion": str(options.companion.resolve()) if options.companion else None,
                "width": code.shape[1], "height": code.shape[0], "crop_origin_xy": preview_roi[:2] if preview_roi is not None else [0, 0],
                "source_dimensions": list(shape[::-1]), "pixel_size_um_xy": list(scale),
                "channels": {role: {"ifd": idx, "name": name} for role, (idx, name) in mapping.items()},
                "nuclei": count, "dapi_cutoff_raw": dapi_cut,
                "dapi_cutoff_method": "explicit" if options.cutoff_dapi is not None else
                    ("preview ROI" if preview_roi is not None else "whole-field") + " uint16 Otsu excluding 0 and saturation",
                "dapi_cleanup": "one-pixel opening, hole fill, at least 12 pixels; no forced splitting of touching nuclei",
                "cytoplasm_pixels": pixels, "nuclei_with_connected_cytoplasm": measured_cells,
                "guide_590_cutoff_smoothed_raw": anchor_cut, "guide_box_radius_px": smooth, "guide_opening_radius_px": opening,
                "max_distance_from_nuclear_edge_um": options.reach_um,
                "soma_method": "590 broad-signal support, nearest DAPI territory, four-connected to its nucleus; nuclei excluded from readout",
                "cutoff_647_raw": cutoff, "cutoff_647_method": cutoff_method,
                "647_present_pct": present, "647_absent_pct": absent, "647_evidence_tally": states,
                "optional_paired_support": paired_info,
                "coverage_policy": "zero and saturated 647 samples excluded as uncertain; require 90% coverage and exclude " +
                    ("preview-edge" if preview_roi is not None else "field-edge") + " cells for calls",
                "interpretation": "Only measured 647 signal evidence. No line/genotype inference, no reconstructed neurite graph, and no claim of exact browser mask parity.",
                "libraries": {"numpy":np.__version__, "scipy":scipy.__version__, "scikit-image":skimage.__version__, "tifffile":tifffile.__version__},
            }
            if preview_roi is not None:
                provenance["preview_roi"] = preview_roi
            if options.method_signature is not None:
                provenance["workspace_method_signature"] = options.method_signature.lower()
    (folder / "provenance.json").write_text(json.dumps(provenance, indent=2)+"\n")
    stage("COMPLETE: " + str(folder))


if __name__ == "__main__":
    main()
