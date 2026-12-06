/* 藏身姿势数值验证：歪身分布 → 头/肩/胸相对边线的位置；再把手 IK 到边线上 */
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

const buf = stripImages(fs.readFileSync(MODEL));
const loader = new GLTFLoader();
loader.register((p) => new VRMLoaderPlugin(p));
const gltf = await loader.parseAsync(buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength), '');
const vrm = gltf.userData.vrm;

const KEYS = ['hips', 'spine', 'chest', 'neck', 'head', 'leftShoulder', 'rightShoulder',
  'leftUpperArm', 'leftLowerArm', 'leftHand', 'rightUpperArm', 'rightLowerArm', 'rightHand',
  'leftUpperLeg', 'leftLowerLeg', 'leftFoot', 'rightUpperLeg', 'rightLowerLeg', 'rightFoot'];
const NORM = new Map(), REST = new Map();
for (const k of KEYS) { const n = vrm.humanoid.getNormalizedBoneNode(k); if (n) { NORM.set(k, n); REST.set(k, n.quaternion.clone()); } }

const scene = new THREE.Scene();
scene.add(vrm.scene);
scene.updateMatrixWorld(true);
const V = (k) => { const n = NORM.get(k); return n ? n.getWorldPosition(new THREE.Vector3()) : null; };
const deg = (d) => THREE.MathUtils.degToRad(d);
const q3 = (x, y, z) => new THREE.Quaternion().setFromEuler(new THREE.Euler(deg(x), deg(y), deg(z), 'XYZ'));

function computeArmBase(upperKey, lowerKey, side) {
  const u = NORM.get(upperKey), l = NORM.get(lowerKey);
  u.updateWorldMatrix(true, true);
  const cur = l.getWorldPosition(new THREE.Vector3()).sub(u.getWorldPosition(new THREE.Vector3())).normalize();
  const target = new THREE.Vector3(0.34 * (Math.sign(cur.x) || side), -1, 0.12).normalize();
  const delta = new THREE.Quaternion().setFromUnitVectors(cur, target);
  const pq = u.parent.getWorldQuaternion(new THREE.Quaternion());
  return u.quaternion.clone().premultiply(pq.clone().invert().multiply(delta).multiply(pq)).normalize();
}
const BASE = new Map([['left', computeArmBase('leftUpperArm', 'leftLowerArm', -1)], ['right', computeArmBase('rightUpperArm', 'rightLowerArm', 1)]]);

function applyPose(rolls) {
  for (const [k, n] of NORM) { const r = REST.get(k); if (r) n.quaternion.copy(r); }
  for (const [k, z] of Object.entries(rolls)) {
    const n = NORM.get(k), r = REST.get(k);
    if (!n || !r) continue;
    n.quaternion.copy(r).multiply(q3(0, 0, z));
  }
  for (const side of ['left', 'right']) {
    const n = NORM.get(side + 'UpperArm');
    if (n) n.quaternion.copy(BASE.get(side));
  }
  scene.updateMatrixWorld(true);
}

/* 两种歪身分布，总角都 40°，往 +X 倒（负角） */
const DIST = {
  '现版(均匀)': { hips: -5.6, spine: -12, chest: -9.6, neck: -4, head: -4 },
  '偏上(颈头多弯)': { hips: -3.6, spine: -7.2, chest: -7.2, neck: -10, head: -8 },
  '髋部起手': { hips: -22, spine: -10, chest: -8, neck: -5, head: -3 },
  '髋部起手2': { hips: -18, spine: -12, chest: -10, neck: -6, head: -4 }
};
for (const [name, rolls] of Object.entries(DIST)) {
  applyPose(rolls);
  const h = V('head'), lsh = V('leftShoulder'), rsh = V('rightShoulder'), c = V('chest'), hip = V('hips');
  const edge = h.x - 0.15;                 // 头心内侧 15cm 处是边线
  const px = (m) => ((m - edge) * 260).toFixed(0);   // 相对边线的像素（正=在屏内）
  console.log(name, '  头', px(h.x), ' 左肩', px(lsh.x), ' 右肩', px(rsh.x), ' 胸', px(c.x), ' 髋', px(hip.x));
}

/* 用「髋部起手」分布做最终抓边验证（= pet.js peekPose 满权重时的比例） */
applyPose({ hips: -22.1, spine: -10.1, chest: -8.2, neck: -4.8, head: -2.9 });
const { solveArm } = await import('../renderer/hand_follow.js');
const h = V('head'), nk = V('neck'), c = V('chest'), hip = V('hips');
const edge = h.x - 0.15;
const tUp = new THREE.Vector3(edge, nk.y - 0.08, c.z + 0.10);
const tLo = new THREE.Vector3(edge, nk.y - 0.24, c.z + 0.10);
solveArm('left', tUp, 1, vrm, NORM, true);
solveArm('right', tLo, 1, vrm, NORM, true);
scene.updateMatrixWorld(true);
const lh = V('leftHand'), rh = V('rightHand'), el = V('leftLowerArm'), er = V('rightLowerArm');
console.log('手  L', [lh.x, lh.y, lh.z].map((n) => +n.toFixed(3)), ' R', [rh.x, rh.y, rh.z].map((n) => +n.toFixed(3)));
console.log('肘  L', [el.x, el.y, el.z].map((n) => +n.toFixed(3)), ' R', [er.x, er.y, er.z].map((n) => +n.toFixed(3)));
console.log('头', [h.x, h.y].map((n) => +n.toFixed(3)), ' 颈', [nk.x, nk.y].map((n) => +n.toFixed(3)));
console.log('竖直间隔(米)', (lh.y - rh.y).toFixed(3), '  手到边线误差(米)', Math.abs(lh.x - edge).toFixed(4), Math.abs(rh.x - edge).toFixed(4));