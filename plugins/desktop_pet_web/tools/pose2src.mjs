// pose2src.mjs —— 把「躺姿 / 坐姿」写成动作库文件（srcquat v1，和 bvh2src.mjs 同格式）
//
//   node tools/pose2src.mjs                       # 生成全部 8 套到 E:\3d-animations\bvh_src
//   node tools/pose2src.mjs --check               # 只打印参考站姿的方向，不写文件
//   node tools/pose2src.mjs --only lie_kick,sit_edge_swing
//
// 为什么不用 BVH 走一遍：
//   这个动作库的骨骼"静息"是一条沿 +X 的直线（见 bvh_src 里 offset 全是 [x,0,0]），
//   每一帧的 local 其实是「把直线骨架掰成真实朝向」的绝对局部旋转，
//   所以直接按"想要的骨段方向"反解 local 最稳：local = 父世界⁻¹ · swing(+X → 目标方向)。
//   bvh2src 里的全局竖直修正（fix）是拿双小腿方向求"上"的，躺姿势小腿是横的，
//   算出来会把整个人翻 90° 怼回竖直 —— 这里直接写 fix = 单位四元数，绕开它。
//
// 方向语义（全部在世界系里说，和现有动作文件一致）：
//   +Y 上  -Y 下  +Z 身体正前  +X 角色左手边
//   腿：pitch 正 = 向后（和 SIT_POSES 一样，大腿前抬取负）；spread 正 = 外展
//   臂：elev 正 = 从水平往上抬（绕 Z）；azim 正 = 向前摆（绕 Y）；flex 正 = 屈肘
//   躺下是两道旋转，别混：
//     roll（绕 Z，视野轴）  —— 只把身体横过来。光有 roll = 侧躺（身体侧边朝下）
//     pitch（绕 X，横向轴） —— 再把后背压向地面。正躺必须 roll + pitch 一起
//   正躺：roll ≈ 88（头朝观众左边）+ pitch ≈ -78（后背贴地，留 12° 让脸稍微朝向镜头）
//   侧躺：只有 roll ≈ 78~80，pitch = 0（侧边贴地）

import fs from 'node:fs';
import path from 'node:path';
import * as THREE from 'three';

const DEG = Math.PI / 180;
const AX = new THREE.Vector3(1, 0, 0);
const AY = new THREE.Vector3(0, 1, 0);
const AZ = new THREE.Vector3(0, 0, 1);
const v = (x, y, z) => new THREE.Vector3(x, y, z);
const rot = (vec, axis, deg) => vec.clone().applyAxisAngle(axis, deg * DEG);
const DOWN = v(0, -1, 0);

const argv = process.argv.slice(2);
const arg = (k, d) => {
  const i = argv.indexOf('--' + k);
  if (i < 0) return d;
  const s = argv[i + 1];
  return s == null || s.startsWith('--') ? true : s;
};
const OUTDIR = arg('out', 'E:\\3d-animations\\bvh_src');
const TEMPLATE = arg('template', 'E:\\3d-animations\\bvh_src\\respond_normal.json');   // 只借骨架表
const REF = arg('ref', 'E:\\3d-animations\\bvh_src\\respond_normal.json');             // 站姿参考（取首帧方向）
const FPS = 15;
const CHECK = !!arg('check', false);
const ONLY = arg('only', null);

/* ------------------------------------------------------------------ 骨架表 */
const tpl = JSON.parse(fs.readFileSync(TEMPLATE, 'utf8'));
const BONES = tpl.bones, PARENT = tpl.parent, CHILD = tpl.child, OFFSET = tpl.offset;

/* 每根骨的「骨轴」在静息帧里的方向：右侧骨的 offset 是负的（-X），骨轴天然反号，
 * 必须按真实轴反解，否则右臂右腿会把方向写成反的（rightUpperArm 会朝上） */
const REST_AXIS = BONES.map((n, i) => {
  const src = CHILD[i] >= 0 ? OFFSET[CHILD[i]] : OFFSET[i];
  const v2 = new THREE.Vector3(src[0], src[1], src[2]);
  if (v2.lengthSq() < 1e-10) v2.set(1, 0, 0);
  return v2.normalize();
});
const boneAxis = (i) => REST_AXIS[i];

function worldOf(local) {
  const W = new Array(BONES.length);
  for (let i = 0; i < BONES.length; i++) {
    const p = PARENT[i];
    W[i] = p >= 0 ? W[p].clone().multiply(local[i]) : local[i].clone();
  }
  return W;
}

/* 站姿参考方向：直接读现有动作文件的首帧，省得自己猜"站直"要转多少度 */
const refClip = JSON.parse(fs.readFileSync(REF, 'utf8'));
const refLocal = [];
for (let i = 0; i < BONES.length; i++) {
  const j = i * 4, L = refClip.local[0];
  refLocal.push(new THREE.Quaternion(L[j], L[j + 1], L[j + 2], L[j + 3]).normalize());
}
const refWorld = worldOf(refLocal);
const REF_DIR = BONES.map((_, i) => boneAxis(i).clone().applyQuaternion(refWorld[i]).normalize());

if (CHECK) {
  console.log('参考站姿的骨段方向（' + path.basename(REF) + ' 首帧）：');
  BONES.forEach((n, i) => {
    const d = REF_DIR[i];
    console.log(`  ${n.padEnd(14)} (${d.x.toFixed(2)}, ${d.y.toFixed(2)}, ${d.z.toFixed(2)})`);
  });
  process.exit(0);
}

/* ------------------------------------------------------------------ 语义工具 */
/* 腿：pitch 正 = 向后；knee 正 = 小腿继续往后屈；ankle 正 = 脚尖往下压；spread 正 = 外展 */
function legDirs(side, pitch, knee, ankle, spread = 0) {
  const base = rot(DOWN, AX, pitch);
  const thigh = rot(base, AZ, side * spread);
  const shin = rot(DOWN, AX, pitch + knee);
  const foot = rot(v(0, -0.25, 0.97).normalize(), AX, pitch + knee + ankle);
  const toes = rot(AZ, AX, pitch + knee + ankle);
  return { thigh, shin, foot, toes };
}

/* 臂：elev 从水平往上；azim 向前摆；flex 屈肘（朝 hint 方向折，hint 里 x 分量按"向内"算）
 * uOverride：直接指定大臂方向（给"大臂与同侧大腿共线"用），此时忽略 elev/azim
 * wrist：掌根（腕关节）折角 { deg, hint }，不给就是手腕直着接小臂 */
function armDirs(side, elev, azim, flex, hint = v(0, 0.15, 1), uOverride = null, wrist = null) {
  let u = uOverride ? uOverride.clone().normalize() : rot(v(side, 0, 0), AZ, side * elev);
  if (!uOverride) u = rot(u, AY, -side * azim).normalize();
  const h = v(-side * hint.x, hint.y, hint.z).normalize();
  let w = h.clone().sub(u.clone().multiplyScalar(h.dot(u)));
  if (w.lengthSq() < 1e-8) w = v(0, 1, 0);
  w.normalize();
  const f = flex * DEG;
  const lower = u.clone().multiplyScalar(Math.cos(f)).add(w.clone().multiplyScalar(Math.sin(f))).normalize();
  /* 手腕单独再折一道，方向同样由 hint 给 */
  let hand = lower;
  if (wrist && wrist.deg) {
    const wh = v(-side * wrist.hint.x, wrist.hint.y, wrist.hint.z).normalize();
    let ww = wh.clone().sub(lower.clone().multiplyScalar(wh.dot(lower)));
    if (ww.lengthSq() < 1e-8) ww = v(0, 1, 0);
    ww.normalize();
    const t = wrist.deg * DEG;
    hand = lower.clone().multiplyScalar(Math.cos(t)).add(ww.clone().multiplyScalar(Math.sin(t))).normalize();
  }
  return { upper: u, lower, hand };
}

/* 反解一帧：给定每根骨的世界方向 + 根骨朝向，得到 local（父世界⁻¹·swing）
 * 只对齐方向的毛病：绕骨段那一圈的扭转是 swing 自己挑的，躺下以后躯干会歪 90°
 * （实测 lie_straight 肩线竖直）。躯干骨因此改成「整帧搬」：用参考站姿的完整朝向
 * 乘上身体旋转，扭转就跟着身体走。 */
const TORSO = ['hips', 'spine', 'chest', 'neck', 'head'].map((n) => BONES.indexOf(n)).filter((i) => i >= 0);
const IS_TORSO = BONES.map((_, i) => TORSO.indexOf(i) >= 0);
function solve(dirsBody, rootQ, qBody) {
  const W = new Array(BONES.length);
  const L = new Array(BONES.length);
  for (let i = 0; i < BONES.length; i++) {
    const p = PARENT[i];
    if (p < 0) {
      L[i] = rootQ.clone().normalize();
    } else {
      const ax = boneAxis(i);
      const wantB = dirsBody[i] ? dirsBody[i].clone().normalize() : REF_DIR[i].clone();
      if (IS_TORSO[i] && qBody) {
        /* 躯干：body 系里的弯（swing）→ 叠上身体旋转 → 乘参考朝向，得到目标世界朝向 */
        const bend = new THREE.Quaternion().setFromUnitVectors(REF_DIR[i], wantB);
        const want = qBody.clone().multiply(bend).multiply(refWorld[i]);
        L[i] = W[p].clone().invert().multiply(want).normalize();
      } else {
        const want = wantB.applyQuaternion(qBody || new THREE.Quaternion()).normalize();
        const dLocal = want.applyQuaternion(W[p].clone().invert()).normalize();
        L[i] = new THREE.Quaternion().setFromUnitVectors(ax, dLocal);
      }
    }
    W[i] = p >= 0 ? W[p].clone().multiply(L[i]) : L[i].clone();
  }
  return { L, W };
}

/* ------------------------------------------------------------------ 姿态定义 */
/* 每套返回 { roll, dirs }，dirs 按骨名给世界方向（roll 会在最后统一绕 Z 转） */
const P = {};
const idx = (n) => BONES.indexOf(n);

function bodyDirs(o) {
  /* o: { spine, chest, neck, head } 累积前倾角；lean 累积侧弯角（正 = 往角色左侧/上方抬）；legs；arms */
  const D = {};
  const sp = o.spine || 0, ch = o.chest || 0, nk = o.neck || 0, hd = o.head || 0;
  const ln = o.lean || {};
  const L1 = ln.spine || 0, L2 = ln.chest || 0, L3 = ln.neck || 0, L4 = ln.head || 0;
  const spineD = (pitchDeg, leanDeg) => rot(rot(v(0, 1, 0), AX, pitchDeg), AZ, -leanDeg);
  D.hips = v(0, 1, 0);
  D.spine = spineD(sp, L1);
  D.chest = spineD(sp + ch, L1 + L2);
  D.neck = spineD(sp + ch + nk, L1 + L2 + L3);
  D.head = spineD(sp + ch + nk + hd, L1 + L2 + L3 + L4);
  /* 肩沿用参考站姿，但要跟着胸腔一起侧弯，否则锁骨会和胸腔断开 */
  D.leftShoulder = rot(REF_DIR[idx('leftShoulder')].clone(), AZ, -(L1 + L2));
  D.rightShoulder = rot(REF_DIR[idx('rightShoulder')].clone(), AZ, -(L1 + L2));

  const L = o.legL || {}, R = o.legR || {};
  const l = legDirs(+1, L.pitch || 0, L.knee || 0, L.ankle || 0, L.spread || 0);
  const r = legDirs(-1, R.pitch || 0, R.knee || 0, R.ankle || 0, R.spread || 0);
  D.leftUpperLeg = l.thigh; D.leftLowerLeg = l.shin; D.leftFoot = l.foot; D.leftToes = l.toes;
  D.rightUpperLeg = r.thigh; D.rightLowerLeg = r.shin; D.rightFoot = r.foot; D.rightToes = r.toes;

  /* followThigh：大臂方向直接取同侧大腿方向，保证"大臂与同侧大腿一条直线"
   flip：取反方向（同一条直线的另一头，比如手臂举过头顶托头，腿朝脚那头） */
  const uL = o.armL && o.armL.followThigh ? (o.armL.flip ? l.thigh.clone().negate() : l.thigh) : null;
  const uR = o.armR && o.armR.followThigh ? (o.armR.flip ? r.thigh.clone().negate() : r.thigh) : null;
  const aL = armDirs(+1, (o.armL && o.armL.elev) || 0, (o.armL && o.armL.azim) || 0, (o.armL && o.armL.flex) || 0, o.armL && o.armL.hint, uL, o.armL && o.armL.wrist);
  const aR = armDirs(-1, (o.armR && o.armR.elev) || 0, (o.armR && o.armR.azim) || 0, (o.armR && o.armR.flex) || 0, o.armR && o.armR.hint, uR, o.armR && o.armR.wrist);
  D.leftUpperArm = aL.upper; D.leftLowerArm = aL.lower; D.leftHand = aL.hand;
  D.rightUpperArm = aR.upper; D.rightLowerArm = aR.lower; D.rightHand = aR.hand;
  return D;
}

const br = (u, k = 6) => Math.sin(u * Math.PI * 2 * k);   // 呼吸，k 拍/循环

const POSES = {
  /* 正躺：笔直，双手放身侧 */
  lie_straight: {
    sec: 14,
    frame(u) {
      const b = br(u, 6);                                   // ≈2.3s 一拍 @14s
      return {
        roll: 90, pitch: -90,
        dirs: bodyDirs({
          spine: -2 + b * 1.2, chest: b * 1.0, neck: -1, head: -5,
          legL: { pitch: -7, knee: 12, ankle: -8, spread: 3 },
          legR: { pitch: -5, knee: 10, ankle: -8, spread: 3 },
          armL: { flex: 6, followThigh: true, wrist: { deg: 8, hint: v(0, -0.3, -1) } },
          armR: { flex: 6, followThigh: true, wrist: { deg: 8, hint: v(0, -0.3, -1) } }
        })
      };
    }
  },

  /* 仰躺摊开：大字，一条腿支起来 */
  lie_sprawl: {
    sec: 15,
    frame(u) {
      const b = br(u, 6);
      const drift = Math.sin(u * Math.PI * 2 * 2);
      return {
        roll: 90, pitch: -90,
        dirs: bodyDirs({
          spine: -1 + b * 1.2, chest: b, neck: 0, head: -4,
          legL: { pitch: -10, knee: 16, ankle: -9, spread: 9 },
          /* 右腿支起：大腿抬 55°、膝屈 96°，小腿才是压回地面而不是扎下去 */
          legR: { pitch: -55, knee: 96 + b * 2, ankle: 6, spread: 12 },
          armL: { elev: -38 + drift, azim: -4, flex: 8, wrist: { deg: 8, hint: v(0, -0.3, -1) } },
          armR: { elev: -52 + drift, azim: 6, flex: 10, wrist: { deg: 8, hint: v(0, -0.3, -1) } }
        })
      };
    }
  },

  /* 仰躺晃腿：两条腿反相摆。膝盖只在腿抬高时才屈，且屈到小腿仍朝上，
     否则小腿会甩到地面以下（pitch+knee 必须 ≤ -8） */
  lie_kick: {
    sec: 14,
    frame(u) {
      const p = u * Math.PI * 2 * 3;
      const l = Math.sin(p), r = Math.sin(p + Math.PI);
      const b = br(u, 6);
      const bend = (th) => Math.max(0, Math.min(30, -th - 8));
      const thL = -19 + l * 15, thR = -19 + r * 15;
      return {
        roll: 90, pitch: -90,
        dirs: bodyDirs({
          spine: -2 + b, chest: b * 0.8, neck: 0, head: -5,
          legL: { pitch: thL, knee: bend(thL), ankle: -10 - l * 8, spread: 4 },
          legR: { pitch: thR, knee: bend(thR), ankle: -10 - r * 8, spread: 4 },
          armL: { elev: -64, azim: -6, flex: 10, wrist: { deg: 8, hint: v(0, -0.3, -1) } },
          armR: { elev: -70, azim: 4, flex: 10, wrist: { deg: 8, hint: v(0, -0.3, -1) } }
        })
      };
    }
  },

  /* 侧躺枕臂：头枕在自己手臂上，手臂举过头顶＝与大腿同一条直线的另一头
     （正襟危坐的"肘撑地托腮"在这个骨架里几何上够不到脸：肩到头的距离比臂长短太多，
      硬要撑只能把肘支到离身体 25cm 外，看着像手悬在半空） */
  lie_prop_head: {
    sec: 16,
    frame(u) {
      const b = br(u, 6);
      const tilt = Math.sin(u * Math.PI * 2 * 1.5);
      return {
        roll: 90, pitch: 0,
        dirs: bodyDirs({
          /* 上半身侧弯抬起：脊柱 12 + 胸 8 + 颈 3，头比地面高出一个倾斜段 */
          spine: -4 + b, chest: -2 + b * 0.8, neck: -1, head: -2 + tilt * 1.5,
          lean: { spine: 18, chest: 10, neck: 4, head: 2 },
          legL: { pitch: -18, knee: 16, ankle: -12, spread: 0 },
          legR: { pitch: -18, knee: 16, ankle: -12, spread: 0 }
        }),
        /* 手臂按"点"反解（身体系：+X 向上=离地，+Y 朝头，+Z 朝身体正面；地面在 x≈-6.5）
           右臂：肘甩到头顶那侧的地上，腕落在头顶，手掌顺着颅顶往前搭
           左臂：往前伸出，手掌平贴在身前的地面上 */
        ik: {
          right: {
            wrist: [15.3, 54.0, -3.0],
            /* pole 的 z 取 0：肘的 z 就等于肩的 z，大臂整条留在正面平面里 */
            pole: [-0.7, 0.7, 0],
            /* 手顺着颅顶切向往前搭，不要顺着半径往外戳 */
            hand: [0.15, 0, 1]
          },
          left: {
            wrist: [-8.5, 32.0, 30.0],
            pole: [0.5, -0.3, 0.8],
            hand: [0.05, -0.3, 1]
          }
        }
      };
    }
  },

  /* 侧蜷：缩成一团，呼吸放慢 */
  lie_curl: {
    sec: 13,
    frame(u) {
      const b = br(u, 4);
      return {
        roll: 90, pitch: 0,
        dirs: bodyDirs({
          spine: 24 + b * 0.8, chest: 20 + b * 0.6, neck: 12, head: 14 + b * 0.4,
          /* 胎儿蜷：髋屈到 105°（膝抬到胸前），膝再折 148°（小腿贴回大腿、脚靠臀）。
             原来髋只屈 74°、膝只 86°，腿在身前折成 L 形支棱着，所以难看 */
          legL: { pitch: -108, knee: 148, ankle: -2, spread: 7 },
          legR: { pitch: -96, knee: 140, ankle: -2, spread: 2 }
        }),
        /* 双手收在下巴/胸前（蜷睡），别伸出去够膝，那会把胳膊拉直 */
        ik: {
          left: { wrist: [4.0, 32.0, 22.0], pole: [0.5, -0.7, -0.3], hand: [-0.6, -0.3, 0.7] },
          right: { wrist: [-3.0, 30.0, 15.0], pole: [-0.2, -0.9, -0.2], hand: [0.6, -0.3, 0.7] }
        }
      };
    }
  },

  /* 坐边晃腿：手撑在身后，两条腿反相晃 */
  sit_edge_swing: {
    sec: 14,
    frame(u) {
      const p = u * Math.PI * 2 * 3;
      const l = Math.sin(p), r = Math.sin(p + Math.PI);
      const b = br(u, 6);
      return {
        roll: 0, pitch: 0,
        dirs: bodyDirs({
          spine: -4 + b, chest: -2 + b * 0.8, neck: 0, head: -2,
          legL: { pitch: -84 + l * 16, knee: 84 - l * 22, ankle: -6 - l * 10, spread: 3 },
          legR: { pitch: -84 + r * 16, knee: 84 - r * 22, ankle: -6 - r * 10, spread: 3 },
          armL: { elev: -60, azim: -26, flex: 10, wrist: { deg: 55, hint: v(0, -0.2, 1) } },
          armR: { elev: -60, azim: -26, flex: 10, wrist: { deg: 55, hint: v(0, -0.2, 1) } }
        })
      };
    }
  },

  /* 抱膝摇：抱着膝盖前后轻摇 */
  sit_knees_hug: {
    sec: 12,
    frame(u) {
      const rock = Math.sin(u * Math.PI * 2 * 2.5);
      const b = br(u, 5);
      return {
        roll: 0, pitch: 0,
        dirs: bodyDirs({
          spine: 10 + rock * 3, chest: 7 + rock * 2 + b * 0.8, neck: 3, head: 4 + rock * 1.5,
          legL: { pitch: -104, knee: 112, ankle: 4, spread: 4 },
          legR: { pitch: -104, knee: 112, ankle: 4, spread: 4 }
        }),
        /* 双手环抱到膝前（身体系，膝在 (5.7,7.0,38.3) 一带）；腕够不到太远，就贴到膝面上 */
        ik: {
          left: { wrist: [7.0, 8.0, 40.0], pole: [1, 0.3, -0.6], hand: [-0.9, -0.2, 0.4] },
          right: { wrist: [-7.0, 8.0, 40.0], pole: [-1, 0.3, -0.6], hand: [0.9, -0.2, 0.4] }
        }
      };
    }
  },

  /* 后撑坐：胳膊撑身后，一条腿屈着踩边、一条垂着晃 */
  sit_lean_back: {
    sec: 14,
    frame(u) {
      const b = br(u, 6);
      const sw = Math.sin(u * Math.PI * 2 * 2);
      return {
        roll: 0, pitch: 0,
        dirs: bodyDirs({
          spine: -9 + b, chest: -5 + b * 0.8, neck: 2, head: 0,
          legL: { pitch: -70, knee: 44, ankle: -12, spread: 8 },
          legR: { pitch: -88 + sw * 10, knee: 88 - sw * 12, ankle: -4 - sw * 8, spread: 3 },
          armL: { elev: -56, azim: -34, flex: 14, wrist: { deg: 55, hint: v(0, -0.2, 1) } },
          armR: { elev: -58, azim: -30, flex: 14, wrist: { deg: 55, hint: v(0, -0.2, 1) } }
        })
      };
    }
  },

  /* 俯卧撑下巴：趴在地上、肘撑地托住下巴，小腿竖起来反相交替甩。
     俯卧 = roll 90 + pitch 90：身体正面(+Z)朝地，地面在 z≈+9，远离地面 = -Z。
     所以腿的 knee 要取负才把小竖起来（正躺时正号才是抬小腿）。 */
  lie_prone_kick: {
    sec: 14,
    frame(u) {
      const p = u * Math.PI * 2 * 3;
      const l = Math.sin(p), r = Math.sin(p + Math.PI);
      const b = br(u, 6);
      return {
        roll: 90, pitch: 90, yaw: 0, headYaw: 55,
        dirs: bodyDirs({
          /* 脊柱/颈/头取负 = 往 -Z 起，把上半身和头抬离地面、脸转向镜头 */
          spine: -5 + b * 0.6, chest: -4 + b * 0.5, neck: -6, head: -5,
          /* 大腿平贴地面，膝取正才把小竖起来（俯卧时正号＝小腿朝 -Z＝朝天），两腿反相摆 */
          legL: { pitch: 6 + l * 2, knee: 50 + l * 18, ankle: -14 - l * 8, spread: 5 },
          legR: { pitch: 6 + r * 2, knee: 50 + r * 18, ankle: -14 - r * 8, spread: 5 }
        }),
        /* 肘落在地上（地面在 z≈+9）、双手前伸到头顶前方贴地。
           早先腕给在下巴底下（离肩 3~7cm），IK 只能把肘甩过身体中线，两条上臂横穿胸腔。
           现在腕放到肩前 27cm、与头前齐高，上臂斜前下、前臂贴地前伸，肘只轻微外张：
           肩(±11,35,-9) → 腕(±8,62,8)，两骨 46.6cm 走到 32cm，肘外张 ~9cm，不碰躯干。 */
        ik: {
          left: { wrist: [11.0, 68.0, 9.0], pole: [0.45, 0.1, 0.85], hand: [0.1, 0.95, 0.15] },
          right: { wrist: [-11.0, 67.0, 9.0], pole: [-0.45, 0.1, 0.85], hand: [-0.1, 0.95, 0.15] }
        }
      };
    }
  }
};

/* 扭头看镜头：绕**世界竖直轴**把脖子/头转过去（脖子 40%、头 60%）。
   为什么不靠 spine/neck/head 的角度：那是绕身体左右轴后仰，身体一侧倾这个轴就跟着歪，
   脸会甩到侧前方（实测偏了 64°）；扭头本来就是绕竖直轴，得单独给。 */
function applyHeadYaw(L, W, deg) {
  if (!deg) return;
  const ci = BONES.indexOf('chest'), ni = BONES.indexOf('neck'), hi = BONES.indexOf('head');
  const r1 = new THREE.Quaternion().setFromAxisAngle(AY, deg * 0.4 * DEG);
  const r2 = new THREE.Quaternion().setFromAxisAngle(AY, deg * 0.6 * DEG);
  const Wn = W[ni].clone().premultiply(r1);
  L[ni] = W[ci].clone().invert().multiply(Wn).normalize();
  const Wh = W[hi].clone().premultiply(r1).premultiply(r2);
  L[hi] = Wn.clone().invert().multiply(Wh).normalize();
}

/* 两骨 IK：肩 S、目标腕 W、极向量 pole（肘往哪边鼓），返回肘与腕
   腕距肩只有十几厘米、两骨共 46.6 的时候，肘会折得很厉害，纯角度不好调，所以直接给点 */
function ik2(S, W, pole) {
  const L1 = 24.33, L2 = 22.29;
  const d0 = W.clone().sub(S);
  let d = d0.length();
  d = Math.max(Math.abs(L1 - L2) + 0.5, Math.min(L1 + L2 - 0.5, d));
  const dir = d0.clone().normalize();
  const a = (L1 * L1 - L2 * L2 + d * d) / (2 * d);
  const h = Math.sqrt(Math.max(0, L1 * L1 - a * a));
  let perp = pole.clone().sub(dir.clone().multiplyScalar(pole.dot(dir)));
  if (perp.lengthSq() < 1e-8) perp = new THREE.Vector3(0, 0, 1);
  perp.normalize();
  const elbow = S.clone().add(dir.clone().multiplyScalar(a)).add(perp.clone().multiplyScalar(h));
  const wrist = S.clone().add(dir.clone().multiplyScalar(d));
  return { elbow, wrist };
}

/* 关节位置（世界系），solve 只回旋转，位置得自己累 */
function positions(W) {
  const P = new Array(BONES.length);
  for (let i = 0; i < BONES.length; i++) {
    const off = new THREE.Vector3(OFFSET[i][0], OFFSET[i][1], OFFSET[i][2]);
    P[i] = PARENT[i] >= 0 ? P[PARENT[i]].clone().add(off.applyQuaternion(W[PARENT[i]])) : off.clone();
  }
  return P;
}

/* 把某条臂按 ik 点重算方向：ik = { wrist:[x,y,z], pole:[x,y,z], hand:[x,y,z] } 全是 body 系 */
function applyArmIK(dirs, side, ik, W, qBody) {
  const P = positions(W);
  const hips = P[0];
  const inv = qBody.clone().invert();
  const toB = (p) => p.clone().sub(hips).applyQuaternion(inv);
  const name = side > 0 ? 'leftUpperArm' : 'rightUpperArm';
  const S = toB(P[BONES.indexOf(name)]);
  const { elbow, wrist } = ik2(S, v(ik.wrist[0], ik.wrist[1], ik.wrist[2]), v(ik.pole[0], ik.pole[1], ik.pole[2]));
  const pre = side > 0 ? 'left' : 'right';
  dirs[pre + 'UpperArm'] = elbow.clone().sub(S).normalize();
  dirs[pre + 'LowerArm'] = wrist.clone().sub(elbow).normalize();
  if (ik.hand) dirs[pre + 'Hand'] = v(ik.hand[0], ik.hand[1], ik.hand[2]).normalize();
  return dirs;
}

/* ------------------------------------------------------------------ 写文件 */
const want = ONLY ? String(ONLY).split(',').map((s) => s.trim()).filter(Boolean) : null;
fs.mkdirSync(OUTDIR, { recursive: true });
let n = 0;
for (const [id, def] of Object.entries(POSES)) {
  if (want && !want.includes(id)) continue;
  const frames = Math.max(8, Math.round(def.sec * FPS));
  const local = [];
  for (let f = 0; f < frames; f++) {
    const u = f / frames;                       // 不含末帧，首尾同相位，可直接 loop
    const { roll, pitch, yaw, headYaw, dirs, ik } = def.frame(u);
    /* 整体朝向：先绕 Z 滚倒（身体横过来），再绕 X 俯仰（后背压向地面）。
       只做前者 = 侧躺；两道一起才是正躺。顺序不能反：pitch 得在滚倒之后、以世界横向轴为准。
       yaw 是最外层：绕世界竖直轴把人转到偏侧面（"下半身甩到后面"），躺平的姿态才需要 */
    const qBody = new THREE.Quaternion().setFromAxisAngle(AY, (yaw || 0) * DEG)
      .multiply(new THREE.Quaternion().setFromAxisAngle(AX, (pitch || 0) * DEG))
      .multiply(new THREE.Quaternion().setFromAxisAngle(AZ, roll * DEG));
    const rootQ = qBody.clone().multiply(refLocal[0]).normalize();
    /* dirs 按骨名给的是 body 系方向，转成按骨序的数组；qBody 交给 solve 内部处理
       （躯干要拿整套朝向，不能只拿方向） */
    let dirsArr = BONES.map((nm) => (dirs[nm] ? dirs[nm].clone() : null));
    /* 先解一遍拿肩位，再按 ik 点覆盖该臂的方向，重解 */
    if (ik) {
      const pass1 = solve(dirsArr, rootQ, qBody);
      if (ik.left) applyArmIK(dirs, +1, ik.left, pass1.W, qBody);
      if (ik.right) applyArmIK(dirs, -1, ik.right, pass1.W, qBody);
      dirsArr = BONES.map((nm) => (dirs[nm] ? dirs[nm].clone() : null));
    }
    const { L, W } = solve(dirsArr, rootQ, qBody);
    applyHeadYaw(L, W, headYaw);
    const row = [];
    for (const q of L) row.push(+q.x.toFixed(6), +q.y.toFixed(6), +q.z.toFixed(6), +q.w.toFixed(6));
    local.push(row);
  }
  const out = {
    format: 'srcquat',
    ver: 1,
    name: id + '_normal',
    source: '',
    fps: FPS,
    interval_ms: +(1000 / FPS).toFixed(3),
    frame_count: local.length,
    duration_ms: Math.round((local.length * 1000) / FPS),
    /* fix 置单位：这类躺/坐姿态的小腿是横的，bvh2src 的"竖直修正"会把整个人翻转怼回竖直 */
    fix: [0, 0, 0, 1],
    fix_deg: [0, 0, 0],
    bones: BONES,
    parent: PARENT,
    offset: OFFSET,
    child: CHILD,
    local
  };
  const file = path.join(OUTDIR, out.name + '.json');
  fs.writeFileSync(file, JSON.stringify(out));
  console.log(`✓ ${out.name.padEnd(24)} ${String(out.frame_count).padStart(4)}帧 ${(out.duration_ms / 1000).toFixed(1)}s ` +
    `${(fs.statSync(file).size / 1024).toFixed(0)}KB`);
  n++;
}
console.log(`\n完成 ${n} 套 → ${OUTDIR}`);

