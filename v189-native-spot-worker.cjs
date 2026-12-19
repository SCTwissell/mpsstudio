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

// v188: per-object filters (NIS-Elements "Restrictions", Harmony "Select Population").
// Shared by the page (preview and local runs) and the Farm22 worker, so both keep the same objects.
const MPS_OBJECT_FEATURES = Object.freeze({
  area: 'area', perimeter: 'length', circularity: '', eccentricity: '',
  mean: '', min: '', peak: '', sd: '', sum: ''
});
function mpsObjectFilterRules(spec) {
  if (spec == null) return null;
  const ok = spec && typeof spec === 'object' && !Array.isArray(spec) && ['px', 'um'].includes(spec.unit ?? 'px') &&
    Array.isArray(spec.rules) && spec.rules.length <= 8 && spec.rules.every(rule => rule && typeof rule === 'object' &&
      Object.hasOwn(MPS_OBJECT_FEATURES, rule.feature) && ['inside', 'outside'].includes(rule.mode ?? 'inside') &&
      (rule.min == null || Number.isFinite(rule.min)) && (rule.max == null || Number.isFinite(rule.max)) &&
      (rule.on == null || typeof rule.on === 'boolean'));
  if (!ok) throw Error('A mask object filter is invalid.');
  return spec.rules.filter(rule => rule.on !== false && (Number.isFinite(rule.min) || Number.isFinite(rule.max)));
}
// m: a mask {data,n,labels?}. Returns a new mask holding only the objects that pass every active rule, relabelled 1..k.
// spec.previewScale=[areaFactor,lengthFactor] marks a downscaled preview: pixel thresholds are scaled to it, and the
// reported values are scaled back, so the card shows full-resolution numbers.
async function mpsObjectFilter(A, src, c, z, t, m, alive, xy, spec, report) {
  const rules = mpsObjectFilterRules(spec);
  if (!rules || (!rules.length && !report)) return m;
  const W = src.W, H = src.H, um = spec.unit === 'um';
  if (um && !(xy?.x > 0 && xy?.y > 0)) throw Error('Object filters in µm need calibrated X/Y pixel sizes. Choose px.');
  const g = m.labels ?? (m.labels = await A.label(m.data, W, H, alive));
  const [areaFactor, lengthFactor] = !um && Array.isArray(spec.previewScale) ? spec.previewScale : [1, 1];
  const factor = feature => MPS_OBJECT_FEATURES[feature] === 'area' ? areaFactor : MPS_OBJECT_FEATURES[feature] === 'length' ? lengthFactor : 1;
  let objects = [];
  if (g.count) {
    const summary = await A.summarize(src, c, z, t, m, um ? xy.x * xy.y : null, alive, ['count'], um ? xy : {}, g.count);
    objects = summary.objects || [];
  }
  const keep = new Uint8Array(g.count + 1);
  let kept = 0;
  for (const o of objects) {
    let pass = true;
    for (const rule of rules) {
      const v = o[rule.feature], f = factor(rule.feature);
      const inside = Number.isFinite(v) && (!Number.isFinite(rule.min) || v >= rule.min * f) && (!Number.isFinite(rule.max) || v <= rule.max * f);
      if ((rule.mode === 'outside') === inside) { pass = false; break; }
    }
    if (pass) { keep[o.id] = 1; kept++; }
  }
  if (report) {
    const values = {};
    for (const feature of Object.keys(MPS_OBJECT_FEATURES)) {
      const f = factor(feature);
      values[feature] = Float64Array.from(objects, o => Number.isFinite(o[feature]) ? o[feature] / f : NaN);
    }
    try { report({values, keep: Uint8Array.from(objects, o => keep[o.id]), unit: um ? 'um' : 'px', total: objects.length, kept,
      preview: areaFactor !== 1 || lengthFactor !== 1}); } catch {}
  }
  if (!rules.length || kept === objects.length) return m;
  const map = new Int32Array(g.count + 1);
  let next = 0, n = 0;
  for (let id = 1; id <= g.count; id++) if (keep[id]) map[id] = ++next;
  const ids = new Int32Array(W * H), data = new Uint8Array(W * H);
  for (let i = 0; i < W * H; i++) {
    if (i % 262144 === 0) {
      if (typeof alive === 'function' && !alive()) throw Error('Analysis interrupted.');
      await new Promise(resolve => setTimeout(resolve, 0));
    }
    const id = g.ids[i];
    if (id && map[id]) { ids[i] = map[id]; data[i] = 1; n++; }
  }
  return {...m, data, n, labels: {ids, count: next}, objectFilter: {total: objects.length, kept}};
}

// v189: trainable pixel classifier (learn by example, like NIS-Elements Pixel Classifier and ilastik).
// Shared by the page (training, preview, local runs) and the Farm22 worker (runs), so both give the same mask.
// Features per channel, at fixed scales: raw, Gaussian σ1/σ2/σ4, DoG 1–2 and 2–4, gradient σ1/σ2, local SD σ2.
// Intensities are scaled with the lo/hi stored at training (not per image), so a dim well stays dim.
const MPS_PIXEL_FEATURES = Object.freeze(['raw', 'g1', 'g2', 'g4', 'dog12', 'dog24', 'grad1', 'grad2', 'sd2']);
const MPS_PIXEL_MARGIN = 13;
function mpsPixelKernel(sigma) {
  const r = Math.max(1, Math.ceil(3 * sigma)), k = new Float32Array(2 * r + 1);
  let s = 0;
  for (let i = -r; i <= r; i++) s += k[i + r] = Math.exp(-i * i / (2 * sigma * sigma));
  for (let i = 0; i < k.length; i++) k[i] /= s;
  return k;
}
function mpsPixelBlur(src, w, h, sigma) {
  const k = mpsPixelKernel(sigma), r = (k.length - 1) / 2, tmp = new Float32Array(w * h), out = new Float32Array(w * h);
  for (let y = 0; y < h; y++) {
    const row = y * w;
    for (let x = 0; x < w; x++) {
      let s = 0;
      for (let i = -r; i <= r; i++) { let xx = x + i; xx = xx < 0 ? -xx - 1 : xx >= w ? 2 * w - xx - 1 : xx; s += k[i + r] * src[row + Math.min(w - 1, Math.max(0, xx))]; }
      tmp[row + x] = s;
    }
  }
  for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
    let s = 0;
    for (let i = -r; i <= r; i++) { let yy = y + i; yy = yy < 0 ? -yy - 1 : yy >= h ? 2 * h - yy - 1 : yy; s += k[i + r] * tmp[Math.min(h - 1, Math.max(0, yy)) * w + x]; }
    out[y * w + x] = s;
  }
  return out;
}
function mpsPixelGrad(g, w, h) {
  const out = new Float32Array(w * h);
  for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
    const i = y * w + x, gx = (g[y * w + Math.min(w - 1, x + 1)] - g[y * w + Math.max(0, x - 1)]) / 2,
      gy = (g[Math.min(h - 1, y + 1) * w + x] - g[Math.max(0, y - 1) * w + x]) / 2;
    out[i] = Math.hypot(gx, gy);
  }
  return out;
}
// Feature planes (Float32Array per feature) for one channel tile. scale < 1 for downscaled previews.
function mpsPixelChannelFeatures(raw, w, h, lo, hi, scale = 1) {
  const span = hi > lo ? hi - lo : 1, v = new Float32Array(w * h);
  for (let i = 0; i < v.length; i++) { const p = raw[i]; v[i] = Number.isFinite(p) ? (p - lo) / span : 0; }
  const s = x => Math.max(.3, x * scale);
  const g1 = mpsPixelBlur(v, w, h, s(1)), g2 = mpsPixelBlur(v, w, h, s(2)), g4 = mpsPixelBlur(v, w, h, s(4));
  const sq = new Float32Array(w * h);
  for (let i = 0; i < sq.length; i++) sq[i] = v[i] * v[i];
  const m2 = mpsPixelBlur(sq, w, h, s(2)), sd = new Float32Array(w * h), d12 = new Float32Array(w * h), d24 = new Float32Array(w * h);
  for (let i = 0; i < sd.length; i++) { sd[i] = Math.sqrt(Math.max(0, m2[i] - g2[i] * g2[i])); d12[i] = g1[i] - g2[i]; d24[i] = g2[i] - g4[i]; }
  return [v, g1, g2, g4, d12, d24, mpsPixelGrad(g1, w, h), mpsPixelGrad(g2, w, h), sd];
}
async function mpsPixelTile(src, z, t, channels, spec, x, y, tile) {
  const W = src.W, H = src.H, scale = spec.previewScale || 1, m = MPS_PIXEL_MARGIN;
  const x0 = Math.max(0, x - m), y0 = Math.max(0, y - m), x1 = Math.min(W, x + tile + m), y1 = Math.min(H, y + tile + m);
  const pw = x1 - x0, ph = y1 - y0, planes = [];
  for (const [k, c] of channels.entries()) {
    const raw = await src.read(t, c, z, x0, y0, pw, ph);
    planes.push(...mpsPixelChannelFeatures(raw, pw, ph, spec.norm[k][0], spec.norm[k][1], scale));
  }
  return {planes, px: x - x0, py: y - y0, pw, w: Math.min(tile, W - x), h: Math.min(tile, H - y)};
}
// Visit the image in tiles with a margin; fn(features, tileX, tileY, tileW, tileH, padX, padY, paddedW).
async function mpsPixelTiles(src, z, t, channels, spec, alive, fn, tile = 512) {
  for (let y = 0; y < src.H; y += tile) for (let x = 0; x < src.W; x += tile) {
    if (typeof alive === 'function' && !alive()) throw Error('Analysis interrupted.');
    const T = await mpsPixelTile(src, z, t, channels, spec, x, y, tile);
    await fn(T.planes, x, y, T.w, T.h, T.px, T.py, T.pw);
    await new Promise(resolve => setTimeout(resolve, 0));
  }
}
// Feature rows for labelled pixels: points [{x,y,cls}] → {x: Float32Array(n*F), y: Uint8Array(n)}
async function mpsPixelSamples(src, z, t, channels, spec, points, tile = 512) {
  const F = channels.length * MPS_PIXEL_FEATURES.length, byTile = new Map();
  for (const p of points) { const key = Math.floor(p.x / tile) + ',' + Math.floor(p.y / tile); if (!byTile.has(key)) byTile.set(key, []); byTile.get(key).push(p); }
  const xs = new Float32Array(points.length * F), ys = new Uint8Array(points.length);
  let n = 0;
  for (const [key, list] of byTile) {
    const [tx, ty] = key.split(',').map(Number), T = await mpsPixelTile(src, z, t, channels, spec, tx * tile, ty * tile, tile);
    for (const p of list) {
      const k = (T.py + p.y - ty * tile) * T.pw + T.px + p.x - tx * tile;
      for (let f = 0; f < F; f++) xs[n * F + f] = T.planes[f][k];
      ys[n++] = p.cls;
    }
  }
  return {x: xs, y: ys, F};
}
function mpsPixelCheck(spec) {
  const ok = spec && typeof spec === 'object' && Array.isArray(spec.channels) && spec.channels.length >= 1 && spec.channels.length <= 3 &&
    spec.channels.every(c => typeof c === 'string' && c) && Array.isArray(spec.norm) && spec.norm.length === spec.channels.length &&
    spec.norm.every(n => Array.isArray(n) && n.length === 2 && n.every(Number.isFinite)) &&
    Array.isArray(spec.classes) && spec.classes.length >= 2 && spec.classes.length <= 6 && spec.classes.every(c => typeof c === 'string') &&
    Array.isArray(spec.target) && spec.target.length >= 1 && spec.target.every(k => Number.isInteger(k) && k >= 0 && k < spec.classes.length) &&
    spec.model && Array.isArray(spec.model.trees) && spec.model.trees.length >= 1 && spec.model.trees.length <= 64 &&
    spec.model.features === spec.channels.length * MPS_PIXEL_FEATURES.length &&
    spec.model.trees.every(tr => ['f', 't', 'l', 'r'].every(k => Array.isArray(tr[k]) && tr[k].length === tr.f.length) && Array.isArray(tr.p));
  if (!ok) throw Error('The pixel classifier is invalid or not trained yet.');
  return spec;
}
function mpsPixelPredict(model, row, nClass, out) {
  out.fill(0);
  for (const tr of model.trees) {
    let n = 0;
    while (tr.f[n] >= 0) n = row[tr.f[n]] <= tr.t[n] ? tr.l[n] : tr.r[n];
    const p = tr.p[tr.l[n]];
    for (let k = 0; k < nClass; k++) out[k] += p[k];
  }
  return out;
}
// Mask from the classifier: pixels whose most likely class is one of the target classes.
async function mpsPixelMask(src, z, t, channels, spec, alive) {
  mpsPixelCheck(spec);
  if (channels.some(c => !(c >= 0))) throw Error('A channel used by the pixel classifier is missing in this image.');
  const W = src.W, H = src.H, bits = new Uint8Array(W * H), nClass = spec.classes.length, target = new Set(spec.target);
  const F = spec.model.features, row = new Float32Array(F), prob = new Float64Array(nClass);
  let n = 0;
  await mpsPixelTiles(src, z, t, channels, spec, alive, (planes, x, y, w, h, px, py, pw) => {
    for (let j = 0; j < h; j++) for (let i = 0; i < w; i++) {
      const k = (py + j) * pw + px + i;
      for (let f = 0; f < F; f++) row[f] = planes[f][k];
      mpsPixelPredict(spec.model, row, nClass, prob);
      let best = 0;
      for (let c = 1; c < nClass; c++) if (prob[c] > prob[best]) best = c;
      if (target.has(best)) { bits[(y + j) * W + x + i] = 1; n++; }
    }
  });
  return {data: bits, n, finite: W * H, cut: null};
}
// Training: extremely randomized trees on labelled pixels (features x, class y). Seeded, so retraining is repeatable.
function mpsPixelTrain(x, y, nClass, F, {trees = 24, depth = 10, minLeaf = 2, seed = 1} = {}) {
  let state = seed >>> 0 || 1;
  const rand = () => { state ^= state << 13; state >>>= 0; state ^= state >>> 17; state ^= state << 5; state >>>= 0; return state / 4294967296; };
  const N = y.length, out = [], tries = Math.max(2, Math.round(Math.sqrt(F)));
  const gini = counts => { let s = 0, t = 0; for (const c of counts) t += c; if (!t) return 0; for (const c of counts) s += (c / t) ** 2; return 1 - s; };
  for (let k = 0; k < trees; k++) {
    const tree = {f: [], t: [], l: [], r: [], p: []};
    const idx = Array.from({length: N}, () => Math.floor(rand() * N));
    const grow = (items, d) => {
      const node = tree.f.length;
      tree.f.push(-1); tree.t.push(0); tree.l.push(-1); tree.r.push(-1);
      const counts = new Array(nClass).fill(0);
      for (const i of items) counts[y[i]]++;
      const pure = counts.filter(Boolean).length <= 1;
      let best = null;
      if (!pure && d < depth && items.length >= 2 * minLeaf) {
        for (let attempt = 0; attempt < tries; attempt++) {
          const f = Math.floor(rand() * F);
          let lo = Infinity, hi = -Infinity;
          for (const i of items) { const v = x[i * F + f]; if (v < lo) lo = v; if (v > hi) hi = v; }
          if (!(hi > lo)) continue;
          const thr = lo + rand() * (hi - lo), left = new Array(nClass).fill(0), right = new Array(nClass).fill(0);
          let nl = 0;
          for (const i of items) { if (x[i * F + f] <= thr) { left[y[i]]++; nl++; } else right[y[i]]++; }
          const nr = items.length - nl;
          if (nl < minLeaf || nr < minLeaf) continue;
          const score = (nl * gini(left) + nr * gini(right)) / items.length;
          if (!best || score < best.score) best = {f, thr, score};
        }
      }
      if (!best) {
        const total = counts.reduce((a, b) => a + b, 0) || 1;
        tree.p.push(counts.map(c => Math.round(c / total * 1e4) / 1e4));
        tree.l[node] = tree.p.length - 1;
        return node;
      }
      tree.f[node] = best.f; tree.t[node] = Math.fround(best.thr);
      const L = [], R = [];
      for (const i of items) (x[i * F + best.f] <= best.thr ? L : R).push(i);
      tree.l[node] = grow(L, d + 1); tree.r[node] = grow(R, d + 1);
      return node;
    };
    grow(idx, 0);
    out.push(tree);
  }
  return {trees: out, features: F, version: 1};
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
    // v188: per-object filters, the same code as the page
    const output = '      const out={m,c,src};\n';
    assert.equal(method.split(output).length - 1, 1, 'Unexpected workspace mask output');
    method = method.replace(output, '      if(a.objectFilters!=null)m=await MPS_FILTER(MPS_ANALYSIS,src,c,z,t,m,alive,{x:r.d.um,y:r.d.umY},a.objectFilters,null);\n' + output);
    // v189: pixel classifier, the same code as the page
    const baseMask = '      let base=await mask(src,c,z,t,trackDetectionPeak?{...a,keepDoGResponse:true}:a,alive);\n';
    assert.equal(method.split(baseMask).length - 1, 1, 'Unexpected workspace base mask');
    method = method.replace(baseMask, '      let base=a.pixelClassifier!=null?await MPS_PIXEL(src,z,t,a.pixelClassifier.channels.map(n=>available(r,n)),a.pixelClassifier,alive):' +
      'await mask(src,c,z,t,trackDetectionPeak?{...a,keepDoGResponse:true}:a,alive);\n');
    let channelMask = closure('MPS_CHANNEL_MASK');
    if (largeField) {
      // v177: the first mask tool stopped at 24 million pixels per plane; native fields use the native limit.
      assert.equal(channelMask.split('total>24_000_000').length - 1, 1);
      channelMask = channelMask.replace('total>24_000_000', 'total>' + nativePixelLimit);
    }
    compute = channelMask + '\nconst key=MPS_EXPERIMENT.key,{mask,couple}=MPS_ANALYSIS;' +
      '\nconst HEIF_CONVERT={zarrSource:d=>d.source};\n' +
      block(html, '  const isNuclearStain=name=>', '\n  const defaultSpotTuning=Object.freeze(') + '\n' +
      block(html, '    const nuclearChannel=name=>', '\n    function syncMaskPreset(') + '\n' +
      block(html, '    const xyCalibrated=r=>', '\n    function addStartingMasks(') + '\n' +
      block(html, '    const available=(r,label)=>', '\n    const index=') + '\n' +
      block(html, '    const compatibleBasis=r=>', '\n    const roles={sample:') + '\n' + method;
  }
  const engine = new Function('setTimeout', 'MPS_EDITS', 'MPS_DL', 'MPS_FILTER', 'MPS_PIXEL', experiment + analysis + registrar + setup + compute +
    '\nreturn {analysis:MPS_ANALYSIS,registrar:MPS_REGISTRAR,validateSetup:validateSpotSetup,defaultSpotTuning,' +
    'key:MPS_EXPERIMENT.key,compute:' + (imageAnalysis ? 'compute' : 'null') + '};')(setImmediate, editHook, dlHook, mpsObjectFilter, mpsPixelMask);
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


// v178: live status and mask preview for the run progress panel.
const zlib = require('node:zlib');
function writeLive(output, fields) {
  try {
    const target = path.join(output, 'live-status.json'), temporary = path.join(output, '.live-status.tmp');
    fs.writeFileSync(temporary, JSON.stringify({...fields, time: Math.floor(Date.now() / 1000)}), {mode: 0o600});
    fs.renameSync(temporary, target);
  } catch {}
}
function pngRGB(width, height, rgb) {
  const crcTable = new Int32Array(256).map((_, n) => { let c = n; for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1; return c; });
  const crc = buf => { let c = -1; for (const b of buf) c = crcTable[(c ^ b) & 255] ^ (c >>> 8); return (c ^ -1) >>> 0; };
  const chunk = (type, data) => {
    const head = Buffer.alloc(8); head.writeUInt32BE(data.length, 0); head.write(type, 4, 'ascii');
    const tail = Buffer.alloc(4); tail.writeUInt32BE(crc(Buffer.concat([head.subarray(4), data])), 0);
    return Buffer.concat([head, data, tail]);
  };
  const raw = Buffer.alloc((width * 3 + 1) * height);
  for (let y = 0; y < height; y++) { raw[y * (width * 3 + 1)] = 0; rgb.copy(raw, y * (width * 3 + 1) + 1, y * width * 3, (y + 1) * width * 3); }
  const ihdr = Buffer.alloc(13); ihdr.writeUInt32BE(width, 0); ihdr.writeUInt32BE(height, 4); ihdr[8] = 8; ihdr[9] = 2;
  return Buffer.concat([Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]), chunk('IHDR', ihdr),
    chunk('IDAT', zlib.deflateSync(raw, {level: 6})), chunk('IEND', Buffer.alloc(0))]);
}
async function writeLivePreview(output, plane, W, H, labels) {
  try {
    const step = Math.max(1, Math.ceil(Math.max(W, H) / 320)), w = Math.max(1, Math.floor(W / step)), h = Math.max(1, Math.floor(H / step));
    const gray = new Float32Array(w * h), hit = new Uint8Array(w * h), ids = labels?.ids;
    for (let y = 0; y < h; y++) {
      const row = await plane.read(0, 0, 0, 0, y * step, W, 1);
      for (let x = 0; x < w; x++) gray[y * w + x] = row[x * step];
    }
    if (ids) for (let Y = 0; Y < h * step; Y++) {
      const base = Y * W, out = Math.floor(Y / step) * w;
      for (let X = 0; X < w * step; X++) if (ids[base + X] > 0) hit[out + Math.floor(X / step)] = 1;
    }
    const sorted = Float32Array.from(gray).sort(), lo = sorted[Math.floor(sorted.length * .01)], hi = sorted[Math.floor(sorted.length * .99)] || lo + 1;
    const rgb = Buffer.alloc(w * h * 3);
    for (let i = 0; i < w * h; i++) {
      const v = Math.max(0, Math.min(255, Math.round(255 * (gray[i] - lo) / Math.max(1, hi - lo))));
      if (hit[i]) { rgb[i * 3] = Math.round(v * .35); rgb[i * 3 + 1] = Math.min(255, 110 + Math.round(v * .6)); rgb[i * 3 + 2] = Math.round(v * .45); }
      else rgb[i * 3] = rgb[i * 3 + 1] = rgb[i * 3 + 2] = v;
    }
    const temporary = path.join(output, '.live-preview.tmp');
    fs.writeFileSync(temporary, pngRGB(w, h, rgb), {mode: 0o600});
    fs.renameSync(temporary, path.join(output, 'live-preview.png'));
  } catch {}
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
    mpsObjectFilterRules(slot.objectFilters);
    if (slot.pixelClassifier != null) mpsPixelCheck(slot.pixelClassifier);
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
        writeLive(output, {step: 'mask', index: index + 1, total: list.length, mask: name, channel: slot.channel});
        try {
          const {m,c} = await get(slot);
          const {objects,regionExportOmitted,...values} = await analysis.summarize(src,c,0,0,m,areaScale,alive,
            requested,{x:um,y:umY},p.objectData?(objectRemaining||-1):0);
          objectRemaining -= objects?.length || 0;
          const chosen = Object.fromEntries(requested.map(metric => [metric,values[metric]]));
          const heading = 'mask-' + (index + 1);
          saveMask(heading,m.labels);
          await writeLivePreview(output, planes[c], W, H, m.labels);
          writeLive(output, {step: 'mask-done', index: index + 1, total: list.length, mask: name, channel: slot.channel, preview: true});
          fields.push({id:slot.id,name,channel:slot.channel,...(m.objectFilter?{objectFilter:m.objectFilter}:{}),...(slot.pixelClassifier?{pixelClassifier:{id:slot.pixelClassifier.id,classes:slot.pixelClassifier.classes,target:slot.pixelClassifier.target}}:{}),algorithm:slot.guidanceChannel?'image-guided-soma':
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
