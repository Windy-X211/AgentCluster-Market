import fs from 'fs'; import * as THREE from 'three';
const A = JSON.parse(fs.readFileSync('E:/3d-animations/bvh_src/respond_normal.json'));
const BONES=A.bones, PARENT=A.parent;
const q=(row,i)=>new THREE.Quaternion(row[i*4],row[i*4+1],row[i*4+2],row[i*4+3]);
function W(row){const o=[];for(let i=0;i<BONES.length;i++){const l=q(row,i);o[i]=PARENT[i]>=0?o[PARENT[i]].clone().multiply(l):l.clone();}return o;}
const w=W(A.local[0]);
const f=(x)=>[x.x,x.y,x.z].map(n=>n.toFixed(2)).join(',');
for (const b of ['chest','head','hips']) {
  const Q=w[BONES.indexOf(b)];
  console.log(b, '左', f(new THREE.Vector3(1,0,0).applyQuaternion(Q)), '| 上朝头', f(new THREE.Vector3(0,1,0).applyQuaternion(Q)), '| 正面', f(new THREE.Vector3(0,0,1).applyQuaternion(Q)));
}
