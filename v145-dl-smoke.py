#!/usr/bin/env python3
"""MPsStudio v145: check one deep-learning tool on a synthetic image with a known answer.

Usage: python v139-dl-smoke.py cellpose|stardist|spotiflow|microsam|postcode
Prints one line: MPS_SMOKE {"ok": ..., "version": ..., "expected": ..., "found": ...}.
Weights are cached in the folders named by CELLPOSE_LOCAL_MODELS_PATH, KERAS_HOME, MICROSAM_CACHEDIR.
"""
import json
import os
import sys
import time

import numpy as np

DISKS, RADIUS, SPOTS = 12, 9, 20


def version(package):
    try:
        from importlib.metadata import version as v
        return v(package)
    except Exception:
        return "unknown"


def disks(size=256, seed=139):
    """12 separated bright disks (radius 9 px) on a noisy background, and their centers."""
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[:size, :size]
    image, centers = np.zeros((size, size), np.float32), []
    while len(centers) < DISKS:
        c = rng.integers(RADIUS + 6, size - RADIUS - 6, 2)
        if all((c[0] - a) ** 2 + (c[1] - b) ** 2 > (4 * RADIUS) ** 2 for a, b in centers):
            centers.append((int(c[0]), int(c[1])))
            image[(yy - c[0]) ** 2 + (xx - c[1]) ** 2 <= RADIUS ** 2] = 1
    return (image * 800 + 100 + rng.normal(0, 20, image.shape)).astype(np.float32), centers


def spots(size=256, seed=139):
    """20 separated diffraction-limited spots (Gaussian, sigma 1.5 px)."""
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[:size, :size]
    image, centers = np.zeros((size, size), np.float32), []
    while len(centers) < SPOTS:
        c = rng.uniform(8, size - 8, 2)
        if all((c[0] - a) ** 2 + (c[1] - b) ** 2 > 12 ** 2 for a, b in centers):
            centers.append((float(c[0]), float(c[1])))
            image += np.exp(-((yy - c[0]) ** 2 + (xx - c[1]) ** 2) / (2 * 1.5 ** 2))
    return (image * 600 + 100 + rng.normal(0, 10, image.shape)).astype(np.float32), centers


def objects(labels):
    values = np.unique(np.asarray(labels))
    return int(np.count_nonzero(values))


def hits(labels, centers):
    labels = np.asarray(labels)
    return sum(1 for y, x in centers if labels[y, x] > 0)


def cellpose():
    from cellpose import models
    image, centers = disks()
    models.Cellpose(gpu=False, model_type="cyto3")          # fetch the cytoplasm model too
    masks = models.Cellpose(gpu=False, model_type="nuclei").eval(image, diameter=2 * RADIUS, channels=[0, 0])[0]
    return {"version": version("cellpose"), "expected": DISKS, "found": objects(masks), "centersHit": hits(masks, centers)}


def stardist():
    from csbdeep.utils import normalize
    from stardist.models import StarDist2D
    image, centers = disks()
    labels = StarDist2D.from_pretrained("2D_versatile_fluo").predict_instances(normalize(image, 1, 99.8))[0]
    return {"version": version("stardist"), "expected": DISKS, "found": objects(labels), "centersHit": hits(labels, centers)}


def spotiflow():
    from spotiflow.model import Spotiflow
    image, centers = spots()
    points = np.asarray(Spotiflow.from_pretrained("general").predict(image)[0])
    matched = sum(1 for y, x in centers if len(points) and np.min(np.hypot(points[:, 0] - y, points[:, 1] - x)) <= 2)
    return {"version": version("spotiflow"), "expected": SPOTS, "found": int(len(points)), "centersHit": matched}


def microsam():
    try:
        from micro_sam.automatic_segmentation import automatic_instance_segmentation, get_predictor_and_segmenter
        api = "micro_sam.automatic_segmentation"
    except ImportError:  # micro-sam 2.x keeps the 1.x interface here
        from micro_sam.v1.automatic_segmentation import automatic_instance_segmentation, get_predictor_and_segmenter
        api = "micro_sam.v1.automatic_segmentation"
    image, centers = disks()
    try:
        predictor, segmenter = get_predictor_and_segmenter(model_type="vit_b_lm", device="cpu")
    except TypeError:
        predictor, segmenter = get_predictor_and_segmenter(model_type="vit_b_lm")
    labels = automatic_instance_segmentation(predictor=predictor, segmenter=segmenter, input_path=image, ndim=2)
    return {"version": version("micro_sam"), "model": "vit_b_lm", "api": api, "expected": DISKS, "found": objects(labels),
            "centersHit": hits(labels, centers)}


def postcode():
    """300 spots from 6 barcodes (4 channels x 2 rounds, one channel lit per round), with noise."""
    from postcode.decoding_functions import decoding_function
    rng = np.random.default_rng(139)
    codes = [(0, 1), (1, 2), (2, 3), (3, 0), (0, 2), (1, 3)]
    barcodes = np.zeros((len(codes), 4, 2), np.float32)
    for k, (a, b) in enumerate(codes):
        barcodes[k, a, 0] = barcodes[k, b, 1] = 1
    truth = rng.integers(0, len(codes), 300)
    data = barcodes[truth] * rng.uniform(0.8, 1.2, (300, 1, 1)) + 0.15 + rng.normal(0, 0.08, (300, 4, 2))
    out = decoding_function(np.clip(data, 0, None).astype(np.float32), barcodes, print_training_progress=False)
    probs = np.asarray(out["class_probs"])
    predicted = probs[:, :len(codes)].argmax(1)
    accuracy = float(np.mean(predicted == truth))
    return {"version": "commit 7356910e", "expected": 1.0, "found": round(accuracy, 3), "metric": "accuracy"}


CHECKS = {"cellpose": cellpose, "stardist": stardist, "spotiflow": spotiflow, "microsam": microsam, "postcode": postcode}


def passed(name, result):
    if name == "postcode":
        return result["found"] >= 0.9
    if name == "spotiflow":
        return abs(result["found"] - SPOTS) <= 3 and result["centersHit"] >= SPOTS - 3
    return abs(result["found"] - DISKS) <= 2 and result["centersHit"] >= DISKS - 2


def main():
    name = sys.argv[1] if len(sys.argv) > 1 else ""
    if name not in CHECKS:
        print("MPS_SMOKE " + json.dumps({"ok": False, "detail": "unknown tool"}))
        return 2
    os.environ.setdefault("MPLBACKEND", "Agg")
    started = time.time()
    try:
        result = CHECKS[name]()
        result["ok"] = bool(passed(name, result))
    except Exception as error:
        result = {"ok": False, "detail": type(error).__name__ + ": " + str(error)[-600:]}
    result["testSeconds"] = round(time.time() - started, 1)
    print("MPS_SMOKE " + json.dumps(result), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
