// 源数据自身的「绕骨轴扭转」有多大、会不会突变（与模型无关）
import fs from 'node:fs';
import * as THREE from 'three';

const NAME = process.argv[2] || 'dance_long_normal';
const clip = JSON.parse(fs.readFileSync(`E:\\3d-animations\\bvh_src\\${NAME}.json`, 'utf8'));
const deg = (r) => r * 180 / Math.PI;
const nb = clip.bones.length;

for (const bone of ['leftUpperLeg', 'leftLowerLeg', 'leftFoot', 'rightLowerLeg', 'rightFoot']) {
  const i = clip.bones.indexOf(bone);
  const child = clip.child[i];
  if (child < 0) { console.log(`${bone} 无子骨`); continue; }
  const a0 = new THREE.Vector3(...clip.offset[child]).normalize();  // 子骨在局部系里的方向（近似骨轴）
  // offset 是在"最近映射祖先"局部系里的静态位移，未必等于父系方向；改用 world 累积更准
  const series = [];
  let prevW = null;
  for (let f = 0; f < clip.frame_count; f++) {
    const row = clip.local[f];
    const q = new THREE.Quaternion(row[i * 4], row[i * 4 + 1], row[i * 4 + 2], row[i * 4 + 3]);
    const pc = clip.parent[i];
    let world = q.clone();
    if (pc >= 0) {
      // 简化：只用到父累积，需要重算整链
    }
    series.push(q);
  }
  // 重建世界累积后再取
  const worldSeries = [];
  for (let f = 0; f < clip.frame_count; f++) {
    const row = clip.local[f];
    const w = new Array(nb);
    for (let j = 0; j < nb; j++) {
      const q = new THREE.Quaternion(row[j * 4], row[j * 4 + 1], row[j * 4 + 2], row[j * 4 + 3]);
      const pj = clip.parent[j];
      w[j] = pj >= 0 ? w[pj].clone().multiply(q) : q.clone();
    }
    worldSeries.push(w);
  }
  // 源局部旋转的扭转：把「骨轴从 rest 方向摆到当前方向」的摆转除掉
  const axis = new THREE.Vector3();
  const i0 = child;
  // 骨轴用「父→子」在世界里的 rest 方向太绕；直接用该骨局部旋转的 twist 相对于其自身 X 轴更不稳定。
  // 改用：把世界朝向 W 的 twist 相对 "骨段方向对齐后" 的剩余量。
  const tws = [];
  for (let f = 0; f < clip.frame_count; f++) {
    const W = worldSeries[f][i];
    const Wc = worldSeries[f][i0];
    const Wp = clip.parent[i] >= 0 ? worldSeries[f][clip.parent[i]] : new THREE.Quaternion();
    const aCur = new THREE.Vector3(...clip.offset[i0]).normalize();
    // 骨段方向（世界里）= W 应用 aCur
    const dir = aCur.clone().applyQuaternion(W).normalize();
    const dirRest = aCur.clone().normalize();
    const swing = new THREE.Quaternion().setFromUnitVectors(dirRest, dir);
    const tw = swing.clone().invert().multiply(W);
    const ang = 2 * Math.acos(Math.min(1, Math.abs(tw.w)));
    const sg = (tw.x * dir.x + tw.y * dir.y + tw.z * dir.z) >= 0 ? 1 : -1;
    tws.push(sg * deg(ang));
  }
  const unw = [tws[0]];
  for (let k = 1; k < tws.length; k++) {
    let d = tws[k] - tws[k - 1];
    while (d > 180) d -= 360;
    while (d < -180) d += 360;
    unw.push(unw[k - 1] + d);
  }
  let maxStep = 0;
  for (let k = 1; k < tws.length; k++) {
    let d = tws[k] - tws[k - 1];
    while (d > 180) d -= 360;
    while (d < -180) d += 360;
    maxStep = Math.max(maxStep, Math.abs(d));
  }
  console.log(`${bone.padEnd(12)} 扭转范围 ${(Math.max(...unw) - Math.min(...unw)).toFixed(0)}°  首末 ${unw[0].toFixed(0)}→${unw[unw.length - 1].toFixed(0)}°  最大帧间 ${maxStep.toFixed(1)}°`);
}