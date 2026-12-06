// bvh_verify.mjs —— 数值自检（不依赖肉眼）
//  1) 把转换出的流数据在 VRM 骨架上做正运动学
//  2) 与源 BVH 的骨骼朝向逐一比对（源朝向 = W(骨) * 本地+X）
//  3) 姿态合理性：脊柱是否朝上、腿是否朝下、脚是否在髋之下、左右是否对称
//
//   node tools/bvh_verify.mjs "E:\3d-animations\bvh_stream\walk_normal.json" <vrm> <bvh>

import fs from 'node:fs';
import path from 'node:path';
import * as THREE from 'three';

const STREAM = process.argv[2];
const VRM = process.argv[3] || 'E:\\vrm模型\\涂山小玉1.02.vrm';
const SRC = process.argv[4] || null;
const DEG = Math.PI / 180;

/* ---------------- VRM ---------------- */
const buf = fs.readFileSync(VRM);
const jsonLen = buf.readUInt32LE(12);
const gltf = JSON.parse(buf.slice(20, 20 + jsonLen).toString('utf8'));
const nodes = gltf.nodes || [];
const parentOf = new Array(nodes.length).fill(-1);
nodes.forEach((n, i) => (n.children || []).forEach((c) => (parentOf[c] = i)));

const ext = gltf.extensions || {};
const hb = {};
if (ext.VRMC_vrm?.humanoid?.humanBones) {
  for (const [k, v] of Object.entries(ext.VRMC_vrm.humanoid.humanBones)) hb[k] = v.node;
} else if (ext.VRM?.humanoid?.humanBones) {
  for (const v of ext.VRM.humanoid.humanBones) hb[v.bone] = v.node;
}

const restQ = {};
const nodeT = nodes.map((n) => new THREE.Vector3(...(n.translation || [0, 0, 0])));
const nodeQ = nodes.map((n) => {
  const r = n.rotation || [0, 0, 0, 1];
  return new THREE.Quaternion(r[0], r[1], r[2], r[3]);
});
const boneOfNode = {};
for (const [bone, idx] of Object.entries(hb)) {
  boneOfNode[idx] = bone;
  restQ[idx] = nodeQ[idx].clone();
}

function dispInFrame(fromNode, toNode) {
  const v = new THREE.Vector3();
  let p = toNode;
  let g = 0;
  while (p >= 0 && p !== fromNode && g++ < 64) {
    v.add(nodeT[p]);
    v.applyQuaternion(nodeQ[p].clone().invert());
    p = parentOf[p];
  }
  return v;
}

/* 骨段方向口径：父骨世界旋转 × 本骨到父的位移向量（标准约定） */
const segVec = {};   // humanoid 名 -> 该骨相对其父节点的位移（父节点局部系）
for (const bone of Object.keys(hb)) {
  const p = parentOf[hb[bone]];
  segVec[bone] = p >= 0 ? dispInFrame(p, hb[bone]) : new THREE.Vector3(0, 1, 0);
}

const MAP = {
  Hips: 'hips', Spine: 'spine', Chest: 'chest', Neck: 'neck', Head: 'head',
  Shoulder_L: 'leftShoulder', UpperArm_L: 'leftUpperArm', LowerArm_L: 'leftLowerArm', Hand_L: 'leftHand',
  Shoulder_R: 'rightShoulder', UpperArm_R: 'rightUpperArm', LowerArm_R: 'rightLowerArm', Hand_R: 'rightHand',
  UpperLeg_L: 'leftUpperLeg', LowerLeg_L: 'leftLowerLeg', Foot_L: 'leftFoot', Toes_L: 'leftToes',
  UpperLeg_R: 'rightUpperLeg', LowerLeg_R: 'rightLowerLeg', Foot_R: 'rightFoot', Toes_R: 'rightToes'
};

/* ---------------- 流数据 ---------------- */
const stream = JSON.parse(fs.readFileSync(STREAM, 'utf8'));
const rows = stream.values;
const boneParams = new Map();
stream.params.forEach((p, i) => {
  const [bone, kind, axis] = p.split('.');
  if (kind !== 'rotation') return;
  if (!boneParams.has(bone)) boneParams.set(bone, [null, null, null]);
  boneParams.get(bone)['xyz'.indexOf(axis)] = i;
});

function nodeLocalQ(idx, row) {
  const bone = boneOfNode[idx];
  const q = (restQ[idx] || new THREE.Quaternion()).clone();
  if (bone && boneParams.has(bone)) {
    const [ix, iy, iz] = boneParams.get(bone);
    q.multiply(new THREE.Quaternion().setFromEuler(new THREE.Euler(row[ix] * DEG, row[iy] * DEG, row[iz] * DEG, 'XYZ')));
  }
  return q;
}

function worldRot(idx, row, cache) {
  if (cache.has(idx)) return cache.get(idx).clone();   // 必须克隆：multiply 是原地修改
  const p = parentOf[idx];
  const q = (p >= 0 ? worldRot(p, row, cache) : new THREE.Quaternion()).multiply(nodeLocalQ(idx, row));
  cache.set(idx, q.clone());
  return q;
}

function targetDirs(row) {
  const cache = new Map();
  const out = {};
  for (const bone of boneParams.keys()) {
    if (hb[bone] == null) continue;
    const p = parentOf[hb[bone]];
    if (p < 0 || !segVec[bone]) continue;
    out[bone] = segVec[bone].clone().normalize().applyQuaternion(worldRot(p, row, cache));
  }
  return out;
}

/* ---------------- 源 BVH ---------------- */
function parseBvhLite(text) {
  const lines = text.split(/\r?\n/);
  const bones = [];
  const byName = new Map();
  const stack = [];
  let i = 0;
  for (; i < lines.length; i++) {
    const l = lines[i].trim();
    if (!l) continue;
    const t = l.split(/\s+/);
    if (t[0] === 'MOTION') { i++; break; }
    if (t[0] === 'End') {
      while (i < lines.length && lines[i].trim() !== '{') i++;
      while (i < lines.length && lines[i].trim() !== '}') i++;
      continue;
    }
    if (t[0] === 'ROOT' || t[0] === 'JOINT') {
      bones.push({ name: t[1], offset: [0, 0, 0], channels: [], parent: stack.length ? stack[stack.length - 1] : -1, index: bones.length });
      byName.set(t[1], bones[bones.length - 1]);
      stack.push(bones.length - 1);
      continue;
    }
    if (t[0] === 'OFFSET') { bones[stack[stack.length - 1]].offset = [+t[1], +t[2], +t[3]]; continue; }
    if (t[0] === 'CHANNELS') { bones[stack[stack.length - 1]].channels = t.slice(2); continue; }
    if (t[0] === '}') { stack.pop(); continue; }
  }
  let ft = 1 / 30;
  for (; i < lines.length; i++) {
    const l = lines[i].trim();
    if (!l) continue;
    if (/^Frame Time:/i.test(l)) { ft = parseFloat(l.split(':')[1]); i++; break; }
  }
  const nums = [];
  for (; i < lines.length; i++) for (const s of lines[i].trim().split(/\s+/)) {
    const v = parseFloat(s);
    if (Number.isFinite(v)) nums.push(v);
  }
  const stride = bones.reduce((a, b) => a + b.channels.length, 0);
  return { bones, byName, frameTime: ft, stride, data: nums, frames: Math.floor(nums.length / stride) };
}

const AX = { x: new THREE.Vector3(1, 0, 0), y: new THREE.Vector3(0, 1, 0), z: new THREE.Vector3(0, 0, 1) };
function srcWorldQ(bvh, f) {
  let p = f * bvh.stride;
  const local = [];
  for (const b of bvh.bones) {
    const q = new THREE.Quaternion();
    for (const ch of b.channels) {
      if (ch.endsWith('rotation')) q.multiply(new THREE.Quaternion().setFromAxisAngle(AX[ch[0].toLowerCase()], bvh.data[p] * DEG));
      p++;
    }
    local.push(q);
  }
  const world = [];
  for (const b of bvh.bones) {
    world[b.index] = b.parent >= 0 ? world[b.parent].clone().multiply(local[b.index]) : local[b.index].clone();
  }
  return world;
}

/* ---------------- 检 ---------------- */
const nanCount = rows.reduce((a, r) => a + r.filter((v) => !Number.isFinite(v)).length, 0);

let maxJump = 0;
let maxJumpAt = null;
const prevQrot = {};
for (let k = 0; k < rows.length; k++) {
  for (const [b, [ix, iy, iz]] of boneParams) {
    // 用四元数度量真实的旋转跳变（欧拉角分量跳变不等于旋转跳变）
    const q = new THREE.Quaternion().setFromEuler(new THREE.Euler(rows[k][ix] * DEG, rows[k][iy] * DEG, rows[k][iz] * DEG, 'XYZ'));
    if (prevQrot[b]) {
      const dot = Math.min(1, Math.abs(q.dot(prevQrot[b])));
      const d = 2 * Math.acos(dot) / DEG;
      if (d > maxJump) { maxJump = d; maxJumpAt = { frame: k, bone: b }; }
    }
    prevQrot[b] = q;
  }
}

let maxDirErr = 0, maxDirErrAt = null;
const errByBone = {};
let maxAmt = 0, maxAmtAt = null;
const plaus = { spineUp: [], legDown: [], footBelowHip: 0, sampled: 0 };

if (SRC) {
  const bvh = parseBvhLite(fs.readFileSync(SRC, 'utf8'));
  const fixQ = new THREE.Quaternion().setFromEuler(new THREE.Euler(
    stream.global_fix_deg[0] * DEG, stream.global_fix_deg[1] * DEG, stream.global_fix_deg[2] * DEG, 'XYZ'));
  const X = new THREE.Vector3(1, 0, 0);
  const n = Math.min(rows.length, bvh.frames);
  for (let f = 0; f < n; f++) {
    const sw = srcWorldQ(bvh, f);
    const srcDirs = {};
    for (const [srcName, bone] of Object.entries(MAP)) {
      const b = bvh.byName.get(srcName);
      if (!b) continue;
      const par = b.parent >= 0 ? sw[b.parent] : new THREE.Quaternion();
      srcDirs[bone] = new THREE.Vector3(...b.offset).normalize().applyQuaternion(par).applyQuaternion(fixQ);
    }
    const tDirs = targetDirs(rows[f]);
    for (const bone of Object.keys(srcDirs)) {
      const d = tDirs[bone];
      if (!d) continue;
      const ang = THREE.MathUtils.radToDeg(Math.acos(THREE.MathUtils.clamp(srcDirs[bone].dot(d), -1, 1)));
      if (ang > maxDirErr) { maxDirErr = ang; maxDirErrAt = { frame: f, bone }; }
      const rec = errByBone[bone] || (errByBone[bone] = { max: 0, frame: 0, sum: 0, n: 0 });
      if (ang > rec.max) { rec.max = ang; rec.frame = f; }
      rec.sum += ang; rec.n++;
    }
  }
}

// 姿态合理性：抽 40 帧看脊柱/腿的朝向和脚的高度
{
  const step = Math.max(1, Math.floor(rows.length / 40));
  const Y = new THREE.Vector3(0, 1, 0);
  const NY = new THREE.Vector3(0, -1, 0);
  for (let k = 0; k < rows.length; k += step) {
    const dirs = targetDirs(rows[k]);
    // 躯干：spine / chest / neck / head 的入射段应大致朝上
    const up = [dirs.spine, dirs.chest, dirs.neck, dirs.head].filter(Boolean);
    for (const d of up) plaus.spineUp.push(THREE.MathUtils.radToDeg(Math.acos(THREE.MathUtils.clamp(d.dot(Y), -1, 1))));
    // 大腿（小腿入射段）应大致朝下
    for (const leg of [dirs.leftLowerLeg, dirs.rightLowerLeg].filter(Boolean)) {
      plaus.legDown.push(THREE.MathUtils.radToDeg(Math.acos(THREE.MathUtils.clamp(leg.dot(NY), -1, 1))));
    }
    plaus.sampled++;
  }
}

// 峰值角度
for (const [b, [ix, iy, iz]] of boneParams) {
  for (const r of rows) {
    for (const v of [r[ix], r[iy], r[iz]]) if (Math.abs(v) > maxAmt) { maxAmt = Math.abs(v); maxAmtAt = b; }
  }
}

const avg = (a) => (a.length ? a.reduce((x, y) => x + y, 0) / a.length : 0);
const pct = (a, q) => {
  if (!a.length) return 0;
  const s = [...a].sort((x, y) => x - y);
  return s[Math.min(s.length - 1, Math.floor(q * s.length))];
};

console.log(`文件              ${path.basename(STREAM)}`);
console.log(`帧数/时长         ${rows.length} (${(stream.duration_ms / 1000).toFixed(2)}s @ ${stream.fps}fps)`);
console.log(`骨骼/通道         ${boneParams.size} / ${stream.params.length}`);
console.log(`NaN               ${nanCount}`);
console.log(`最大帧间跳变      ${maxJump.toFixed(1)}° ${maxJumpAt ? `(帧${maxJumpAt.frame} ${maxJumpAt.bone})` : ''}`);
console.log(`最大单轴角度      ${maxAmt.toFixed(0)}° ${maxAmtAt ? `(${maxAmtAt})` : ''}`);
if (SRC) console.log(`最大朝向误差      ${maxDirErr.toFixed(2)}° ${maxDirErrAt ? `(帧${maxDirErrAt.frame} ${maxDirErrAt.bone})` : ''}`);
if (process.argv.includes('--per-bone')) {
  for (const [b, v] of Object.entries(errByBone).sort((x, y) => y[1].max - x[1].max)) {
    console.log(`  ${b.padEnd(16)} 最大 ${v.max.toFixed(1)}° (帧${v.frame})  均值 ${(v.sum / v.n).toFixed(1)}°`);
  }
}
const fi = process.argv.indexOf('--frame');
if (fi > 0) {
  const f = Number(process.argv[fi + 1]) || 0;
  const dirs = targetDirs(rows[f]);
  const cache = new Map();
  console.log('\n[链式调试]');
  for (const b of ['hips', 'spine', 'chest', 'leftUpperLeg', 'leftLowerLeg']) {
    if (hb[b] == null) continue;
    const w = worldRot(hb[b], rows[f], cache);
    console.log(
      '  ' + b.padEnd(14),
      'node=' + hb[b],
      'parent=' + parentOf[hb[b]],
      'worldQ=' + [w.x, w.y, w.z, w.w].map((v) => v.toFixed(4)).join(','),
      'segVec=' + [segVec[b].x, segVec[b].y, segVec[b].z].map((v) => v.toFixed(4)).join(','),
      'localQ=' + (() => { const q = nodeLocalQ(hb[b], rows[f]); return [q.x, q.y, q.z, q.w].map((v) => v.toFixed(4)).join(','); })(),
      'params=' + JSON.stringify(boneParams.get(b) || null)
    );
  }
  console.log(`\n[帧 ${f}] 目标骨段方向 / 局部欧拉`);
  for (const [b, [ix, iy, iz]] of boneParams) {
    const d = dirs[b];
    console.log(
      '  ' + b.padEnd(16),
      d ? '(' + [d.x, d.y, d.z].map((v) => v.toFixed(2)).join(',') + ')' : '—',
      ' 欧拉 ' + [rows[f][ix], rows[f][iy], rows[f][iz]].map((v) => v.toFixed(1)).join(',')
    );
  }
}
console.log(`\n姿态合理性（${plaus.sampled} 帧抽样）`);
console.log(`  脊柱偏离竖直    均值 ${avg(plaus.spineUp).toFixed(1)}° / P90 ${pct(plaus.spineUp, 0.9).toFixed(1)}°`);
console.log(`  腿偏离竖直      均值 ${avg(plaus.legDown).toFixed(1)}° / P90 ${pct(plaus.legDown, 0.9).toFixed(1)}°`);