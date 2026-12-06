import fs from 'fs'; import * as THREE from 'three';
const A = JSON.parse(fs.readFileSync('E:/3d-animations/bvh_src/respond_normal.json'));
const B = JSON.parse(fs.readFileSync('E:/3d-animations/bvh_src/lie_prone_kick_normal.json'));
const BONES=A.bones, PARENT=A.parent;
const q=(row,i)=>new THREE.Quaternion(row[i*4],row[i*4+1],row[i*4+2],row[i*4+3]);
function W(row){const o=[];for(let i=0;i<BONES.length;i++){const l=q(row,i);o[i]=PARENT[i]>=0?o[PARENT[i]].clone().multiply(l):l.clone();}return o;}
const wA=W(A.local[0]), wB=W(B.local[0]);
const f=(x)=>[x.x,x.y,x.z].map(n=>n.toFixed(2)).join(',');
for (const b of ['chest','neck','head']) {
  const d=wB[BONES.indexOf(b)].clone().multiply(wA[BONES.indexOf(b)].clone().invert());
  const front=new THREE.Vector3(0,0,1).applyQuaternion(d);
  const up=new THREE.Vector3(0,1,0).applyQuaternion(d);
  console.log(b.padEnd(6),'脸/正面', f(front), ' 仰角', (Math.asin(front.y)*180/Math.PI).toFixed(0)+'°', ' | 体轴', f(up));
}
