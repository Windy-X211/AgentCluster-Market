// vrma_info.mjs —— 不依赖 three，直接读 GLB 容器检查 .vrma
//   node tools/vrma_info.mjs <目录或文件>
// 输出：时长、骨骼数、通道数、表情轨道、是否含 hips 位移

import fs from 'node:fs';
import path from 'node:path';

function readGlb(file) {
  const buf = fs.readFileSync(file);
  if (buf.readUInt32LE(0) !== 0x46546c67) throw new Error('不是 GLB');
  let off = 12;
  let json = null, bin = null;
  while (off < buf.length) {
    const len = buf.readUInt32LE(off);
    const type = buf.readUInt32LE(off + 4);
    const data = buf.subarray(off + 8, off + 8 + len);
    if (type === 0x4e4f534a) json = JSON.parse(data.toString('utf8'));
    else if (type === 0x004e4942) bin = data;
    off += 8 + len + ((4 - (len % 4)) % 4);
  }
  if (!json) throw new Error('无 JSON chunk');
  return { json, bin };
}

function accessorRange(json, bin, idx) {
  const a = json.accessors[idx];
  if (!a) return null;
  if (a.min && a.max) return { min: a.min[0], max: a.max[0], count: a.count };
  // 很多导出器不写 min/max，直接从 BIN 里读时间列
  const bv = json.bufferViews?.[a.bufferView];
  if (!bv || !bin) return { min: null, max: null, count: a.count };
  const start = (bv.byteOffset || 0) + (a.byteOffset || 0);
  const stride = bv.byteStride || 4;
  let lo = Infinity, hi = -Infinity;
  for (let i = 0; i < a.count; i++) {
    const v = bin.readFloatLE(start + i * stride);
    if (v < lo) lo = v;
    if (v > hi) hi = v;
  }
  return { min: lo, max: hi, count: a.count };
}

function info(file) {
  const { json, bin } = readGlb(file);
  const ext = json.extensions?.VRMC_vrm_animation;
  if (!ext) throw new Error('缺 VRMC_vrm_animation 扩展');
  const hb = ext.humanoid?.humanBones || {};
  const bones = Object.keys(hb).length;
  const anims = json.animations || [];
  const out = { file: path.basename(file), bones, anims: [] };
  for (const an of anims) {
    let dur = 0, ch = 0, expr = 0, hipsT = 0;
    const boneOfNode = new Map();
    for (const [name, v] of Object.entries(hb)) boneOfNode.set(v.node, name);
    for (const c of an.channels || []) {
      ch++;
      const s = an.samplers[c.sampler];
      const r = accessorRange(json, bin, s.input);
      if (r && r.max != null) dur = Math.max(dur, r.max);
      const nodeName = json.nodes?.[c.target.node]?.name || boneOfNode.get(c.target.node) || '';
      if (String(nodeName).toLowerCase() === 'hips' && c.target.path === 'translation') hipsT++;
      if (c.target.path === 'weights') expr++;
    }
    out.anims.push({ name: an.name || '(unnamed)', duration: +dur.toFixed(2), channels: ch, hipsTranslation: hipsT > 0 });
  }
  out.expressions = (ext.expressions?.preset || {});
  out.lookAt = !!ext.lookAt;
  return out;
}

const target = process.argv[2];
if (!target) { console.log('用法: node tools/vrma_info.mjs <目录或 .vrma>'); process.exit(1); }
const stat = fs.statSync(target);
const files = stat.isDirectory()
  ? fs.readdirSync(target).filter((f) => /\.vrma$/i.test(f)).sort().map((f) => path.join(target, f))
  : [target];

for (const f of files) {
  try {
    const i = info(f);
    const a = i.anims[0] || {};
    const kb = (fs.statSync(f).size / 1024).toFixed(0);
    console.log(
      path.basename(f).padEnd(24) +
      String(kb + 'KB').padStart(8) +
      String(a.duration != null ? a.duration + 's' : '?').padStart(8) +
      String(i.bones + '骨').padStart(7) +
      String(a.channels || 0).padStart(5) + '通道' +
      (a.hipsTranslation ? '  hips位移' : '') +
      (i.lookAt ? '  lookAt' : '') +
      (i.expressions && Object.keys(i.expressions).length ? '  表情' + Object.keys(i.expressions).length : '')
    );
  } catch (e) {
    console.log(path.basename(f).padEnd(24) + '  ERROR ' + e.message);
  }
}
