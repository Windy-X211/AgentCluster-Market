// 同一份动作数据，喂给不同 VRM：验证「换模型不用重新生成」
import fs from 'node:fs';
import path from 'node:path';
import * as THREE from 'three';
import { restInfoFromVrm, createRetargeter } from '../renderer/retarget.js';

function buildFakeVrm(file) {
  const buf = fs.readFileSync(file);
  const gltf = JSON.parse(buf.slice(20, 20 + buf.readUInt32LE(12)).toString('utf8'));
  const nodes = gltf.nodes || [];
  const objs = nodes.map(() => new THREE.Object3D());
  nodes.forEach((n, i) => {
    const o = objs[i];
    if (n.translation) o.position.set(...n.translation);
    if (n.rotation) o.quaternion.set(...n.rotation);
    o.name = n.name || ('node' + i);
    for (const c of n.children || []) o.add(objs[c]);
  });
  const scene = new THREE.Object3D();
  const roots = nodes.map((_, i) => i).filter((i) => !nodes.some((n) => (n.children || []).includes(i)));
  for (const r of roots) scene.add(objs[r]);
  const ext = gltf.extensions || {};
  const map = new Map();
  if (ext.VRMC_vrm?.humanoid?.humanBones) for (const [k, v] of Object.entries(ext.VRMC_vrm.humanoid.humanBones)) map.set(k, objs[v.node]);
  else if (ext.VRM?.humanoid?.humanBones) for (const v of ext.VRM.humanoid.humanBones) map.set(v.bone, objs[v.node]);
  return { scene, humanoid: { getRawBoneNode: (k) => map.get(k) || null }, keys: [...map.keys()] };
}

const KEYS = ['hips', 'spine', 'chest', 'neck', 'head',
  'leftShoulder', 'leftUpperArm', 'leftLowerArm', 'leftHand',
  'rightShoulder', 'rightUpperArm', 'rightLowerArm', 'rightHand',
  'leftUpperLeg', 'leftLowerLeg', 'leftFoot', 'leftToes',
  'rightUpperLeg', 'rightLowerLeg', 'rightFoot', 'rightToes'];

const clip = JSON.parse(fs.readFileSync('E:\\3d-animations\\bvh_src\\wave_right_hand_normal.json', 'utf8'));
const ang = (q) => (2 * Math.acos(Math.min(1, Math.abs(q[3]))) * 180) / Math.PI;

for (const file of process.argv.slice(2)) {
  const vrm = buildFakeVrm(file);
  const rest = restInfoFromVrm(vrm, KEYS);
  const rt = createRetargeter(rest);
  const t0 = Date.now();
  const out = rt.build(clip);
  const ms = Date.now() - t0;
  const at = (b) => { const i = out.params.indexOf(b); return i < 0 ? null : out.values[0].slice(i * 4, i * 4 + 4); };
  const miss = KEYS.filter((k) => !vrm.keys.includes(k));
  console.log(`\n${path.basename(file)}  (${ms}ms, ${out.params.length} 骨${miss.length ? ', 缺 ' + miss.join('/') : ''})`);
  for (const b of ['hips', 'leftUpperArm', 'head', 'leftHand', 'leftToes']) {
    const q = at(b);
    console.log('  ' + b.padEnd(14), q ? `q=${q.map((v) => v.toFixed(4)).join(',')}  ${ang(q).toFixed(2)}°` : '缺骨');
  }
}