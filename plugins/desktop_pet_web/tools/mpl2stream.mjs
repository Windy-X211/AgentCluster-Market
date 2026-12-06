// mpl2stream.mjs —— MPL（语义姿势脚本）→ 本插件流式自定义动画
//
//   node tools/mpl2stream.mjs --file mpl/burpee.mpl --dump           # 只解析，打印结构
//   node tools/mpl2stream.mjs --file mpl/burpee.mpl --still squat    # 摆一个静态姿势（--hold 3000 保持）
//   node tools/mpl2stream.mjs --file mpl/burpee.mpl --play           # 按 @animation 播放一遍
//   node tools/mpl2stream.mjs --file mpl/burpee.mpl --play --json out.json --keep
//
// 设计要点：
//   1. 语义轴不抄 MMD 常量表（那是 MMD 骨骼局部系的数值），从模型绑定姿态现算：
//      bend 轴 = normalize(cross(骨段方向, 角色朝前))
//      sway 轴 = normalize(cross(骨段方向, 角色朝上))，竖直骨段退化时用「角色朝前」
//      turn 轴 = 角色朝上
//      换模型自动适配，不需要每个模型改一张表。
//   2. 插件侧 q = restQ_local · delta，所以 delta = Qw⁻¹ · R · Qw
//      （Qw = 该骨绑定姿态世界朝向，R = 角色空间旋转）。渲染端零改动。
//   3. 输出走 euler 通道：rotation 用 delta 的 XYZ 欧拉（与 quatFromDeg 同序）+ 位移通道
//      （quat 流一个骨只能占 4 个分量，塞不进 translation）。
//   4. 关键帧按 fps 采样成等间隔行，start_stream 一次灌进去，插件按 interval 播。

import fs from 'node:fs';
import * as THREE from 'three';
import { connect } from './petws.mjs';

/* ------------------------------------------------------------------ 语法 */

const BONE_ALIAS = {
  root: 'hips', base: 'hips', center: 'hips', hips: 'hips',
  spine: 'spine', upper_body: 'spine', waist: 'spine',
  chest: 'chest', upper_chest: 'upperChest', upperChest: 'upperChest',
  neck: 'neck', head: 'head',
  shoulder_l: 'leftShoulder', shoulder_r: 'rightShoulder',
  arm_l: 'leftUpperArm', arm_r: 'rightUpperArm',
  elbow_l: 'leftLowerArm', elbow_r: 'rightLowerArm',
  wrist_l: 'leftHand', wrist_r: 'rightHand',
  leg_l: 'leftUpperLeg', leg_r: 'rightUpperLeg',
  knee_l: 'leftLowerLeg', knee_r: 'rightLowerLeg',
  ankle_l: 'leftFoot', ankle_r: 'rightFoot',
  foot_l: 'leftFoot', foot_r: 'rightFoot',
  hand_l: 'leftHand', hand_r: 'rightHand',
  toe_l: 'leftToes', toe_r: 'rightToes',
};

const ARM_BONES = new Set(['leftShoulder', 'rightShoulder', 'leftUpperArm', 'rightUpperArm', 'leftLowerArm', 'rightLowerArm', 'leftHand', 'rightHand']);
const LEG_BONES = new Set(['leftUpperLeg', 'rightUpperLeg', 'leftLowerLeg', 'rightLowerLeg', 'leftFoot', 'rightFoot', 'leftToes', 'rightToes']);

const boneKind = (n) => (n === 'hips' ? 'hips' : ARM_BONES.has(n) ? 'arm' : LEG_BONES.has(n) ? 'leg' : 'spine');

function parseStatement(stmt) {
  const s = stmt.trim();
  if (!s) return null;
  const out = [];
  let bone = null;
  for (const raw of s.split(',').map((x) => x.trim()).filter(Boolean)) {
    const tok = raw.split(/\s+/);
    if (tok[0] === 'ground') { out.push({ bone: null, action: 'ground', on: tok[1] !== 'off' }); continue; }
    if (BONE_ALIAS[tok[0]]) { bone = BONE_ALIAS[tok[0]]; tok.shift(); }
    if (!bone) throw new Error('缺少骨骼名 ← ' + raw);
    if (tok[0] === 'reset') { out.push({ bone, action: 'reset' }); continue; }
    const deg = Number(tok[2] ?? 0);
    if (!Number.isFinite(deg)) throw new Error('角度不合法: ' + raw);
    out.push({ bone, action: tok[0], dir: tok[1], deg });
  }
  return out;
}

export function parseMPL(text) {
  const src = text.replace(/\/\/[^\n]*/g, '').replace(/\/\*[\s\S]*?\*\//g, '');
  const poses = new Map();
  const anims = new Map();
  const loops = new Map();     // animation -> [a, b]（无限循环尾段，秒）
  let main = null;
  let m;
  const poseRe = /@pose\s+([A-Za-z_]\w*)\s*\{([\s\S]*?)\}/g;
  while ((m = poseRe.exec(src))) {
    poses.set(m[1], m[2].split(';').map((s) => s.trim()).filter(Boolean).map(parseStatement).filter(Boolean).flat());
  }
  const dirRe = /^(repeat|loop)\s+([\d.]+)\s*\.\.\s*([\d.]+)(?:\s+(\d+))?$/;
  const animRe = /@animation\s+([A-Za-z_]\w*)\s*\{([\s\S]*?)\}/g;
  while ((m = animRe.exec(src))) {
    const keys = [];
    const dirs = [];
    for (const line of m[2].split(';')) {
      const t = line.trim();
      if (!t) continue;
      const km = t.match(/^([\d.]+)\s*:\s*([A-Za-z_]\w*)$/);
      if (km) { keys.push({ t: Number(km[1]), pose: km[2] }); continue; }
      const dm = t.match(dirRe);
      if (dm) {
        dirs.push({ type: dm[1], a: Number(dm[2]), b: Number(dm[3]), n: dm[4] ? Number(dm[4]) : null, raw: t });
        continue;
      }
      throw new Error('@animation 行不合法: ' + t);
    }
    keys.sort((a, b) => a.t - b.t);
    const { list, loop } = expandKeys(keys, dirs);
    anims.set(m[1], list);
    if (loop) loops.set(m[1], loop);
  }
  const mm = src.match(/main\s*\{\s*([A-Za-z_]\w*)\s*;?\s*\}/);
  if (mm) main = mm[1];
  return { poses, anims, main, loops };
}

/* repeat <a>..<b> <次数>：把区间播 n 遍（含第一遍），之后的动作时间整体后移
 * loop   <a>..<b>       ：区间无限循环，必须是整条动画的结尾
 * 两条指令里的 a/b 都按**脚本里写的关键帧时间**解释（不是展开后的时间），
 * 因此 repeat 也能写在 loop 前面，互不干扰。 */
function expandKeys(keys, dirs) {
  const orig = keys.map((k) => ({ ...k }));
  const idx = (t) => orig.findIndex((k) => Math.abs(k.t - t) < 1e-6);
  const reps = [];
  let loopSpec = null;

  for (const d of dirs) {
    const ia = idx(d.a);
    const ib = idx(d.b);
    if (ia < 0 || ib < 0 || ia === ib) {
      throw new Error(`${d.raw}：起止必须是已有关键帧时间点，且不能相同`);
    }
    if (orig[ia].pose !== orig[ib].pose) {
      throw new Error(`${d.raw}：段首尾必须是同一个姿势（现在是 ${orig[ia].pose} → ${orig[ib].pose}），否则重复/回环时会跳帧`);
    }
    if (d.type === 'loop') {
      if (loopSpec) throw new Error('一条动画只能有一个 loop 段');
      if (ib !== orig.length - 1) {
        throw new Error(`loop 段必须在动画结尾：现在 ${d.b}s 后面还有关键帧到 ${orig[orig.length - 1].t}s`);
      }
      loopSpec = { ia, ib, raw: d.raw };
    } else {
      const n = d.n == null ? 1 : d.n;
      if (n < 2) throw new Error(`${d.raw}：次数要 ≥ 2（等于 1 没有意义）`);
      if (reps.some((r) => !(ib < r.ia || ia > r.ib))) throw new Error(`${d.raw}：repeat 段之间不能重叠`);
      reps.push({ ia, ib, n, raw: d.raw });
    }
  }
  if (loopSpec && reps.some((r) => !(r.ib < loopSpec.ia || r.ia > loopSpec.ib))) {
    throw new Error(`${loopSpec.raw}：loop 段不能和 repeat 段重叠`);
  }

  reps.sort((x, y) => x.ia - y.ia);
  const out = [];
  const mapped = new Map();      // 原始时间 -> 展开后时间
  let shift = 0;
  for (let i = 0; i < orig.length; i++) {
    mapped.set(orig[i].t, +(orig[i].t + shift).toFixed(4));
    out.push({ t: mapped.get(orig[i].t), pose: orig[i].pose });
    const rep = reps.find((x) => x.ib === i);
    if (rep && i === rep.ib) {
      const span = orig[rep.ib].t - orig[rep.ia].t;
      for (let r = 1; r < rep.n; r++) {
        for (let j = rep.ia + 1; j <= rep.ib; j++) {
          out.push({ t: +(orig[j].t + shift + span * r).toFixed(4), pose: orig[j].pose });
        }
      }
      shift += span * (rep.n - 1);
    }
  }

  out.sort((x, y) => x.t - y.t);
  const dedup = out.filter((k, i) => i === 0 || Math.abs(k.t - out[i - 1].t) > 1e-6);
  const loop = loopSpec ? [mapped.get(orig[loopSpec.ia].t), mapped.get(orig[loopSpec.ib].t)] : null;
  return { list: dedup, loop };
}

/* ------------------------------------------------------- 模型语义轴标定 */

const rest = { bones: {}, hipsY: 0.9, fwd: new THREE.Vector3(0, 0, 1) };

function buildBasis(restBones, hipsY) {
  const V = (p) => new THREE.Vector3(p[0], p[1], p[2]);
  const pos = {};
  const qw = {};
  for (const [k, v] of Object.entries(restBones)) {
    pos[k] = V(v.p);
    qw[k] = new THREE.Quaternion(v.q[0], v.q[1], v.q[2], v.q[3]);
  }

  // 角色朝前 = 脚趾相对脚踝的水平方向（比硬编码 +Z 稳）
  const fwd = new THREE.Vector3(0, 0, 1);
  if (pos.leftToes && pos.leftFoot) {
    fwd.copy(pos.leftToes).sub(pos.leftFoot);
    fwd.y = 0;
    if (fwd.lengthSq() > 1e-6) fwd.normalize(); else fwd.set(0, 0, 1);
  }
  const up = new THREE.Vector3(0, 1, 0);

  const CHILD = {
    hips: 'spine', spine: 'chest', chest: 'upperChest', upperChest: 'neck', neck: 'head',
    leftShoulder: 'leftUpperArm', leftUpperArm: 'leftLowerArm', leftLowerArm: 'leftHand',
    rightShoulder: 'rightUpperArm', rightUpperArm: 'rightLowerArm', rightLowerArm: 'rightHand',
    leftUpperLeg: 'leftLowerLeg', leftLowerLeg: 'leftFoot', leftFoot: 'leftToes',
    rightUpperLeg: 'rightLowerLeg', rightLowerLeg: 'rightFoot', rightFoot: 'rightToes',
  };
  const LEAF_FROM_PARENT = {
    head: 'neck', leftHand: 'leftLowerArm', rightHand: 'rightLowerArm',
    leftToes: 'leftFoot', rightToes: 'rightFoot',
  };

  const bones = {};
  for (const name of Object.keys(pos)) {
    let dir = null;
    const c = CHILD[name];
    if (c && pos[c]) dir = pos[c].clone().sub(pos[name]);
    else if (LEAF_FROM_PARENT[name]) dir = pos[name].clone().sub(pos[LEAF_FROM_PARENT[name]]);
    if (!dir || dir.lengthSq() < 1e-8) dir = up.clone();
    dir.normalize();

    const aBend = new THREE.Vector3().crossVectors(dir, fwd);
    if (aBend.lengthSq() < 1e-6) aBend.set(1, 0, 0);
    aBend.normalize();

    const aSway = new THREE.Vector3().crossVectors(dir, up);
    if (aSway.lengthSq() < 0.04) aSway.copy(fwd).clone().normalize();
    else aSway.normalize();

    bones[name] = { kind: boneKind(name), dir, qw: qw[name], aBend, aSway, aTurn: new THREE.Vector3(0, 1, 0) };
  }
  rest.bones = bones;
  rest.hipsY = hipsY;
  rest.fwd = fwd;
  rest.up = up;
  rest.pos = pos;
  rest.qw = qw;
  return rest;
}

/* ------------------------------------------------------ 脚落地自校正（A） */
/* 纯 FK 管线里没有任何接触约束，姿态是「关节角 → 结果」。这里反过来解一次：
 * 已知大腿/膝的角度（意图），求髋要放多高才能让脚踝回到绑定姿态的高度，
 * 同时把脚掌的水平漂移抵掉。等价于「脚钉死，反求骨盆」。 */

function fkAnkle(side, map) {
  const p = rest.pos;
  const qw = rest.qw;
  const B = { hips: 'hips', leg: side === 'l' ? 'leftUpperLeg' : 'rightUpperLeg', knee: side === 'l' ? 'leftLowerLeg' : 'rightLowerLeg', foot: side === 'l' ? 'leftFoot' : 'rightFoot' };
  if (!p[B.leg] || !p[B.knee] || !p[B.foot] || !p[B.hips]) return null;

  const e = (n) => map.get(n) || EMPTY();
  const hips = e('hips');
  // 骨骼旋转是叠加在绑定姿态上的世界旋转；子骨再叠父骨
  const qH = hips.R.clone();
  const qL = qH.clone().multiply(e(B.leg).R);
  const qK = qL.clone().multiply(e(B.knee).R);

  const o1 = p[B.leg].clone().sub(p[B.hips]).applyQuaternion(qH);
  const o2 = p[B.knee].clone().sub(p[B.leg]).applyQuaternion(qL);
  const o3 = p[B.foot].clone().sub(p[B.knee]).applyQuaternion(qK);

  const ankle = p[B.hips].clone().add(hips.T).add(o1).add(o2).add(o3);
  return { ankle, rest: p[B.foot].clone() };
}

/** 把 hips 的位移修正到「双脚踩在绑定姿态的地面位置」；返回修正量（米） */
function groundFix(map) {
  const fixes = [];
  for (const side of ['l', 'r']) {
    const r = fkAnkle(side, map);
    if (r) fixes.push(r.ankle.clone().sub(r.rest));
  }
  if (!fixes.length) return { dy: 0, dz: 0, residual: 0 };

  // 左右脚取平均：髋只有一组自由度，两脚不可能同时完全对齐
  const corr = new THREE.Vector3();
  for (const f of fixes) corr.add(f);
  corr.multiplyScalar(1 / fixes.length);

  const dy = corr.dot(rest.up);
  const dz = corr.dot(rest.fwd);

  if (!map.has('hips')) map.set('hips', { R: new THREE.Quaternion(), T: new THREE.Vector3() });
  const hips = map.get('hips');
  hips.T.y -= dy;
  hips.T.addScaledVector(rest.fwd, -dz);

  // 残差：修正后左右脚离地高度（米）
  let residual = 0;
  for (const side of ['l', 'r']) {
    const r = fkAnkle(side, map);
    if (r) residual = Math.max(residual, Math.abs(r.ankle.y - r.rest.y));
  }
  return { dy, dz, residual };
}

/* --------------------------------------------------- 双骨 IK + 接触点（B） */
/* 接触语义：把脚踝 / 手腕钉在世界坐标的某一点上，反解大腿-膝、上臂-肘。
 * 骨骼链、骨长、静息朝向全部来自绑定姿态快照，换模型不用改代码。
 * 每个 pose 先按「躯干意图」（脊柱/髋旋转 + 髋位移）做一次 FK，得到肩点和髋点，
 * 再用两条 2-bone IK 去够接触点，够不到就夹到最大伸展并报残差。 */

const CHAIN = {
  torso: ['hips', 'spine', 'chest', 'upperChest', 'neck', 'head'],
  armL: ['leftShoulder', 'leftUpperArm', 'leftLowerArm', 'leftHand'],
  armR: ['rightShoulder', 'rightUpperArm', 'rightLowerArm', 'rightHand'],
  legL: ['leftUpperLeg', 'leftLowerLeg', 'leftFoot'],
  legR: ['rightUpperLeg', 'rightLowerLeg', 'rightFoot'],
};

const R_ID = () => new THREE.Quaternion();
const clampf = (v, a, b) => Math.min(b, Math.max(a, v));

/** 只按躯干旋转 + 髋位移做 FK，得到各关节的世界朝向 W 与位置 P */
function fkAll(map) {
  const p = rest.pos;
  const W = new Map();
  const P = new Map();
  const R = (n) => (map.get(n)?.R ?? R_ID());

  if (!p.hips) return { W, P };

  const hips = map.get('hips');
  P.set('hips', p.hips.clone().add(hips?.T ?? new THREE.Vector3()));
  W.set('hips', R('hips').clone());

  const walk = (child, parent) => {
    if (!p[child] || !p[parent]) return false;
    P.set(child, P.get(parent).clone().add(p[child].clone().sub(p[parent]).applyQuaternion(W.get(parent))));
    W.set(child, W.get(parent).clone().multiply(R(child)));
    return true;
  };

  let prev = 'hips';
  for (const b of CHAIN.torso.slice(1)) {
    if (!p[b]) continue;
    walk(b, prev);
    prev = b;
  }

  for (const [side, chain] of [['l', CHAIN.armL], ['r', CHAIN.armR]]) {
    if (!p[chain[0]]) continue;
    walk(chain[0], prev);                    // 肩挂在最靠下的那段躯干上
    for (let i = 1; i < chain.length; i++) walk(chain[i], chain[i - 1]);
  }
  for (const side of ['legL', 'legR']) {
    const chain = CHAIN[side];
    if (!p[chain[0]]) continue;
    walk(chain[0], 'hips');
    for (let i = 1; i < chain.length; i++) walk(chain[i], chain[i - 1]);
  }
  return { W, P };
}

/** 解析双骨 IK：root 出发，够 target；pole 决定关节往哪边鼓 */
function ik2(root, target, a, b, pole) {
  const v = target.clone().sub(root);
  const dRaw = v.length();
  const dMax = (a + b) * 0.999;
  const d = clampf(dRaw, Math.abs(a - b) * 1.001 + 1e-4, dMax);
  const dir = v.clone().normalize();

  const cosA = clampf((a * a + d * d - b * b) / (2 * a * d), -1, 1);
  const alpha = Math.acos(cosA);

  let axis = new THREE.Vector3().crossVectors(dir, pole);
  // 极点与骨骼方向接近平行时叉积退化（数值噪声主导轴向），关节会被甩到侧面/地下。
  // 阈值放宽到 sin≈0.25（约 14°），并回退到上方向，保证躺姿时关节朝上鼓。
  if (axis.length() < 0.25) axis = new THREE.Vector3().crossVectors(dir, rest.up);
  if (axis.lengthSq() < 1e-8) axis = new THREE.Vector3().crossVectors(dir, rest.fwd);
  axis.normalize();

  const upperDir = dir.clone().applyAxisAngle(axis, alpha).normalize();
  const joint = root.clone().addScaledVector(upperDir, a);
  const lowerDir = target.clone().sub(joint).normalize();
  return { upperDir, lowerDir, reach: dRaw / (a + b), residual: Math.max(0, dRaw - dMax) };
}

const qFrom = (from, to) => new THREE.Quaternion().setFromUnitVectors(from.clone().normalize(), to.clone().normalize());

/** 解一条腿：脚踝钉在 target，脚趾朝 toeDir（默认为「脚掌朝前平放」） */
function solveLeg(side, map, target, fk, toeTarget) {
  const p = rest.pos;
  const leg = side === 'l' ? 'leftUpperLeg' : 'rightUpperLeg';
  const knee = side === 'l' ? 'leftLowerLeg' : 'rightLowerLeg';
  const foot = side === 'l' ? 'leftFoot' : 'rightFoot';
  const toes = side === 'l' ? 'leftToes' : 'rightToes';
  if (!p[leg] || !p[knee] || !p[foot]) return null;

  const a = p[knee].distanceTo(p[leg]);
  const b = p[foot].distanceTo(p[knee]);
  const ik = ik2(fk.P.get(leg), target, a, b, rest.fwd);

  // 大腿世界旋转：静息世界方向 → 目标方向
  const restThigh = p[knee].clone().sub(p[leg]);
  const Wthigh = qFrom(restThigh, ik.upperDir);
  const Wh = fk.W.get('hips').clone();
  map.set(leg, { R: Wh.clone().invert().multiply(Wthigh), T: new THREE.Vector3() });

  const Wknee = qFrom(p[foot].clone().sub(p[knee]), ik.lowerDir);
  map.set(knee, { R: Wthigh.clone().invert().multiply(Wknee), T: new THREE.Vector3() });

  // 脚掌朝向：平放 = 脚趾指向身前；蹬地 = 脚趾指向身后偏下
  if (p[toes]) {
    const tip = toeTarget ?? target.clone().addScaledVector(rest.fwd, 0.065);
    const Wfoot = qFrom(p[toes].clone().sub(p[foot]), tip.clone().sub(target));
    map.set(foot, { R: Wknee.clone().invert().multiply(Wfoot), T: new THREE.Vector3() });
  }
  return { reach: ik.reach, residual: ik.residual, y: target.y };
}

/** 解一条手臂：手腕钉在 target */
function solveArm(side, map, target, fk) {
  const p = rest.pos;
  const up = side === 'l' ? 'leftUpperArm' : 'rightUpperArm';
  const lo = side === 'l' ? 'leftLowerArm' : 'rightLowerArm';
  const hand = side === 'l' ? 'leftHand' : 'rightHand';
  if (!p[up] || !p[lo] || !p[hand] || !fk.P.get(up)) return null;

  const a = p[lo].distanceTo(p[up]);
  const b = p[hand].distanceTo(p[lo]);
  const pole = rest.fwd.clone().negate();          // 肘尖朝后
  const ik = ik2(fk.P.get(up), target, a, b, pole);

  const Wup = qFrom(p[lo].clone().sub(p[up]), ik.upperDir);
  const parent = side === 'l' ? 'leftShoulder' : 'rightShoulder';
  const Wp = fk.W.get(parent) || fk.W.get('chest') || fk.W.get('hips');
  map.set(up, { R: Wp.clone().invert().multiply(Wup), T: new THREE.Vector3() });

  const Wlo = qFrom(p[hand].clone().sub(p[lo]), ik.lowerDir);
  map.set(lo, { R: Wup.clone().invert().multiply(Wlo), T: new THREE.Vector3() });

  // 手掌压平：指骨朝身前、掌心朝下（钉地时手才像"撑着"，而不是垂着）
  if (rest.bones[hand]?.dir) {
    const W_hand = qFrom(rest.bones[hand].dir, rest.fwd);
    map.set(hand, { R: Wlo.clone().invert().multiply(W_hand), T: new THREE.Vector3() });
  }
  return { reach: ik.reach, residual: ik.residual, y: target.y };
}

/* ------------------------------------------------------------ 姿态求值 */

const DEG = Math.PI / 180;
const axisRot = (axis, deg) => new THREE.Quaternion().setFromAxisAngle(axis, deg * DEG);

function dirSpec(kind, action, dir) {
  if (action === 'bend') return { ax: 'aBend', s: dir === 'backward' ? -1 : 1 };
  if (action === 'turn') return { ax: 'aTurn', s: dir === 'right' ? -1 : 1 };
  if (action === 'sway') {
    if (dir === 'up') return { ax: 'aSway', s: 1 };
    if (dir === 'down') return { ax: 'aSway', s: -1 };
    return { ax: 'aSway', s: dir === 'left' ? -1 : 1 };
  }
  if (action === 'raise') return { ax: 'aSway', s: dir === 'down' ? -1 : 1 };
  return null;
}

function evalBone(name, stmts) {
  const b = rest.bones[name];
  const R = new THREE.Quaternion();
  const T = new THREE.Vector3();
  if (!b) throw new Error('模型缺骨骼: ' + name);
  for (const s of stmts) {
    if (s.action === 'reset') { R.identity(); T.set(0, 0, 0); continue; }
    if (s.action === 'move') {
      const v = new THREE.Vector3();
      if (s.dir === 'up') v.y = 1; else if (s.dir === 'down') v.y = -1;
      else if (s.dir === 'left') v.x = 1; else if (s.dir === 'right') v.x = -1;
      else if (s.dir === 'forward') v.z = 1; else if (s.dir === 'backward') v.z = -1;
      T.addScaledVector(v, s.deg);
      continue;
    }
    const m = dirSpec(b.kind, s.action, s.dir);
    if (!m) throw new Error(`未知动作 ${s.action} ${s.dir}`);
    R.multiply(axisRot(b[m.ax], m.s * s.deg));
  }
  return { R, T };
}

function evalPose(stmts) {
  let ground = true;
  let hasMove = false;
  const pins = new Map();
  const byBone = new Map();
  for (const s of stmts) {
    if (s.action === 'ground') { ground = !!s.on; continue; }
    if (s.action === 'pin') { pins.set(s.bone, { dir: s.dir, v: s.deg }); continue; }
    if (s.action === 'move') hasMove = true;
    if (!byBone.has(s.bone)) byBone.set(s.bone, []);
    byBone.get(s.bone).push(s);
  }
  const out = new Map();
  for (const [bone, list] of byBone) out.set(bone, evalBone(bone, list));
  return { map: out, ground, pins, hasMove };
}

/** 接触点目标：脚踝钉在地面某个位置；手腕钉在地面某个前伸距离 */
function footTarget(bone, pin) {
  const rest0 = rest.pos[bone];
  const t = rest0.clone();
  if (!pin) return t;
  const v = pin.v || 0;
  if (pin.dir === 'backward') t.addScaledVector(rest.fwd, -v);
  else if (pin.dir === 'forward') t.addScaledVector(rest.fwd, v);
  else if (pin.dir === 'left') t.x += v;
  else if (pin.dir === 'right') t.x -= v;
  return t;
}

function wristTarget(bone, pin) {
  const side = bone.startsWith('left') ? 'l' : 'r';
  const up = side === 'l' ? 'leftUpperArm' : 'rightUpperArm';
  const t = rest.pos[bone].clone();
  t.y = 0.03;
  t.x = (rest.pos[up]?.x ?? t.x * 0.25) * 1.6;   // 手放在肩宽略外侧，而不是 T-pose 的臂端
  if (pin) {
    const v = pin.v || 0;
    if (pin.dir === 'floor' || pin.dir === 'forward') t.z = rest.pos.hips.z + v;
    else if (pin.dir === 'up' || pin.dir === 'down') t.y = v;
  }
  return t;
}

/* 带落地校正 + 接触点 IK 的求值（同一段语句只算一次） */
const poseCache = new WeakMap();
function solvePose(stmts) {
  let hit = poseCache.get(stmts);
  if (hit) return hit;

  const raw = evalPose(stmts);
  const map = raw.map;

  // 1) 脚钉在默认位置时，先用 A 的方法把髋高垫对（省得每个 pose 手写 move down）
  const footPinBones = [...raw.pins.keys()].filter((b) => /Foot$/.test(b));
  const customFoot = footPinBones.some((b) => raw.pins.get(b).dir !== 'none');
  const fix = (raw.ground && !raw.hasMove && !customFoot)
    ? groundFix(map)
    : { dy: 0, dz: 0, residual: 0 };

  // 2) 躯干 FK
  const fk = fkAll(map);

  // 3) 腿：接地就解 IK（脚踝钉在地面），腾空就用 pose 里的角度
  const legReport = {};
  if (raw.ground) {
    for (const side of ['l', 'r']) {
      const foot = side === 'l' ? 'leftFoot' : 'rightFoot';
      const pin = raw.pins.get(foot);
      const tp = footTarget(foot, pin);
      // 脚在身后（平板支撑）= 踮脚尖：脚跟抬起，脚趾落在踝前下方
      const behind = pin && pin.dir === 'backward' && (pin.v || 0) > 0.15;
      const toe = behind
        ? new THREE.Vector3(tp.x, 0.045, tp.z + 0.045)
        : null;
      const r = solveLeg(side, map, tp, fk, toe);
      if (r) legReport[side] = r;
    }
  }

  // 4) 手腕钉点（解 IK 用的是腿解完之后的 map，躯干部分不变）
  const armReport = {};
  for (const side of ['l', 'r']) {
    const hand = side === 'l' ? 'leftHand' : 'rightHand';
    const pin = raw.pins.get(hand);
    if (!pin) continue;
    const r = solveArm(side, map, wristTarget(hand, pin), fk);
    if (r) armReport[side] = r;
  }

  hit = { map, ground: raw.ground, fix, legs: legReport, arms: armReport };
  hit.pts = {
    hips: fk.P.get('hips')?.clone(),
    chest: fk.P.get('chest')?.clone(),
    shoulder: fk.P.get('leftUpperArm')?.clone(),
    head: fk.P.get('head')?.clone(),
    ankle: fk.P.get('leftFoot')?.clone(),
    wrist: wristTarget('leftHand', raw.pins.get('leftHand')),
  };
  poseCache.set(stmts, hit);
  return hit;
}

/* -------------------------------------------------------------- 烘焙 */

const EMPTY = () => ({ R: new THREE.Quaternion(), T: new THREE.Vector3() });

function bake(keys, poses, fps, durSec) {
  const all = new Set();
  for (const k of keys) for (const b of solvePose(poses.get(k.pose)).map.keys()) all.add(b);
  const bonesList = [...all].sort();

  const moved = bonesList.filter((b) => {
    for (const k of keys) {
      const s = solvePose(poses.get(k.pose)).map.get(b);
      if (s && s.T.lengthSq() > 1e-10) return true;
    }
    return false;
  });

  const params = [];
  for (const b of bonesList) params.push(`${b}.rotation.x`, `${b}.rotation.y`, `${b}.rotation.z`);
  for (const b of moved) params.push(`${b}.translation.x`, `${b}.translation.y`, `${b}.translation.z`);

  const n = Math.max(2, Math.round(durSec * fps));
  const rows = [];
  const prevEuler = new Map();

  for (let i = 0; i < n; i++) {
    const t = (i / (n - 1)) * durSec;
    let k = 0;
    while (k < keys.length - 1 && keys[k + 1].t <= t) k++;
    const k0 = keys[k];
    const k1 = keys[Math.min(k + 1, keys.length - 1)];
    let f = k1 === k0 ? 0 : (t - k0.t) / Math.max(1e-6, k1.t - k0.t);
    f = Math.min(1, Math.max(0, f));
    f = f * f * (3 - 2 * f);

    const p0 = solvePose(poses.get(k0.pose)).map;
    const p1 = solvePose(poses.get(k1.pose)).map;
    const row = [];

    for (const name of bonesList) {
      const b = rest.bones[name];
      const a = p0.get(name) || EMPTY();
      const c = p1.get(name) || EMPTY();
      const q0 = a.R.clone();
      const q1 = c.R.clone();
      if (q0.dot(q1) < 0) q1.set(-q1.x, -q1.y, -q1.z, -q1.w);
      const R = q0.clone().slerp(q1, f);

      const inv = b.qw.clone().invert();
      const delta = inv.clone().multiply(R).multiply(b.qw);
      const e = new THREE.Euler().setFromQuaternion(delta, 'XYZ');
      const deg = [e.x / DEG, e.y / DEG, e.z / DEG];
      const prev = prevEuler.get(name);
      if (prev) for (let j = 0; j < 3; j++) {
        while (deg[j] - prev[j] > 180) deg[j] -= 360;
        while (deg[j] - prev[j] < -180) deg[j] += 360;
      }
      prevEuler.set(name, deg);
      row.push(deg[0], deg[1], deg[2]);
    }

    for (const name of moved) {
      const b = rest.bones[name];
      const a = p0.get(name) || EMPTY();
      const c = p1.get(name) || EMPTY();
      const Tw = a.T.clone().lerp(c.T, f);
      const Tl = Tw.applyQuaternion(b.qw.clone().invert());
      row.push(Tl.x, Tl.y, Tl.z);
    }
    rows.push(row);
  }
  return { params, rows, bones: bonesList, moved };
}

/* -------------------------------------------------------------- 播放 */

async function play(pet, baked, { fps, repeat = false, fade = 220 }) {
  return pet.call('start_stream', {
    stream_data: {
      format: 'euler',
      interval: Math.round(1000 / fps),
      params: baked.params,
      values: baked.rows.map((r) => r.map((v) => +v.toFixed(4))),
      repeat,
      fade_ms: fade,
    },
  });
}

/* ------------------------------------------------------------------ CLI */

const argv = process.argv.slice(2);
const arg = (k, d) => {
  const i = argv.indexOf('--' + k);
  if (i < 0) return d;
  const v = argv[i + 1];
  return v == null || v.startsWith('--') ? true : v;
};
const FILE = arg('file', null);
const FPS = Number(arg('fps', 30));
const PORT = Number(arg('port', 8765));
if (!FILE) {
  console.error('用法: node tools/mpl2stream.mjs --file x.mpl [--dump|--still pose|--play] [--fps 30]');
  process.exit(1);
}

const { poses, anims, main, loops } = parseMPL(fs.readFileSync(FILE, 'utf8'));
const pet = await connect(PORT);
const info = await pet.call('bone.rest');
buildBasis(info.bones, info.hipsY);
console.log(`[mpl] 模型=${info.model} hipsY=${info.hipsY} 前向=(${rest.fwd.toArray().map((x) => x.toFixed(2)).join(',')})`);

if (arg('dump')) {
  console.log(`[mpl] pose=${poses.size} animation=${anims.size} main=${main}`);
  for (const [n, k] of anims) {
    const lp = loops.get(n);
    console.log('  @animation', n, k.map((x) => `${x.t}s→${x.pose}`).join('  '));
    if (lp) console.log(`      loop ${lp[0]}..${lp[1]}s（尾段无限循环）`);
  }
  for (const [n, s] of poses) {
    const r = solvePose(s);
    const tag = r.ground ? '落地' : '腾空';
    console.log(`  @pose ${n.padEnd(11)} ${tag}  ΔY=${(-r.fix.dy).toFixed(3)}  ΔZ=${(-r.fix.dz).toFixed(3)}  残差=${(r.fix.residual * 1000).toFixed(1)}mm  ${s.length} stmt`);
    for (const [side, l] of Object.entries(r.legs)) {
      console.log(`      leg_${side} reach=${l.reach.toFixed(3)} 欠=${(l.residual * 1000).toFixed(0)}mm 踝Y=${l.y.toFixed(3)}`);
    }
    for (const [side, a] of Object.entries(r.arms)) {
      console.log(`      arm_${side} reach=${a.reach.toFixed(3)} 欠=${(a.residual * 1000).toFixed(0)}mm 腕Y=${a.y.toFixed(3)}`);
    }
    if (arg('probe')) {
      const f = (v) => (v ? v.toArray().map((x) => x.toFixed(3)).join(',') : '-');
      for (const [k, v] of Object.entries(r.pts)) console.log(`      ${k.padEnd(9)} ${f(v)}`);
    }
  }
  pet.close();
  process.exit(0);
}

if (arg('still')) {
  const name = arg('still');
  if (!poses.has(name)) throw new Error('没有这个 pose: ' + name);
  const one = bake([{ t: 0, pose: name }, { t: 1, pose: name }], poses, FPS, 0.05);
  const r = await play(pet, one, { fps: FPS, fade: 260 });
  console.log(`[mpl] still ${name} → ${one.params.length} 通道`, JSON.stringify(r));
  if (arg('hold')) await new Promise((res) => setTimeout(res, Number(arg('hold'))));
  else await new Promise((res) => setTimeout(res, 900));
  pet.close();
  process.exit(0);
}

/* --bake-json <路径>：只烘焙不自播，写一份和 BVH 帧数据同构的 JSON
 * （动画库的 MPL 条目走这条：主进程编译 → 渲染端当普通帧数据播） */
if (arg('bake-json')) {
  const name = main;
  if (!anims.has(name)) throw new Error('没有这个 animation: ' + name);
  const keys = anims.get(name);
  const dur = keys[keys.length - 1].t;
  const baked = bake(keys, poses, FPS, dur);
  const lp = loops.get(name) || null;
  const out = {
    format: 'euler',
    interval_ms: Math.round(1000 / FPS),
    fps: FPS,
    duration_ms: Math.round(dur * 1000),
    params: baked.params,
    values: baked.rows.map((r) => r.map((v) => +v.toFixed(4))),
    frames: baked.rows.length,
    bones: baked.bones.length,
    animation: name,
    // 有 loop 段时：播到 from_ms 之后回跳到 from_ms 无限循环（渲染端切片，从帧号 i0 = from_ms/interval）
    loop: lp ? { from_ms: Math.round(lp[0] * 1000), to_ms: Math.round(lp[1] * 1000) } : null,
  };
  fs.writeFileSync(arg('bake-json'), JSON.stringify(out));
  console.log(`[mpl] bake ${name} ${dur}s | ${baked.bones.length} 骨 / ${baked.params.length} 通道 / ${baked.rows.length} 帧`);
  pet.close();
  process.exit(0);
}

if (arg('play')) {
  const name = arg('play') === true ? main : arg('play');
  if (!anims.has(name)) throw new Error('没有这个 animation: ' + name);
  const keys = anims.get(name);
  const dur = keys[keys.length - 1].t;
  const lp = loops.get(name) || null;
  const fade = Number(arg('fade', 200));

  if (lp) {
    // 尾段无限循环：先播前缀（0~a），到点再切成 loop 段并 repeat
    const [a, b] = lp;
    if (a > 1e-6) {
      const head = keys.filter((k) => k.t <= a + 1e-6);
      const hb = bake(head, poses, FPS, a);
      await play(pet, hb, { fps: FPS, fade });
      console.log(`[mpl] play ${name} 前缀 0~${a}s | ${hb.rows.length} 帧`);
      await new Promise((res) => setTimeout(res, a * 1000));
    }
    const tailKeys = keys.filter((k) => k.t >= a - 1e-6).map((k) => ({ t: +(k.t - a).toFixed(4), pose: k.pose }));
    const tb = bake(tailKeys, poses, FPS, b - a);
    await play(pet, tb, { fps: FPS, fade, repeat: true });
    console.log(`[mpl] play ${name} 尾段 ${a}~${b}s 循环 | ${tb.rows.length} 帧`);
    await new Promise((res) => setTimeout(res, (b - a) * 1000 + 400));
    if (!arg('keep')) await pet.call('stop_stream');
  } else {
    const baked = bake(keys, poses, FPS, dur);
    const r = await play(pet, baked, { fps: FPS, fade });
    console.log(`[mpl] play ${name} ${dur}s | ${baked.bones.length} 骨 / ${baked.params.length} 通道 / ${baked.rows.length} 帧`, JSON.stringify(r));
    if (arg('json')) {
      fs.writeFileSync(arg('json'), JSON.stringify({ params: baked.params, interval: Math.round(1000 / FPS), rows: baked.rows }));
      console.log('[mpl] wrote', arg('json'));
    }
    await new Promise((res) => setTimeout(res, dur * 1000 + 500));
    if (!arg('keep')) await pet.call('stop_stream');
  }
  pet.close();
}