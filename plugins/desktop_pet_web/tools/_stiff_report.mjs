// 统计模型无关动作库里各叶骨的活动度：帧间角速度 + 总幅度
import fs from 'node:fs';
import path from 'node:path';

const DIR = process.argv[2] || 'E:\\3d-animations\\bvh_src';
const WATCH = ['head', 'neck', 'leftHand', 'rightHand', 'leftFoot', 'rightFoot', 'leftToes', 'rightToes', 'leftLowerArm', 'rightLowerArm', 'leftLowerLeg', 'rightLowerLeg'];

const deg = (a, b) => {
  const d = Math.min(1, Math.abs(a[0] * b[0] + a[1] * b[1] + a[2] * b[2] + a[3] * b[3]));
  return (2 * Math.acos(d) * 180) / Math.PI;
};

const rows = [];
for (const f of fs.readdirSync(DIR).filter((n) => n.endsWith('.json')).sort()) {
  const j = JSON.parse(fs.readFileSync(path.join(DIR, f), 'utf8'));
  const idx = new Map(j.bones.map((b, i) => [b, i]));
  const stat = {};
  for (const bone of WATCH) {
    const i = idx.get(bone);
    if (i == null) { stat[bone] = null; continue; }
    let prev = null, maxStep = 0, sumStep = 0, steps = 0, minA = 999, maxA = -999;
    const ref = j.local[0].slice(i * 4, i * 4 + 4);
    for (const row of j.local) {
      const q = row.slice(i * 4, i * 4 + 4);
      if (prev) { const d = deg(prev, q); maxStep = Math.max(maxStep, d); sumStep += d; steps++; }
      prev = q;
      const a = deg(ref, q);
      minA = Math.min(minA, a); maxA = Math.max(maxA, a);
    }
    stat[bone] = { avg: steps ? sumStep / steps : 0, max: maxStep, span: maxA - minA };
  }
  rows.push({ name: j.name, frames: j.frame_count, stat });
}

const hdr = ['动作'.padEnd(24), ...WATCH.map((b) => b.replace('left', 'L').replace('right', 'R').padEnd(8))];
console.log('单位：平均帧间角度（°）/ 全片最大幅度（°）\n');
for (const r of rows) {
  const cells = WATCH.map((b) => {
    const s = r.stat[b];
    return s ? `${s.avg.toFixed(2)}/${s.span.toFixed(0)}`.padEnd(8) : '-'.padEnd(8);
  });
  console.log(r.name.padEnd(24) + cells.join(''));
}
console.log('\n' + hdr.join(''));