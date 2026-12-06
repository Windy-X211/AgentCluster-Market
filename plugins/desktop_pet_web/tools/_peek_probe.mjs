/* 无界面姿态探针：直接加载 pet 用的 VRM，跑一遍 pet.js 的姿态管线，
 * 打印头 / 双手 / 髋 的世界坐标，用来验证藏身姿势到底把手摆到了哪。
 * 用法：node tools/_peek_probe.mjs
 */
import fs from 'node:fs';
import * as THREE from 'three';
import { GLTFLoader } from 'three/examples/jsm/loaders/GLTFLoader.js';
import { VRMLoaderPlugin } from '@pixiv/three-vrm';

const MODEL = 'E:/vrm模型/涂山小玉1.02.vrm';

/* ---- 把 VRM 里的贴图全剥掉：node 里没有 document/createImageBitmap，
 * 不剥的话 GLTFLoader 会在贴图上抛错，整个 parse 失败。骨骼/蒙皮数据不受影响。 ---- */
function stripImages(buf) {
  if (buf.readUInt32LE(0) !== 0x46546c67) throw new Error('not glb');
  let off = 12;
  const chunks = [];
  while (off < buf.length) {
    const len = buf.readUInt32LE(off);
    const type = buf.readUInt32LE(off + 4);
    const data = buf.subarray(off + 8, off + 8 + len);
    chunks.push({ type, data });
    off += 8 + len;
  }
  const jsonChunk = chunks.find((c) => c.type === 0x4e4f534a);
  const gltf = JSON.parse(jsonChunk.data.toString('utf8'));
  delete gltf.images;
  delete gltf.textures;
  delete gltf.samplers;
  for (const m of gltf.materials || []) {
    for (const k of Object.keys(m)) {
      if (k.toLowerCase().includes('texture')) delete m[k];
    }
    if (m.pbrMetallicRoughness) {
      for (const k of Object.keys(m.pbrMetallicRoughness)) {
        if (k.toLowerCase().includes('texture')) delete m.pbrMetallicRoughness[k];
      }
    }
    if (m.extensions) {
      for (const ext of Object.values(m.extensions)) {
        if (!ext || typeof ext !== 'object') continue;
        for (const k of Object.keys(ext)) {
          if (k.toLowerCase().includes('texture')) delete ext[k];
        }
      }
    }
  }
  const jsonBuf = Buffer.from(JSON.stringify(gltf), 'utf8');
  const pad = (4 - (jsonBuf.length % 4)) % 4;
  const jsonPadded = Buffer.concat([jsonBuf, Buffer.alloc(pad, 0x20)]);
  const rest = chunks.filter((c) => c.type !== 0x4e4f534a);
  const parts = [];
  const head = Buffer.alloc(12);
  const total = 12 + 8 + jsonPadded.length + rest.reduce((s, c) => s + 8 + c.data.length, 0);
  head.writeUInt32LE(0x46546c67, 0);
  head.writeUInt32LE(2, 4);
  head.writeUInt32LE(total, 8);
  parts.push(head);
  const jh = Buffer.alloc(8);
  jh.writeUInt32LE(jsonPadded.length, 0);
  jh.writeUInt32LE(0x4e4f534a, 4);
  parts.push(jh, jsonPadded);
  for (const c of rest) {
    const h = Buffer.alloc(8);
    h.writeUInt32LE(c.data.length, 0);
    h.writeUInt32LE(c.type, 4);
    parts.push(h, c.data);
  }
  return Buffer.concat(parts);
}

const buf = stripImages(fs.readFileSync(MODEL));
const loader = new GLTFLoader();
loader.register((parser) => new VRMLoaderPlugin(parser));
const gltf = await loader.parseAsync(
  buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength),
  ''
);
const vrm = gltf.userData.vrm;
if (!vrm) throw new Error('no vrm userData');

const HUMAN_BONES = ['hips', 'spine', 'chest', 'upperChest', 'neck', 'head',
  'leftShoulder', 'leftUpperArm', 'leftLowerArm', 'leftHand',
  'rightShoulder', 'rightUpperArm', 'rightLowerArm', 'rightHand',
  'leftUpperLeg', 'leftLowerLeg', 'leftFoot',
  'rightUpperLeg', 'rightLowerLeg', 'rightFoot'];

const NORM = new Map();
const NORM_REST = new Map();
for (const k of HUMAN_BONES) {
  const n = vrm.humanoid.getNormalizedBoneNode(k);
  if (!n) { console.log('缺少骨骼', k); continue; }
  NORM.set(k, n);
  NORM_REST.set(k, n.quaternion.clone());
}

const scene = new THREE.Scene();
scene.add(vrm.scene);
scene.updateMatrixWorld(true);

const V = (k) => {
  const n = NORM.get(k);
  if (!n) return null;
  n.updateWorldMatrix(true, false);
  return n.getWorldPosition(new THREE.Vector3());
};
const show = (label) => {
  const p = {};
  for (const k of ['head', 'leftHand', 'rightHand', 'hips', 'chest', 'neck']) {
    const v = V(k);
    p[k] = v ? [v.x, v.y, v.z].map((n) => +n.toFixed(3)) : null;
  }
  console.log(label, JSON.stringify(p));
  return p;
};

console.log('=== 静息（T/A 合成后的 normalized 姿态）===');
show('rest');

/* ---- 复刻 pet.js 的 computeArmBase ---- */
function computeArmBase(upperKey, lowerKey, side) {
  const u = NORM.get(upperKey), l = NORM.get(lowerKey);
  u.updateWorldMatrix(true, true);
  const up = u.getWorldPosition(new THREE.Vector3());
  const lo = l.getWorldPosition(new THREE.Vector3());
  const cur = lo.sub(up).normalize();
  const sx = Math.sign(cur.x) || side;
  const target = new THREE.Vector3(0.34 * sx, -1, 0.12).normalize();
  const delta = new THREE.Quaternion().setFromUnitVectors(cur, target);
  const parentQ = u.parent.getWorldQuaternion(new THREE.Quaternion());
  const localDelta = parentQ.clone().invert().multiply(delta).multiply(parentQ);
  return u.quaternion.clone().premultiply(localDelta).normalize();
}
const ARM_BASE = new Map();
ARM_BASE.set('left', computeArmBase('leftUpperArm', 'leftLowerArm', -1));
ARM_BASE.set('right', computeArmBase('rightUpperArm', 'rightLowerArm', 1));

const deg = (d) => THREE.MathUtils.degToRad(d);
const quatFromDeg = (x, y, z) => new THREE.Quaternion().setFromEuler(new THREE.Euler(deg(x), deg(y), deg(z), 'XYZ'));

/* ---- 复刻 applyLife（只保留姿态部分） ---- */
function applyLife(life) {
  const { pose, armSwing, armRaise } = life;
  for (const [key, e] of pose) {
    const n = NORM.get(key), rest = NORM_REST.get(key);
    if (!n || !rest) continue;
    n.quaternion.copy(rest).multiply(quatFromDeg(e[0], e[1], e[2]));
  }
  const _raiseQ = new THREE.Quaternion();
  for (const side of ['left', 'right']) {
    const n = NORM.get(side + 'UpperArm');
    const baseQ = ARM_BASE.get(side);
    if (!n || !baseQ) continue;
    const swing = armSwing[side] || 0;
    const parent = n.parent || scene;
    const pq = parent.getWorldQuaternion(new THREE.Quaternion());
    const dq = new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(1, 0, 0), deg(swing));
    const localDelta = pq.clone().invert().multiply(dq).multiply(pq);
    let q = localDelta.multiply(baseQ);
    const raise = (armRaise && armRaise[side]) || 0;
    if (raise) {
      _raiseQ.setFromAxisAngle(new THREE.Vector3(0, 0, 1), deg(raise * (side === 'left' ? 1 : -1)));
      const lz = pq.clone().invert().multiply(_raiseQ).multiply(pq);
      q = lz.multiply(q);
    }
    n.quaternion.copy(q);
  }
  for (const [key, n] of NORM) {
    if (key === 'leftUpperArm' || key === 'rightUpperArm') continue;
    if (!pose.has(key)) {
      const rest = NORM_REST.get(key);
      if (rest) n.quaternion.copy(rest);
    }
  }
  scene.updateMatrixWorld(true);
}

/* ---- 探针 1：现在的正面歪身姿势（不摆手臂），看手到底在哪 ---- */
const lean = (k) => -36 * k;   // 往 +X 倒 36°
applyLife({
  pose: new Map([
    ['hips', [0, 0, lean(0.14)]],
    ['spine', [0, 0, lean(0.30)]],
    ['chest', [0, 0, lean(0.24)]],
    ['upperChest', [0, 0, lean(0.12)]],
    ['neck', [0, 0, lean(0.10)]],
    ['head', [3, 0, lean(0.10)]]
  ]),
  armSwing: { left: 0, right: 0 },
  armRaise: { left: 0, right: 0 }
});
show('歪身36°');

/* ---- 探针 2：armSwing 前后摆到底朝哪 ---- */
for (const s of [-90, -75, -60, 60]) {
  applyLife({ pose: new Map([]), armSwing: { left: s, right: s }, armRaise: { left: 0, right: 0 } });
  const l = V('leftHand'), r = V('rightHand'), sh = V('leftUpperArm');
  console.log(`armSwing ${s}°  左手 z=${l.z.toFixed(2)} y=${l.y.toFixed(2)} x=${l.x.toFixed(2)} (肩 y=${sh.y.toFixed(2)})  右手 z=${r.z.toFixed(2)}`);
}

/* ---- 探针 3：armRaise 抬臂 ---- */
for (const s of [40, 70, 90, 110]) {
  applyLife({ pose: new Map([]), armSwing: { left: 0, right: 0 }, armRaise: { left: s, right: s } });
  const l = V('leftHand'), r = V('rightHand');
  console.log(`armRaise ${s}°  左手 x=${l.x.toFixed(2)} y=${l.y.toFixed(2)}   右手 x=${r.x.toFixed(2)} y=${r.y.toFixed(2)}`);
}

console.log('完成');

/* ---- 探针 4：直接调 hand_follow 的 solveArm，看手能不能落到实处 ---- */
const { solveArm } = await import('../renderer/hand_follow.js');
applyLife({
  pose: new Map([
    ['hips', [0, 0, lean(0.14)]],
    ['spine', [0, 0, lean(0.30)]],
    ['chest', [0, 0, lean(0.24)]],
    ['neck', [0, 0, lean(0.10)]],
    ['head', [3, 0, lean(0.10)]]
  ]),
  armSwing: { left: 0, right: 0 },
  armRaise: { left: 0, right: 0 }
});
const chest = V('chest');
const hips = V('hips');
const edgeX = chest.x - 0.09;             // 假设边线在胸 x 内侧 9cm（约 24px）
const tUp = new THREE.Vector3(edgeX, chest.y - 0.02, chest.z + 0.20);
const tLo = new THREE.Vector3(edgeX, hips.y + 0.06, hips.z + 0.20);
console.log('目标 上', tUp.toArray().map((n) => +n.toFixed(3)), ' 下', tLo.toArray().map((n) => +n.toFixed(3)));
solveArm('left', tUp, 1, vrm, NORM, true);
solveArm('right', tLo, 1, vrm, NORM, true);
scene.updateMatrixWorld(true);
show('IK 后');

/* ---- 探针 5：按参考图的目标（下巴高度抓边线）再测一次 ---- */
applyLife({
  pose: new Map([
    ['hips', [0, 0, lean(0.14)]],
    ['spine', [0, 0, lean(0.30)]],
    ['chest', [0, 0, lean(0.24)]],
    ['neck', [0, 0, lean(0.10)]],
    ['head', [3, 0, lean(0.10)]]
  ]),
  armSwing: { left: 0, right: 0 },
  armRaise: { left: 0, right: 0 }
});
const head0 = V('head'), neck0 = V('neck'), chest0 = V('chest'), hip0 = V('hips');
const edge2 = head0.x - 0.14;                 // 头心内侧 14cm ≈ 37px 处是边线
const up2 = new THREE.Vector3(edge2, neck0.y + 0.02, chest0.z + 0.10);
const lo2 = new THREE.Vector3(edge2, neck0.y - 0.16, chest0.z + 0.10);
const shL = V('leftUpperArm'), shR = V('rightUpperArm');
console.log('肩', shL.toArray().map((n) => +n.toFixed(3)), shR.toArray().map((n) => +n.toFixed(3)));
console.log('上目标', up2.toArray().map((n) => +n.toFixed(3)), '距左肩', shL.distanceTo(up2).toFixed(3));
console.log('下目标', lo2.toArray().map((n) => +n.toFixed(3)), '距右肩', shR.distanceTo(lo2).toFixed(3));
solveArm('left', up2, 1, vrm, NORM, true);
solveArm('right', lo2, 1, vrm, NORM, true);
scene.updateMatrixWorld(true);
show('参考图目标 IK 后');
const elb = V('leftLowerArm'), elbr = V('rightLowerArm');
console.log('左肘', elb.toArray().map((n) => +n.toFixed(3)), ' 右肘', elbr.toArray().map((n) => +n.toFixed(3)));