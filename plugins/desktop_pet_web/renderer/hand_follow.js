/* ============================ 手部跟随光标 ============================
 * 移植 Mate-Engine 的 HandHolder.cs 思路，适配 three-vrm 的 normalized 骨骼：
 *
 * 1) 感应区：以手骨为中心的一个球（半径按骨长换算成屏幕像素），
 *    光标进入内圈 = 权重 1，进入外圈后线性衰减到 0。远近两只手只驱动更近的那只。
 * 2) 锁定：一旦吸入就「锁住」这只手，直到光标离开更大的释放圈才松手。
 *    否则手往上一抬、光标离静息姿态越来越远，权重自己掉回 0，看起来就是「抬不上去」。
 * 3) 目标点：光标世界位置投到身体平面，换算到模型局部后夹进「可及盒」——
 *    前向距离、肩高上下限、不过身体中线、不伸到背后（对应原版 minForwardOffset / maxHandDistance）。
 * 4) 两骨解析 IK：余弦定理算肘点 + 极向量定弯曲方向，再按世界方向差逐级 aim。
 *    全程只用世界空间方向差换算到父空间，不依赖骨骼局部轴向，换模型不会炸。
 * 5) 平滑：目标点一阶低通（FOLLOW_SPEED），权重进快出慢，避免光标 30Hz 跳动带出抖。
 */
import * as THREE from 'three';

/* ---- 可调参数 ---- */
const RADIUS = 0.16;        // 内圈半径（米，按手骨世界缩放换算）
const PRE_MARGIN = 0.10;    // 外圈余量：0.16 → 0.26 米线性淡入
const HOLD_MARGIN = 0.30;   // 释放圈：吸住后要离开 0.46 米才松手（滞回，防抬手中途脱锁）
const ENGAGE = 0.55;        // 吸入门槛：内圈权重达到这个值才锁定
const BLEND_IN = 0.30;      // 权重上升时间（秒）
const BLEND_OUT = 0.45;     // 权重回落时间（秒）
const FOLLOW_SPEED = 5.5;   // 目标点跟随速度（1/s）：越小越黏、越顺滑
const FORWARD_MIN = 0.14;   // 前向最小距离：手不会缩回身体里
const FORWARD_MAX = 0.52;   // 前向最大距离：手不会完全伸直去够远处
const SIDE_LIMIT = 0.42;    // 横向夹紧：不跨过身体中线
const UP_OFFSET = 0.04;     // 目标点上抬一点，手腕观感更自然
const SHOULDER_UP = 0.44;   // 手最高不超过肩高 + 0.44m，别把手甩过头顶
const SHOULDER_DOWN = 0.70; // 手最低不低于肩高 - 0.70m
const SHOULDER_BACK = 0.10; // 手不能伸到肩后 0.10m 以外
const REACH_MARGIN = 0.02;  // 肘部不完全打直：留 2% 弯度，避免「锁死」的僵硬感

/* 极向量（手肘朝向）：向外 + 略向后 + 略向下 */
const POLE_OUT = 1.0;
const POLE_BACK = 0.55;
const POLE_DOWN = 0.25;

/* ---- 手掌形态：握手的半握拳 ----
 * 每根手指三节各自的弯曲角（弧度，约 52°/63°/29°），拇指另算。
 * 只弯手指，不动手腕：手腕朝向由 IK 决定，硬掰会破坏「顺着光标」的观感。 */
const GRIP_CURL = {
  thumb: [0.30, 0.42, 0.48],
  index: [0.78, 0.98, 0.45],
  middle: [0.92, 1.12, 0.52],
  ring: [0.98, 1.18, 0.54],
  little: [1.04, 1.24, 0.58]
};
/* 手掌朝向参考：VRM 规范的 T-pose 手掌朝下，归一化骨骼静息即世界轴，
 * 因此每个指节的屈曲轴 = cross(指骨方向, (0,-1,0))，绕它正向旋转就是握向掌心。 */
const PALM_DOWN = new THREE.Vector3(0, -1, 0);
const FINGER_SEGS = {
  thumb: ['ThumbMetacarpal', 'ThumbProximal', 'ThumbDistal'],
  index: ['IndexProximal', 'IndexIntermediate', 'IndexDistal'],
  middle: ['MiddleProximal', 'MiddleIntermediate', 'MiddleDistal'],
  ring: ['RingProximal', 'RingIntermediate', 'RingDistal'],
  little: ['LittleProximal', 'LittleIntermediate', 'LittleDistal']
};

const _v1 = new THREE.Vector3();
const _v2 = new THREE.Vector3();
const _v3 = new THREE.Vector3();
const _v5 = new THREE.Vector3();
const _v6 = new THREE.Vector3();
const _v7 = new THREE.Vector3();
const _dir = new THREE.Vector3();
const _aim = new THREE.Vector3();
const _elbow = new THREE.Vector3();
const _elbow2 = new THREE.Vector3();
const _p1 = new THREE.Vector3();
const _p2 = new THREE.Vector3();
const _clampV = new THREE.Vector3();
const _shL = new THREE.Vector3();
const _bodyL = new THREE.Vector3();
const _elbL = new THREE.Vector3();
const _outW = new THREE.Vector3();
const _fwdW = new THREE.Vector3();
const _upW = new THREE.Vector3();
const _camPos = new THREE.Vector3();
const _proj = new THREE.Vector3();
const _proj2 = new THREE.Vector3();
const _anchorW = new THREE.Vector3();
const _scale = new THREE.Vector3();
const _q1 = new THREE.Quaternion();
const _q2 = new THREE.Quaternion();
const _q3 = new THREE.Quaternion();
const IDENT = new THREE.Quaternion();

/* 每只手的测量结果（复用对象，避免每帧 new） */
const PM = {
  left: { w: 0, d: 0, inner: 0, outer: 0, hold: 0 },
  right: { w: 0, d: 0, inner: 0, outer: 0, hold: 0 }
};

/* 光标到手掌的像素距离 → 权重 + 各圈半径（像素）
 * anchorWorld 是「这只手已经抬到的位置」：测量时取它和静息位置里更近的那个。
 * 否则抬手时手离开静息位，光标反而被判成「离手掌很远」，抬到一半就脱锁。 */
function measureHand(hand, camera, pointer, out, anchorWorld) {
  hand.getWorldPosition(_v1);
  camera.getWorldPosition(_camPos);
  const depth = Math.max(0.2, _v1.distanceTo(_camPos));

  const focal = (window.innerHeight / 2) / Math.tan(THREE.MathUtils.degToRad(camera.fov / 2));
  hand.getWorldScale(_scale);
  // 用三轴平均缩放（length() 对单位缩放会给 1.73，感应区会莫名其妙变大）
  const s = Math.max(0.05, (Math.abs(_scale.x) + Math.abs(_scale.y) + Math.abs(_scale.z)) / 3);
  const k = focal / depth;

  out.inner = RADIUS * s * k;
  out.outer = (RADIUS + PRE_MARGIN) * s * k;
  out.hold = (RADIUS + HOLD_MARGIN) * s * k;

  const screenDist = (p) => {
    _proj.copy(p).project(camera);
    const sx = (_proj.x * 0.5 + 0.5) * window.innerWidth;
    const sy = (-_proj.y * 0.5 + 0.5) * window.innerHeight;
    return Math.hypot(pointer.x - sx, pointer.y - sy);
  };

  out.d = screenDist(_v1);
  if (anchorWorld) out.d = Math.min(out.d, screenDist(anchorWorld));

  if (out.d >= out.outer) out.w = 0;
  else if (out.d <= out.inner) out.w = 1;
  else out.w = 1 - (out.d - out.inner) / Math.max(1e-3, out.outer - out.inner);
  return out;
}

/* 把目标点夹进「这条胳膊够得到、且不违反关节限制」的盒子（模型局部空间）
 * shLocal / bodyX 由 solveArm 算好传进来：VRM0 与 VRM1 的左右镜像相反，
 * 外侧方向必须按骨架实际位置判断，写死 side==='left' ? -1 : 1 会把肘点算到身体里。 */
function clampToReachable(targetWorld, scene, shLocal, bodyX, outwardSign) {
  const out = _clampV.copy(targetWorld);
  scene.worldToLocal(out);

  // 横向：不越过身体中线（离中轴至少 4cm）
  if (outwardSign > 0) out.x = THREE.MathUtils.clamp(out.x, bodyX + 0.04, bodyX + SIDE_LIMIT);
  else out.x = THREE.MathUtils.clamp(out.x, bodyX - SIDE_LIMIT, bodyX - 0.04);

  // 纵向：肩高上下限，别把手甩过头顶、也别垂到膝盖
  out.y = THREE.MathUtils.clamp(out.y, shLocal.y - SHOULDER_DOWN, shLocal.y + SHOULDER_UP);

  // 前向：不伸到背后，也不缩回胸腔
  out.z = THREE.MathUtils.clamp(out.z, Math.max(FORWARD_MIN, shLocal.z - SHOULDER_BACK), FORWARD_MAX);

  return scene.localToWorld(out);
}

/* 光标世界点 → 目标点（局部夹前向 + 微抬） */
function computeTarget(pointerWorld, vrm, out) {
  const scene = vrm.scene;
  out.copy(pointerWorld);
  scene.worldToLocal(out);
  out.z = THREE.MathUtils.clamp(out.z, FORWARD_MIN, FORWARD_MAX);
  out.x = THREE.MathUtils.clamp(out.x, -SIDE_LIMIT, SIDE_LIMIT);
  out.y += UP_OFFSET;
  scene.localToWorld(out);
  return out;
}

/* 把 node→child 这条骨段从当前世界方向 aim 到 targetPos（weight 部分混合） */
function aimBone(node, child, targetPos, weight) {
  const p = node.getWorldPosition(_v5);
  const cur = child.getWorldPosition(_v6).sub(p);
  const want = _v7.copy(targetPos).sub(p);
  if (cur.lengthSq() < 1e-10 || want.lengthSq() < 1e-10) return;

  cur.normalize();
  want.normalize();

  // 世界空间增量：cur → want
  _q1.setFromUnitVectors(cur, want);
  if (weight < 1) _q1.slerp(IDENT, 1 - weight);

  // 换算到父空间：p⁻¹ · Δ · p
  const pq = node.parent.getWorldQuaternion(_q2);
  const inv = _q3.copy(pq).invert();
  const localDelta = inv.multiply(_q1).multiply(pq);

  node.quaternion.premultiply(localDelta).normalize();
  // 这一步必须做：下一段骨要读更新后的世界位置
  node.updateWorldMatrix(false, true);
}

/* 两骨解析 IK（肩 → 肘 → 手）
 * free=true 时跳过「可及盒」夹取（前向距离 / 横向 ±SIDE_LIMIT / 不过身体中线），
 * 只保留臂长约束 —— 藏身抓边要求手必须精确落在边线上，不能被盒子拽走。 */
export function solveArm(side, targetWorld, weight, vrm, nodes, free) {
  const up = nodes.get(side + 'UpperArm');
  const lo = nodes.get(side + 'LowerArm');
  const hand = nodes.get(side + 'Hand');
  if (!up || !lo || !hand) return false;

  up.updateWorldMatrix(true, true);

  const scene = vrm.scene;
  scene.updateWorldMatrix(true, false);

  const S = up.getWorldPosition(_v1);
  const E = lo.getWorldPosition(_v2);
  const H = hand.getWorldPosition(_v3);
  const l1 = S.distanceTo(E);
  const l2 = E.distanceTo(H);
  if (l1 < 1e-4 || l2 < 1e-4) return false;

  /* 外侧方向：肩相对身体中轴（胸/脊柱）的横向偏移方向。
   * 不写死 side，VRM0/VRM1 左右镜像不同，写死会把肘点算进身体里。 */
  const shLocal = _shL.copy(S);
  scene.worldToLocal(shLocal);
  const ref = nodes.get('chest') || nodes.get('spine') || nodes.get('hips');
  let bodyX = 0;
  if (ref) {
    ref.getWorldPosition(_bodyL);
    scene.worldToLocal(_bodyL);
    bodyX = _bodyL.x;
  }
  const outwardSign = Math.sign(shLocal.x - bodyX) || (side === 'left' ? 1 : -1);

  const target = free ? targetWorld : clampToReachable(targetWorld, scene, shLocal, bodyX, outwardSign);

  const dir = _dir.copy(target).sub(S);
  let d0 = dir.length();
  if (d0 < 1e-4) return false;
  dir.divideScalar(d0);

  // 夹到可达范围：上下限都留余量，肘部不会打直锁死，也不会把手臂压进躯干
  const reach = l1 + l2;
  const dMax = reach * (1 - REACH_MARGIN);
  const dMin = Math.abs(l1 - l2) * 1.02 + 1e-3;

  let aimPoint = _aim.copy(S).addScaledVector(dir, Math.min(dMax, Math.max(dMin, d0)));

  /* 二次夹取：目标超出臂长时会沿原方向继续前伸到 dMax，
   * 这一步可能越过身体中线、扎进躯干 —— 所以对「延伸后的可达点」再夹一次。 */
  aimPoint.copy(clampToReachable(aimPoint, scene, shLocal, bodyX, outwardSign));
  if (free) aimPoint.copy(S).addScaledVector(dir, Math.min(dMax, Math.max(dMin, d0)));

  let aimDir = _dir.copy(aimPoint).sub(S);
  let dist = aimDir.length();
  if (dist < 1e-4) return false;
  aimDir.divideScalar(dist);

  // 夹取后仍需落在臂长范围内（夹到盒子外侧时沿同方向回缩）
  if (dist > dMax) {
    dist = dMax;
    aimPoint.copy(S).addScaledVector(aimDir, dist);
  } else if (dist < dMin) {
    dist = dMin;
    aimPoint.copy(S).addScaledVector(aimDir, dist);
  }

  // 余弦定理：肘点沿目标方向的投影 a、垂直分量 h
  const a = (l1 * l1 - l2 * l2 + dist * dist) / (2 * dist);
  const h = Math.sqrt(Math.max(0, l1 * l1 - a * a));

  /* 极向量：外 + 后 + 下（对照 Mate-Engine 的 GetElbowHint），
   * 去掉沿目标方向的分量后就是肘点绕目标轴的偏移方向。 */
  const outW = _outW.set(outwardSign, 0, 0).transformDirection(scene.matrixWorld);
  const fwdW = _fwdW.set(0, 0, 1).transformDirection(scene.matrixWorld);
  const upW = _upW.set(0, 1, 0).transformDirection(scene.matrixWorld);

  const poleOf = (sign, out) => {
    out.copy(outW).multiplyScalar(POLE_OUT * sign)
      .addScaledVector(fwdW, -POLE_BACK)
      .addScaledVector(upW, -POLE_DOWN);
    out.addScaledVector(aimDir, -out.dot(aimDir));
    if (out.lengthSq() < 1e-8) {
      // 退化成与目标同向：任取一个垂直方向兜底
      out.copy(upW).addScaledVector(aimDir, -upW.dot(aimDir));
      if (out.lengthSq() < 1e-8) out.set(1, 0, 0);
    }
    return out.normalize();
  };

  /* 两个镜像的肘点都算出来，取「更靠身体外侧」的那个。
   * 只往一侧押注会在某些目标方向上把肘点算进躯干（大臂穿模、看着像反关节）。 */
  let elbow = _elbow.copy(S).addScaledVector(aimDir, a).addScaledVector(poleOf(1, _p1), h);
  if (h > 1e-4) {
    const alt = _elbow2.copy(S).addScaledVector(aimDir, a).addScaledVector(poleOf(-1, _p2), h);
    _elbL.copy(elbow);
    scene.worldToLocal(_elbL);
    const outMain = (_elbL.x - bodyX) * outwardSign;
    _elbL.copy(alt);
    scene.worldToLocal(_elbL);
    const outAlt = (_elbL.x - bodyX) * outwardSign;
    if (outAlt > outMain) elbow = alt;
  }

  aimBone(up, lo, elbow, weight);
  aimBone(lo, hand, aimPoint, weight);
  return true;
}

/* 采集 5 指 × 3 节的静息四元数 + 屈曲轴。归一化骨骼的静息为单位四元数，
 * 所以「子骨骼相对本节的偏移」直接就是本节局部空间里的指骨方向。 */
function buildGrip(vrm) {
  const hum = vrm.humanoid;
  const out = { left: [], right: [] };
  if (!hum || typeof hum.getNormalizedBoneNode !== 'function') return out;

  for (const side of ['left', 'right']) {
    for (const f of Object.keys(FINGER_SEGS)) {
      const nodes = FINGER_SEGS[f].map((seg) => hum.getNormalizedBoneNode(side + seg));
      const angles = GRIP_CURL[f];
      const dir = new THREE.Vector3();

      /* 掌心方向：优先用模型自带的屈指弧度反推（cross(第一节, 第二节) 就指向掌心），
       * 手指是直的（规范 T-pose）才退回「掌面朝下」。有些模型的 T-pose 掌面朝前，
       * 写死朝下会让手指往手背方向翻 —— 那就是明显的穿帮。 */
      const palm = new THREE.Vector3().copy(PALM_DOWN);
      if (nodes[0] && nodes[1] && nodes[2]) {
        const d1 = new THREE.Vector3().copy(nodes[1].position).normalize();
        const d2 = new THREE.Vector3().copy(nodes[2].position).normalize();
        // cross(d1, d2) 是「从 d1 转到 d2」的旋转轴，即屈曲轴；掌心方向 = cross(屈曲轴, 指骨方向)
        const bendAxis = new THREE.Vector3().crossVectors(d1, d2);
        if (bendAxis.length() > 0.1) {
          palm.crossVectors(bendAxis.normalize(), d1);
          if (palm.lengthSq() > 1e-8) palm.normalize();
        }
      }

      for (let i = 0; i < nodes.length; i++) {
        const node = nodes[i];
        if (!node) continue;
        const next = nodes[i + 1];
        // 指骨方向：优先取下一节骨骼的静息偏移，没有（末节）就取本节自身的偏移
        if (next) dir.copy(next.position);
        else dir.copy(node.position);
        if (dir.lengthSq() < 1e-10) continue;
        dir.normalize();
        const axis = new THREE.Vector3().crossVectors(dir, palm);
        if (axis.lengthSq() < 1e-10) continue;   // 指骨朝上下时无解，跳过这一节
        axis.normalize();
        out[side].push({
          node,
          rest: node.quaternion.clone(),
          axis,
          angle: angles[i],
          q: new THREE.Quaternion()
        });
      }
    }
  }
  return out;
}

/* 按权重把手指从静息弯到「握手」的弧度 */
function applyGrip(grip, weight) {
  if (!grip) return;
  for (const j of grip) {
    j.q.setFromAxisAngle(j.axis, j.angle * weight);
    j.node.quaternion.copy(j.rest).multiply(j.q);
  }
}

export function createHandFollow() {
  const w = { left: 0, right: 0 };
  const target = new THREE.Vector3();
  let hasTarget = false;
  let engaged = null;   // 'left' | 'right' | null
  // 记录每只手已经抬到的位置（模型局部坐标），供下一帧的量距用
  const anchor = {
    left: { v: new THREE.Vector3(), ok: false },
    right: { v: new THREE.Vector3(), ok: false }
  };
  let vrmRef = null;
  let grip = null;
  let gripVrm = null;
  const gripOn = { left: false, right: false };
  const anchorWorld = (side) => (anchor[side].ok
    ? _anchorW.copy(anchor[side].v).applyMatrix4(vrmRef.scene.matrixWorld)
    : null);

  function reset() {
    w.left = 0;
    w.right = 0;
    engaged = null;
    hasTarget = false;
    anchor.left.ok = false;
    anchor.right.ok = false;
    grip = null;
    gripVrm = null;
    gripOn.left = false;
    gripOn.right = false;
  }

  /* ctx: { enabled, vrm, nodes, camera, pointer:{x,y,inside}, pointerWorld, blocked } */
  function apply(dt, ctx) {
    const { enabled, vrm, nodes, camera, pointer, pointerWorld, blocked } = ctx;
    if (!vrm || !vrm.humanoid) { reset(); return; }
    vrmRef = vrm;

    /* 1) 感应 + 锁定（滞回）：吸入后看释放圈，而不是内圈，否则抬手抬到一半就掉权重 */
    const live = enabled && !blocked && pointer && pointer.inside && pointerWorld;
    if (!live) {
      engaged = null;
    } else {
      const lh = nodes.get('leftHand');
      const rh = nodes.get('rightHand');
      if (lh) measureHand(lh, camera, pointer, PM.left, anchorWorld('left')); else PM.left.w = 0;
      if (rh) measureHand(rh, camera, pointer, PM.right, anchorWorld('right')); else PM.right.w = 0;

      if (!engaged) {
        const cand = PM.left.w >= PM.right.w ? 'left' : 'right';
        if (PM[cand].w >= ENGAGE) engaged = cand;
      } else {
        // 光标明确压到另一只手上时换手，避免抬着一只手去够另一只手
        const other = engaged === 'left' ? 'right' : 'left';
        if (PM[other].w >= 0.85 && PM[other].w > PM[engaged].w + 0.15) {
          engaged = other;
          anchor[engaged].ok = false;
        }
      }
      if (!engaged) {
        anchor.left.ok = false;
        anchor.right.ok = false;
      } else if (PM[engaged].d > PM[engaged].hold) {
        engaged = null;
        anchor.left.ok = false;
        anchor.right.ok = false;
      }
    }

    /* 2) 权重：锁住的那只手目标权重 1，另一只 0；进快出慢 */
    const wantW = {
      left: engaged === 'left' ? 1 : 0,
      right: engaged === 'right' ? 1 : 0
    };
    for (const side of ['left', 'right']) {
      const t = wantW[side];
      const cur = w[side];
      const rate = dt / (t > cur ? BLEND_IN : BLEND_OUT);
      w[side] = THREE.MathUtils.clamp(cur + Math.sign(t - cur) * Math.min(Math.abs(t - cur), rate), 0, 1);
    }

    /* 3) 手掌形态：握手。只弯被吸住的那只手，另一只保持原样；
     * 权重回落后写回静息，松手后不会留着一只攥紧的拳头。 */
    if (!grip || gripVrm !== vrm) {
      grip = buildGrip(vrm);
      gripVrm = vrm;
      gripOn.left = false;
      gripOn.right = false;
    }
    for (const s of ['left', 'right']) {
      const g = grip[s];
      if (!g || !g.length) continue;
      if (w[s] > 0.001) { applyGrip(g, Math.min(1, w[s])); gripOn[s] = true; }
      else if (gripOn[s]) { applyGrip(g, 0); gripOn[s] = false; }
    }

    const side = w.left >= w.right ? 'left' : 'right';
    const weight = Math.max(w.left, w.right);
    if (weight <= 0.002) { hasTarget = false; return; }

    /* 4) 目标点低通：光标 30Hz 一跳，跟太快就是「甩」，这里压到慢半拍 */
    if (pointer && pointer.inside && pointerWorld) {
      computeTarget(pointerWorld, vrm, _v1);
      if (!hasTarget) { target.copy(_v1); hasTarget = true; }
      else target.lerp(_v1, 1 - Math.exp(-dt * FOLLOW_SPEED));
    }
    if (!hasTarget) return;

    solveArm(side, target, weight, vrm, nodes);

    /* 5) 记下这只手现在的世界位置（转成模型局部，模型走动也不失效） */
    if (engaged) {
      const handNode = nodes.get(engaged + 'Hand');
      if (handNode) {
        vrm.scene.worldToLocal(handNode.getWorldPosition(anchor[engaged].v));
        anchor[engaged].ok = true;
      }
    }
  }

  return { apply, reset, get weights() { return { ...w }; }, get engaged() { return engaged; } };
}

