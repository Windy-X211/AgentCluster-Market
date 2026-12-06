// 对比链式骨两种解算方式：'rm'（旧）与 'abs'（新）
// 关注三件事：骨段方向对齐误差、绕骨轴漂移、帧间角速度跳变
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
for (const i of nodes.map((_, i) => i).filter((i) => !nodes.some((n) => (n.children || []).includes(i)))) scene.add(objs[i]);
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
const clip = JSON.parse(fs.readFileSync(`E:\\3d-animations\\bvh_src\\${NAME}.json`, 'utf8'));
const deg = (r) => r * 180 / Math.PI;

function analyse(mode, tweak) {
  const rt = createRetargeter(rest, Object.assign({ chain: mode }, tweak || {}));
  const sk = rt.prepare(clip);
  const out = rt.build(clip);
  const idx = new Map(out.params.map((n, i) => [n, i]));
  const m = out.params.length;
  const nf = out.values.length;

  /* 源数据本身的扭转（与模型无关，用 prepare 算出的 srcChildDir 作骨轴） */
  const res = {};
  res.__src = {};
  for (const b of ['leftLowerLeg', 'rightLowerLeg', 'leftFoot', 'rightFoot']) {
    const i = sk.names.indexOf(b);
    const bj = clip.bones.indexOf(b);
    if (i < 0 || bj < 0 || !sk.srcChildDir[i]) continue;
    const ax = sk.srcChildDir[i];
    const arr = [];
    for (let f = 0; f < nf; f++) {
      const row = clip.local[f];
      const q = new THREE.Quaternion(row[bj * 4], row[bj * 4 + 1], row[bj * 4 + 2], row[bj * 4 + 3]);
      const cur = ax.clone().applyQuaternion(q).normalize();
      const sw = new THREE.Quaternion().setFromUnitVectors(ax, cur);
      const tw = sw.clone().invert().multiply(q);
      const ang = 2 * Math.acos(Math.min(1, Math.abs(tw.w)));
      const sg = (tw.x * cur.x + tw.y * cur.y + tw.z * cur.z) >= 0 ? 1 : -1;
      arr.push(sg * deg(ang));
    }
    let ms = 0;
    for (let k = 1; k < arr.length; k++) {
      let d = arr[k] - arr[k - 1];
      while (d > 180) d -= 360;
      while (d < -180) d += 360;
      ms = Math.max(ms, Math.abs(d));
    }
    res.__src[b] = { max: Math.max(...arr.map(Math.abs)), step: ms };
  }

  const res2 = res;
  /* 顺带检查骨段方向（腿到底指哪儿）有没有被新解算带偏：
   * 目标世界朝向 T_world(b) = T_world(p) · R_b，骨轴 = restChildDir 经 T_world
   * 源侧骨轴 = srcChildDir 经 fix · S_world(b) */
  const fixQ = new THREE.Quaternion(...clip.fix);
  const srcW = new Array(m).fill(null);
  const srcLocal = new Map();
  for (let j = 0; j < m; j++) {
    const s = (j === 0 ? 0 : j) * 4;   // 占位，下面按 params 顺序重算
  }
  // 重建源世界（按 clip 的 bones 顺序）
  const srcOrder = clip.bones.map((n, i) => i);
  const srcParent = clip.parent;
  let dirErrMax = 0;
  let dirErrSum = 0;
  let dirErrN = 0;
  let prevWorld = null;
  const boneStep = {};
  for (let f = 0; f < nf; f++) {
    const sw = new Array(clip.bones.length);
    for (let j = 0; j < clip.bones.length; j++) {
      const row = clip.local[f];
      const o = j * 4;
      const q = new THREE.Quaternion(row[o], row[o + 1], row[o + 2], row[o + 3]);
      const pj = srcParent[j];
      sw[j] = pj >= 0 ? sw[pj].clone().multiply(q) : q.clone();
    }
    // 目标累积
    const tw2 = new Array(m).fill(null);
    for (let j = 0; j < m; j++) {
      const q = new THREE.Quaternion(...out.values[f].slice(j * 4, j * 4 + 4));
      const pj = sk.parent[j];
      tw2[j] = pj >= 0 ? tw2[pj].clone().multiply(q) : q.clone();
    }
    if (f % 3) continue;
    /* 相邻采样帧的世界朝向变化幅度（跨整条骨链，含父级影响） */
    if (prevWorld) {
      for (let j = 0; j < m; j++) {
        const d = deg(prevWorld[j].angleTo(tw2[j]));
        if (!(boneStep[sk.names[j]] >= d)) boneStep[sk.names[j]] = d;
      }
    }
    prevWorld = tw2.map((q) => q.clone());
    for (let j = 0; j < m; j++) {
      if (!sk.restChildDir[j] || !sk.srcChildDir[j]) continue;
      const bj = clip.bones.indexOf(sk.names[j]);
      if (bj < 0) continue;
      const a = sk.restChildDir[j].clone().applyQuaternion(tw2[j]).normalize();
      const bb = sk.srcChildDir[j].clone().applyQuaternion(fixQ.clone().multiply(sw[bj])).normalize();
      const e = deg(Math.acos(Math.max(-1, Math.min(1, a.dot(bb)))));
      dirErrMax = Math.max(dirErrMax, e);
      dirErrSum += e;
      dirErrN++;
    }
  }
  res.__dirErr = { max: dirErrMax, avg: dirErrSum / dirErrN };
  res.__step = boneStep;
  for (const b of ['leftLowerLeg', 'rightLowerLeg', 'leftFoot', 'rightFoot', 'leftToes', 'rightToes']) {
    const i = sk.names.indexOf(b);
    if (i < 0) continue;
    const qIdx = idx.get(b);
    let ai = i;
    while (ai >= 0 && !sk.restChildDir[ai]) ai = sk.parent[ai];   // 叶骨没有自己的骨轴，沿用父骨
    const axis = sk.restChildDir[ai];
    if (!axis) continue;
    const tw = [];
    let maxStep = 0;
    let prevQ = null;
    let alignMax = 0;
    for (let f = 0; f < nf; f++) {
      const q = new THREE.Quaternion(...out.values[f].slice(qIdx * 4, qIdx * 4 + 4));
      // 绕骨轴自转 = 去除"把 rest 骨轴转到当前骨轴"那一摆之后剩余的部分
      const cur = axis.clone().applyQuaternion(q).normalize();
      const swing = new THREE.Quaternion().setFromUnitVectors(axis, cur);
      const t = swing.clone().invert().multiply(q);
      const ang = 2 * Math.acos(Math.min(1, Math.abs(t.w)));
      tw.push((t.x + t.y + t.z >= 0 ? 1 : -1) * deg(ang));
      if (prevQ) {
        const d = prevQ.angleTo(q);
        if (d > maxStep) maxStep = d;
      }
      prevQ = q;
      alignMax = Math.max(alignMax, cur.angleTo(axis.clone().applyQuaternion(q).normalize()));
    }
    // unwrap 看漂移
    const unw = [tw[0]];
    for (let k = 1; k < tw.length; k++) {
      let d = tw[k] - tw[k - 1];
      while (d > 180) d -= 360;
      while (d < -180) d += 360;
      unw.push(unw[k - 1] + d);
    }
    res[b] = {
      drift: unw[unw.length - 1] - unw[0],
      span: Math.max(...unw) - Math.min(...unw),
      maxStep: deg(maxStep)
    };
  }
  return res;
}

const A = analyse('rm');
const variants = [
  ['st25/.04', { twistLimitDeg: 25, twistTau: 0.04 }],
  ['st15/.10', { twistLimitDeg: 15, twistTau: 0.10 }],
  ['st12/.12', { twistLimitDeg: 12, twistTau: 0.12 }]
];
const outs = variants.map(([n, o]) => [n, analyse('st', o)]);
const B = outs[0][1];
console.log(`\n模型 ${VRM.split('\\').pop()}   动作 ${NAME}   帧数 ${clip.frame_count}\n`);
console.log('骨              旧rm 漂移  旧rm 摆幅  旧rm 最大帧间 ' + variants.map(([n]) => `${n} 漂移/摆幅`).join('  '));
for (const k of Object.keys(A)) {
  if (k.startsWith('__')) continue;
  const a = A[k];
  let line = `${k.padEnd(14)}${a.drift.toFixed(0).padStart(8)}°${a.span.toFixed(0).padStart(8)}°${a.maxStep.toFixed(1).padStart(10)}°`;
  for (const [, o] of outs) line += `   ${o[k].drift.toFixed(0).padStart(4)}/${o[k].span.toFixed(0)}°`;
  console.log(line);
}
console.log('\n世界朝向最大帧间变化（3 帧采样，越小越平顺）  骨          旧rm  ' + variants.map(([n]) => n).join('  '));
for (const k of Object.keys(A.__step)) {
  const vals = [A.__step[k], ...outs.map(([, o]) => o.__step[k])];
  if (Math.max(...vals) < 8) continue;
  console.log(`                                            ${k.padEnd(13)}${vals.map((v) => v.toFixed(1).padStart(6) + '°').join(' ')}`);
}
const da = A.__dirErr, db = B.__dirErr;
console.log(`\n骨段方向与源的平均/最大偏差   旧rm ${da.avg.toFixed(2)}° / ${da.max.toFixed(2)}°   st ${db.avg.toFixed(2)}° / ${db.max.toFixed(2)}°`);