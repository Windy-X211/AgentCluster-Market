// bvh2src.mjs —— 把 BVH 转成「模型无关」的动作文件（srcquat 格式）
//
//   node tools/bvh2src.mjs --dir "E:\3d-animations\bvh" --out "E:\3d-animations\bvh_src"
//   node tools/bvh2src.mjs --in "E:\3d-animations\bvh\walk_normal.bvh" --out "..."
//
// 与旧的 bvh2stream.mjs 的区别：
//   旧：把目标模型的轴向修正 K、静息朝向、目标父子链全部烘进帧数据 → 换模型必须重生成。
//   新：只存「源骨架自己的逐帧局部旋转」+ 骨段长度方向 + 一个与模型无关的竖直修正。
//       目标模型的 K / 静息旋转 / 父子链在渲染端按当前 VRM 现算（renderer/retarget.js），
//       所以同一份动作文件可以喂给任意 VRM，不用重跑转换。
//
// 输出字段：
//   bones[]   目标 humanoid 骨名（父在前）
//   parent[]  在 bones 内的父索引（-1 = 根）
//   offset[]  该骨在父骨局部系中的静态位移（骨段方向来源）
//   child[]   该骨的首选子骨索引（-1 = 叶骨）
//   local[]   每帧 × 每骨的四元数：S_world(父)⁻¹ · S_world(本骨)，根骨直接是 S_world
//   fix       全局竖直修正四元数（只由 BVH 自身的腿/肩方向算出，与模型无关）

import fs from 'node:fs';
import path from 'node:path';
import * as THREE from 'three';

/* ------------------------------------------------------------------ 参数 */
const argv = process.argv.slice(2);
const arg = (k, d) => {
  const i = argv.indexOf('--' + k);
  if (i < 0) return d;
  const v = argv[i + 1];
  return v == null || v.startsWith('--') ? true : v;
};

const SRCDIR = arg('dir', null);
const SRCFILE = arg('in', null);
const OUTDIR = arg('out', 'E:\\3d-animations\\bvh_src');
const ONLY = arg('only', null);
const FPS = Number(arg('fps', 0)) || 0;
const STEP = Number(arg('step', 1)) || 1;

/* BVH 骨名 → VRM humanoid 骨名（与渲染端一致） */
const BONE_MAP = {
  Hips: 'hips',
  Spine: 'spine',
  Chest: 'chest',
  Neck: 'neck',
  Head: 'head',
  Shoulder_L: 'leftShoulder', UpperArm_L: 'leftUpperArm', LowerArm_L: 'leftLowerArm', Hand_L: 'leftHand',
  Shoulder_R: 'rightShoulder', UpperArm_R: 'rightUpperArm', LowerArm_R: 'rightLowerArm', Hand_R: 'rightHand',
  UpperLeg_L: 'leftUpperLeg', LowerLeg_L: 'leftLowerLeg', Foot_L: 'leftFoot', Toes_L: 'leftToes',
  UpperLeg_R: 'rightUpperLeg', LowerLeg_R: 'rightLowerLeg', Foot_R: 'rightFoot', Toes_R: 'rightToes'
};

/* 首选子骨：只用来取「骨段方向」，和旧的转换器保持一致 */
const CHILD = {
  hips: 'spine', spine: 'chest', chest: 'neck', neck: 'head',
  leftShoulder: 'leftUpperArm', rightShoulder: 'rightUpperArm',
  leftUpperArm: 'leftLowerArm', rightUpperArm: 'rightLowerArm',
  leftLowerArm: 'leftHand', rightLowerArm: 'rightHand',
  leftUpperLeg: 'leftLowerLeg', rightUpperLeg: 'rightLowerLeg',
  leftLowerLeg: 'leftFoot', rightLowerLeg: 'rightFoot',
  leftFoot: 'leftToes', rightFoot: 'rightToes'
};

/* ============================================================ BVH 解析 */
function parseBvh(text) {
  const lines = text.split(/\r?\n/);
  const bones = [];
  const byName = new Map();
  const stack = [];
  let i = 0;

  for (; i < lines.length; i++) {
    const line = lines[i].trim();
    if (!line) continue;
    const t = line.split(/\s+/);
    const head = t[0].toUpperCase();

    if (head === 'MOTION') { i++; break; }

    if (t[0] === 'End' || head === 'ENDSITE' || (head === 'END' && (t[1] || '').toUpperCase() === 'SITE')) {
      while (i < lines.length && lines[i].trim() !== '{') i++;
      while (i < lines.length && lines[i].trim() !== '}') i++;
      continue;
    }

    if (t[0] === 'ROOT' || t[0] === 'JOINT') {
      const b = {
        name: t[1], offset: [0, 0, 0], channels: [],
        parent: stack.length ? stack[stack.length - 1] : -1,
        index: bones.length
      };
      bones.push(b);
      byName.set(b.name, b);
      stack.push(b.index);
      continue;
    }

    if (t[0] === '{') continue;

    if (t[0] === 'OFFSET') {
      bones[stack[stack.length - 1]].offset = [+t[1], +t[2], +t[3]];
      continue;
    }

    if (t[0] === 'CHANNELS') {
      bones[stack[stack.length - 1]].channels = t.slice(2);
      continue;
    }

    if (t[0] === '}') { stack.pop(); continue; }
  }

  let frameTime = 1 / 30;
  for (; i < lines.length; i++) {
    const line = lines[i].trim();
    if (!line) continue;
    if (/^Frame Time:/i.test(line)) { frameTime = parseFloat(line.split(':')[1]); i++; break; }
  }

  const nums = [];
  for (; i < lines.length; i++) {
    const line = lines[i].trim();
    if (!line) continue;
    for (const s of line.split(/\s+/)) {
      const v = parseFloat(s);
      if (Number.isFinite(v)) nums.push(v);
    }
  }

  const stride = bones.reduce((a, b) => a + b.channels.length, 0);
  const total = stride ? Math.floor(nums.length / stride) : 0;
  return { bones, byName, frameTime, stride, data: nums, frames: total };
}

/* ============================================================ 源世界旋转 */
const AXIS = { x: new THREE.Vector3(1, 0, 0), y: new THREE.Vector3(0, 1, 0), z: new THREE.Vector3(0, 0, 1) };
const _tq = new THREE.Quaternion();
const DEG = Math.PI / 180;

function localQuats(bvh, frameIdx) {
  const base = frameIdx * bvh.stride;
  const out = [];
  let p = base;
  for (const b of bvh.bones) {
    const q = new THREE.Quaternion();
    for (const ch of b.channels) {
      if (ch.endsWith('rotation')) {
        _tq.setFromAxisAngle(AXIS[ch[0].toLowerCase()], bvh.data[p] * DEG);
        q.multiply(_tq);
      }
      p++;
    }
    out.push(q);
  }
  return out;
}

function worldQuats(bvh, local) {
  const world = new Array(bvh.bones.length);
  for (const b of bvh.bones) {
    const par = b.parent >= 0 ? world[b.parent] : null;
    world[b.index] = par ? par.clone().multiply(local[b.index]) : local[b.index].clone();
  }
  return world;
}

/* ============================================================ 全局竖直修正 */
/* 用双小腿方向求「上」：只把整体怼正到竖直，不校正朝向（转身是动作本身的一部分） */
function computeGlobalFix(bvh) {
  const need = ['LowerLeg_L', 'LowerLeg_R'];
  for (const n of need) if (!bvh.byName.has(n)) return new THREE.Quaternion();

  const upAcc = new THREE.Vector3();
  const frames = Math.min(bvh.frames, 240);
  for (let f = 0; f < frames; f++) {
    const world = worldQuats(bvh, localQuats(bvh, f));
    const segDir = (name) => {
      const b = bvh.byName.get(name);
      const p = b.parent >= 0 ? world[b.parent] : new THREE.Quaternion();
      return new THREE.Vector3(...b.offset).normalize().applyQuaternion(p);
    };
    const up = segDir('LowerLeg_L').add(segDir('LowerLeg_R')).multiplyScalar(-0.5);
    if (up.lengthSq() < 1e-8) continue;
    up.normalize();
    upAcc.add(up);
  }
  if (upAcc.lengthSq() < 1e-8) return new THREE.Quaternion();
  return new THREE.Quaternion().setFromUnitVectors(upAcc.normalize(), new THREE.Vector3(0, 1, 0)).normalize();
}

/* ============================================================ 单文件转换 */
function convert(srcFile) {
  const bvh = parseBvh(fs.readFileSync(srcFile, 'utf8'));
  if (!bvh.frames) throw new Error('没有可用帧数据');
  const fix = computeGlobalFix(bvh);

  /* 映射骨 + 最近映射祖先 */
  const mapped = bvh.bones.filter((b) => BONE_MAP[b.name]);
  if (!mapped.length) throw new Error('没有任何骨骼能映射到 VRM humanoid');

  const mappedIdx = new Set(mapped.map((b) => b.index));
  const nearestMapped = (bone) => {
    let p = bone.parent;
    let guard = 0;
    while (p >= 0 && guard++ < 64) {
      if (mappedIdx.has(p)) return p;
      p = bvh.bones[p].parent;
    }
    return -1;
  };

  /* 拓扑序：根('hips') 在前，子骨递归 */
  const byMapName = new Map(mapped.map((b) => [b.name, b]));
  const parentOf = new Map();
  for (const b of mapped) parentOf.set(b.name, nearestMapped(b));

  const order = [];
  const seen = new Set();
  const walk = (bone) => {
    if (!bone || seen.has(bone.name)) return;
    seen.add(bone.name);
    order.push(bone);
    for (const c of mapped) if (parentOf.get(c.name) === bone.index) walk(c);
  };
  walk(byMapName.get('Hips') || mapped[0]);
  for (const b of mapped) walk(b);          // 兜底：漏掉的子树
  if (!order.length) throw new Error('骨骼树为空');

  const idxInOrder = new Map(order.map((b, i) => [b.index, i]));

  /* 每骨：父索引、静态位移、首选子骨 */
  const names = order.map((b) => BONE_MAP[b.name]);
  const parent = order.map((b) => {
    const p = parentOf.get(b.name);
    return p >= 0 ? idxInOrder.get(p) : -1;
  });
  const offset = order.map((b) => {
    const v = new THREE.Vector3(...b.offset);
    return [v.x, v.y, v.z];
  });
  const child = names.map((n) => {
    const c = CHILD[n];
    if (!c) return -1;
    const i = names.indexOf(c);
    return i;
  });

  /* 帧率与抽帧（与旧脚本同规则） */
  const srcFps = bvh.frameTime > 0 ? 1 / bvh.frameTime : 30;
  const keepFps = FPS || srcFps;
  const ratio = keepFps / srcFps;
  const pickIdx = [];
  if (Math.abs(ratio - 1) < 1e-3) {
    for (let f = 0; f < bvh.frames; f += STEP) pickIdx.push(f);
  } else {
    const n = Math.floor((bvh.frames - 1) * ratio) + 1;
    for (let k = 0; k < n; k++) pickIdx.push(Math.min(bvh.frames - 1, Math.round(k / ratio)));
  }

  /* 逐帧：把源世界旋转压成「相对最近映射祖先」的局部量 */
  const local = [];
  const prev = new Array(order.length).fill(null);
  for (const f of pickIdx) {
    const world = worldQuats(bvh, localQuats(bvh, f));
    const row = [];
    for (let i = 0; i < order.length; i++) {
      const p = parent[i];
      const q = p >= 0 ? world[order[p].index].clone().invert().multiply(world[order[i].index]) : world[order[i].index].clone();
      q.normalize();
      // 半球连续化：同一旋转取更接近上一帧的表示，播放端 slerp 不会绕远路
      const pq = prev[i];
      if (pq && q.dot(pq) < 0) q.set(-q.x, -q.y, -q.z, -q.w);
      prev[i] = q.clone();
      row.push(+q.x.toFixed(6), +q.y.toFixed(6), +q.z.toFixed(6), +q.w.toFixed(6));
    }
    local.push(row);
  }

  const fixArr = [+fix.x.toFixed(6), +fix.y.toFixed(6), +fix.z.toFixed(6), +fix.w.toFixed(6)];
  const fixEuler = new THREE.Euler().setFromQuaternion(fix, 'XYZ');

  return {
    format: 'srcquat',
    ver: 1,
    name: path.basename(srcFile, '.bvh'),
    source: srcFile,
    fps: +keepFps.toFixed(3),
    interval_ms: +(1000 / keepFps).toFixed(3),
    frame_count: local.length,
    duration_ms: Math.round((local.length * 1000) / keepFps),
    fix: fixArr,
    fix_deg: [fixEuler.x / DEG, fixEuler.y / DEG, fixEuler.z / DEG].map((v) => +v.toFixed(2)),
    bones: names,
    parent,
    offset,
    child,
    local
  };
}

/* ============================================================ 主流程 */
function listSources() {
  if (SRCFILE) return [SRCFILE];
  if (!SRCDIR) throw new Error('需要 --in <file.bvh> 或 --dir <目录>');
  let files = fs.readdirSync(SRCDIR).filter((f) => f.toLowerCase().endsWith('.bvh')).map((f) => path.join(SRCDIR, f));
  if (ONLY) {
    const want = String(ONLY).split(',').map((s) => s.trim().toLowerCase());
    files = files.filter((f) => want.some((w) => path.basename(f, '.bvh').toLowerCase().includes(w)));
  }
  return files.sort();
}

fs.mkdirSync(OUTDIR, { recursive: true });
let ok = 0, fail = 0;
for (const f of listSources()) {
  const t0 = Date.now();
  try {
    const json = convert(f);
    const out = path.join(OUTDIR, json.name + '.json');
    fs.writeFileSync(out, JSON.stringify(json));
    const size = (fs.statSync(out).size / 1024).toFixed(0);
    console.log(
      `✓ ${json.name.padEnd(28)} ${String(json.frame_count).padStart(5)}帧 ` +
      `${(json.duration_ms / 1000).toFixed(1).padStart(6)}s  ${String(json.bones.length).padStart(2)}骨 ` +
      `${String(size).padStart(5)}KB  fix=(${json.fix_deg.map((v) => v.toFixed(1) + '°').join(',')})  ${Date.now() - t0}ms`
    );
    ok++;
  } catch (e) {
    console.log(`✗ ${path.basename(f)}  ${e.message}`);
    fail++;
  }
}
console.log(`\n完成 ${ok} 个，失败 ${fail} 个 → ${OUTDIR}`);