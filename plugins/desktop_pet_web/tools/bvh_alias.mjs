// bvh_alias.mjs —— 把其它骨架的 BVH 关节名改写成 bvh2stream 认得的 Mixamo 命名
//
//   node tools/bvh_alias.mjs --in "E:\3d-animations\bvh_cmu\05_01.bvh" --out "E:\3d-animations\bvh_cmu_mixamo\05_01.bvh" --map cmu
//   node tools/bvh_alias.mjs --dir "E:\3d-animations\bvh_cmu" --out "E:\3d-animations\bvh_cmu_mixamo" --map cmu
//
// 只改 HIERARCHY 里 ROOT/JOINT 后面的标识符，其余字节原样保留，
// 因此层级、通道顺序、帧数据都不受影响，可以安全地喂给 bvh2stream。

import fs from 'node:fs';
import path from 'node:path';

const argv = process.argv.slice(2);
const arg = (k, d) => {
  const i = argv.indexOf('--' + k);
  if (i < 0) return d;
  const v = argv[i + 1];
  return v == null || v.startsWith('--') ? true : v;
};

const MAPS = {
  // CMU（cgspeed 版 BVH）→ Mixamo
  cmu: {
    Hips: 'Hips',
    Spine: 'Spine',
    Spine1: 'Chest',
    Neck: 'Neck',
    Head: 'Head',
    LeftShoulder: 'Shoulder_L', LeftArm: 'UpperArm_L', LeftForeArm: 'LowerArm_L', LeftHand: 'Hand_L',
    RightShoulder: 'Shoulder_R', RightArm: 'UpperArm_R', RightForeArm: 'LowerArm_R', RightHand: 'Hand_R',
    LeftUpLeg: 'UpperLeg_L', LeftLeg: 'LowerLeg_L', LeftFoot: 'Foot_L', LeftToeBase: 'Toes_L',
    RightUpLeg: 'UpperLeg_R', RightLeg: 'LowerLeg_R', RightFoot: 'Foot_R', RightToeBase: 'Toes_R'
    // LHipJoint / RHipJoint / LowerBack / Neck1 / 手指等保持原名，交给 bvh2stream 忽略
  }
};

const mapName = arg('map', 'cmu');
const table = MAPS[mapName];
if (!table) {
  console.error(`未知骨架: ${mapName}，可选 ${Object.keys(MAPS).join(', ')}`);
  process.exit(1);
}

function rewrite(text) {
  return text.replace(/^(\s*)(ROOT|JOINT)\s+(\w+)/gm, (m, ws, kw, name) => {
    const t = table[name];
    return t ? `${ws}${kw} ${t}` : m;
  });
}

const SRC = arg('in', null);
const SRCDIR = arg('dir', null);
const OUTDIR = arg('out', null);
if (!SRC && !SRCDIR) {
  console.error('用法: node tools/bvh_alias.mjs --in <bvh> | --dir <目录> --out <目录> --map cmu');
  process.exit(1);
}

let jobs = [];
if (SRCDIR) {
  fs.mkdirSync(OUTDIR, { recursive: true });
  jobs = fs.readdirSync(SRCDIR).filter((f) => /\.bvh$/i.test(f)).map((f) => [path.join(SRCDIR, f), path.join(OUTDIR, f)]);
} else {
  const out = OUTDIR && fs.statSync(OUTDIR, { throwIfNoEntry: false })?.isDirectory()
    ? path.join(OUTDIR, path.basename(SRC))
    : (OUTDIR || SRC.replace(/\.bvh$/i, '_mixamo.bvh'));
  fs.mkdirSync(path.dirname(out), { recursive: true });
  jobs = [[SRC, out]];
}

let ok = 0;
for (const [src, out] of jobs) {
  const text = fs.readFileSync(src, 'utf8');
  const renamed = rewrite(text);
  fs.writeFileSync(out, renamed, 'utf8');
  const changed = (text.match(/^(\s*)(ROOT|JOINT)\s+\w+/gm) || []).length;
  ok++;
  console.log(`OK   ${path.basename(out)}  (${changed} 个关节已检查)`);
}
console.log(`\n完成 ${ok} 个`);