"use strict";

const fs = require("node:fs");
const { createHash } = require("node:crypto");
const vm = require("node:vm");
const path = require("node:path");
const { endianness } = require("node:os");

const modules = [
  "MPS_CHANNEL_MASK", "MPS_ANALYSIS", "MPS_NEURITES", "MPS_NEURITE_FUSION",
  "MPS_NEURITE_RECOVERY", "MPS_CODETRACE", "MPS_CODETRACE_NEURITES",
  "MPS_CODETRACE_RECOVERY", "MPS_REGISTRAR", "MPS_CODETRACE_BRIDGE",
];

function loadEngine(filename, expectedDigest) {
  const bytes = fs.readFileSync(filename);
  if (expectedDigest && createHash("sha256").update(bytes).digest("hex") !== expectedDigest)
    throw Error("The pinned workspace changed before the worker opened it.");
  const html = bytes.toString("utf8");
  const code = modules.map(name => {
    const start = new RegExp("^const " + name + "\\s*=", "m").exec(html);
    if (!start) throw Error("The pinned workspace does not define " + name + ".");
    const part = html.slice(start.index);
    const end = /^\}\)\(\);/m.exec(part);
    if (!end) throw Error("The pinned " + name + " module is incomplete.");
    return part.slice(0, end.index + end[0].length);
  });
  const previewStart = html.indexOf("  function composePreview(data, matchMask, frame,");
  const previewEnd = html.indexOf("  function mount(root, api) {", previewStart);
  if (previewStart < 0 || previewEnd < 0) throw Error("The pinned CodeTrace preview module is incomplete.");
  code.push(html.slice(previewStart, previewEnd));
  code.push("({ MPS_CODETRACE_BRIDGE, MPS_CODETRACE, MPS_CODETRACE_NEURITES, composePreview })");
  return new vm.Script(code.join("\n\n"), { filename: "pinned-MPsStudio-CodeTrace.js" })
    .runInNewContext({ window: Object.create(null), HEIF_CONVERT: { zarrSource: d => d.source }, setTimeout, console });
}

function readChannel(filename, total) {
  const bytes = fs.readFileSync(filename);
  if (bytes.byteLength !== total * 2) throw Error("An input channel has an incomplete pixel buffer.");
  return new Uint16Array(bytes.buffer, bytes.byteOffset, total);
}

function makeField(specification) {
  const { width: W, height: H, channels, pixelSize, fieldId, projection } = specification;
  const planes = channels.map(channel => channel.pixels ? readChannel(channel.pixels, W * H) : null);
  const source = {
    W, H, kind: "u2",
    async read(t, c, z, x, y, w, h) {
      if (t !== 0 || z !== 0 || !planes[c] || x < 0 || y < 0 || x+w > W || y+h > H)
        throw Error("The pinned method requested pixels outside the supplied field.");
      const data = new Uint16Array(w * h);
      for (let j = 0; j < h; j++) {
        const at = (y + j) * W + x;
        data.set(planes[c].subarray(at, at + w), j * w);
      }
      return data;
    },
  };
  return {
    file: fieldId, label: fieldId, view: "Original pixels",
    d: {
      W, H, nz: 1, nt: 1, channels: channels.map(({ label }) => ({ title: label })),
      um: pixelSize?.[0], umY: pixelSize?.[1], projection, source,
    },
  };
}

function writeRaster(folder, filename, raster) {
  if (raster) fs.writeFileSync(path.join(folder, filename),
    Buffer.from(raster.buffer, raster.byteOffset, raster.byteLength));
}

function writePreview(engine, specification, result) {
  const { width, height } = specification;
  const { dw, dh, pixels, flags } = engine.composePreview(result.preview, result.matchMask,
    { left: 0, top: 0, columns: width, rows: height });
  writeRaster(specification.scratch, "raw.rgba", pixels);
  const colors = [[162,196,211], [153,237,157], [255,152,197]];
  const opacity = [.65, .84, .86];
  for (let i = 0; i < flags.length; i++) {
    if (!flags[i]) continue;
    const layer = flags[i] & 4 ? 2 : flags[i] & 2 ? 1 : 0;
    for (let c = 0; c < 3; c++) {
      const p = 4 * i + c;
      pixels[p] = Math.round(pixels[p] * (1 - opacity[layer]) + colors[layer][c] * opacity[layer]);
    }
  }
  writeRaster(specification.scratch, "overlay.rgba", pixels);
  return { width: dw, height: dh };
}

async function run() {
  if (endianness() !== "LE") throw Error("The CodeTrace runner requires a little-endian system.");
  const [workspace, job] = process.argv.slice(2);
  if (!workspace || !job) throw Error("Supply the pinned workspace HTML and the staged job JSON.");
  const specification = JSON.parse(fs.readFileSync(job, "utf8"));
  const engine = loadEngine(workspace, specification.workspaceSha256);
  const field = makeField(specification);
  console.log("Running the CodeTrace bridge from the pinned MPsStudio build.");
  const result = await engine.MPS_CODETRACE_BRIDGE.create([field]).analyze(specification.config);
  const { output, scratch, fieldId } = specification;
  fs.writeFileSync(path.join(output, "cells.csv"), engine.MPS_CODETRACE.toCSV(result));
  if (result.morphology) {
    fs.writeFileSync(path.join(output, "neurites.csv"),
      engine.MPS_CODETRACE_NEURITES.toCSV(result.morphology, { fieldId }));
    fs.writeFileSync(path.join(output, "branches.csv"),
      engine.MPS_CODETRACE_NEURITES.pathsToCSV(result.morphology, { fieldId }));
  }
  writeRaster(scratch, "cells.i32", result.preview.labels);
  writeRaster(scratch, "neurites.u8", result.preview.anchorTrace);
  writeRaster(scratch, "matched.u8", result.preview.matchedTrace);
  writeRaster(scratch, "matched-cells.u8", result.matchMask);
  const preview = writePreview(engine, specification, result);
  const summary = {
    preview, settings: result.settings, geometry: result.geometry, totals: result.totals,
    warning: result.warning, matchThreshold: result.matchThreshold,
    morphology: result.morphology?.summary ?? null,
  };
  fs.writeFileSync(path.join(scratch, "summary.json"), JSON.stringify(summary));
}

if (require.main === module) run().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});

module.exports = { loadEngine, makeField };
