import * as THREE from 'three';
import { createHandFollow } from '../renderer/hand_follow.js';

globalThis.window = { innerWidth: 460, innerHeight: 820 };

function rig(mirror = false, bentRest = false) {
  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(28, 460 / 820, 0.1, 100);
  camera.position.set(0, 1.1, 3.4);
  camera.lookAt(0, 0.9, 0);
  camera.updateMatrixWorld(true);

  const s = mirror ? -1 : 1;
  const mk = (name, x, y, parent) => {
    const o = new THREE.Object3D();
    o.name = name;
    o.position.set(x, y, 0);
    parent.add(o);
    return o;
  };
  const root = mk('root', 0, 0, scene);
  const hips = mk('hips', 0, 0.9, root);
  const chest = mk('chest', 0, 0.25, hips);
  const lu = mk('leftUpperArm', s * 0.17, 0.1, chest);
  const ll = mk('leftLowerArm', 0, -0.26, lu);
  const lh = mk('leftHand', 0, -0.24, ll);
  const ru = mk('rightUpperArm', -s * 0.17, 0.1, chest);
  const rl = mk('rightLowerArm', 0, -0.26, ru);
  const rh = mk('rightHand', 0, -0.24, rl);

  /* 手指：VRM 规范 T-pose 下四指沿 ±X 伸展、手掌朝下，
   * 归一化骨骼静息为单位四元数，所以这里也按 ±X 摆 */
  const fingerNodes = new Map();
  const FINGERS = {
    Thumb: ['ThumbMetacarpal', 'ThumbProximal', 'ThumbDistal'],
    Index: ['IndexProximal', 'IndexIntermediate', 'IndexDistal'],
    Middle: ['MiddleProximal', 'MiddleIntermediate', 'MiddleDistal'],
    Ring: ['RingProximal', 'RingIntermediate', 'RingDistal'],
    Little: ['LittleProximal', 'LittleIntermediate', 'LittleDistal']
  };
  const baseZ = { Thumb: 0.034, Index: 0.020, Middle: 0.006, Ring: -0.008, Little: -0.022 };
  for (const [handName, hand, hs] of [['left', lh, s], ['right', rh, -s]]) {
    for (const [f, segs] of Object.entries(FINGERS)) {
      let parent = hand;
      segs.forEach((seg, i) => {
        const o = new THREE.Object3D();
        o.name = handName + seg;
        o.position.set(hs * (i === 0 ? 0.018 : 0.030), bentRest && i > 0 ? -0.005 * i : 0, i === 0 ? baseZ[f] : 0);
        parent.add(o);
        parent = o;
        fingerNodes.set(o.name, o);
      });
    }
  }
  scene.updateMatrixWorld(true);

  const norm = new Map([
    ['hips', hips], ['spine', chest], ['chest', chest],
    ['leftUpperArm', lu], ['leftLowerArm', ll], ['leftHand', lh],
    ['rightUpperArm', ru], ['rightLowerArm', rl], ['rightHand', rh]
  ]);
  return {
    scene, camera, norm, lu, ll, lh, ru, rl, rh, chest, fingerNodes,
    vrm: {
      scene,
      humanoid: { getNormalizedBoneNode: (name) => fingerNodes.get(name) || null }
    }
  };
}

const W = (o) => o.getWorldPosition(new THREE.Vector3());
const toPx = (camera, p) => {
  const v = p.clone().project(camera);
  return { x: (v.x * 0.5 + 0.5) * 460, y: (-v.y * 0.5 + 0.5) * 820 };
};
const unproject = (camera, px, py) => {
  const v = new THREE.Vector3((px / 460) * 2 - 1, -(py / 820) * 2 + 1, 0.5).unproject(camera);
  const dir = v.sub(camera.position).normalize();
  const fwd = camera.getWorldDirection(new THREE.Vector3());
  const t = new THREE.Vector3(0, 0.9, 0).sub(camera.position).dot(fwd) / dir.dot(fwd);
  return camera.position.clone().add(dir.multiplyScalar(t));
};

const results = [];
const check = (name, ok, extra = '') => {
  results.push(`${ok ? 'PASS' : 'FAIL'}  ${name}${extra ? '  ' + extra : ''}`);
};

function run(label, mirror, bentRest = false) {
  const { scene, camera, norm, vrm, lu, ll, lh, ru, rl, rh, fingerNodes } = rig(mirror, bentRest);
  const hf = createHandFollow();
  const arms = [lu, ll, lh, ru, rl, rh];
  const handPx = toPx(camera, W(lh));
  const restY = W(lh).y;

  const frame = (px, py, pw) => {
    for (const n of arms) n.quaternion.identity();
    scene.updateMatrixWorld(true);
    hf.apply(1 / 60, { enabled: true, vrm, norm, camera, pointer: { x: px, y: py, inside: true }, pointerWorld: pw, blocked: false });
  };

  // 1) 光标压在手掌上 → 吸住
  const midDistal = fingerNodes.get('leftMiddleDistal');
  const otherDistal = fingerNodes.get('rightMiddleDistal');
  const restTip = W(midDistal);
  const restDist = restTip.distanceTo(W(lh));

  let pw = W(lh);
  for (let i = 0; i < 60; i++) frame(handPx.x, handPx.y, pw);
  check(`${label} 吸住`, hf.weights.left > 0.9, `w=${hf.weights.left.toFixed(2)}`);

  // 1b) 握手形态：指尖朝掌心卷下去，且只弯被吸住的那只手
  {
    const tip = W(midDistal);
    const gap = tip.distanceTo(W(lh));
    // 手掌侧 = 手骨局部 -Y（静息掌面朝下）；卷起来后指尖必须落到掌侧
    const local = lh.worldToLocal(tip.clone());
    const curled = 2 * Math.acos(Math.min(1, Math.abs(midDistal.quaternion.w)));
    check(`${label} 握手形态`, local.y < -0.03 && gap < restDist - 0.015 && curled > 0.3,
      `掌侧y=${local.y.toFixed(3)} 到掌心 ${restDist.toFixed(3)}→${gap.toFixed(3)} 末节转角=${curled.toFixed(2)}rad`);
    const otherStraight = Math.abs(otherDistal.quaternion.w) > 0.9999;
    check(`${label} 另一只手不跟着握`, otherStraight);
  }

  // 2) 目标往上抬 30cm → 手跟着抬，肘必须在躯干外侧
  const start = W(lh).clone();
  pw = start.clone().add(new THREE.Vector3(0.02, 0.30, 0.12));
  for (let i = 0; i < 120; i++) frame(handPx.x, handPx.y, pw);
  const hand = W(lh);
  const sh = W(lu);
  const el = W(ll);
  const outward = Math.sign(W(norm.get('chest')).x - 0) || 1;
  const side = Math.sign(sh.x) || outward;

  check(`${label} 抬手`, hand.y > start.y + 0.12, `y ${start.y.toFixed(2)}→${hand.y.toFixed(2)}`);
  check(`${label} 肘朝外`, (el.x - sh.x) * side > 0.02, `Δx=${((el.x - sh.x) * side).toFixed(2)}`);
  check(`${label} 肘不穿躯干`, Math.abs(el.x) > 0.06, `|x|=${Math.abs(el.x).toFixed(2)}`);

  // 3) 全部有限
  const finite = [lh, ll, lu].every((b) => {
    const p = W(b);
    return Number.isFinite(p.x) && Number.isFinite(p.y) && Number.isFinite(p.z) && Number.isFinite(b.quaternion.w);
  });
  check(`${label} 数值有限`, finite);

  // 4) 光标压到手臂内侧 → 手不得越过身体中线
  for (let i = 0; i < 90; i++) {
    const px = toPx(camera, W(rh)).x;
    frame(px, toPx(camera, W(rh)).y, new THREE.Vector3(-0.05, 0.95, 0.16));
  }
  const innerHand = W(lh);
  check(`${label} 不越中线`, Math.abs(innerHand.x) > 0.03, `x=${innerHand.x.toFixed(2)}`);

  // 5) 松开
  for (let i = 0; i < 120; i++) frame(-900, -900, new THREE.Vector3());
  check(`${label} 松开归零`, hf.weights.left < 0.01 && hf.weights.right < 0.01 && !hf.engaged);
  check(`${label} 回到静息`, Math.abs(W(lh).y - restY) < 0.02);
  check(`${label} 松手手指还原`, Math.abs(W(midDistal).y - restTip.y) < 0.002 && Math.abs(midDistal.quaternion.w) > 0.9999);
}

run('VRM1(+X)', false);
run('镜像(-X)', true);
run('预弯指(+X)', false, true);

/* 扫一遍目标空间：肘必须始终在躯干外侧，手不能钻进身体、不能出现非有限数 */
function sweep(label, mirror) {
  const { scene, camera, norm, vrm, lu, ll, lh, ru, rl, rh } = rig(mirror);
  const hf = createHandFollow();
  const arms = [lu, ll, lh, ru, rl, rh];
  const handPx = toPx(camera, W(lh));
  const frame = (pw) => {
    for (const n of arms) n.quaternion.identity();
    scene.updateMatrixWorld(true);
    hf.apply(1 / 60, { enabled: true, vrm, norm, camera, pointer: { x: handPx.x, y: handPx.y, inside: true }, pointerWorld: pw, blocked: false });
  };
  for (let i = 0; i < 40; i++) frame(W(lh));
  const side = Math.sign(W(lu).x) || 1;

  let worstElbow = 9;
  let worstHand = 9;
  let worstElbowZ = 9;
  let bad = 0;
  for (let ix = -0.5; ix <= 0.5; ix += 0.1) {
    for (let iy = 0.7; iy <= 1.7; iy += 0.1) {
      for (let iz = -0.2; iz <= 0.6; iz += 0.1) {
        const pw = new THREE.Vector3(ix, iy, iz);
        for (let i = 0; i < 20; i++) frame(pw);
        const e = W(ll);
        const h = W(lh);
        if (![e.x, e.y, e.z, h.x, h.y, h.z].every(Number.isFinite)) { bad++; continue; }
        // 肘在躯干外侧 = 离脊柱中轴足够远（不要求比肩更外，跨身前的姿势本来就会略微内收）
        worstElbow = Math.min(worstElbow, Math.abs(e.x));
        worstElbowZ = Math.min(worstElbowZ, e.z);
        worstHand = Math.min(worstHand, Math.abs(h.x));
      }
    }
  }
  check(`${label} 扫掠无 NaN`, bad === 0, `bad=${bad}`);
  check(`${label} 扫掠肘不穿躯干`, worstElbow > 0.10, `最差|x|=${worstElbow.toFixed(3)}`);
  check(`${label} 扫掠肘不伸到背后`, worstElbowZ > -0.15, `最差z=${worstElbowZ.toFixed(3)}`);
  check(`${label} 扫掠手不入体`, worstHand > 0.03, `最差|x|=${worstHand.toFixed(3)}`);
}

sweep('VRM1(+X)', false);
sweep('镜像(-X)', true);

console.log(results.join('\n'));
console.log(results.some((r) => r.startsWith('FAIL')) ? '\n有失败项' : '\n全部通过');


