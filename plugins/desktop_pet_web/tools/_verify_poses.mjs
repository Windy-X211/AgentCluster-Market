// _verify_poses.mjs —— 检查生成的动作文件：骨段方向 + 哪个面朝下
//   node tools/_verify_poses.mjs                       # 默认看正躺/晃腿/坐边
//   node tools/_verify_poses.mjs lie_straight_normal lie_curl_normal
import fs from 'node:fs';
import path from 'node:path';
import * as THREE from 'three';

const DIR = 'E:\\3d-animations\\bvh_src';
const names = process.argv.slice(2);
const files = names.length ? names : ['lie_straight_normal', 'lie_kick_normal', 'sit_edge_swing_normal'];

/* 参考站姿首帧的根旋转：qBody = 根世界旋转 · ref⁻¹，用它看"哪个面朝下" */
const ref = JSON.parse(fs.readFileSync(path.join(DIR, 'respond_normal.json'), 'utf8'));
const refQ = new THREE.Quaternion(ref.local[0][0], ref.local[0][1], ref.local[0][2], ref.local[0][3]).normalize();

const fmt = (v) => `(${v.x.toFixed(2)},${v.y.toFixed(2)},${v.z.toFixed(2)})`;

for (const nm of files) {
  const j = JSON.parse(fs.readFileSync(path.join(DIR, nm + '.json'), 'utf8'));
  const axis = j.bones.map((_, i) => {
    const s = j.child[i] >= 0 ? j.offset[j.child[i]] : j.offset[i];
    const v = new THREE.Vector3(s[0], s[1], s[2]);
    return v.lengthSq() < 1e-10 ? new THREE.Vector3(1, 0, 0) : v.normalize();
  });
  const build = (f) => {
    const row = j.local[f];
    const W = new Array(j.bones.length), P = new Array(j.bones.length);
    const dir = {};
    j.bones.forEach((n, i) => {
      const q = new THREE.Quaternion(row[i * 4], row[i * 4 + 1], row[i * 4 + 2], row[i * 4 + 3]);
      W[i] = j.parent[i] >= 0 ? W[j.parent[i]].clone().multiply(q) : q.clone();
      const off = new THREE.Vector3(j.offset[i][0], j.offset[i][1], j.offset[i][2]);
      P[i] = j.parent[i] >= 0 ? P[j.parent[i]].clone().add(off.applyQuaternion(W[j.parent[i]])) : off.clone();
      dir[n] = axis[i].clone().applyQuaternion(W[i]).normalize();
    });
    return { W, P, dir };
  };

  const f0 = build(0), fMid = build(Math.floor(j.frame_count / 2));
  const qBody = f0.W[0].clone().multiply(refQ.clone().invert()).normalize();
  const head = new THREE.Vector3(0, 1, 0).applyQuaternion(qBody);
  const back = new THREE.Vector3(0, 0, -1).applyQuaternion(qBody);
  const front = new THREE.Vector3(0, 0, 1).applyQuaternion(qBody);
  const left = new THREE.Vector3(1, 0, 0).applyQuaternion(qBody);

  console.log(`\n=== ${nm}  ${j.frame_count}帧 ${(j.duration_ms / 1000).toFixed(1)}s`);
  console.log(` 身体朝向: 头${fmt(head)}  后背${fmt(back)}  左侧${fmt(left)}`);
  console.log(`          → ${back.y < -0.7 ? '后背朝下（正躺 OK）'
    : left.y < -0.7 ? '左侧朝下（侧躺 OK）'
      : left.y > 0.7 ? '右侧朝下（侧躺 OK，镜像）'
        : front.y < -0.7 ? '正面朝下（俯卧 OK）'
          : '既没后背也没侧边也没正面朝下 · 不对'}`);
  for (const [tag, fr] of [['首帧', f0], ['中帧', fMid]]) {
    const d = fr.dir;
    console.log(` ${tag}: 髋${fmt(d.hips)} 头骨${fmt(d.head)} 左脚${fmt(d.leftFoot)} 左手${fmt(d.leftHand)}`);
    const degA = (a, b) => {
      const d = a.angleTo(b) * 180 / Math.PI;
      return Math.min(d, 180 - d).toFixed(1);   // 180° 也是同一条直线（手臂举过头顶那侧）
    };
    console.log(`        大臂↔同侧大腿: 左 ${degA(d.leftUpperArm, d.leftUpperLeg)}°  右 ${degA(d.rightUpperArm, d.rightUpperLeg)}°（侧躺应为 0°）`);
  }
  const ang = (p, q2) => {
    let m = 0;
    for (let i = 0; i < p.length; i += 4) {
      const a = new THREE.Quaternion(p[i], p[i + 1], p[i + 2], p[i + 3]);
      const b = new THREE.Quaternion(q2[i], q2[i + 1], q2[i + 2], q2[i + 3]);
      m = Math.max(m, a.angleTo(b) * 180 / Math.PI);
    }
    return m.toFixed(1);
  };
  /* 穿地检查：拿躯干最低点当地面，看腿有没有扎到地面以下 */
  const SUP = ['hips', 'spine', 'chest', 'neck', 'head', 'leftShoulder', 'rightShoulder', 'leftUpperLeg', 'rightUpperLeg'];
  const LEG = ['leftLowerLeg', 'leftFoot', 'leftToes', 'rightLowerLeg', 'rightFoot', 'rightToes'];
  let worst = -1e9, worstAt = '';
  for (let f = 0; f < j.frame_count; f++) {
    const { P } = build(f);
    let ground = 1e9;
    for (const b of SUP) { const i = j.bones.indexOf(b); if (i >= 0) ground = Math.min(ground, P[i].y); }
    for (const b of LEG) {
      const i = j.bones.indexOf(b);
      if (i < 0) continue;
      const pen = ground - P[i].y;
      if (pen > worst) { worst = pen; worstAt = b; }
    }
  }
  const penTxt = worst <= 0.3 ? '不穿地' : `穿地 ${worst.toFixed(0)}cm（${worstAt}）`;
  console.log(` 地面: ${penTxt}`);

  console.log(` loop: 首帧↔第2帧 ${ang(j.local[0], j.local[1])}°，首帧↔末帧 ${ang(j.local[0], j.local[j.frame_count - 1])}°（应≈一帧的量）`);
}