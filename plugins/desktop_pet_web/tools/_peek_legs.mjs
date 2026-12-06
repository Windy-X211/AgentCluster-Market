/* 腿的数值搜索：在「上身歪、腿竖直（Z 反向补偿）」的前提下，
 * 找一组膝弯角让脚骨落回静止时的水平线，且不左右滑太远。
 * 用法：node tools/_peek_legs.mjs */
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
const REST_FOOT_L = V('leftFoot').clone(), REST_FOOT_R = V('rightFoot').clone();
console.log('静止脚骨 L', REST_FOOT_L.toArray().map((n) => +n.toFixed(3)), ' R', REST_FOOT_R.toArray().map((n) => +n.toFixed(3)));

const total = -38, hr = total * 0.46;

function build(upL, loL, upR, loR) {
  reset();
  const set = (k, x, y, z) => { const n = NORM.get(k); if (n) n.quaternion.copy(REST.get(k)).multiply(q3(x, y, z)); };
  set('hips', 0, 0, hr);
  set('spine', 0, 0, total * 0.21);
  set('chest', 0, 0, total * 0.17);
  set('neck', 0, 0, total * 0.10);
  set('head', 3, 0, total * 0.06);
  set('leftUpperLeg', upL, 0, -hr); set('leftLowerLeg', loL, 0, 0);
  set('rightUpperLeg', upR, 0, -hr); set('rightLowerLeg', loR, 0, 0);
  scene.updateMatrixWorld(true);
}

/* 近边线一侧（side>0 时的右腿）多弯一点膝盖；远侧几乎伸直 */
function best(side, knee, groundY, refFoot) {
  let out = null;
  for (let up = -24; up <= 24; up += 0.5) {
    build(side === 'left' ? up : 0, side === 'left' ? knee : 0, side === 'right' ? up : 0, side === 'right' ? knee : 0);
    const f = V(side + 'Foot');
    const err = Math.abs(f.y - groundY);
    if (!out || err < out.err) out = { up, knee, err, x: f.x, y: f.y, z: f.z, dz: Math.abs(f.z - refFoot.z), dx: Math.abs(f.x - refFoot.x) };
  }
  return out;
}
for (const [side, knee] of [['right', 10], ['right', 14], ['right', 18], ['left', 2], ['left', 4]]) {
  const b = best(side, knee, REST_FOOT_L.y, side === 'left' ? REST_FOOT_L : REST_FOOT_R);
  console.log(side.padEnd(5), '膝', String(knee).padStart(2),
    '→ upperLegX', b.up.toFixed(1), ' footY', b.y.toFixed(3), '(目标', REST_FOOT_L.y.toFixed(3), ')',
    ' dx', b.dx.toFixed(3), ' dz', b.dz.toFixed(3));
}