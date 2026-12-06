/* 藏身姿态：脚底是否着地（脚骨 y 是否还在静止姿势的同一水平线上），以及两侧脚的 x 摆位。
 * 用法：node tools/_peek_feet.mjs
 * 输出：静止 / 现版歪身 / 腿部反向补偿后 三种情况下 leftFoot、rightFoot 的世界坐标。 */
import fs from 'node:fs';
import * as THREE from 'three';
import { GLTFLoader } from 'three/examples/jsm/loaders/GLTFLoader.js';
import { VRMLoaderPlugin } from '@pixiv/three-vrm';

const MODEL = 'E:/vrm模型/涂山小玉1.02.vrm';

function stripImages(buf) {
  let off = 12;
  const chunks = [];
  while (off < buf.length) {
    const len = buf.readUInt32LE(off), type = buf.readUInt32LE(off + 4);
    chunks.push({ type, data: buf.subarray(off + 8, off + 8 + len) });
    off += 8 + len;
  }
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
  const jb = Buffer.from(JSON.stringify(gltf), 'utf8');
  const pad = (4 - (jb.length % 4)) % 4;
  const jp = Buffer.concat([jb, Buffer.alloc(pad, 0x20)]);
  const rest = chunks.filter((c) => c.type !== 0x4e4f534a);
  const parts = [Buffer.alloc(12)];
  const total = 12 + 8 + jp.length + rest.reduce((s, c) => s + 8 + c.data.length, 0);
  parts[0].writeUInt32LE(0x46546c67, 0); parts[0].writeUInt32LE(2, 4); parts[0].writeUInt32LE(total, 8);
  const jh = Buffer.alloc(8); jh.writeUInt32LE(jp.length, 0); jh.writeUInt32LE(0x4e4f534a, 4);
  parts.push(jh, jp);
  for (const c of rest) { const h = Buffer.alloc(8); h.writeUInt32LE(c.data.length, 0); h.writeUInt32LE(c.type, 4); parts.push(h, c.data); }
  return Buffer.concat(parts);
}

const KEYS = ['hips', 'spine', 'chest', 'neck', 'head',
  'leftUpperLeg', 'leftLowerLeg', 'leftFoot', 'rightUpperLeg', 'rightLowerLeg', 'rightFoot'];
const buf = stripImages(fs.readFileSync(MODEL));
const loader = new GLTFLoader();
loader.register((p) => new VRMLoaderPlugin(p));
const gltf = await loader.parseAsync(buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength), '');
const vrm = gltf.userData.vrm;
const NORM = new Map(), REST = new Map();
for (const k of KEYS) { const n = vrm.humanoid.getNormalizedBoneNode(k); if (n) { NORM.set(k, n); REST.set(k, n.quaternion.clone()); } }
const scene = new THREE.Scene();
scene.add(vrm.scene);
const deg = (d) => THREE.MathUtils.degToRad(d);
const q3 = (x, y, z) => new THREE.Quaternion().setFromEuler(new THREE.Euler(deg(x), deg(y), deg(z), 'XYZ'));
const V = (k) => NORM.get(k).getWorldPosition(new THREE.Vector3());

function reset() {
  for (const [k, n] of NORM) n.quaternion.copy(REST.get(k));
  scene.updateMatrixWorld(true);
}

/* 应用一组「骨骼 → (x,y,z) 角度」，顺序按传入顺序（父先子后） */
function apply(list) {
  reset();
  for (const [k, x, y, z] of list) {
    const n = NORM.get(k);
    if (!n) continue;
    n.quaternion.copy(REST.get(k)).multiply(q3(x, y, z));
  }
  scene.updateMatrixWorld(true);
}

function report(tag) {
  const lf = V('leftFoot'), rf = V('rightFoot');
  const lk = V('leftLowerLeg'), rk = V('rightLowerLeg');
  console.log(tag.padEnd(16),
    'Lfoot', [lf.x, lf.y, lf.z].map((n) => +n.toFixed(3)).join(','),
    ' Rfoot', [rf.x, rf.y, rf.z].map((n) => +n.toFixed(3)).join(','),
    ' 膝高 L/R', lk.y.toFixed(3), rk.y.toFixed(3));
}

reset(); report('静止');

/* 现版：总倾角 38°（hw=1, ow=0）按髋/脊/胸/颈/头分，腿只给几度的 X */
const total = -38;
const near = 'right';   // side>0 时靠近边线的那条腿
const cur = [
  ['hips', 0, 0, total * 0.46],
  ['spine', 0, 0, total * 0.21],
  ['chest', 0, 0, total * 0.17],
  ['neck', 0, 0, total * 0.10],
  ['head', 3, 0, total * 0.06],
  ['leftUpperLeg', -2, 0, 0], ['rightUpperLeg', 2, 0, 0],
  ['leftLowerLeg', 6, 0, 0], ['rightLowerLeg', 4, 0, 0],
  ['leftFoot', 2, 0, 0], ['rightFoot', 1, 0, 0]
];
apply(cur); report('现版'); const f0 = V('leftFoot'), f0r = V('rightFoot');

/* 反向补偿：腿绕 Z 反向抵消髋的 roll，脚掌再补一点，脚底保持水平 */
const hr = total * 0.46;
const fix = (bendNear, bendFar) => [
  ['hips', 0, 0, hr],
  ['spine', 0, 0, total * 0.21],
  ['chest', 0, 0, total * 0.17],
  ['neck', 0, 0, total * 0.10],
  ['head', 3, 0, total * 0.06],
  ['leftUpperLeg', near === 'left' ? bendNear : bendFar, 0, -hr],
  ['rightUpperLeg', near === 'right' ? bendNear : bendFar, 0, -hr],
  ['leftLowerLeg', 8, 0, -hr * 0.15],
  ['rightLowerLeg', 5, 0, -hr * 0.15],
  ['leftFoot', 3, 0, hr * 1.15],
  ['rightFoot', 2, 0, hr * 1.15]
];
apply(fix(-6, 2)); report('腿反向(-6/2)'); const f1 = V('leftFoot');
apply(fix(-10, 4)); report('腿反向(-10/4)');
console.log('脚底抬升（米）：现版 L', (f0.y - V('leftFoot').y).toFixed(3), ' 补偿后 L', (f1.y - V('leftFoot').y).toFixed(3));