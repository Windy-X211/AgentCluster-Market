/* ============================ 脚部跟随光标 ============================
 * 与 hand_follow.js 同一条链路：「感应区 → 滞回锁定 → 可及盒 → 两骨解析 IK → 低通平滑」，
 * 但腿的生理约束和手完全不是一回事，这里逐条列清楚：
 *
 * 1) 髋关节：前屈 ≤ 0.40m、后伸 ≤ 0.13m、外展 ≤ 0.20m、内收到离中线 4cm 就停。
 *    双脚交叉是最容易穿模的姿势，宁可「够不着」也不让它跨过去。
 * 2) 膝关节：只能屈、不能反折。极向量取「脚尖方向」（前）+ 少量外展，
 *    并且两个镜像解里取更朝前的那个；只往一侧押注会算出反关节。
 * 3) 高度：抬脚上限 0.34m（再高就得屈髋屈膝成套，站姿下看着像下跪），
 *    下沉上限 0.06m（脚不能陷进地板）。
 * 4) 踝关节：小腿一转，脚背就会整个翻过去，所以 IK 之后把脚骨的「世界朝向」
 *    按权重拉回静息朝向（脚掌保持水平），抬脚时再给一点脚尖下垂。
 * 5) 平滑：低通 + 进快出慢，比手更黏（腿是长杠杆，1px 的抖都会被放大成甩腿）。
 *
 * 与手一样，全程只用世界空间的方向差换算到父空间，不依赖骨骼局部轴向。
 */
import * as THREE from 'three';

/* ---- 感应区 / 权重 ---- */
const RADIUS = 0.17;        // 内圈半径（米，按脚骨世界缩放换算）
const PRE_MARGIN = 0.11;    // 外圈余量
const HOLD_MARGIN = 0.30;   // 释放圈（滞回）
const ENGAGE = 0.60;        // 吸入门槛
const BLEND_IN = 0.36;      // 权重上升时间（秒）
const BLEND_OUT = 0.55;     // 权重回落时间（秒）
const FOLLOW_SPEED = 4.2;   // 目标点跟随速度（1/s）

/* ---- 髋关节 / 腿长限位（米，相对静息站姿） ---- */
const HIP_ABDUCT = 0.38;    // 外展上限（≈27° 髋外展，成人正常活动度的量级）
const HIP_ADDUCT = 0.16;    // 内收上限（≈11°）
const MID_GAP = 0.04;       // 离身体中线的安全距
const FOOT_FORWARD = 0.40;  // 前伸（髋前屈）
const FOOT_BACK = -0.13;    // 后伸（髋后伸）
const LIFT_MAX = 0.58;      // 抬脚上限：大腿能抬到接近水平（高抬腿），再高就成了抱膝
const SINK_MAX = 0.06;      // 下沉上限（别陷进地板）
const REACH_MARGIN = 0.005; // 膝不完全打直：0.5%（腿比手长得多，留 2% 就会把人拽离地面）

/* ---- 踝关节 ---- */
const ANKLE_FOLLOW = 0.65;  // 脚掌回正强度（1 = 完全保持静息朝向）
const LIFT_TOE = 0.28;      // 抬高时脚尖下垂（弧度）

/* ---- 膝关节极向量 ---- */
const POLE_FWD = 1.0;
const POLE_OUT = 0.12;

/* ---- 重心平衡 ----
 * 单脚离地时重心必须挪到支撑脚上方，否则看着就是「吊威亚」。
 * 髋部位置不能动（applyLife 里髋部一浮动双脚就离地），所以重心靠上身倾 + 手臂配重：
 *   脊柱/胸向支撑侧倾 → 上半身压到支撑脚上方；
 *   头部反向一点点 → 别歪着脑袋；
 *   摆动侧手臂外展当配重，支撑侧手臂略收。
 * 角度都压在 8° 以内，属于「用力站稳」的量级，不是体操。 */
const BAL_TAU = 5.5;        // 平衡量平滑速度（1/s）
const BAL_LIFT_REF = 0.32;  // 抬到这个高度（米）平衡量就吃满，再高也只按满额处理
const HIP_ROLL = 0.035;     // 骨盆侧倾 ≈ 2°（整条髋线跟着倒向支撑侧）
const SPINE_LEAN = 0.045;   // 脊柱侧倾 ≈ 2.6°
const CHEST_LEAN = 0.020;   // 胸腔再补 ≈ 1.1°
const HEAD_LEVEL = 0.030;   // 头部反向 ≈ 1.7°
const ARM_SWING_UP = 0.14;  // 摆动侧手臂外展 ≈ 8°
const ARM_SUPPORT_IN = 0.05; // 支撑侧手臂内收 ≈ 3°

const _v1 = new THREE.Vector3();
const _v2 = new THREE.Vector3();
const _v3 = new THREE.Vector3();
const _v4 = new THREE.Vector3();
const _v5 = new THREE.Vector3();
const _v6 = new THREE.Vector3();
const _v7 = new THREE.Vector3();
const _v8 = new THREE.Vector3();
const _dir = new THREE.Vector3();
const _aim = new THREE.Vector3();
const _knee = new THREE.Vector3();
const _knee2 = new THREE.Vector3();
const _p1 = new THREE.Vector3();
const _p2 = new THREE.Vector3();
const _kneeL = new THREE.Vector3();
const _hipL = new THREE.Vector3();
const _restL = new THREE.Vector3();
const _fwdW = new THREE.Vector3();
const _outW = new THREE.Vector3();
const _upW = new THREE.Vector3();
const _axisW = new THREE.Vector3();
const _camPos = new THREE.Vector3();
const _proj = new THREE.Vector3();
const _anchorW = new THREE.Vector3();
const _scale = new THREE.Vector3();
const _q1 = new THREE.Quaternion();
const _q2 = new THREE.Quaternion();
const _q3 = new THREE.Quaternion();
const _q4 = new THREE.Quaternion();
const IDENT = new THREE.Quaternion();

const _ballOutSup = new THREE.Vector3();
const _ballOutLift = new THREE.Vector3();
const _balAxis = new THREE.Vector3();
const _balAxis2 = new THREE.Vector3();
const _balQ = new THREE.Quaternion();

const clamp = THREE.MathUtils.clamp;

const PM = {
  left: { w: 0, d: 0, inner: 0, outer: 0, hold: 0 },
  right: { w: 0, d: 0, inner: 0, outer: 0, hold: 0 }
};

/* 光标到脚踝的像素距离 → 权重 + 各圈半径（像素）
 * anchorWorld = 这只脚已经抬到的位置：测量时取它和静息位置里更近的那个，
 * 否则脚一抬离静息位，光标就被判成「离脚很远」，抬到一半就脱锁。 */
function measureFoot(foot, camera, pointer, out, anchorWorld) {
  foot.getWorldPosition(_v1);
  camera.getWorldPosition(_camPos);
  const depth = Math.max(0.2, _v1.distanceTo(_camPos));

  const focal = (window.innerHeight / 2) / Math.tan(THREE.MathUtils.degToRad(camera.fov / 2));
  foot.getWorldScale(_scale);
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

/* 可及盒：把目标点夹进「这条腿蹲得到、且不违反关节限制」的范围（模型局部） */
function clampFoot(targetWorld, scene, restLocal, hipLocal, outwardSign) {
  const out = _v4.copy(targetWorld);
  scene.worldToLocal(out);

  const outer = Math.abs(hipLocal.x) + HIP_ABDUCT;
  if (outwardSign > 0) out.x = clamp(out.x, Math.max(MID_GAP, hipLocal.x - HIP_ADDUCT), outer);
  else out.x = clamp(out.x, -outer, Math.min(-MID_GAP, hipLocal.x + HIP_ADDUCT));

  out.z = clamp(out.z, restLocal.z + FOOT_BACK, restLocal.z + FOOT_FORWARD);
  out.y = clamp(out.y, restLocal.y - SINK_MAX, restLocal.y + LIFT_MAX);

  return scene.localToWorld(out);
}

/* 把 node→child 这段骨从当前世界方向 aim 到 targetPos（按 weight 混合） */
function aimBone(node, child, targetPos, weight) {
  const p = node.getWorldPosition(_v5);
  const cur = child.getWorldPosition(_v6).sub(p);
  const want = _v7.copy(targetPos).sub(p);
  if (cur.lengthSq() < 1e-10 || want.lengthSq() < 1e-10) return;

  cur.normalize();
  want.normalize();

  _q1.setFromUnitVectors(cur, want);
  if (weight < 1) _q1.slerp(IDENT, 1 - weight);

  const pq = node.parent.getWorldQuaternion(_q2);
  const inv = _q3.copy(pq).invert();
  const localDelta = inv.multiply(_q1).multiply(pq);

  node.quaternion.premultiply(localDelta).normalize();
  node.updateWorldMatrix(false, true);
}

/* 两骨解析 IK（髋 → 膝 → 踝）。
 * 膝极向量取脚尖方向（前）+ 少量外展：腿只会往前弯，绝不会反关节。
 * 两个镜像解都算，取「更朝前」的那个（脚尖朝前比朝外更符合站姿）。 */
export function solveLeg(side, targetWorld, weight, vrm, nodes, toesNode) {
  const up = nodes.get(side + 'UpperLeg');
  const lo = nodes.get(side + 'LowerLeg');
  const foot = nodes.get(side + 'Foot');
  if (!up || !lo || !foot) return false;

  up.updateWorldMatrix(true, true);

  const scene = vrm.scene;
  scene.updateWorldMatrix(true, false);

  const Hp = up.getWorldPosition(_v1);
  const Kp = lo.getWorldPosition(_v2);
  const Ap = foot.getWorldPosition(_v3);
  const l1 = Hp.distanceTo(Kp);
  const l2 = Kp.distanceTo(Ap);
  if (l1 < 1e-4 || l2 < 1e-4) return false;

  /* 前向：脚骨 → 趾骨，压平到水平。比写死世界轴稳，
   * VRM0/VRM1 的镜像、模型自带朝向都不用管；没有趾骨时退回模型 +Z。 */
  if (toesNode) {
    _fwdW.copy(toesNode.getWorldPosition(_v6)).sub(Ap);
  } else {
    _fwdW.set(0, 0, 1).transformDirection(scene.matrixWorld);
  }
  _fwdW.y = 0;
  if (_fwdW.lengthSq() < 1e-8) _fwdW.set(0, 0, 1).transformDirection(scene.matrixWorld);
  _fwdW.normalize();

  const restL = _restL.copy(Ap);
  scene.worldToLocal(restL);
  const hipL = _hipL.copy(Hp);
  scene.worldToLocal(hipL);
  /* 外展方向取「脚在中线哪一侧」：脚踝和髋的横向坐标几乎相等（直腿），
   * 拿两者相减判方向会被浮点噪声带偏，一翻就把腿甩到身体另一边去。 */
  const outwardSign = Math.abs(restL.x) > 1e-3
    ? Math.sign(restL.x)
    : (side === 'left' ? 1 : -1);

  const target = clampFoot(targetWorld, scene, restL, hipL, outwardSign);

  const dir = _dir.copy(target).sub(Hp);
  let d0 = dir.length();
  if (d0 < 1e-4) return false;
  dir.divideScalar(d0);

  // 夹到可达范围：膝不打直锁死，也不会把小腿压进大腿
  const reach = l1 + l2;
  const dMax = reach * (1 - REACH_MARGIN);
  const dMin = Math.abs(l1 - l2) * 1.02 + 1e-3;

  const aimPoint = _aim.copy(Hp).addScaledVector(dir, clamp(d0, dMin, dMax));

  const aimDir = _dir.copy(aimPoint).sub(Hp);
  const dist = aimDir.length();
  if (dist < 1e-4) return false;
  aimDir.divideScalar(dist);

  const a = (l1 * l1 - l2 * l2 + dist * dist) / (2 * dist);
  const h = Math.sqrt(Math.max(0, l1 * l1 - a * a));

  const fwdW = _fwdW;
  const outW = _outW.set(outwardSign, 0, 0).transformDirection(scene.matrixWorld);
  const upW = _upW.set(0, 1, 0).transformDirection(scene.matrixWorld);

  const poleOf = (sign, out) => {
    out.copy(fwdW).multiplyScalar(POLE_FWD)
      .addScaledVector(outW, POLE_OUT * sign);
    out.addScaledVector(aimDir, -out.dot(aimDir));
    if (out.lengthSq() < 1e-8) {
      out.copy(upW).addScaledVector(aimDir, -upW.dot(aimDir));
      if (out.lengthSq() < 1e-8) out.set(1, 0, 0);
    }
    return out.normalize();
  };

  let knee = _knee.copy(Hp).addScaledVector(aimDir, a).addScaledVector(poleOf(1, _p1), h);
  if (h > 1e-4) {
    const alt = _knee2.copy(Hp).addScaledVector(aimDir, a).addScaledVector(poleOf(-1, _p2), h);
    // 世界空间里比「膝点相对髋点的前向分量」，取更朝前的那个
    const fwdMain = _kneeL.copy(knee).sub(Hp).dot(fwdW);
    const fwdAlt = _kneeL.copy(alt).sub(Hp).dot(fwdW);
    if (fwdAlt > fwdMain) knee = alt;
  }

  aimBone(up, lo, knee, weight);
  aimBone(lo, foot, aimPoint, weight);
  return true;
}

/* 踝关节回正：把脚骨的世界朝向按权重拉回静息朝向，抬脚时加一点脚尖下垂。
 * restLocalQ 是「模型局部」的静息朝向 —— 用局部的才不会在转身时把脚掰歪。 */
function levelFoot(foot, scene, restLocalQ, weight, lift01) {
  if (!foot) return;
  const curW = foot.getWorldQuaternion(_q1);

  // 目标世界朝向 = 模型朝向 · 静息朝向 · 下沉旋转
  const want = _q3.multiplyQuaternions(scene.getWorldQuaternion(_q4), restLocalQ);
  if (lift01 > 0.001) {
    _axisW.set(0, 1, 0).cross(_fwdW);
    if (_axisW.lengthSq() > 1e-8) {
      _q4.setFromAxisAngle(_axisW.normalize(), LIFT_TOE * lift01);
      want.premultiply(_q4);
    }
  }

  const desired = curW.slerp(want, clamp(ANKLE_FOLLOW * weight, 0, 1));
  const pq = foot.parent.getWorldQuaternion(_q2);
  foot.quaternion.copy(pq.invert()).multiply(desired).normalize();
  foot.updateWorldMatrix(false, true);
}

/* 绕世界轴给骨骼加一个旋转增量（换算到父空间，不依赖局部轴向） */
function addWorldRot(node, axisW, angle) {
  if (!node || Math.abs(angle) < 1e-5) return;
  _balQ.setFromAxisAngle(axisW, angle);
  const pq = node.parent.getWorldQuaternion(_q2);
  const inv = _q3.copy(pq).invert();
  const localDelta = inv.multiply(_balQ).multiply(pq);
  node.quaternion.premultiply(localDelta).normalize();
  node.updateWorldMatrix(false, true);
}

/* 重心平衡 · 下半身：骨盆整体倒向支撑侧。
 * 只倾脊柱的话「看起来没在让重心」，髋线得跟着倒；
 * 但髋（normalized 根）一转，两条腿都被带走 —— 支撑脚会被甩出去 3cm 左右，
 * 所以这里必须立刻用 IK 把它钉回静息落点，摆动腿的 IK 排在后面自己会重算。 */
function balancePelvis(scene, nodes, vrm, liftSide, amount, rest) {
  const support = liftSide === 'left' ? 'right' : 'left';
  const supSign = Math.sign(rest[support].pos.x) || (support === 'left' ? 1 : -1);
  const outSup = _ballOutSup.set(supSign, 0, 0).transformDirection(scene.matrixWorld);

  _balAxis.set(0, 1, 0).cross(outSup).normalize();
  addWorldRot(nodes.get('hips'), _balAxis, HIP_ROLL * amount);

  if (!rest[support].ok) return;
  const ankle = _v8.copy(rest[support].pos);
  scene.localToWorld(ankle);
  const toes = vrm.humanoid.getNormalizedBoneNode?.(support + 'Toes') || null;
  if (!solveLeg(support, ankle, 1, vrm, nodes, toes)) return;
  const foot = nodes.get(support + 'Foot');
  if (foot) levelFoot(foot, scene, rest[support].q, 1, 0);   // 支撑脚脚掌依然贴平
}

/* 重心平衡 · 上半身：胸背继续倒向支撑侧、头保持水平、手臂当配重 */
function balanceTorso(scene, nodes, liftSide, amount, rest) {
  const support = liftSide === 'left' ? 'right' : 'left';
  const supSign = Math.sign(rest[support].pos.x) || (support === 'left' ? 1 : -1);
  const liftSign = Math.sign(rest[liftSide].pos.x) || (liftSide === 'left' ? 1 : -1);

  const outSup = _ballOutSup.set(supSign, 0, 0).transformDirection(scene.matrixWorld);
  const outLift = _ballOutLift.set(liftSign, 0, 0).transformDirection(scene.matrixWorld);

  // 上身继续倒向支撑侧：绕「上 × 支撑外向」正向旋转，头顶就会往支撑脚上方压
  _balAxis.set(0, 1, 0).cross(outSup).normalize();
  addWorldRot(nodes.get('spine'), _balAxis, SPINE_LEAN * amount);
  addWorldRot(nodes.get('chest'), _balAxis, CHEST_LEAN * amount);
  addWorldRot(nodes.get('head'), _balAxis, -HEAD_LEVEL * amount);   // 头保持水平，别歪脖子

  // 手臂配重：绕「下 × 外向」正向旋转 = 手往外抬
  _balAxis2.set(0, -1, 0).cross(outLift).normalize();
  addWorldRot(nodes.get(liftSide + 'UpperArm'), _balAxis2, ARM_SWING_UP * amount);
  _balAxis2.set(0, -1, 0).cross(outSup).normalize();
  addWorldRot(nodes.get(support + 'UpperArm'), _balAxis2, -ARM_SUPPORT_IN * amount);
}

export function createFootFollow() {
  const w = { left: 0, right: 0 };
  const target = new THREE.Vector3();
  let hasTarget = false;
  let engaged = null;   // 'left' | 'right' | null
  let bal = 0;          // 重心平衡量（平滑后的 0..1）

  // 静息基准（模型局部）：脚踝位置 / 世界朝向，权重≈0 时每帧刷新
  const rest = {
    left: { pos: new THREE.Vector3(), q: new THREE.Quaternion(), ok: false, lift: 0 },
    right: { pos: new THREE.Vector3(), q: new THREE.Quaternion(), ok: false, lift: 0 }
  };
  const anchor = {
    left: { v: new THREE.Vector3(), ok: false },
    right: { v: new THREE.Vector3(), ok: false }
  };

  let vrmRef = null;
  const anchorWorld = (side) => (anchor[side].ok
    ? _anchorW.copy(anchor[side].v).applyMatrix4(vrmRef.scene.matrixWorld)
    : null);

  function reset() {
    w.left = 0;
    w.right = 0;
    engaged = null;
    hasTarget = false;
    bal = 0;
    for (const s of ['left', 'right']) {
      anchor[s].ok = false;
      rest[s].ok = false;
      rest[s].lift = 0;
    }
  }

  /* 记录静息基准：脚还没被 IK 碰过时，它的位置/朝向就是「站着的脚」。
   * 位置存模型局部（走动/转身都不会失效），朝向存「相对模型」的朝向。 */
  function captureRest(side, foot, scene) {
    if (!foot) return;
    foot.getWorldPosition(_v1);
    scene.worldToLocal(rest[side].pos.copy(_v1));
    scene.getWorldQuaternion(_q1).invert().multiply(foot.getWorldQuaternion(_q2));
    rest[side].q.copy(_q1);
    rest[side].ok = true;
    rest[side].lift = 0;
  }

  /* ctx: { enabled, vrm, nodes, camera, pointer:{x,y,inside}, pointerWorld, blocked, seated, rawBones } */
  function apply(dt, ctx) {
    const { enabled, vrm, nodes, camera, pointer, pointerWorld, blocked, seated, rawBones } = ctx;
    if (!vrm || !vrm.humanoid) { reset(); return; }
    vrmRef = vrm;
    const scene = vrm.scene;

    const feet = {
      left: nodes.get('leftFoot'),
      right: nodes.get('rightFoot')
    };
    if (!feet.left && !feet.right) { reset(); return; }

    /* 1) 感应 + 滞回锁定 */
    const live = enabled && !blocked && pointer && pointer.inside && pointerWorld;
    if (!live) {
      engaged = null;
    } else {
      if (feet.left) measureFoot(feet.left, camera, pointer, PM.left, anchorWorld('left')); else PM.left.w = 0;
      if (feet.right) measureFoot(feet.right, camera, pointer, PM.right, anchorWorld('right')); else PM.right.w = 0;

      if (!engaged) {
        const cand = PM.left.w >= PM.right.w ? 'left' : 'right';
        if (PM[cand].w >= ENGAGE) engaged = cand;
      } else {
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

    /* 2) 权重：锁住的那只脚目标权重 1，进快出慢 */
    const wantW = {
      left: engaged === 'left' ? 1 : 0,
      right: engaged === 'right' ? 1 : 0
    };
    for (const s of ['left', 'right']) {
      const t = wantW[s];
      const cur = w[s];
      const rate = dt / (t > cur ? BLEND_IN : BLEND_OUT);
      w[s] = clamp(cur + Math.sign(t - cur) * Math.min(Math.abs(t - cur), rate), 0, 1);
    }

    /* 2.5) 重心平衡量：跟着「实际离地高度 × 权重」走，0.32m 吃满，松脚后自己落回 0 */
    const balTarget = engaged ? w[engaged] * rest[engaged].lift : 0;
    bal += (balTarget - bal) * (1 - Math.exp(-dt * BAL_TAU));

    /* 3) 静息基准：只有权重≈0（脚没被 IK 碰过）时才刷新，否则基准会跟着飘。
     *    还没采到基准时（刚加载完、光标正好压在脚上）无条件采一次，否则永远起不来。 */
    for (const s of ['left', 'right']) {
      if (feet[s] && (w[s] <= 0.01 || !rest[s].ok)) captureRest(s, feet[s], scene);
    }

    const side = w.left >= w.right ? 'left' : 'right';
    const weight = Math.max(w.left, w.right);
    if (weight <= 0.002) { hasTarget = false; return; }
    if (!rest[side].ok) return;   // 还没采到基准，这帧先不动

    /* 3.5) 骨盆先倒向支撑侧，并把支撑脚钉回原位。
     *      必须排在摆动腿 IK 之前 —— 骨盆一转，摆动腿的根也跟着动。 */
    if (bal > 0.002 && engaged && !seated) balancePelvis(scene, nodes, vrm, engaged, bal, rest);

    /* 4) 目标点：光标世界点直接进可及盒；低通压掉 30Hz 抖动 */
    if (pointer && pointer.inside && pointerWorld) {
      if (!hasTarget) { target.copy(pointerWorld); hasTarget = true; }
      else target.lerp(pointerWorld, 1 - Math.exp(-dt * FOLLOW_SPEED));
    }
    if (!hasTarget) return;

    // 趾骨参考必须和脚骨同源：坐姿 raw 轨脚骨是 raw，趾骨也取 raw，
    // 否则跨层级取到静息位置，脚尖前向指反，膝点会选到身后（反关节）。
    const toes = rawBones
      ? (vrm.humanoid.getRawBoneNode?.(side + 'Toes') || null)
      : (vrm.humanoid.getNormalizedBoneNode?.(side + 'Toes') || null);
    const ok = solveLeg(side, target, weight, vrm, nodes, toes);

    /* 5) 踝关节回正：抬多高就垂多少，脚掌始终「站得住」 */
    if (ok) {
      const foot = feet[side];
      if (foot) {
        foot.getWorldPosition(_v3);
        scene.worldToLocal(_v3);
        /* 归一化用的是「平衡饱和高度」而不是抬腿上限：
         * 抬到 0.32m 就算满额，再高脚尖下垂和重心侧倾都不再加深 ——
         * 否则改了 LIFT_MAX 平衡幅度会跟着缩水。 */
        const hM = Math.max(0, _v3.y - rest[side].pos.y);
        const lift = clamp(hM / BAL_LIFT_REF, 0, 1);
        rest[side].lift += (lift - rest[side].lift) * (1 - Math.exp(-dt * 8));
        levelFoot(foot, scene, rest[side].q, weight, rest[side].lift);

        scene.worldToLocal(foot.getWorldPosition(anchor[side].v));
        anchor[side].ok = true;
      }
    }

    /* 6) 重心平衡（上半身）：胸背继续倒向支撑侧，摆动侧手臂外展当配重。
     *    必须压在持手 IK 之前（pet.js 里 footFollow 先跑），否则会把已经对准光标的手带歪。 */
    if (bal > 0.002 && engaged && !seated) balanceTorso(scene, nodes, engaged, bal, rest);
  }

  return { apply, reset, get weights() { return { ...w }; }, get engaged() { return engaged; } };
}