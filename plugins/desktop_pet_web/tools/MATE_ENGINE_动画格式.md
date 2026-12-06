# Mate-Engine 动画资产格式（为什么没直接转）

日期：2026-12-05 · 结论：**仓库里的 .anim 不是骨骼四元数，不能直接转成 VRMA**

## 资产清单

`Assets/MATE ENGINE - Animations/`

| 目录 | 数量 | 内容 |
| --- | --- | --- |
| PET_IDLE | 18 | `PET_IDLE`、`PET_IDLE_2..15`、`PET_IDLE_NON_1`、`CUSTOM_DANCE` |
| PET_SITTING | 11 | `PET_SITTING_DEMO`、`_2`、`sippose39`、`sipposeC06`、`BETA_PET_WINDOW_LAY` 及 `_2.._7` |
| PET_SLEEPING | 1 | 睡姿 |
| PET_POSE | 4 | 静态姿势 |
| PET_LOCOMOTION | 7 | 行走 |

## 曲线结构（实测）

- 全部曲线挂在 Animator（`classID: 95`）上，`path` 为空，**没有任何骨骼节点路径**；
- 曲线名是 Unity Humanoid 肌肉名：`Left Upper Leg Front-Back`、`Left Lower Leg Stretch`、
  `LeftHand.Index.1 Stretched` …；
- 另有 `RootT.x/y/z`、`RootQ.x/y/z/w`、`LeftFootT/Q`、`RightHandT/Q` 等根运动与 IK 目标曲线；
- 没有 `m_MuscleClip` 二进制段，数据全在 `m_FloatCurves`。

## 为什么不能按「1 = 90°」反算

`PET_IDLE.anim` 第 0 帧实测值：

```
Left Upper Leg Front-Back  0.916     RootT.y  0.965（站立髋高）
Left Lower Leg Stretch     1.033     Left Shoulder Down-Up  -1.491
Left Hand In-Out           1.851     Middle.Spread          -1.948
```

- 数值超出 Unity 肌肉的常规 [-1, 1] 区间，说明每个 DOF 的限位不是默认 ±90°；
- 按 ±90° 反算，大腿前抬 82°，与 `RootT.y = 0.965`（直立）自相矛盾；
- 按弧度算也是 52°，同样矛盾。

也就是说：**肌肉值 → 角度需要 Mate-Engine 那份 avatar 的每 DOF 限位表**，仓库里没带。
没有这张表，盲转的结果是姿态错乱，所以本期没有导这些片子。

## 当前做法

- 坐姿 4 套 + 躺姿 1 套：按 normalized 骨骼手写角度（`renderer/pet.js` 的 `SIT_POSES`）；
- 待机：补齐到 19 组（`IDLE_POOL`），沿用 12s 间隔、过渡时长可调，与原版 `totalIdleAnimations = 18` 的节奏一致。

## 如果以后要真转

需要补两样东西之一：
1. 原版 avatar 的肌肉限位（HumanDescription 里每个 DOF 的 min/max）；
2. 或一次「已知姿态」标定：拿某一帧的肌肉值 + 同一模型的骨骼姿态，反解出每个 DOF 的标度与符号。

第 2 条可行：任取一段 Mate-Engine 录屏姿态做标定即可。