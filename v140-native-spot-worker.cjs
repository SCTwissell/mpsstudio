// Runs the pinned workspace's Spot-to-cell primitives against staged native planes.
// v126: also applies the workspace's hand mask edits right after each mask is built.
'use strict';
const assert = require('node:assert/strict');
const {createHash} = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const {endianness} = require('node:os');

const browserPixelLimit = 8_000_000;
const nativePixelLimit = 300_000_000;
const alive = () => !interrupted;
let interrupted = false;
process.on('SIGINT', () => { interrupted = true; });
process.on('SIGTERM', () => { interrupted = true; });

function block(html, start, end) {
  const first = html.indexOf(start);
  assert(first >= 0 && html.indexOf(start, first + start.length) < 0, 'Unexpected workspace block ' + start);
  const last = html.indexOf(end, first + start.length);
  assert(last > first, 'Missing workspace block end ' + start);
  return html.slice(first, last);
}

function loadEngine(asset, expectedSHA, largeField = false, imageAnalysis = false, editHook = null, dlHook = null) {
  const bytes = fs.readFileSync(asset);
  assert(/^[0-9a-f]{64}$/.test(expectedSHA), 'Pin the workspace asset with its SHA-256.');
  assert.equal(createHash('sha256').update(bytes).digest('hex'), expectedSHA, 'Workspace file hash mismatch');
  const html = bytes.toString('utf8');
  const build = html.match(/window\.__MPS_BUILD=\{id:"([a-f0-9]+)",built:"[^"]+",kind:"live",ver:"(\d+)"/);
  assert(build, 'Choose the released MPsStudio workspace HTML.');
  const closure = name => block(html, 'const ' + name + '=(()=>{', '\n})();') + '\n})();\n';
  let analysis = closure('MPS_ANALYSIS'), registrar = closure('MPS_REGISTRAR');
  const experiment = closure('MPS_EXPERIMENT');
  const setup = block(html, '  const defaultSpotTuning=Object.freeze(', '\n  function setupSpotRegistrar(');
  if (largeField) {
    // Raise only pixel capacity guards. Object-count limits and numerical methods are unchanged.
    assert.equal(analysis.split('N>8e6').length - 1, 5);
    assert.equal(registrar.split('N>8e6').length - 1, 3);
    analysis = analysis.replaceAll('N>8e6', 'N>' + nativePixelLimit);
    registrar = registrar.replaceAll('N>8e6', 'N>' + nativePixelLimit);
  }
  let compute = '';
  if (imageAnalysis) {
    let method = block(html, '    async function compute(r,a,list,z,t,cache,alive,trackDetectionPeak=false){', '\n    async function rebuild(token){');
    if (largeField) {
      assert.equal(method.split('src.W*src.H>8e6').length - 1, 1);
      method = method.replace('src.W*src.H>8e6', 'src.W*src.H>' + nativePixelLimit);
    }
    const built = '      const m=await couple(base,depends,a.mode,src.W,src.H,alive);';
    assert.equal(method.split(built).length - 1, 1, 'Unexpected workspace mask step');
    method = method.replace(built, '      let m=MPS_DL?.(a,src.W,src.H)||await couple(base,depends,a.mode,src.W,src.H,alive);\n' +
      '      m=MPS_EDITS?.(m,src.W,src.H,r,a)||m;');
    compute = closure('MPS_CHANNEL_MASK') + '\nconst key=MPS_EXPERIMENT.key,{mask,couple}=MPS_ANALYSIS;' +
      '\nconst HEIF_CONVERT={zarrSource:d=>d.source};\n' +
      block(html, '  const isNuclearStain=name=>', '\n  const defaultSpotTuning=Object.freeze(') + '\n' +
      block(html, '    const nuclearChannel=name=>', '\n    function syncMaskPreset(') + '\n' +
      block(html, '    const xyCalibrated=r=>', '\n    function addStartingMasks(') + '\n' +
      block(html, '    const available=(r,label)=>', '\n    const index=') + '\n' +
      block(html, '    const compatibleBasis=r=>', '\n    const roles={sample:') + '\n' + method;
  }
  const engine = new Function('setTimeout', 'MPS_EDITS', 'MPS_DL', experiment + analysis + registrar + setup + compute +
    '\nreturn {analysis:MPS_ANALYSIS,registrar:MPS_REGISTRAR,validateSetup:validateSpotSetup,defaultSpotTuning,' +
    'key:MPS_EXPERIMENT.key,compute:' + (imageAnalysis ? 'compute' : 'null') + '};')(setImmediate, editHook, dlHook);
  return {...engine, build: build[1], version: Number(build[2])};
}

// v140: masks made by a deep-learning model on Farm22 (labels staged by the runner), instance labels kept.
function readDeepLabels(folder, file, W, H) {
  const buffer = fs.readFileSync(path.join(folder, file));
  assert.equal(buffer.length, W * H * 4, 'Deep-learning labels have the wrong size.');
  const raw = new Int32Array(buffer.buffer.slice(buffer.byteOffset, buffer.byteOffset + buffer.length));
  const ids = new Int32Array(W * H), data = new Uint8Array(W * H), numbers = new Map();
  let count = 0, n = 0;
  for (let i = 0; i < raw.length; i++) {
    const v = raw[i];
    if (v > 0) {
      let k = numbers.get(v);
      if (k === undefined) { k = ++count; numbers.set(v, k); }
      ids[i] = k; data[i] = 1; n++;
    }
  }
  return {data, n, labels: {ids, count}};
}
// After hand edits on labelled objects: kept pixels keep their object, drawn pixels become new objects.
function keepLabels(labels, data, W, H) {
  const ids = new Int32Array(W * H);
  let next = labels.count;
  for (let i = 0; i < ids.length; i++) if (data[i] && labels.ids[i]) ids[i] = labels.ids[i];
  const queue = new Int32Array(W * H);
  for (let i = 0; i < ids.length; i++) {
    if (!data[i] || ids[i]) continue;
    ids[i] = ++next;
    let head = 0, tail = 0;
    queue[tail++] = i;
    while (head < tail) {
      const j = queue[head++], x = j % W, y = (j - x) / W;
      for (const k of [x > 0 ? j - 1 : -1, x < W - 1 ? j + 1 : -1, y > 0 ? j - W : -1, y < H - 1 ? j + W : -1])
        if (k >= 0 && data[k] && !ids[k]) { ids[k] = next; queue[tail++] = k; }
    }
  }
  // Number the remaining objects 1..count (erased objects leave no gaps).
  const numbers = new Map();
  let count = 0;
  for (let i = 0; i < ids.length; i++) {
    if (!ids[i]) continue;
    let k = numbers.get(ids[i]);
    if (k === undefined) { k = ++count; numbers.set(ids[i], k); }
    ids[i] = k;
  }
  return {ids, count};
}

// v126: hand mask edits from the workspace, in native pixel coordinates of the source image.
const EDIT_TOOLS = new Set(['pen', 'erase', 'line']);
function stampDisk(data, W, H, cx, cy, r, value) {
  const x0 = Math.max(0, Math.floor(cx - r)), x1 = Math.min(W - 1, Math.ceil(cx + r));
  const y0 = Math.max(0, Math.floor(cy - r)), y1 = Math.min(H - 1, Math.ceil(cy + r)), r2 = r * r;
  for (let y = y0; y <= y1; y++) {
    const dy = y + .5 - cy;
    for (let x = x0; x <= x1; x++) { const dx = x + .5 - cx; if (dx * dx + dy * dy <= r2) data[y * W + x] = value; }
  }
}
function stampPath(data, W, H, points, r, value) {
  if (!points.length) return;
  if (points.length === 1) { stampDisk(data, W, H, points[0][0], points[0][1], r, value); return; }
  const step = Math.max(.35, r / 2);
  for (let i = 1; i < points.length; i++) {
    const [ax, ay] = points[i - 1], [bx, by] = points[i], n = Math.max(1, Math.ceil(Math.hypot(bx - ax, by - ay) / step));
    for (let k = 0; k <= n; k++) stampDisk(data, W, H, ax + (bx - ax) * k / n, ay + (by - ay) * k / n, r, value);
  }
}
// Same operation as the workspace editor (v124 applyMaskEdits), with the crop origin as the offset.
function applyMaskEdits(m, W, H, ops, ox, oy) {
  const paint = (ops || []).filter(op => EDIT_TOOLS.has(op.t));
  if (!m?.data || !paint.length) return null;
  const data = new Uint8Array(W * H);
  for (let i = 0; i < data.length; i++) data[i] = m.data[i] ? 1 : 0;
  for (const op of paint) {
    const r = Math.max(.5, (op.w || 1) / 2), pts = op.p.map(([x, y]) => [x - ox, y - oy]);
    stampPath(data, W, H, pts, r, op.t === 'erase' ? 0 : 1);
  }
  let n = 0;
  for (let i = 0; i < data.length; i++) n += data[i];
  return {...m, data, n, labels: undefined, edited: paint.length};
}
function fieldEdits(p, input, known) {
  if (p.maskEdits == null) return {};
  const isObject = value => !!value && typeof value === 'object' && !Array.isArray(value);
  assert(isObject(p.maskEdits) && Object.keys(p.maskEdits).length <= 512, 'Invalid mask edits.');
  for (const entry of Object.values(p.maskEdits)) {
    assert(isObject(entry), 'Invalid mask edits.');
    for (const [id, ops] of Object.entries(entry)) {
      assert(known.has(id) && Array.isArray(ops) && ops.length <= 4000, 'Mask edits name an unknown mask.');
      for (const op of ops) assert(isObject(op) && EDIT_TOOLS.has(op.t) && Number.isFinite(op.w) && op.w > 0 && op.w <= 512 &&
        Array.isArray(op.p) && op.p.length >= 1 && op.p.length <= 20000 &&
        op.p.every(pt => Array.isArray(pt) && pt.length === 2 && pt.every(Number.isFinite)), 'Invalid mask edit.');
    }
  }
  const name = input.sourceName;
  return typeof name === 'string' && Object.hasOwn(p.maskEdits, name) ? p.maskEdits[name] : {};
}

const json = file => JSON.parse(fs.readFileSync(file, 'utf8'));
function source(file, W, H) {
  const fd = fs.openSync(file, 'r');
  if (fs.fstatSync(fd).size !== W * H * 2) {
    fs.closeSync(fd);
    throw Error('Invalid staged uint16 plane size.');
  }
  return {
    W, H, kind: 'u2', close: () => fs.closeSync(fd),
    async read(t, c, z, x, y, w, h) {
      assert(t === 0 && z === 0 && x >= 0 && y >= 0 && x + w <= W && y + h <= H);
      const tile = new Uint16Array(w * h), bytes = Buffer.from(tile.buffer);
      for (let row = 0; row < h; row++) {
        const count = fs.readSync(fd, bytes, row * w * 2, w * 2, ((y + row) * W + x) * 2);
        assert.equal(count, w * 2, 'Truncated native tile');
      }
      return tile;
    },
  };
}

function writeNative(file, pixels) {
  fs.writeFileSync(file, Buffer.from(pixels.buffer, pixels.byteOffset, pixels.byteLength), {mode: 0o600});
}

function writeCSV(file, columns, rows) {
  const escape = value => {
    let text = value === null || value === undefined ? '' : String(value);
    if (typeof value === 'string' && /^[\s\u0000-\u001f]*[=+@-]/.test(text)) text = "'" + text;
    return /[",\r\n]/.test(text) ? '"' + text.replaceAll('"', '""') + '"' : text;
  };
  const fd = fs.openSync(file, 'wx', 0o600);
  try {
    fs.writeSync(fd, columns.join(',') + '\n');
    let block = '';
    for (const row of rows) {
      block += columns.map(column => escape(row[column])).join(',') + '\n';
      if (block.length >= 65536) { fs.writeSync(fd, block); block = ''; }
    }
    if (block) fs.writeSync(fd, block);
  } finally { fs.closeSync(fd); }
}

function writeSpotResults(output, result) {
  writeCSV(path.join(output, 'cells.csv'), ['id', 'x', 'y', 'size', 'edge', 'excluded', 'spots',
    'nuclear', 'nonNuclear', 'boundary', 'spotArea', 'spotCoverage'], result.cells);
  writeCSV(path.join(output, 'spots.csv'), ['id', 'cell', 'x', 'y', 'roiPeakX', 'roiPeakY', 'size', 'overlap',
    'status', 'reason', 'compartment', 'intensityMean', 'intensityPeak', 'intensitySum'], result.spots);
}

async function run(asset, expectedSHA, folder, setupFile, output, largeField) {
  assert.equal(endianness(), 'LE', 'Choose a little-endian compute node');
  const {analysis, registrar, validateSetup, defaultSpotTuning, key, build, version} =
    loadEngine(asset, expectedSHA, largeField);
  assert(fs.statSync(setupFile).size <= 16384, 'Spot-to-cell setup must be 16 KB or smaller.');
  const setup = validateSetup(json(setupFile));
  const {channels, boundary, assignment, splitPuncta} = setup;
  assert(!channels.membraneAnchor && !channels.membraneMatched,
    'A saved anchor or matched neurite trace requires a separate review method.');
  const tuning = setup.spotDetection || defaultSpotTuning;
  const input = json(path.join(folder, 'input.json'));
  const {width: W, height: H, pixelSizeUm: [umX, umY]} = input;
  const N = W * H;
  const maximum = largeField ? nativePixelLimit : browserPixelLimit;
  assert(Number.isSafeInteger(W) && Number.isSafeInteger(H) && W > 0 && H > 0 && Number.isSafeInteger(N) && N <= maximum,
    'Unsupported field size. Choose a smaller region or enable the large-field capacity.');
  const calibrated = Number.isFinite(umX) && umX > 0 && Number.isFinite(umY) && umY > 0;
  assert(calibrated || (boundary.unit === 'px' && assignment.areaUnit === 'px2'),
    'The setup requires calibrated X and Y pixel sizes.');
  const guided = boundary.method === 'guided';
  assert(!guided || key(channels.nuclear) !== key(channels.guidance), 'Choose a separate guidance and nuclear channel.');
  function open(role) {
    assert.equal(key(input.channels[role].name), key(channels[role]), 'Staged channel differs from the saved setup: ' + role);
    return source(path.join(folder, role + '.u16'), W, H);
  }
  const staged = [];
  try {
    const nuclearSource = open('nuclear'); staged.push(nuclearSource);
    const signalSource = open('spot'); staged.push(signalSource);
    const guide = guided ? open('guidance') : null;
    if (guide) staged.push(guide);

    console.log('Building nuclear labels with the workspace Otsu and cleanup steps.');
    const nuc = await registrar.cleanup(await analysis.mask(nuclearSource, 0, 0, 0, {method: 'otsu'}, alive),
      W, H, {minPixels: 12, openPx: 1, fillHoles: true}, analysis.label, alive);
    const seeds = boundary.splitNuclei ? await analysis.splitNuclearSeeds(nuc, W, H, boundary.nuclearSeparation, alive) :
      nuc.labels ?? await analysis.label(nuc.data, W, H, alive);
    writeNative(path.join(folder, 'nuclei.i32'), seeds.ids);

    console.log('Building cell and cytoplasm labels from the saved boundary settings.');
    const radiusPx = boundary.unit === 'um' ? boundary.reach / umY : boundary.reach;
    const xScale = boundary.unit === 'um' ? umX / umY : null;
    const masks = guide ? await guidedMasks() : await analysis.expandNuclei(seeds, W, H, radiusPx, alive, xScale);
    async function guidedMasks() {
      const intensity = new Float32Array(N);
      await analysis.tiles(guide, 0, 0, 0, alive, (tile, x, y, w, h) => {
        for (let j = 0; j < h; j++) intensity.set(tile.subarray(j * w, (j + 1) * w), (y + j) * W + x);
      });
      return analysis.growSoma(seeds, intensity, W, H, {radiusPx, xScale, sensitivity: boundary.sensitivity}, alive);
    }
    const parent = masks[boundary.region === 'cell' ? 'cells' : 'cytoplasm'].labels;
    writeNative(path.join(folder, 'cell.i32'), masks.cells.labels.ids);
    writeNative(path.join(folder, 'cytoplasm.i32'), masks.cytoplasm.labels.ids);
    const membrane = await analysis.inferredMembrane(masks.cells.labels, W, H, alive, guided ? nuc.data : null);
    writeNative(path.join(folder, 'estimated-membrane.i32'), membrane.labels.ids);
    delete masks.cells; delete masks.cytoplasm;
    global.gc?.();

    console.log('Detecting puncta and measuring their native input intensities.');
    const useROI = guided && boundary.region === 'cytoplasm';
    const spotMask = await analysis.mask(signalSource, 0, 0, 0, {
      method: splitPuncta ? 'dogPeaks' : 'dog', radius: tuning.scale,
      dogCut: tuning.dogCut, peakDistance: splitPuncta ? tuning.peakSeparation : null, keepDoGResponse: useROI,
    }, alive);
    const spot = spotMask.labels ?? await analysis.label(spotMask.data, W, H, alive);
    assert(spot.count + parent.count <= registrar.limits.runRows, 'The workspace run row limit was reached.');
    const positions = useROI && spotMask.dogResponse ? await analysis.detectionPeaks(spot, spotMask.dogResponse, alive) : null;
    delete spotMask.dogResponse;
    writeNative(path.join(folder, 'puncta.i32'), spot.ids);
    const signal = await registrar.intensities(signalSource, 0, 0, spot, analysis.tiles, alive, useROI && !positions);
    const peakROI = useROI ? {positions: positions ?? signal.peakPositions, basis: positions ? 'DoG response' : 'Input intensity'} : null;

    console.log('Assigning detected puncta to saved parent regions.');
    const areaScale = calibrated ? umX * umY : null;
    const result = await registrar.assign({width: W, height: H, spot, parent, nuclear: nuc.data, signal, areaScale, peakROI},
      assignment, alive);
    assert(alive(), 'Analysis interrupted.');
    writeSpotResults(output, result);
    const report = {workspace: {build, version, sha256: expectedSHA}, setup, areaScale, nuclearCount: seeds.count,
      nuclearCut: nuc.cut, spotCut: spotMask.cut, split: spotMask.split ?? null, components: spotMask.components ?? null,
      guideSupport: masks.support ?? null, estimatedMembranePixels: membrane.n, summary: result.summary};
    fs.writeFileSync(path.join(folder, 'report.json'), JSON.stringify(report, null, 2) + '\n', {mode: 0o600});
  } finally {
    for (const plane of staged) plane.close();
  }
}

async function runWorkflow(asset, sha, folder, doc, output, largeField) {
  let edits = {};
  const applied = {};
  const editHook = (m, width, height, r, a) => {
    const result = applyMaskEdits(m, width, height, edits[a.id], origin[0], origin[1]);
    if (result) {
      applied[a.id] = result.edited;
      if (m.labels?.ids) result.labels = keepLabels(m.labels, result.data, width, height);   // v140
    }
    return result;
  };
  let deepFiles = {};
  const deepApplied = {};
  const dlHook = (a, width, height) => {
    const file = deepFiles[a.id];
    if (!file) return null;
    const result = readDeepLabels(folder, file, width, height);
    deepApplied[a.id] = result.labels.count;
    return result;
  };
  const engine = loadEngine(asset, sha, largeField, true, editHook, dlHook);
  const {analysis, registrar, compute, build, version} = engine;
  const p = doc.parameters, mode = doc.tool;
  const input = json(path.join(folder, 'input.json'));
  const {width: W, height: H, pixelSizeUm: [um, umY], channels} = input;
  const origin = input.origin ?? [0, 0];
  assert(Array.isArray(origin) && origin.length === 2 && origin.every(v => Number.isSafeInteger(v) && v >= 0), 'Invalid crop origin.');
  const max = largeField ? nativePixelLimit : browserPixelLimit;
  assert(Number.isSafeInteger(W * H) && W > 0 && H > 0 && W * H <= max, 'Unsupported field dimensions.');
  assert((p.t ?? 1) === 1 && (p.z ?? 1) === 1, 'Choose the first time point and a single 2D projection.');
  assert(!/^Processed\b/i.test(p.view || ''), 'The launcher accepts original TIFF pixels only.');
  assert(Array.isArray(p.slots) && p.slots.length > 0 && p.slots.length <= 12, 'Choose between one and twelve saved masks.');
  const known = new Set();
  for (const slot of p.slots) {
    assert(typeof slot.id === 'string' && slot.id && !known.has(slot.id) &&
      typeof slot.channel === 'string' && slot.channel && Object.hasOwn(analysis.methods, slot.method) &&
      Array.isArray(slot.deps) && slot.deps.every(id => known.has(id)) &&
      (!slot.deps.length || ['all','union','seed'].includes(slot.mode)), 'Invalid mask definition or dependency order.');
    assert(!(slot.method === 'custom' && slot.basis !== 'original'), 'A taught cutoff must use original TIFF pixels.');
    known.add(slot.id);
  }
  edits = fieldEdits(p, input, known);
  if (input.dl != null) {
    assert(input.dl && typeof input.dl === 'object' && !Array.isArray(input.dl) &&
      Object.entries(input.dl).every(([id, file]) => known.has(id) && /^dl-[A-Za-z0-9_-]{1,40}\.i32$/.test(file)), 'Invalid deep-learning labels.');
    deepFiles = input.dl;
    console.log('Using deep-learning labels for ' + Object.keys(deepFiles).length + ' mask(s).');
  }
  if (Object.keys(edits).length) console.log('Applying hand mask edits to ' + Object.keys(edits).length + ' mask(s).');
  const planes = [], names = [];
  try {
    for (const [id, channel] of Object.entries(channels)) {
      assert(/^channel-\d+$/.test(id));
      planes.push(source(path.join(folder, id + '.u16'), W, H));
      names.push({title: channel.name});
    }
    const src = {W, H, kind: 'u2', read: (t,c,z,x,y,w,h) => planes[c].read(t,c,z,x,y,w,h)};
    const row = {view: 'Original', d:{W,H,nz:1,nt:1,um,umY,channels:names,source:src}};
    const areaScale = um > 0 && umY > 0 ? um * umY : null;
    const cache = new Map(), list = p.slots;
    const get = (slot, peak = false) => compute(row, slot, list, 0, 0, cache, alive, peak);
    const report = {workspace:{build,version,sha256:sha}, areaScale, masks:[],
      maskEdits:{engine:140, source:typeof input.sourceName === 'string' ? input.sourceName : null, origin, applied},
      deepLearning:{engine:140, objects:deepApplied}};
    function saveMask(name, labels) {
      writeNative(path.join(folder, name + '.i32'), labels.ids);
      report.masks.push(name);
    }
    if (mode === 'spots') {
      const opt = p.options, [a,c,n] = [opt.spots,opt.cells,opt.nuclei].map(id => list.find(slot => slot.id === id));
      assert((opt.time ?? 1) === 1 && !opt.external && a && c && (!opt.nuclei || n),
        'Select saved spot and parent masks at time 1. Attached label TIFFs need their own export.');
      const roi = c.inferredRegion === 'cytoplasm' && !!c.guidanceChannel;
      console.log('Computing the selected Spot-to-cell masks.');
      const spots = await get(a, roi), parent = await get(c), nuclei = n ? await get(n) : null;
      const spot = spots.m.labels ?? await analysis.label(spots.m.data,W,H,alive);
      const parentLabels = parent.m.labels ?? await analysis.label(parent.m.data,W,H,alive);
      const nuclear = nuclei ? nuclei.m.labels ?? await analysis.label(nuclei.m.data,W,H,alive) : null;
      const isNuclearMask = (slot, pattern) => slot?.type === 'nuclei' && !slot.deps.length && pattern.test(slot.channel);
      const countSlot = [n,c].find(slot=>isNuclearMask(slot,/\bdapi\b/i)) ||
        [n,c].find(slot=>isNuclearMask(slot,/^\s*405(?:\s*nm)?\s*$/i));
      const nuclearCount = countSlot ? (countSlot === c ? parentLabels.count : nuclear?.count??null) : null;
      assert(spot.count + parentLabels.count <= registrar.limits.runRows, 'The workspace run row limit was reached.');
      const signal = await registrar.intensities(src,spots.c,0,spot,analysis.tiles,alive,roi&&!spots.detectionPeaks);
      const peakROI = roi ? {positions:spots.detectionPeaks ?? signal.peakPositions,
        basis:spots.detectionPeaks ? 'DoG response' : 'Input intensity'} : null;
      const result = await registrar.assign({width:W,height:H,spot,parent:parentLabels,nuclear:nuclei?.m.data||null,
        signal,areaScale,peakROI},opt,alive);
      writeSpotResults(output,result);
      saveMask('puncta',spot);
      if(nuclear)saveMask('nuclei',nuclear);
      if(parent.inferredMasks) {
        const {cells,cytoplasm} = parent.inferredMasks;
        saveMask('cell',cells.labels);
        saveMask('cytoplasm',cytoplasm.labels);
        const membrane = await analysis.inferredMembrane(cells.labels,W,H,alive,c.guidanceChannel ? nuclei?.m.data||null : null);
        saveMask('estimated-membrane',membrane.labels);
      } else saveMask('parent',parentLabels);
      Object.assign(report,{summary:result.summary,nuclearCount,nuclearCut:nuclei?.m.cut??null,
        spotCut:spots.m.cut, parentCut:parent.m.cut, selectedMasks:{spot:a.id,parent:c.id,nuclear:n?.id??null}, setup:p});
    } else {
      const {results} = p;
      assert(!results || ((!results.units || results.units === 'raw') && (!results.norm || results.norm === 'none')),
        'Use raw measurements. Control-group normalization needs compatible multi-field results.');
      assert(Array.isArray(p.metrics) && p.metrics.every(metric => Object.hasOwn(analysis.metrics,metric)), 'Choose valid saved measurements.');
      const fields = [], failures = [];
      let objectRemaining = 100000;
      for (const [index, slot] of list.entries()) {
        assert(alive(),'Analysis interrupted.');
        const name = slot.name?.trim() || slot.channel;
        const requested = slot.report ?? p.metrics;
        assert(Array.isArray(requested) && requested.every(metric => Object.hasOwn(analysis.metrics,metric)), 'Invalid per-mask measurements.');
        console.log('Measuring saved mask ' + (index + 1) + ' of ' + list.length + '.');
        try {
          const {m,c} = await get(slot);
          const {objects,regionExportOmitted,...values} = await analysis.summarize(src,c,0,0,m,areaScale,alive,
            requested,{x:um,y:umY},p.objectData?(objectRemaining||-1):0);
          objectRemaining -= objects?.length || 0;
          const chosen = Object.fromEntries(requested.map(metric => [metric,values[metric]]));
          const heading = 'mask-' + (index + 1);
          saveMask(heading,m.labels);
          fields.push({id:slot.id,name,channel:slot.channel,algorithm:slot.guidanceChannel?'image-guided-soma':
            slot.inferredRegion?'nucleus-expansion':slot.method,cut:m.cut,unit:areaScale?'µm²':'px²',mask:heading,values:chosen,regionExportOmitted});
          if (objects) writeCSV(path.join(output,heading+'-regions.csv'),
            ['id','x','y','area','perimeter','circularity','eccentricity','mean','min','peak','sum','sd'],objects);
        } catch (error) {
          if (!alive()) throw error;
          failures.push({id:slot.id,name,reason:error.message});
        }
        const remaining = new Set(list.slice(index+1).flatMap(next => next.deps));
        for (const id of cache.keys()) if (!remaining.has(id)) cache.delete(id);
      }
      assert(fields.length, 'Every requested mask failed. ' + failures.map(mask => mask.reason).join(' '));
      writeCSV(path.join(output,'measurements.csv'), ['id','name','channel','algorithm','cut','unit',...Object.keys(analysis.metrics)],
        fields.map(field => ({...field,...field.values})));
      Object.assign(report,{fields,failures,setup:p});
    }
    assert(alive(),'Analysis interrupted.');
    fs.writeFileSync(path.join(folder,'report.json'),JSON.stringify(report,null,2)+'\n',{mode:0o600});
  } finally {
    for (const plane of planes) plane.close();
  }
}

if (require.main === module) {
  const [asset, sha, folder, setup, output, large] = process.argv.slice(2);
  async function main() {
    assert.equal(endianness(),'LE','Choose a little-endian compute node.');
    const doc = json(setup);
    if (doc.format === 'MPsStudio workflow' && doc.version === 1 && ['analysis','spots'].includes(doc.tool))
      return runWorkflow(asset,sha,folder,doc,output,large==='large');
    return run(asset,sha,folder,setup,output,large==='large');
  }
  main().catch(error => {
    console.error(error.message);
    process.exitCode = 1;
  });
}
module.exports = {loadEngine};
