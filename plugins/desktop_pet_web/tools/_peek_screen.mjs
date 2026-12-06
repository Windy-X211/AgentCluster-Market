/* 屏幕边缘藏身：算出「头在屏内 14cm 时，身体还剩多少在屏内」。
 * 屏幕边缘是真裁切（没有 SetWindowRgn），所以身子必须整体挪到屏外，
 * 只有头（+肩一点点）跨过边线露进来 —— 这里就是量「歪多少度才够藏」。
 */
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
  'leftFoot', 'rightFoot'];
const NORM = new Map(), REST = new Map();
for (const k of KEYS) { const n = vrm.humanoid.getNormalizedBoneNode(k); if (n) { NORM.set(k, n); REST.set(k, n.quaternion.clone()); } }

const scene = new THREE.Scene();
scene.add(vrm.scene);
scene.updateMatrixWorld(true);
const V = (k) => { const n = NORM.get(k); return n ? n.getWorldPosition(new THREE.Vector3()) : null; };
const deg = (d) => THREE.MathUtils.degToRad(d);
const q3 = (x, y, z) => new THREE.Quaternion().setFromEuler(new THREE.Euler(deg(x), deg(y), deg(z), 'XYZ'));

/* 与 pet.js peekPose 同一套比例（髋.18/脊.38/胸.28/颈.10/头.06），只改总角 */
const W = { hips: 0.18, spine: 0.38, chest: 0.28, neck: 0.10, head: 0.06 };

function pose(total) {
  for (const [k, r] of NORM) NORM.get(k).quaternion.copy(REST.get(k) || r);
  for (const [k, w] of Object.entries(W)) {
    const n = NORM.get(k), r = REST.get(k);
    if (!n || !r) continue;
    n.quaternion.copy(r).multiply(q3(0, 0, -total * w));
  }
  scene.updateMatrixWorld(true);
}

const f = (n) => (n >= 0 ? ' ' : '') + n.toFixed(2);
console.log('== 满权重歪身（total=56°，= pet.js 现版比例）下，头停在离屏边多少才叫「藏住」 ==');
pose(56);
{
  const h = V('head'), lsh = V('leftShoulder'), rsh = V('rightShoulder'), c = V('chest'), hp = V('hips');
  const lf = V('leftFoot'), rf = V('rightFoot');
  console.log('头-髋横差', (h.x - hp.x).toFixed(3), 'm   头-肩横差', (h.x - c.x).toFixed(3), 'm');
  for (const inset of [0.15, 0.09, 0.06, 0.03, 0.0]) {
    const edge = h.x - inset;            // 头心在屏内 inset 米
    const r = (v) => (v.x - edge).toFixed(2);
    console.log('头内 ' + inset.toFixed(2) + 'm → 肩 ' + r(lsh) + '/' + r(rsh) +
      '  胸 ' + r(c) + '  髋 ' + r(hp) + '  脚 ' + r(lf) + '/' + r(rf) + '  (正=屏内)');
  }
}
console.log('');
console.log('== 歪身幅度扫描（头钉在屏内 0.06m）==');
for (const total of [34, 42, 50, 56, 62]) {
  pose(total);
  const h = V('head'), lsh = V('leftShoulder'), rsh = V('rightShoulder'), c = V('chest'), hp = V('hips');
  const edge = h.x - 0.06;
  const r = (v) => (v.x - edge).toFixed(2);
  console.log('总歪角 ' + String(total).padStart(2) + '°  头内 0.06m → 肩 ' + r(lsh) + '/' + r(rsh) +
    '  胸 ' + r(c) + '  髋 ' + r(hp));
}