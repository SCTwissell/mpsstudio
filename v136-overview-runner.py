#!/usr/bin/env python3
"""MPsStudio v136: build an overview pack for one field inside a Farm22 session task.

Called by the session job like the analysis engine: <tiff> --output <folder> [--companion <ome>] plus engine
arguments it ignores. Reads the original TIFF (the task input is a link to it) and writes
<output>/<file name>.mpsov with the overview code MPsStudio already ships (v136-overview-lib.py).
"""
import argparse
import importlib.util
import os
from pathlib import Path

import numpy as np

spec = importlib.util.spec_from_file_location("mps_overview", Path(__file__).with_name("v136-overview-lib.py"))
lib = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lib)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tiff")
    parser.add_argument("--output", required=True)
    parser.add_argument("--companion")
    args, _ = parser.parse_known_args()
    import tifffile
    source = Path(args.tiff)
    output = Path(args.output)
    output.mkdir(mode=0o700)
    name = source.name
    info = os.stat(source)  # follows the link to the original file
    with tifffile.TiffFile(source) as tif:
        first = tif.pages[0]
        height, width = first.shape[:2]
        dtype = first.dtype
        if args.companion:
            channels, depth, ifd, names = lib.ome_layout(args.companion, name)
        else:
            channels, depth, ifd, names = len(tif.pages), 1, {(c, 0): c for c in range(len(tif.pages))}, []

        def planes(c):
            projected = None
            for z in range(depth):
                page = tif.pages[ifd[(c, z)]].asarray()
                projected = page if projected is None else np.maximum(projected, page)
            return projected

        lib.build(planes, width, height, channels, dtype, str(output / (name + ".mpsov")),
                  {"file": name, "bytes": info.st_size, "mtime": int(info.st_mtime)}, names, depth)
    print("Done:", output / (name + ".mpsov"), flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit(str(error))
