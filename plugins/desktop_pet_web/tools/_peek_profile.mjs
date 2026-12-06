/* 藏身姿态：把「歪身分布」从髋挪到脊柱，看两件事
 *   ① 轮廓有没有变（头/胸/髋相对边线的像素位置）
 *   ② 骨盆倾斜变小后，两条腿的脚高差还剩多少（决定近腿要弯多少）
 * 用法：node tools/_peek_profile.mjs */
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
const KEYS = ['hips', 'spine', 'chest', 'neck', 'head', 'leftShoulder', 'rightShoulder', 'leftUpperLeg', 'leftLowerLeg', 'leftFoot', 'rightUpperLeg', 'rightLowerLeg', 'rightFoot'];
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
const GY = V('leftFoot').y;
const PPM = 260;

/* 分布候选：{髋, 脊, 胸, 颈, 头} 份额，和 = 1 */
const DISTS = {
  '现版 .46/.21/.17/.10/.06': [0.46, 0.21, 0.17, 0.10, 0.06],
  '髋 .34': [0.34, 0.30, 0.20, 0.10, 0.06],
  '髋 .24': [0.24, 0.36, 0.24, 0.10, 0.06],
  '髋 .18': [0.18, 0.38, 0.28, 0.10, 0.06],
  '髋 .12': [0.12, 0.42, 0.30, 0.10, 0.06]
};
const TOTAL = -48;   // hw=1, ow=0, side<0 时的倾角

function pose(d, legs) {
  reset();
  const set = (k, x, y, z) => { const n = NORM.get(k); if (n) n.quaternion.copy(REST.get(k)).multiply(q3(x, y, z)); };
  const [h, s, c, nk, hd] = d;
  set('hips', 0, 0, TOTAL * h);
  set('spine', 0, 0, TOTAL * s);
  set('chest', 0, 0, TOTAL * c);
  set('neck', 0, 0, TOTAL * nk);
  set('head', 3, 0, TOTAL * hd);
  const hr = TOTAL * h;
  for (const side of ['left', 'right']) {
    const L = (legs && legs[side]) || [0, 0, 0];
    set(side + 'UpperLeg', L[0], 0, -hr);
    set(side + 'LowerLeg', L[1], 0, 0);
    set(side + 'Foot', L[2], 0, 0);
  }
  scene.updateMatrixWorld(true);
}

for (const [name, d] of Object.entries(DISTS)) {
  pose(d, null);
  const hd = V('head'), ch = V('chest'), hip = V('hips');
  const edge = hd.x - 0.15;
  const px = (m) => Math.round((m - edge) * PPM);
  const lf = V('leftFoot'), rf = V('rightFoot');
  console.log(name.padEnd(26),
    '头', String(px(hd.x)).padStart(4), '胸', String(px(ch.x)).padStart(4), '髋', String(px(hip.x)).padStart(4),
    '| 脚高差', ((lf.y - rf.y) * 100).toFixed(1) + 'cm',
    'L', ((lf.y - GY) * 100).toFixed(1), 'R', ((rf.y - GY) * 100).toFixed(1));
}

/* 用「髋 .18」做最终细调：近腿（total<0 时是左腿）微屈，找弯多少能让两脚等高 */
const d18 = DISTS['髋 .18'];
console.log('\n髋 .18 的近腿（左）弯曲搜索：');
let best = null;
for (let kx = 2; kx <= 24; kx += 1) {
  for (let ux = -14; ux <= 2; ux += 0.5) {
    pose(d18, { left: [ux, kx, -(ux + kx)], right: [0, 0, 0] });
    const l = V('leftFoot'), r = V('rightFoot');
    const err = Math.abs(l.y - r.y) * 1000;   // mm
    const slide = Math.abs(l.z - V('rightFoot').z - 0.098) * 300;
    if (!best || err + slide < best.score) best = { ux, kx, dy: (l.y - r.y) * 100, z: (l.z - RFz()).toFixed(3), score: err + slide };
  }
}
function RFz() { return -0.007; }
console.log('  最佳：upperX', best.ux, 'kneeX', best.kx, '→ 左右脚高差', best.dy.toFixed(2) + 'cm', ' 近脚 z', best.z);
pose(d18, { left: [best.ux, best.kx, -(best.ux + best.kx)], right: [0, 0, 0] });
const l = V('leftFoot'), r = V('rightFoot'), lk = V('leftLowerLeg'), rk = V('rightLowerLeg');
console.log('  合成：L y', l.y.toFixed(3), ' R y', r.y.toFixed(3), ' 膝高 L', lk.y.toFixed(3), 'R', rk.y.toFixed(3));