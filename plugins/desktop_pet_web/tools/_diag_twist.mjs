// 诊断：跳舞类长动作里，小腿/脚踝绕骨轴的自由度是否在漂移
import fs from 'node:fs';
import * as THREE from 'three';
import { restInfoFromVrm, createRetargeter } from '../renderer/retarget.js';

const VRM = process.argv[2] || 'E:\\vrm模型\\涂山小玉1.02.vrm';
const NAME = process.argv[3] || 'dance_long_normal';

const buf = fs.readFileSync(VRM);
const gltf = JSON.parse(buf.slice(20, 20 + buf.readUInt32LE(12)).toString('utf8'));
const nodes = gltf.nodes || [];
const objs = nodes.map(() => new THREE.Object3D());
nodes.forEach((n, i) => {
  const o = objs[i];
  if (n.translation) o.position.set(...n.translation);
  if (n.rotation) o.quaternion.set(...n.rotation);
  for (const c of n.children || []) o.add(objs[c]);
});
const scene = new THREE.Object3D();
const roots = nodes.map((_, i) => i).filter((i) => !nodes.some((n) => (n.children || []).includes(i)));
for (const r of roots) scene.add(objs[r]);
const ext = gltf.extensions || {};
const map = new Map();
if (ext.VRMC_vrm?.humanoid?.humanBones) for (const [k, v] of Object.entries(ext.VRMC_vrm.humanoid.humanBones)) map.set(k, objs[v.node]);
else if (ext.VRM?.humanoid?.humanBones) for (const v of ext.VRM.humanoid.humanBones) map.set(v.bone, objs[v.node]);
const KEYS = ['hips', 'spine', 'chest', 'neck', 'head',
  'leftShoulder', 'leftUpperArm', 'leftLowerArm', 'leftHand',
  'rightShoulder', 'rightUpperArm', 'rightLowerArm', 'rightHand',
  'leftUpperLeg', 'leftLowerLeg', 'leftFoot', 'leftToes',
  'rightUpperLeg', 'rightLowerLeg', 'rightFoot', 'rightToes'];
const rest = restInfoFromVrm({ scene, humanoid: { getRawBoneNode: (k) => map.get(k) || null } }, KEYS);
rest.model = VRM;
const rt = createRetargeter(rest);
const clip = JSON.parse(fs.readFileSync(`E:\\3d-animations\\bvh_src\\${NAME}.json`, 'utf8'));
const sk = rt.prepare(clip);

const dump = (b) => {
  const i = sk.names.indexOf(b);
  console.log(`\n${b}  K=${(() => { const e = new THREE.Euler().setFromQuaternion(sk.K[i], 'XYZ'); return [e.x, e.y, e.z].map((v) => (v * 180 / Math.PI).toFixed(1)).join('/'); })()}°  子骨=${sk.child[i] >= 0 ? sk.names[sk.child[i]] : '无'}`);
  if (sk.restChildDir[i] && sk.srcChildDir[i]) {
    console.log(`  静息骨段方向 · 源骨段方向 = ${(sk.restChildDir[i].angleTo(sk.srcChildDir[i]) * 180 / Math.PI).toFixed(1)}°`);
  }
};
['leftLowerLeg', 'rightLowerLeg', 'leftFoot', 'rightFoot', 'leftToes', 'rightToes'].forEach(dump);

/* 逐帧：把目标旋转分解成「摆向」+「绕骨轴自转」，看自转是否单调漂移 */
function twistSeries(bone) {
  const i = sk.names.indexOf(bone);
  const restAxis = sk.restChildDir[i] ? sk.restChildDir[i].clone() : new THREE.Vector3(0, 1, 0);
  // restChildDir 是「到子骨的方向」＝骨轴方向（目标局部系）
  const out = [];
  const out2 = rt.build(clip);
  const src = clip.local;
  const idx = out2.params.indexOf(bone);
  // 直接复用 build 的结果（已经是目标局部增量）
  let prevQ = null;
  for (let f = 0; f < out2.values.length; f++) {
    const q = new THREE.Quaternion(...out2.values[f].slice(idx * 4, idx * 4 + 4));
    const axis = restAxis.clone().applyQuaternion(q).normalize();
    const swing = new THREE.Quaternion().setFromUnitVectors(restAxis, axis);
    const tw = swing.clone().invert().multiply(q);   // 绕 axis 的纯自转
    const ang = 2 * Math.acos(Math.min(1, Math.abs(tw.w))) * 180 / Math.PI;
    const sign = tw.y + tw.x + tw.z >= 0 ? 1 : -1;
    out.push(sign * ang);
    if (prevQ) out2._step = 0;
    prevQ = q;
  }
  return out;
}

console.log(`\n—— ${NAME} 绕骨轴自转（°，相对首帧 unwrap 后）——`);
for (const b of ['leftLowerLeg', 'rightLowerLeg', 'leftFoot', 'rightFoot']) {
  const s = twistSeries(b);
  // unwrap
  const unw = [s[0]];
  for (let i = 1; i < s.length; i++) {
    let d = s[i] - s[i - 1];
    while (d > 180) d -= 360;
    while (d < -180) d += 360;
    unw.push(unw[i - 1] + d);
  }
  const rel = unw.map((v) => v - unw[0]);
  const pick = [];
  for (let i = 0; i < rel.length; i += Math.max(1, Math.floor(rel.length / 12))) pick.push(rel[i].toFixed(0));
  console.log(`${b.padEnd(14)} 首帧→末帧 ${rel[rel.length - 1].toFixed(1)}°  范围 ${Math.min(...rel).toFixed(0)}…${Math.max(...rel).toFixed(0)}  采样 ${pick.join(' ')}`);
}