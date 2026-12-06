// 校验：用 bvh_src 的模型无关数据 + 镇海 VRM 的静息骨架，
// 走 renderer/retarget.js 的运行时重定向，和旧 bvh_stream_v3 逐帧对比。
import fs from 'node:fs';
import path from 'node:path';
import * as THREE from 'three';
import { restInfoFromVrm, createRetargeter } from '../renderer/retarget.js';

const VRM = process.argv[2] || 'E:\\vrm模型\\镇海_20261205_001\\镇海_裙摆修正.vrm';
const SRC = process.argv[3] || 'E:\\3d-animations\\bvh_src';
const REF = process.argv[4] || 'E:\\3d-animations\\bvh_stream_v3';
const NAMES = (process.argv[5] || 'walk_normal,wave_right_hand_normal,respond_normal,dance_short_normal').split(',');

const BONE_KEYS = ['hips', 'spine', 'chest', 'neck', 'head',
  'leftShoulder', 'leftUpperArm', 'leftLowerArm', 'leftHand',
  'rightShoulder', 'rightUpperArm', 'rightLowerArm', 'rightHand',
  'leftUpperLeg', 'leftUpperLeg', 'leftLowerLeg', 'leftFoot', 'leftToes',
  'rightUpperLeg', 'rightLowerLeg', 'rightFoot', 'rightToes'];

/* --- 从 VRM(GLb) 建一棵最小的 Object3D 树，喂给 restInfoFromVrm --- */
function buildFakeVrm(file) {
  const buf = fs.readFileSync(file);
  const jsonLen = buf.readUInt32LE(12);
  const gltf = JSON.parse(buf.slice(20, 20 + jsonLen).toString('utf8'));
  const nodes = gltf.nodes || [];
  const objs = nodes.map(() => new THREE.Object3D());
  nodes.forEach((n, i) => {
    const o = objs[i];
    if (n.translation) o.position.set(n.translation[0], n.translation[1], n.translation[2]);
    if (n.rotation) o.quaternion.set(n.rotation[0], n.rotation[1], n.rotation[2], n.rotation[3]);
    o.name = n.name || ('node' + i);
    for (const c of n.children || []) o.add(objs[c]);
  });
  const scene = new THREE.Object3D();
  const roots = nodes.map((_, i) => i).filter((i) => !nodes.some((n) => (n.children || []).includes(i)));
  for (const r of roots) scene.add(objs[r]);

  const ext = gltf.extensions || {};
  const hb = ext.VRMC_vrm?.humanoid?.humanBones;
  const map = new Map();
  if (hb) for (const [k, v] of Object.entries(hb)) map.set(k, objs[v.node]);
  else if (ext.VRM?.humanoid?.humanBones) for (const v of ext.VRM.humanoid.humanBones) map.set(v.bone, objs[v.node]);

  return {
    scene,
    humanoid: { getRawBoneNode: (k) => map.get(k) || null },
    meta: { metaVersion: ext.VRMC_vrm ? '1' : '0' },
    keys: () => [...map.keys()]
  };
}

function angBetween(a, b) {
  const d = Math.min(1, Math.abs(a[0] * b[0] + a[1] * b[1] + a[2] * b[2] + a[3] * b[3]));
  return (2 * Math.acos(d) * 180) / Math.PI;
}

const vrm = buildFakeVrm(VRM);
const rest = restInfoFromVrm(vrm, [...vrm.keys()]);
rest.model = path.basename(VRM);
const rt = createRetargeter(rest);

for (const name of NAMES) {
  const clip = JSON.parse(fs.readFileSync(path.join(SRC, name + '.json'), 'utf8'));
  const t0 = Date.now();
  const adapted = rt.build(clip);
  const ms = Date.now() - t0;

  const ref = JSON.parse(fs.readFileSync(path.join(REF, name + '.json'), 'utf8'));
  const pi = new Map(adapted.params.map((n, i) => [n, i]));
  let worstChain = 0, worstChainBone = '', worstLeaf = 0, worstLeafBone = '';
  const LEAF = new Set(['head', 'leftHand', 'rightHand', 'leftToes', 'rightToes']);
  for (let b = 0; b < ref.params.length; b++) {
    const bone = ref.params[b];
    const ai = pi.get(bone);
    if (ai == null) continue;
    let mx = 0;
    for (let f = 0; f < Math.min(ref.values.length, adapted.values.length); f++) {
      const r = ref.values[f].slice(b * 4, b * 4 + 4);
      const a = adapted.values[f].slice(ai * 4, ai * 4 + 4);
      mx = Math.max(mx, angBetween(a, r));
    }
    if (LEAF.has(bone)) { if (mx > worstLeaf) { worstLeaf = mx; worstLeafBone = bone; } }
    else if (mx > worstChain) { worstChain = mx; worstChainBone = bone; }
  }
  console.log(
    `${name.padEnd(26)} 帧${String(adapted.values.length).padStart(5)} 重定向${String(ms).padStart(4)}ms  ` +
    `链式最大偏差 ${worstChain.toFixed(3)}° (${worstChainBone || '-'})  ` +
    `叶骨最大偏差 ${worstLeaf.toFixed(1)}° (${worstLeafBone || '-'})`
  );
}
