/* 藏身姿态的腿：小腿/大腿角度搜索
 *   - 腿绕 Z 反向抵消髋的 roll（腿保持竖直、脚掌水平）
 *   - 再给每条腿找 (upperX, kneeX)，让脚骨回到静止高度、且尽量不前后滑
 * 用法：node tools/_peek_legs2.mjs */
import fs from 'node:fs';
import * as THREE from 'three';
import { GLTFLoader } from 'three/examples/jsm/loaders/GLTFLoader.js';
import { VRMLoaderPlugin } from '@pixiv/three-vrm';

const MODEL = 'E:/vrm模型/涂山小玉1.02.vrm';
function stripImages(buf) {
  let off = 12; const chunks = [];
  while (off < buf.length) { const len = buf.readUInt32LE(off), type = buf.readUInt32LE(off + 4); chunks.push({ type, data: buf.subarray(off + 8, off + 8 + len) }); off += 8 + len; }
  const jc = chunks.find((c) => c.type === 0x4e4f534a);
  const gltf = JSON.parse(jc.data.toString('utf8'));
  delete gltf.images; delete gltf.textures; delete gltf.samplers;
  for (const m of gltf.materials || []) {
    for (const k of Object.keys(m)) if (k.toLowerCase().includes('texture')) delete m[k];
    if (m.pbrMetallicRoughness) for (const k of Object.keys(m.pbrMetallicRoughness)) if (k.toLowerCase().includes('texture')) delete m.pbrMetallicRoughness[k];
    if (m.extensions) for (const e of Object.values(m.extensions)) {
      if (!e || typeof e !== 'object') continue;
      for (const k of Object.keys(e)) if (k.toLowerCase().includes('texture')) delete e[k];
    }
  }
  const jb = Buffer.from(JSON.stringify(gltf), 'utf8'); const pad = (4 - (jb.length % 4)) % 4;
  const jp = Buffer.concat([jb, Buffer.alloc(pad, 0x20)]);
  const rest = chunks.filter((c) => c.type !== 0x4e4f534a);
  const parts = [Buffer.alloc(12)];
  const total = 12 + 8 + jp.length + rest.reduce((s, c) => s + 8 + c.data.length, 0);
  parts[0].writeUInt32LE(0x46546c67, 0); parts[0].writeUInt32LE(2, 4); parts[0].writeUInt32LE(total, 8);
  const jh = Buffer.alloc(8); jh.writeUInt32LE(jp.length, 0); jh.writeUInt32LE(0x4e4f534a, 4); parts.push(jh, jp);
  for (const c of rest) { const h = Buffer.alloc(8); h.writeUInt32LE(c.data.length, 0); h.writeUInt32LE(c.type, 4); parts.push(h, c.data); }
  return Buffer.concat(parts);
}
const KEYS = ['hips', 'spine', 'chest', 'neck', 'head', 'leftUpperLeg', 'leftLowerLeg', 'leftFoot', 'rightUpperLeg', 'rightLowerLeg', 'rightFoot'];
const buf = stripImages(fs.readFileSync(MODEL));
const loader = new GLTFLoader(); loader.register((p) => new VRMLoaderPlugin(p));
const gltf = await loader.parseAsync(buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength), '');
const vrm = gltf.userData.vrm;
const NORM = new Map(), REST = new Map();
for (const k of KEYS) { const n = vrm.humanoid.getNormalizedBoneNode(k); if (n) { NORM.set(k, n); REST.set(k, n.quaternion.clone()); } }
const scene = new THREE.Scene(); scene.add(vrm.scene);
const deg = (d) => THREE.MathUtils.degToRad(d);
const q3 = (x, y, z) => new THREE.Quaternion().setFromEuler(new THREE.Euler(deg(x), deg(y), deg(z), 'XYZ'));
const V = (k) => NORM.get(k).getWorldPosition(new THREE.Vector3());
const reset = () => { for (const [k, n] of NORM) n.quaternion.copy(REST.get(k)); scene.updateMatrixWorld(true); };
reset();
const RF_L = V('leftFoot').clone(), RF_R = V('rightFoot').clone();
const GY = RF_L.y;
console.log('静止脚骨 y =', GY.toFixed(3), ' L', RF_L.toArray().map((n) => +n.toFixed(3)), ' R', RF_R.toArray().map((n) => +n.toFixed(3)));

function build(roll, legs) {
  reset();
  const set = (k, x, y, z) => { const n = NORM.get(k); if (n) n.quaternion.copy(REST.get(k)).multiply(q3(x, y, z)); };
  set('hips', 0, 0, roll * 0.46);
  set('spine', 0, 0, roll * 0.21);
  set('chest', 0, 0, roll * 0.17);
  set('neck', 0, 0, roll * 0.10);
  set('head', 3, 0, roll * 0.06);
  const hr = roll * 0.46;
  for (const side of ['left', 'right']) {
    const [ux, kx, fz] = legs[side];
    set(side + 'UpperLeg', ux, 0, -hr);
    set(side + 'LowerLeg', kx, 0, 0);
    set(side + 'Foot', fz, 0, 0);   // 脚掌回平（Z 已在腿根抵消）
  }
  scene.updateMatrixWorld(true);
}

/* 对每条腿独立搜索：脚骨 y → 静止高度，惩罚前后位移 */
function solve(roll, side, kneeMin, kneeMax) {
  const ref = side === 'left' ? RF_L : RF_R;
  let best = null;
  for (let kx = kneeMin; kx <= kneeMax; kx += 1) {
    for (let ux = -30; ux <= 20; ux += 0.5) {
      const legs = { left: [0, 0, 0], right: [0, 0, 0] };
      legs[side] = [ux, kx, 0];
      build(roll, legs);
      const f = V(side + 'Foot');
      const ey = Math.abs(f.y - GY) * 1000;          // mm
      const ez = Math.abs(f.z - ref.z) * 400;        // 前后滑：4 倍权重
      const score = ey + ez;
      if (!best || score < best.score) best = { side, ux, kx, y: f.y, z: f.z, dy: (f.y - GY) * 100, dz: (f.z - ref.z) * 100, score };
    }
  }
  return best;
}

for (const roll of [-38, 38]) {
  console.log('\n=== roll ' + roll + ' ===');
  for (const side of ['left', 'right']) {
    const b = solve(roll, side, 0, 26);
    console.log(side.padEnd(5), 'upperX', b.ux.toFixed(1), 'kneeX', b.kx,
      '→ dy', b.dy.toFixed(1) + 'cm', 'dz', b.dz.toFixed(1) + 'cm');
  }
  const legs = {};
  for (const side of ['left', 'right']) { const b = solve(roll, side, 0, 26); legs[side] = [b.ux, b.kx, 0]; }
  build(roll, legs);
  const l = V('leftFoot'), r = V('rightFoot');
  console.log('  合成后 L y', l.y.toFixed(3), ' R y', r.y.toFixed(3), ' 目标', GY.toFixed(3));
}

/* 不用搜索、直接用「一条腿伸直、另一条微弯」的经验值，看差多少 */
/* 最终公式验证：near 腿微屈、腿根 Z 反向抵消髋倾斜、脚掌回平 */
console.log('\n=== 最终公式（hw=1）===');
for (const total of [48, -48]) {
  const hr = total * 0.46;
  const near = total > 0 ? 'right' : 'left';     // side>0 → total>0 → 近腿是右腿
  const tilt = -13.5, bend = 26;
  build(total, {
    left: [near === 'left' ? tilt : 0, near === 'left' ? bend : 0, near === 'left' ? (-tilt - bend) : 0],
    right: [near === 'right' ? tilt : 0, near === 'right' ? bend : 0, near === 'right' ? (-tilt - bend) : 0]
  });
  const l = V('leftFoot'), r = V('rightFoot'), lk = V('leftLowerLeg'), rk = V('rightLowerLeg');
  console.log('total', String(total).padStart(3), ' 近腿', near,
    ' L y', l.y.toFixed(3), ' R y', r.y.toFixed(3),
    ' 高低差', ((l.y - r.y) * 100).toFixed(1) + 'cm',
    ' 膝高 L', lk.y.toFixed(3), 'R', rk.y.toFixed(3),
    ' 脚前后 L', (l.z - RF_L.z).toFixed(3), 'R', (r.z - RF_R.z).toFixed(3));
}

console.log('\n=== 经验值检查（roll 38）===');
for (const cfg of [
  { name: '近腿弯10 远腿直', left: [6, 10, 0], right: [-2, 0, 0] },
  { name: '近腿弯14 远腿直', left: [9, 14, 0], right: [-2, 0, 0] },
  { name: '两腿都略弯', left: [5, 9, 0], right: [1, 5, 0] }
]) {
  build(38, { left: cfg.left, right: cfg.right });
  const l = V('leftFoot'), r = V('rightFoot');
  console.log(cfg.name.padEnd(16), 'L y', l.y.toFixed(3), ' R y', r.y.toFixed(3), ' 与地面差 L', ((l.y - GY) * 100).toFixed(1) + 'cm', 'R', ((r.y - GY) * 100).toFixed(1) + 'cm');
}