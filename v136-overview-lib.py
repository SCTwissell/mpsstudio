#!/usr/bin/env python3
"""MPsStudio overview pack: a small, lossless sidecar for one large OME-TIFF.

Reads the original TIFF only (never writes next to it). Writes <OUT>/<file name>.mpsov/ with
  - the 1/8-scale level and every coarser level (2 x 2 mean, same rule as MPsStudio), Z stacks as a
    maximum-intensity projection (MIP), all channels, native pixel type;
  - per-tile summaries of the full-resolution image (min, max, mean, 99th percentile per 512 x 512 tile);
Format: Zarr v2 (zlib + byte shuffle), readable by MPsStudio and by other Zarr tools.
Needs numpy and tifffile (pip install --user numpy tifffile).
"""
import argparse, json, os, sys, zlib, xml.etree.ElementTree as ET
import numpy as np

CH = 1024          # chunk size of the stored levels
TILE = 512         # tile size of the summaries
FIRST = 3          # first stored level: 1/8 scale (about 1.6% of the pixels)


def pyramid(W, H):
    L, w, h, d = [], W, H, 1
    while True:
        L.append((w, h, d))
        if (w <= 512 and h <= 512) or len(L) >= 22:
            return L
        w, h, d = -(-w // 2), -(-h // 2), d * 2


def down(a):
    """2 x 2 mean, rounding half away from zero like MPsStudio (Math.round on positive sums);
    edge pixels average only the pixels that exist."""
    h, w = a.shape
    h2, w2 = -(-h // 2), -(-w // 2)
    f = a.astype(np.float64)
    s = np.zeros((h2, w2)); n = np.zeros((h2, w2))
    for dy in (0, 1):
        for dx in (0, 1):
            part = f[dy::2, dx::2]
            s[:part.shape[0], :part.shape[1]] += part
            n[:part.shape[0], :part.shape[1]] += 1
    m = s / n
    if np.issubdtype(a.dtype, np.integer):
        m = np.floor(m + 0.5)          # Math.round for the non-negative values of microscopy data
    return m.astype(a.dtype)


def write_array(root, path, data):
    """data: (C, h, w). Zarr v2, chunks (1, CH, CH), zlib level 6 + byte shuffle."""
    os.makedirs(os.path.join(root, path), exist_ok=True)
    C, h, w = data.shape
    item = data.dtype.itemsize
    meta = {"zarr_format": 2, "shape": [C, h, w], "chunks": [1, CH, CH], "dtype": data.dtype.newbyteorder('<').str,
            "compressor": {"id": "zlib", "level": 6}, "filters": ([{"id": "shuffle", "elementsize": item}] if item > 1 else None),
            "fill_value": 0, "order": "C", "dimension_separator": "/"}
    with open(os.path.join(root, path, '.zarray'), 'w') as f:
        json.dump(meta, f)
    for c in range(C):
        for j in range(-(-h // CH)):
            for i in range(-(-w // CH)):
                blk = np.zeros((CH, CH), dtype=data.dtype.newbyteorder('<'))
                part = data[c, j * CH:(j + 1) * CH, i * CH:(i + 1) * CH]
                blk[:part.shape[0], :part.shape[1]] = part
                raw = blk.tobytes()
                if item > 1:   # byte shuffle: all first bytes, then all second bytes, ...
                    raw = np.frombuffer(raw, np.uint8).reshape(-1, item).T.tobytes()
                d = os.path.join(root, path, str(c), str(j))
                os.makedirs(d, exist_ok=True)
                with open(os.path.join(d, str(i)), 'wb') as f:
                    f.write(zlib.compress(raw, 6))


def tile_stats(plane):
    H, W = plane.shape
    ny, nx = -(-H // TILE), -(-W // TILE)
    out = {"min": [], "max": [], "mean": [], "p99": []}
    for j in range(ny):
        for k in out: out[k].append([])
        for i in range(nx):
            t = plane[j * TILE:(j + 1) * TILE, i * TILE:(i + 1) * TILE]
            out["min"][-1].append(float(t.min())); out["max"][-1].append(float(t.max()))
            out["mean"][-1].append(round(float(t.mean()), 3)); out["p99"][-1].append(float(np.percentile(t, 99)))
    return out


def build(planes, W, H, C, dtype, out_dir, source, names=None, z=1):
    """planes(c) -> 2-D array (H, W) for channel c (already projected over Z)."""
    spec = pyramid(W, H)
    first = min(FIRST, len(spec) - 1)
    levels = {l: np.zeros((C, spec[l][1], spec[l][0]), dtype=dtype) for l in range(first, len(spec))}
    stats = []
    for c in range(C):
        a = planes(c)
        assert a.shape == (H, W), (a.shape, (H, W))
        stats.append(tile_stats(a))
        if first == 0:
            levels[0][c] = a
        for l in range(1, len(spec)):
            a = down(a)
            if l >= first:
                levels[l][c] = a
    os.makedirs(out_dir, exist_ok=False)
    for l, data in levels.items():
        write_array(out_dir, str(l), data)
    attrs = {"mpsOverview": {"version": 1, "source": source, "W": W, "H": H, "C": C, "Z": z,
             "projection": "maximum over Z" if z > 1 else None, "dtype": np.dtype(dtype).str,
             "levels": [{"level": l, "factor": spec[l][2], "width": spec[l][0], "height": spec[l][1], "path": str(l)} for l in levels],
             "tile": TILE, "channelNames": names or [], "lossless": True,
             "note": "Display overview only. Analysis must use the original image."}}
    with open(os.path.join(out_dir, '.zattrs'), 'w') as f:
        json.dump(attrs, f)
    with open(os.path.join(out_dir, 'tiles.json'), 'w') as f:
        json.dump({"tile": TILE, "channels": stats}, f)
    with open(os.path.join(out_dir, '.zgroup'), 'w') as f:
        json.dump({"zarr_format": 2}, f)


def ome_layout(companion, file_name):
    """IFD of each (c, z) plane of file_name, from the OME companion (Harmony layout)."""
    root = ET.parse(companion).getroot()
    q = lambda e, t: [x for x in e.iter() if x.tag.split('}')[-1] == t]
    for im in q(root, 'Image'):
        px = q(im, 'Pixels')[0]
        mine = [td for td in q(px, 'TiffData') if any(u.get('FileName') == file_name for u in q(td, 'UUID'))]
        if not mine:
            continue
        C, Z, T = int(px.get('SizeC')), int(px.get('SizeZ')), int(px.get('SizeT', 1))
        order = px.get('DimensionOrder', 'XYCZT')[2:]
        sizes = {'C': C, 'Z': Z, 'T': T}
        ifd = {}
        for td in mine:
            cur = {'C': int(td.get('FirstC', 0)), 'Z': int(td.get('FirstZ', 0)), 'T': int(td.get('FirstT', 0))}
            start = int(td.get('IFD', 0))
            for k in range(int(td.get('PlaneCount', 1))):
                if cur['T'] == 0:
                    ifd[(cur['C'], cur['Z'])] = start + k
                for ax in order:            # next plane in DimensionOrder (first letter changes fastest)
                    cur[ax] += 1
                    if cur[ax] < sizes[ax]:
                        break
                    cur[ax] = 0
        names = [ch.get('Name') or f'Channel {i + 1}' for i, ch in enumerate(q(px, 'Channel'))]
        return C, Z, ifd, names
    raise SystemExit(f'{file_name} is not listed in {companion}')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('tiff'); ap.add_argument('out_folder'); ap.add_argument('--companion')
    a = ap.parse_args()
    import tifffile
    src = os.path.abspath(a.tiff); out_root = os.path.abspath(a.out_folder)
    if out_root == os.path.dirname(src) or out_root.startswith(os.path.dirname(src) + os.sep):
        raise SystemExit('The output folder is inside the raw data folder. Choose another folder.')
    name = os.path.basename(src); out_dir = os.path.join(out_root, name + '.mpsov')
    if os.path.exists(out_dir):
        print('Already done:', out_dir); return
    st = os.stat(src)
    with tifffile.TiffFile(src) as tif:
        p0 = tif.pages[0]; H, W = p0.shape[:2]; dtype = p0.dtype
        if a.companion:
            C, Z, ifd, names = ome_layout(a.companion, name)
        else:
            C, Z, ifd, names = len(tif.pages), 1, {(c, 0): c for c in range(len(tif.pages))}, []

        def planes(c):
            m = None
            for z in range(Z):
                pg = tif.pages[ifd[(c, z)]].asarray()
                m = pg if m is None else np.maximum(m, pg)
            return m
        os.makedirs(out_root, exist_ok=True)
        build(planes, W, H, C, dtype, out_dir, {"file": name, "bytes": st.st_size, "mtime": int(st.st_mtime)}, names, Z)
    print('Done:', out_dir)


if __name__ == '__main__':
    main()
