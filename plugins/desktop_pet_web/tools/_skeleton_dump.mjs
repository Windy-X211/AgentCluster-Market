// _skeleton_dump.mjs —— 把某一帧的关节位置算出来，用「身体坐标系」打印
//   node tools/_skeleton_dump.mjs lie_prop_head_normal [帧号]
//
// 身体坐标系（跟着身体一起倒，所以躺平以后读数也直观）：
//   +Xa 朝头   +Ya 朝背   +Za 朝身体正前（胸口那面）
//   单位 = 米（按 offset 长度累加，和骨骼表一致）
import fs from 'node:fs';
import path from 'node:path';
import * as THREE from 'three';

const DIR = 'E:\\3d-animations\\bvh_src';
const nm = process.argv[2] || 'lie_prop_head_normal';
const frame = Number(process.argv[3] || 0);
const j = JSON.parse(fs.readFileSync(path.join(DIR, nm + '.json'), 'utf8'));
const ref = JSON.parse(fs.readFileSync(path.join(DIR, 'respond_normal.json'), 'utf8'));
const refQ = new THREE.Quaternion(ref.local[0][0], ref.local[0][1], ref.local[0][2], ref.local[0][3]).normalize();

const row = j.local[frame];
const N = j.bones.length;
const W = new Array(N), P = new Array(N);
for (let i = 0; i < N; i++) {
  const q = new THREE.Quaternion(row[i * 4], row[i * 4 + 1], row[i * 4 + 2], row[i * 4 + 3]).normalize();
  W[i] = j.parent[i] >= 0 ? W[j.parent[i]].clone().multiply(q) : q.clone();
  const off = new THREE.Vector3(j.offset[i][0], j.offset[i][1], j.offset[i][2]);
  P[i] = j.parent[i] >= 0 ? P[j.parent[i]].clone().add(off.applyQuaternion(W[j.parent[i]])) : off.clone();
}
/* 身体基：髋骨的 world 旋转去掉参考站姿，就是"身体自己"的朝向 */
const qBody = W[0].clone().multiply(refQ.clone().invert()).normalize();
const toBody = (p) => p.clone().applyQuaternion(qBody.clone().invert());
const hips = P[j.bones.indexOf('hips')];
const fmt = (p) => {
  const b = toBody(p.clone().sub(hips));
  return `(${b.x.toFixed(2).padStart(6)}, ${b.y.toFixed(2).padStart(6)}, ${b.z.toFixed(2).padStart(6)})`;
};
const show = ['head', 'neck', 'chest', 'leftShoulder', 'rightShoulder', 'leftUpperArm', 'leftLowerArm', 'leftHand',
  'rightUpperArm', 'rightLowerArm', 'rightHand', 'leftUpperLeg', 'leftLowerLeg', 'leftFoot',
  'rightUpperLeg', 'rightLowerLeg', 'rightFoot'];
console.log(`\n=== ${nm} 第 ${frame} 帧　身体坐标 (+Xa朝头 +Ya朝背 +Za朝前) 原点=髋\n`);
console.log('              位置                  到髋距离');
for (const b of show) {
  const i = j.bones.indexOf(b);
  if (i < 0) continue;
  console.log(` ${b.padEnd(14)} ${fmt(P[i])}   ${toBody(P[i].clone().sub(hips)).length().toFixed(2)}`);
}
/* 关键对照：撑头那只手离头多远、手臂有没有从脑袋里穿过去 */
const d = (a, b) => P[j.bones.indexOf(a)].distanceTo(P[j.bones.indexOf(b)]);
const segDist = (a, b, p) => {
  const ab = b.clone().sub(a), t = Math.max(0, Math.min(1, p.clone().sub(a).dot(ab) / ab.lengthSq()));
  return a.clone().add(ab.multiplyScalar(t)).distanceTo(p);
};
const headP = P[j.bones.indexOf('head')];
console.log(`\n 右手↔头骨 ${d('rightHand', 'head').toFixed(2)}m  左手↔头骨 ${d('leftHand', 'head').toFixed(2)}m`);
console.log(` 右肘↔头骨 ${d('rightLowerArm', 'head').toFixed(2)}m  左肘↔头骨 ${d('leftLowerArm', 'head').toFixed(2)}m`);
/* 头半径按 9 估（涂山小玉这级模型），小于 9 就是穿模 */
const up = segDist(P[j.bones.indexOf('rightUpperArm')], P[j.bones.indexOf('rightLowerArm')], headP);
const lo = segDist(P[j.bones.indexOf('rightLowerArm')], P[j.bones.indexOf('rightHand')], headP);
const upL = segDist(P[j.bones.indexOf('leftUpperArm')], P[j.bones.indexOf('leftLowerArm')], headP);
const loL = segDist(P[j.bones.indexOf('leftLowerArm')], P[j.bones.indexOf('leftHand')], headP);
console.log(` 右臂离头心: 大臂 ${up.toFixed(1)}  小臂 ${lo.toFixed(1)}　左臂: 大臂 ${upL.toFixed(1)}  小臂 ${loL.toFixed(1)}　（<9 会穿进头里）`);
/* 离地高度：世界 -Y 是地面方向，拿躯干最低点当 0 */
const SUP = ['hips', 'spine', 'chest', 'neck', 'head', 'leftShoulder', 'rightShoulder', 'leftUpperLeg', 'rightUpperLeg'];
let groundY = 1e9;
for (const b of SUP) { const i = j.bones.indexOf(b); if (i >= 0) groundY = Math.min(groundY, P[i].y); }
const hOf = (b) => (P[j.bones.indexOf(b)].y - groundY).toFixed(1);
console.log(`\n 离地高度(cm): 左肘 ${hOf('leftLowerArm')}  右肘 ${hOf('rightLowerArm')}  左手 ${hOf('leftHand')}  右手 ${hOf('rightHand')}` +
  `  左膝 ${hOf('leftLowerLeg')}  右膝 ${hOf('rightLowerLeg')}  左脚 ${hOf('leftFoot')}  右脚 ${hOf('rightFoot')}  头顶 ${hOf('head')}`);
/* 手尖：这只骨架到手就结束了，按手掌 8cm 估手尖位置，看会不会插进头/地 */
const axisOf = (i) => {
  const s = j.child[i] >= 0 ? j.offset[j.child[i]] : j.offset[i];
  const v2 = new THREE.Vector3(s[0], s[1], s[2]);
  return v2.lengthSq() < 1e-10 ? new THREE.Vector3(1, 0, 0) : v2.normalize();
};
const tipOf = (n) => {
  const i = j.bones.indexOf(n);
  return P[i].clone().add(axisOf(i).applyQuaternion(W[i]).multiplyScalar(8));
};
const tipL = tipOf('leftHand'), tipR = tipOf('rightHand');
console.log(` 手尖离地: 左 ${(tipL.y - groundY).toFixed(1)}  右 ${(tipR.y - groundY).toFixed(1)}cm　手尖↔头骨: 左 ${tipL.distanceTo(headP).toFixed(1)}  右 ${tipR.distanceTo(headP).toFixed(1)}cm`);
const legAng = (a, b) => (a.angleTo(b) * 180 / Math.PI).toFixed(1);
const uLegL = P[j.bones.indexOf('leftLowerLeg')].clone().sub(P[j.bones.indexOf('leftUpperLeg')]);
const uLegR = P[j.bones.indexOf('rightLowerLeg')].clone().sub(P[j.bones.indexOf('rightUpperLeg')]);
console.log(` 两腿: 大腿夹角 ${legAng(uLegL, uLegR)}°　膝间距 ${d('leftLowerLeg', 'rightLowerLeg').toFixed(1)}　脚间距 ${d('leftFoot', 'rightFoot').toFixed(1)}（髋间距 ${d('leftUpperLeg', 'rightUpperLeg').toFixed(1)}）`);