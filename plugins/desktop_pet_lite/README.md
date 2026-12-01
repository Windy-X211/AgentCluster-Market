# desktop_pet_lite — 轻量桌宠控制插件

用 Live2D Cubism Native SDK 替换旧版 `desktop_pet` 的 Electron + QtWebEngine 双渲染栈。
**贴图保持原画质**（不降采样、不换贴图），靠加载前的显存预算控制同时开几个模型。

## 一句话对比（同机实测）

| 项目 | desktop_pet（旧） | desktop_pet_lite（新） |
| --- | --- | --- |
| 目录体积 | 677.9MB / 8805 文件 | **62.5MB / 131 文件** |
| 单模型常驻 | 1129.5MB（worker + Electron 4 进程 + WebEngine + TTS daemon） | **196.5MB**（单进程 RSS，含 Qt） |
| 第二个模型 | 再加一整套 Electron/WebEngine | **+约 12MB**（同一进程内多一窗） |
| 帧率 | 25–40fps | **62fps**（单/双模型，自检 3.88ms/帧） |
| 透明 | `LWA_COLORKEY` 抠色，边缘必毛 | 离屏 FBO + 预乘 QImage，四角 alpha=0 |

## 结构

```
tool.py         宿主进程入口（零 GUI）：**原版 3135 行宿主层整体移植**，只换传输层
tool.yaml       30 个 action 的 schema（原版 tool.yaml 直接沿用，plugin 名改 lite）
pet_worker.py   渲染进程：QApplication + 127.0.0.1 TCP 命令循环 + 多模型窗口注册表
pet_window.py   透明窗：拖动 / 滚轮缩放 / alpha 命中穿透 / 右键菜单（全项）/ 跟随避让 / 双击热区 / 部件隐藏 / 显示范围 / 换装；含 LoadingBubble（加载/切换模型的置顶提示小窗）
pet_hotkeys.py  系统级键盘钩子（Ctrl+方向键），不吞键、只落到光标所在模型
pet_render.py   GL 基座 + ModelRenderer + FBO 回读 + 内置动画表情 + 显存预算
pet_app.py      手动预览器（--self-test 不开窗自检）
tts/            配音引擎（QAudioOutput 混音、字幕时钟、口型、BGM，移植自旧版）
tools/          tts_daemon.py（Qwen/sherpa 合成守护进程）+ tts_setup.py
vendor/live2d/  live2d-py 1.1.1（0.9MB，含 _live2d.pyd 与着色器）
assets/         符玄模型 + BGM
_backup/        tool_slim.py —— 移植前的精简版宿主层（回退用，不参与加载）
```

## 宿主层：原版整体移植，只换引擎接缝

`tool.py` 不是新写的精简版，而是**原版 `desktop_pet/tool.py` 整份搬过来**，改动集中在
`_WorkerClient` 这一个类：

| 原版 | 本版 |
| --- | --- |
| 一个模型一个 `pet_window.py --worker` 进程 | 所有模型共享一个 `pet_worker.py` |
| `http://127.0.0.1:<port>/cmd_sync`，payload `{"cmd": {"type": ...}}` | TCP JSON 行，`{"action":..., "args":...}`，每条注入 `model_path` |
| `/state` 查单个进程状态 | `/state` 按 `model_path` 查该模型状态 |
| `/shutdown` 杀进程 | `close` 关该模型；最后一个关掉时渲染进程自行退出 |

`_WorkerClient` 保留 `send_command / send_command_sync / state / tts / tts_status /
wait_model_ready / shutdown` 等原方法签名，旧窗口命令 `type`（`show`、`getParams`、
`getAssets`、`playMotion`、`startStream`、`dumpFrame` …）在这里翻成渲染进程 action，
**所以 tensor 逻辑、action 语义、wait_others 排队、参数别名/标注、模型库扫描全部原样保留**。

为了对接这些旧命令，渲染进程补齐了 5 个只读 action：`state`、`assets`（旧 `getAssets`
形状：`motions[{group,files}]` + `builtin_animations/expressions`）、`dump_frame`（窗口
`grab()` → PNG dataURL）、`frame_stats`（alpha 分布采样）、`debug_info`（引擎/核版本/参数数）。

原版里「只为 webview 存在」的部分被刻意丢掉：`LWA_COLORKEY` 抠色、`_stage_xform`（402 行
letterbox 坐标换算）、`_fit_render_size`（149 行）、Electron 启动路径与 `_tts/` 私有 venv。

## 配音（TTS）怎么跑

`tts/` 是旧版原样移植（合成在独立 venv 的 daemon、播放/字幕/口型在本进程 Qt 主线程），
只有 `tts/config.py` 的 venv 解析改成三级复用，**不复制那 174MB 的私有环境**：

1. `PET_TTS_VENV` 环境变量；
2. 本插件 `_tts_env\Scripts\python.exe`（想自建就 `python tools\tts_setup.py --install`）；
3. 旧插件 `desktop_pet\_tts_env`（当前用的是这一份，省 174MB 磁盘）。

`tts_setup` 只做体检（当前命中第 3 档，`--check` 结论「环境可用」）；安装仍走脚本。
`speak` 默认 `mode=queue`，端口 48000、设备取系统默认输出。

配音期间窗口自己做三件事：底部字幕条（已念字变金）、头顶合成进度气泡、
`ParamMouthOpenY` 跟人声振幅驱动口型。字幕与进度气泡都是**固定像素**尺寸
（字号 20px / 18px，固定边距），不随桌宠缩放变大变小。

唱歌前的等待垫场（背景音 + 一句"清嗓子"说明配音）需要预烘焙缓存
`_tts/sing_wait/<音色>.wav`，本插件已带 `冰糖.wav`（MiMo 默认音色）。
换音色后重新烘焙一次（必须在 `_tts_env` 里跑，脚本依赖 numpy/soundfile）：

```powershell
& "E:\appdata\AgentCluster\plugins\desktop_pet\_tts_env\Scripts\python.exe" tools\bake_sing_wait.py --voice 茉莉
```

找不到本音色缓存时会退到 `_tts/sing_wait/default.wav`，再没有就只放背景音
（`DESKTOP_PET_TTS_DEBUG=1` 时日志会提示该烘焙哪个音色）。

控制链：`宿主 → TCP(JSON 行) → worker 主线程队列 → PetWindow`。宿主进程永远不 import Qt。

## 手动跑一下

```powershell
cd E:\appdata\AgentCluster\plugins\desktop_pet_lite
F:\anaconda3\python.exe pet_app.py                        # 符玄，居中 1.0 倍
F:\anaconda3\python.exe pet_app.py --scale 0.6 --x 0.9 --y 0.85
F:\anaconda3\python.exe pet_app.py --model "E:\...\chicheng_5\chicheng_5.model3.json"
F:\anaconda3\python.exe pet_app.py --self-test --frames 30   # 无窗，打印 fps/alpha/内存
```

关闭：模型身上右键 → 关闭。右键菜单还有 播放动画（内置动画 / 模型动作）/ 换装 / 隐藏部件 / 显示范围 / 切换模型。

## 交互层：按原版逐项复刻（引擎相关的全部丢掉）

原版窗口里真正"能搬"的交互都在 Qt 侧，引擎相关的（`_stage_xform` 402 行 letterbox 换算、
`_fit_render_size` 149 行、`renderer.html` 4223 行、`LWA_COLORKEY`、Electron 启动）一律不搬。

| 功能 | 实现要点 |
| --- | --- |
| 右键菜单（全项） | 单个 `QMenu` 复用 popup（不进 `exec_` 嵌套循环）。顶层顺序同原版：鼠标跟随 / 鼠标避让 / 双击互动 → 显示范围（两项真勾选）→ 隐藏部件… / 恢复部件 → 播放动画 → 换装（有通道才出）→ 隐藏 / 关闭 / 全部关闭 → 选择模型目录…（当前：`目录名`）/ 切换模型 / 重新加载渲染器。「播放动画」「切换模型」用 `lazy_submenu` 展开时才填（顶层实测 1.9ms）；`aboutToHide` 后 0.5s 宽限，菜单弹出后再补一次 `SetWindowPos TOPMOST`（否则被 topmost 的模型窗盖住） |
| 播放动画子菜单 | 「内置动画」→ 每条 `#n 名字`（`#n` 与双击热区上的序号同一个，没建过热区就现建一次）→「模型动作（N 组 / M 个 / K 个带配音）」→ 作者声明 HitAreas 提示行 / `♪ = 该动画带配音…` + 配音诊断 / 否则列出"目录里有 N 个音频但没声明 Sound"→ 按组展开 `组名（n，k 带配音）`，条目 `1. ♪ 动作名`（tooltip 给 `配音：文件名`、`台词：…`，单组超 40 条折叠）→ 分隔 → 循环播放（勾选）/ 显示配音字幕（勾选，默认开）/ 重置字幕位置 / 停止动画 / 刷新列表 → 分隔 → 显示双击热区（3 秒）（没有热区则禁用）/ 重建双击热区。模型没加载完时顶上一行 `（模型还在加载…）` + 刷新列表 |
| 切换模型子菜单 | `模型目录：<目录名>`（禁用）→ `★ 当前模型`（勾选且置前）→ 其余按首字母分组 `X（n）`（单组超 60 再按前缀细分）→ `重新扫描模型`。模型名带 ♪ 标记：真声明了 Sound 的 `♪ 名字 · 配音 13/15`，只有音频素材的 `♪ 名字 · 语音素材 14（未接入）`；后台线程预热缓存（原版同款 scanner），冷/热填充 400ms → 16ms |
| 配音字幕 | 带配音的动作播放时，模型底部出台词；时长按配音真实长度（wav 读 `wave` 头，查不到兜底 3.6s），字幕可用鼠标拖开、`重置字幕位置` 回默认，`显示配音字幕` 关掉即清 |
| 鼠标跟随 | 光标 → Stage(=窗口)归一化 → 7 个姿态参数（`EyeBallX=dx`、`EyeBallY=-dy`、`AngleX=dx*16`、`AngleY=-dy*12`、`AngleZ=-dx*dy*4`、`BodyAngleX=dx*7`、`BodyAngleZ=dx*3`）；Python 侧 τ≈55ms 低通 + 33ms 节流 + 6mm 死区，渲染器每帧再按 `TRACK_TAU` 分层逼近（平滑度与帧率无关） |
| 弹簧惯性 | 拖动时记速度，松手后 k=40 / damp=9 弹簧衰减，绕 X/Z 轴晃动，2px 阈值内归零 |
| 鼠标避让 | 纯几何：`avoid_plan` 把可见包围盒推到光标 `AVOID_PUSH_MARGIN=24px` 之外，速度 300px/s easeInOutCubic；鼠标慢速凑近不再躲，连续躲 4 次停 2s |
| 任务栏层级 | 桌宠窗是 `WindowStaysOnTopHint`，topmost 带里会**压在任务栏之上**——点任务栏时任务栏才抬上来盖住它，观感就是"点一下才被盖住"。默认改成**钉在任务栏下一层**：`_pin_under_taskbar(hwnd)` 用 `SetWindowPos` 把插入点设成任务栏的 `Shell_TrayWnd`（副屏 `Shell_SecondaryTrayWnd`，本机实测 hwnd 65790 且确为 topmost），按 Win32 规则插入点是 topmost 窗时本窗仍在 topmost 带里（照旧压住普通窗口），但排在任务栏之后 → **一直处在任务栏底下**，任务栏再怎么置顶也只会往上走，不再有跳变。`showEvent` 立刻钉一次，之后 `_z_timer` 每 2s 补一次（explorer 重启换了 hwnd 也能跟上）。因此窗口可以贴到屏幕**最底边**（模型被任务栏盖住一截），`_screen()` 默认返回整块 `geometry()` 而非 `availableGeometry()`。`_pet_ui.json` 的 `below_taskbar=false` 可关；旧的几何钳位 `_clamp_work`（只在任务栏所在那条边钳、`QWidget.move()` 重写统一过一遍，`setGeometry` 几处单独补钳）保留但**默认关**，只有 `taskbar_avoid=true` 才启用（模型浮在任务栏上沿、够不到底边） |
| 双击热区 | 「每个动画一个点」：模型自带动作在前、内置动画在后，语义明确的按部位归位、其余贪心最远点采样铺在剪影格子里（上限 48）。**命中走就近原则**（原版同款）：每个点独占一块领地，双击落在谁的领地里就播谁，不再要求"点中圆点 10px 内"，所以点不同位置一定是不同动画；点在剪影外空白处不响应。圆点样式逐值照搬（fill `(255,208,64,235)`、描边 `(38,28,8,250)` 1.8px、半径 9.5、9pt 粗体序号），显示 3s、命中后 1.2s |
| 双击部位兜底 | 只有热区地图建不出来时（模型刚加载、没有剪影/动作）才按部件名（中文关键词）+ 可见区相对高度两级判定（0.34 head / 0.68 body，兜底 lower-sway），提示条 `rgba(20,24,34,215)` 圆角 8、点上方 18px、900ms |
| 加载提示 | 模型（以及「重新加载渲染器」「切换模型」）都是同步加载（符玄 10s 量级），加载期间桌宠窗还没 show。这里用一个独立置顶小窗 `LoadingBubble` 先给「加载中…」/「切换模型中 名字（3/51）」/「重新加载中」：样式同原版（128×54、圆角 12、尾巴 9px、`rgba(38,38,54,225)`、白色 9pt 粗体），贴在窗口将要出现的位置顶部居中，**宽度按文字实测自适应（128~400px，带序号也不截断）**；创建即不透明 + 同步 `repaint()`，随后 `pump_ui()` 转一小段（默认 140ms）事件循环**把首帧真正刷到屏幕上** —— 只 repaint 不转循环的话首帧会等加载结束才出现，提示等于滞后了一整次加载；`UI_PUMPING` 标志挡住 worker `_drain`（10ms 定时器）重入。加载完/失败淡出 0.22s 自毁，最短显示 0.9s、20s 兜底超时；鼠标穿透、不进任务栏。`PET_LOADING_PUMP_MS` 可调（0 = 不转循环），`PET_NO_LOADING_BUBBLE=1` 可关，`PET_DRY_RUN=1` 自检时自动不弹 |
| 隐藏部件 | 部件模式：点哪块藏哪块（`parts_stack_at` 用 peel 逐层剥离出该点**真实的叠放顺序**），点中的层用**三角网格**预览"会整层消失的网格"（半透明蓝填充 `alpha=0.06` + 描边 1.4px，见下一行），确认/取消胶囊按钮；**同一位置再点一次切到下面一层，到底后回到顶层**（候选列表按这次 peel 结果缓存，不再每次重算）；**保持模式可连续隐藏**，提示语/按钮样式照原版；**部件模式期间双击热区整段屏蔽**（双击的第二下改按"再点一次"处理、继续切下一层，不播动作；进入时顺手收掉屏上的黄色圆点）；**提示条不遮挡模型、且自带底色**：提示条是**独立的置顶浮窗**（`Qt.Tool` 无边框 + `WindowTransparentForInput` + 鼠标穿透，不抢焦点），不是桌宠窗口的子控件——「局部包围盒」显示模式下窗口紧贴模型，子控件摆哪儿都会压脸；现在按 `alpha_bbox` 把浮窗**钉在模型头顶之上、窗口外**（水平居中，离头发 8px），**不做屏幕边缘避让**（原来"顶到屏幕就翻到脚下"会让它随窗口上下跳）；底色/圆角/内边距由 `PartHint` 自己画（`rgba(20,24,34,215)`、半径 8、内边距 10/4，尺寸按 12px 字实测、最多折到 460 宽）——顶层透明窗上样式表的 `background` 实测画不出来（grab 出来只有白字没有底），白字压在浅色模型上根本看不清；拖窗口时 `moveEvent` 按记录的相对偏移跟着搬，窗口隐藏/关闭时一起收；先 `set_text`→落位→`show`，避免顶层窗在旧位置闪一帧；只有确认/取消按钮留在窗口内跟着鼠标（点击点右下 14px 起摆、出界反向翻）；按模型记 **part id 列表** `hidden_parts_by_model` 落 `_pet_ui.json`，右键「恢复部件」一键还原 |
| 隐藏实现 | 官方做法：`SetPartOpacity(部件索引, 0.0)`，且**必须写在 `Update` 之前**（`ModelRenderer.step` 里每帧先落透明度再 `Update`），SDK 会在 `Update` 把部件透明度沿层级乘进 drawable，**103/103 个部件全部生效**，隐藏父部件时子部件一起消失（与模型自带分层语义一致）。恢复写回 `1.0`。旧的"乘算色压 0 出 B 帧 + 按网格三角形合成"已整套删除 |
| 高亮网格 | 预览走 GL 直接画三角形（`_draw_overlay`，`GetDrawableVertices`+`GetDrawableIndices` 经 `GetMvp()` 换成窗口像素）：①**归属**——掩码是"这层藏起来后变掉的像素"，对每个 drawable 按**面积加权**在三角形内采样，落在掩码里 ≥45% 就算同一层；②**只画露在外面的**——每个三角形按 7 点（3 顶点 + 3 边中点 + 质心）算覆盖率，<50% 的不画；③**描边裁到掩码里**——整条都在掩码内的边原样留，跨边界的按 ~1.5px 采样切成小段（以前"质心在掩码里就整条画"，大三角形的边会伸到部件外）；④**按面积抽稀只对大部件生效**——三角形数 >300 才保留面积 ≥85 分位的（`_overlay_quantile` 越大越稀疏），小贴图全画。缩放/切换显示范围后掩码最近邻重采样、线框按新 mvp 重建；**再点下一处时先清线框、重画一帧干净的自底图再探**，否则上一块的线框会被算进"这次隐藏造成的变化"。实测边端点落在掩码外 0.0~3.2%（旧质心法整块面积外溢约 34%） |
| 缩放 | 滚轮缩放**以鼠标为锚点**：`apply_scale(scale, anchor_gpos=光标全局坐标)`，窗口内坐标按新宽高比换算出新窗口左上角（窗口内容与窗口尺寸是纯线性关系，ppu ∝ 高、规范化 offset 不随尺寸变），允许略微出屏但至少留 60px 可抓回；不传锚点时仍钉窗口中心（菜单/宿主 `scale` 调用保持原行为） |
| 隐藏的探测 | 点选时 `parts_stack_at(px, py)`：`HitPart(x, y, False)` 拿候选（窗口像素坐标，候选上限 12），然后**逐层剥**——先把已找到的上层压 0，再看谁的隐藏让这个像素变，那就是下一层，于是直接得到"上层→下层"的叠放顺序（只压一层只能捞到最上面那层，下面的被挡着压了也不变，这正是以前"同一点只有 1 层、再点还是同一块"的原因）。探像素只回读点击点周围一小块（16~64px 自适应），掩码才整帧差分；每层剥开后的画面同时当下一层的基线（省一次整帧渲染）。同步完成，实测 700×800 约 95~110ms、同点复用缓存 13~78ms（缓存里只剩线框重建）；受影响 ≥65% 画面的根部件排除 |
| 文字提示 | 照原版 `zone_hint`：白字 + `rgba(20,24,34,215)`、圆角 8、padding `3px 9px`、12px，贴鼠标上方 18px，默认 900ms 自动消失 |
| 显示范围 | `局部包围盒` / `全屏可见` 两项真勾选；按模型各记一份（`display_modes[模型路径]`），下次打开这个模型直接沿用。全屏时窗口铺满屏，用 `SetScale` 把 ppu 精确还原（实测偏差 0.00%），再用 `SetOffset` 把角色钉回原屏幕位置 |
| 关闭背景 | 菜单可勾选项，先找模型自带的**背景参数**（`背景/布景/场景/tmd/透明度/background/bg` 这些名字，参数和 cdi3 中文名都算），把它的取值推到"隐藏"那一端；没有这种参数才退回"整层 part 压掉"。按模型记住结果（`bg_param_by_model` / `bg_parts_by_model` / `bg_off_by_model`），重新加载后自动恢复。关掉时把参数**写回模型默认值**再撤覆盖，实测恢复后与开关前逐像素一致（diff 0） |
| 换装 | 扫 `*.exp3.json` 的 `Clothes*/Costume*/…` 参数 + cdi3 里"服装词+切换词"的独立开关参数，一个参数一个通道；中键点在哪个通道的像素上就切哪个（`set_outfit` 逐帧压值，防自动呼吸抹掉） |
| 全局快捷键 | `WH_KEYBOARD_LL`：`Ctrl+↑/↓` 切动作（内置动画 + 模型动作摊平后按序，提示带 `（5/12）` 序号），`Ctrl+←/→` 在**模型目录里**换模型（同槽位换模型，位置/缩放延续，提示带 `（3/51）` 序号）。按下即把「目标模型名 + 序号」交给加载提示（提示窗 `repaint()` + `pump_ui()` 转一小段事件循环，所以名字在加载开始前就真的显示在屏幕上）；换模型是同步加载，期间按下的方向键**不丢**——先攒进 `_cycle_pending`，这一轮建完合并成**一次跳转**继续切（一次只重建一次渲染器；按住不放的自动重复只算一次）。目录里只有 1 个模型时提示；**一律 `CallNextHookEx` 不吞键**。命中判定照原版：光标在窗口矩形（外扩 40px）内即归我，**只有一个桌宠时不要求鼠标放到模型上**；钩子线程只读主线程抄的几何快照，不碰 Qt 对象 |
| slot 异常守护 | `guard_slot` 包住每个定时器槽与鼠标/菜单入口：异常写 `_worker.log`（`[slot] xxx 异常已拦截`）并跳过这一帧，不让一个坏帧掀掉整只桌宠。`0xC0000409`（Qt5Core 里的 qFatal/abort）说明有异常从**没加守卫**的槽里逃出去了 —— 部件模式那几个入口（进/退/点选/确认/恢复）现已全部加上 |
| 原生崩溃留栈 | worker 启动即开 `faulthandler`，原生层（live2d / Qt / numpy）访问违规前的各线程栈写进 `_crash.log`；进程莫名消失时先看这个文件 |
| 关闭 / 全部关闭 | 右键「关闭」→ `close_pet()` → worker 摘模型 → 最后一个关掉时进程退出；「全部关闭」关掉本进程所有窗口。宿主侧 `_prune_dead` + `_adopt_from_worker` 反向核对 worker 的真实模型清单，切换模型后注册表自动跟上 |

**部件显隐的现状（2026-11-27 复测修正）**：`SetPartOpacity` 完全可用，之前判定"不可用"是**时序错了**——
写在 `Update` 之后时，只有网格直接挂在部件下的 43/103 个叶部件生效，其余（含根部件）看起来毫无反应，
于是被误判成"绑定不支持 per-part 显隐"，绕去做了分帧合成 + 三角形抠像素。现在写成"先写透明度、再 Update"，
实测 **103/103** 全部生效（`Update` 步长用 `1e-4`：`0`/`1e-5` 只能传播 83~87 个，`1e-3` 姿态漂移翻倍）。
另附两条实测边界：`SetPartOpacity` 只吃 `(int, float)`，传部件名字符串会 `TypeError`；`GetPartIds()` 有、
但**没有** `GetPartOpacity`，所以"恢复"一律写 `1.0`。冻结点选态下不逐帧 `Update`（那样姿态每秒漂 6%），
只在显隐集合变化时传播一次，之后纯 `Draw` 能长时间保持（实测连画帧间 diff 0）。

**为什么点选只能做到"部件"这一级（2026-11-28 实测）**：想做"贴图（drawable）级"隐藏，唯一现成的接口是
`SetDrawableMultiplyColor` / `SetDrawableScreenColor`（把 multiply alpha 写成 0，着色器里已有
`if (u_multiplyColor.a <= 0.004) discard;`）。实测这两个接口**根本没接线**：给 `shenti` 写 `(1,0,0,1)`、
写 `(1,1,1,0)`、给屏幕色写红，整帧 0~1 px 变化；同一帧改 `SetPartMultiplyColor` 则是 2386 px。
所以 drawable 级隐藏/改色做不了，点选的最小单位只能是 part。能补的是"顺序"和"精度"：用 peel 拿到真实的
叠放顺序（同一点可以从上层一路点到下层、到底回顶层），网格按掩码裁边（详见上表「高亮网格」「隐藏的探测」两行）。

**关闭背景为什么不直接按 part 藏**：很多模型（Azur Lane 那批）把布景做成了**参数开关**，不用参数就得靠"猜哪一层是布景"，猜错就把角色一起带走。所以顺序是参数优先、part 兜底：

- 参数路径：`bgp_job` 先抓基线帧，`bgp_step` 每次只试 2 个候选（每个候选试 min/max 两端，落在当前值上的那端跳过），回读包围盒 alpha，判据是"消失 ≥12% 可见像素，且其中 ≥45% 落在画面中腹之外"（外圈掉得多 = 掉的是布景而不是身体）。命中就 `set_post` 逐帧压住，防止呼吸/动作把它抹回去。只认"开关型"参数（跨度 ≤2，如 0/1）；`0..10`、`-30..30` 这类状态机参数不试——强推另一头会把模型脚本状态带歪，试完画面对不上。
- part 路径：`bg_job` 逐层把 part 乘算色 alpha 压 0 出一帧，单层要求"15% ≤ 消失 ≤ 85%、外圈 ≥72%"，名字本身带 `bj/bg/背景/布景/幕/场景` 的放宽到 8%/55%。然后**可以叠多层**：按"外圈占比 × 消失占比"排序，最多 3 层、累计不超过 88%，同区域的重复层跳过，最后整组再渲一次复核（超过 92% 或外圈掉到 55% 以下就退回第一层）。实测 `sebao_2` 单层 `bj` 只带走 24.5%（旧版 25% 的下限把它漏掉，只选中了黑色舞台框，于是"背景没关完"），叠上舞台框 part 2 后合计 79.3%、外圈 0.93，棋盘房间整片消失、角色与手上道具完整。
- 实测模型：`qisheng_2`（`ParamBeijing|背景TMD`→0，83%）、`weizhang_3`（`Param|背景透明度`→1，61%）、`xiafei_4`（`bjtmd|背景tmd`→1，55%）走参数；`sebao_2`（part 2+15）、`suweiaitongmeng_3`（part 10）、`chicheng_5`（part 6）、`chuixue_3`（part 19）走 part；`tianlangxing_5`、`siwanshi_3`、`aidang_2`、`Haru` 两头都不中，菜单勾选自动弹回并提示"这个模型没有可关的背景层"。全部模型关掉再恢复后与开关前 `diff 0`。


## 环境变量

| 变量 | 作用 | 默认 |
| --- | --- | --- |
| `PET_MASK_BUFFERS` | Cubism 遮罩缓冲数；`not supported mask count` 时调大 | 8 |
| `PET_VRAM_HEADROOM_MB` | 加载前预留显存余量，超了直接报错（不降质）；不设则按空闲 25% 自适应（256–700MB） | 自适应 |
| `PET_ALLOW_VRAM_OVER=1` | 跳过显存预算，强制加载 | 关 |
| `PET_MAX_MODELS` | 同屏模型上限 | 6 |
| `PET_DRY_RUN=1` | 自检：建窗跑渲染但不显示到屏幕 | 关 |
| `PET_WORKER_IDLE_EXIT` | 无模型时 worker 自行退出前的空闲秒数 | 600 |
| `PET_KEEP_WORKER=1` | 最后一个模型关掉后仍保留 worker（下次 show 更快） | 关 |

`close` / `close_all` 关掉最后一个模型时，worker 会整体退出，GL 上下文与 SDK 内存一起还回去；
再 `show` 会重新拉起（约 0.3s，模型解码才是大头）。

## 必读的 SDK 事实（踩过的坑，已写进代码）

1. `SetParamById` 写的是「当前值」，下一帧 `Update` 会 `LoadParameters` 再被自动呼吸覆盖
   （实测写 20 → 下一帧 0.118 → 再下一帧 0）。必须**同时** `SetSaveParamById` 写保存缓冲。
2. `Draw` 用的是当前参数，不需要重跑 `Update`；`Update → 写参数 → Draw` 立即生效，
   这是动作/表情/流式压过呼吸的落点。
3. **跟随要分两层写：基座进 saved，偏移进 current**。只写 current（`SetParamById`）等于没写：
   下一帧 `Update` 的 `LoadParameters` 会把 current 盖回 saved，跟随每帧都从 0/呼吸重新起步，
   稳态只剩 `呼吸 + alpha*(tgt-呼吸)`（实测目标 8° 的头部平均只有 1.1°，就是"跟随幅度太小"）。
   现在的写法：自持基座 `_track_base` 按 tau 逼近目标 → 写 `SetSaveParamById`；
   再把这一帧读回来的值里"比基座多出来"的部分（呼吸/物理/动作）加回 current 一起写。
   实测目标 8°：头部 0.5~15.5°、均值 8.0°（呼吸 ±7.5° 还在）。反过来"回读值直接再写
   saved"会发散（把呼吸当基座滚雪球，±25° 回不来），基座必须是自持状态、不从回读累加。
4. **写入顺序决定谁生效**：原版 ticker 是 `补间(低) → 跟随(中) → 流式/内置动画(高) → 晃动(叠加)`。
   本插件按同一顺序落笔（`_advance_smooth → _apply_overrides(含跟随) → _apply_anim_last`），
   动画帧最后再写一遍。反过来（动画先写、跟随后写）会让 `ParamAngleY` 这类共享参数被跟随的零目标
   每帧盖掉，表现是"点了内置动画完全不动"。
5. **部件透明度必须写在 `Update` 之前**：`SetPartOpacity(idx, 0.0)` → `Update` → `Draw` 才是官方时序，
   写在 `Update` 之后只有 43/103 个叶部件生效（父层部件整片不动），很容易被误判成"接口不可用"。
   传播步长用 `1e-4`：`0` 和 `1e-5` 只能传播 83~87 个部件，`1e-3` 以上姿态漂移明显。
6. **原生 SDK 不会自动播 idle**：原版靠 pixi `MotionManager`——每帧 `isFinished()` →
   `shouldRequestIdleMotion()` → `startRandomMotion(groups.idle, IDLE)`，播完即续播。
   原生 SDK 没有这套（实测只 `Update` 10 秒，姿态始终只有呼吸幅度）。现在 `_idle_tick` 每帧守着：
   `IsMotionFinished()` 为真（= JS 的 `motionManager.isFinished()`）且没在播内置动画，就
   `StartRandomMotion('idle', 1)`。**不能在 onFinish 回调里直接起下一段**：实测那一刻旧动作还占着
   IDLE 优先级，SDK 会拒绝（`motion priority is too low`），必须等下一帧（留 0.15s 间隔）。
   idle 的落点由 `_pick_idle_target` 决定（返回 `(组名, 索引)`，索引 `None` = 组内随机）：
   ① 名字就是 `idle` 的组（原版 `groups.idle` 同义，大小写不敏感）→ 组内随机；
   ② 没有 idle 组时看默认组（`""`，少数模型是 `Default`）里**文件名精确等于 `idle`** 的那一段 →
   `StartMotion(组, idx, 1)` 定索引播。碧蓝系 264 个模型里 118 个属于这种（`chicheng_5`、
   `bisimai_2`…），idle 在组内的位置还不固定（`adaerbote_2` 是 index 12），所以只能按文件名认；
   **绝不能在这种组里随机**，否则会随机播到 `mail/home/touch_body`，等于把动作当待机。
   ③ 组内一段 idle 都没有（`deyizhi_3`）→ 不播，只靠呼吸/物理。不会去乱挑 `idle1/idleN`。
   **回落判据与兜底**：`_idle_tick` 仍以 `IsMotionFinished()` 为准；但若自家 motion 的 `onFinish`
   已经回调（动作确实结束了）、SDK 却一直报 False（队列没清干净），`_idle_stall` 会在 3 秒后
   `StopAllMotions()` 再补一段 idle——这就是"只在刚加载时播过一次 idle，之后再也不回来"的兜底。
   现场轨迹写在 `_idle_trace.log`（每次 load / play / kick 成败 / onFinish / freeze 切换各一行，
   >512KB 自动轮换，`PET_IDLE_TRACE=0` 可关）。

## 移植后实测过的行为（本机）

| 场景 | 结果 |
| --- | --- |
| 单模型 捏脸 / 表情 / 内置动画 | `set_params` applied=1、`express happy` ok、`play nod` ok |
| 两模型同屏（符玄 + 碧蓝赤城） | `count=2`，各自位置/缩放独立，共用 1 个进程 |
| `wait_others` 串行排队 | 碧蓝播动作期间对符玄 `speak` 返回 `deferred/queued`，随后自动接上（`speaking=true`） |
| `switch` 换模型 | 关旧开新，位置/缩放沿用旧槽位（0.8 / 0.45） |
| `list_motions` | 碧蓝返回 15 个自带动画 + 6 个内置；符玄 0 自带 + 6 内置（与旧版一致） |
| 流式动画 | `start_stream` 5 帧 ×200ms、`append_frames`、`stop_stream` 全通 |
| 诊断 | `dump_frame` 104KB PNG、`frame_stats` alpha 72.9% 透明 / 62.3fps、`debug_info` core 5-r.5 |
| 配音 | `speak` edge 受理，字幕/口型/`tts_status` 正常；`tts_setup --check` 环境可用 |
| P3 交互（宿主集成回归，真窗口） | `interact` 报 `fps 59–62`、`visible_rect (77,9,157,340)`、`track/avoid/dblclick` 状态一致；`menu_dump` 返回完整菜单树；跟随开→写 7 个姿态参数、关→`post_params` 清空；避让 on/off 记录 `orig`；`parts` 103 项；`play_animation`/`express`/`update` 全通 |
| P3 避让几何（合成光标，不动真实鼠标） | 可见区中心被推后位移 104px，`avoid_dist_sq=676 ≥ 24²`；鼠标离开后回位动画从 906 走回 805 → 802 |
| P3 换装（合成模型 + 真模型） | `exp3` 分支与 cdi3 参数分支共识别 3 通道（“裙摆尺寸”被 SKIP 词正确排除）；`set_outfit('ParamAngleX',0.75)` 连跑 6 帧保持 0.75，`clear_outfits` 后交还驱动值 |
| P3 快捷键 | `_worker.log`：`[hk] 快捷键钩子已安装`（`SetWindowsHookEx` 成功） |
| 透明（P3 后复验） | `dump_frame` 四角 RGBA `(0,0,0,0)`、中心 `(210,172,144,255)`——真 alpha，无黑底 |
| P4/P5 追平原版（引擎级） | 顶点→屏幕映射 recall=1.000（`GetMvp` 列主序换算）；GL 固定管线在 `model.Draw()` 之后画三角形高亮（现在只给「关闭背景」的候选层预览用） |
| P5 跟随（原版逐值 + 两层写入） | `EyeBall=(dx,-dy)`、`AngleX=dx*16`、`AngleY=-dy*12`、`AngleZ=-dx*dy*4`、`BodyAngleX=dx*7`、`BodyAngleZ=dx*3`；每帧 `1-exp(-dt/tau)` 分层逼近（tau：眼球 55 / 头 110–140 / 身体 200–220），基座写 saved、呼吸/动作偏移写 current。实测目标 8°/6°：`ParamAngleX 0.5~15.5°`（均值 8.0，呼吸 ±7.5 保留）、`ParamAngleY 2~10°`（均值 6.0） |
| P6 交互复刻（真窗口，不开鼠标自动化） | `menu_dump` 与新版原版顺序一致（跟随/避让/双击/显示范围/隐藏部件/恢复部件/播放动画+表情/换装/隐藏/关闭/全部关闭/模型目录/切换模型/重新加载渲染器）；热区按"每个动画一个点"铺满剪影（碧蓝 20 个动作 20 个点）；双击按部位名+高度两级判定；部件点选→隐藏→恢复与 `hidden_parts_by_model`（part id 列表）落盘 |
| P6 显示范围 | `full` 切换后 ppu 偏差 **0.00%**（`SetScale` 补偿 + `SetOffset` 把角色钉回原屏幕位置）；回到 `local` 同样 0.00% |
| P6 跟随收敛 | 目标 16 → 30 帧到 15.83（身体 tau 大更慢）；清零后 40 帧回 0.04，不再"歪着头回不来" |
| P6 跟随回正保持 | 假光标测：近场收敛后离开 → 参数先归 0，随后**释放通道交还呼吸/物理**（原版 `_trackTick` 的 `delete _trackTargets[name]` 语义），静止时 `ParamAngleX/Y/Z` 恢复自动呼吸摆动 ±7.5°/±4°/±5°、`ParamBodyAngleX` ±2°，不再被 0 钉死；关掉跟随同样释放 |
| P6 拖拽惯性（对齐原版 `_sway`） | 通道按参数名解析：符玄 4 条（`ParamBodyAngleZ` 8.2° / `ParamBodyAngleX` 8.2° / `ParamAngleZ` 7° / `ParamAngleY` 5°），碧蓝 `zhenzhuhao_2` 3 条；这两个模型都没有 hair/cloth 命名参数，与原版一样解析为空（不误写）。速度 EMA（死区 45px/s、满幅 1500px/s、exp 1.25 反向）+ 每通道二阶弹簧（身体 K40/C7.6、头 K55/C9.4、头发 K16/C3.4、衣物 K17/C3.6）+ 目标限速 500°/s + 软饱和 + 每帧 2 子步；模拟快拖（±1500px/s 来回 0.3s）头部峰值 4.99°、身体 5.46°，松手按 0.10^t 衰减，偏移 <0.02° 就不写并撤掉覆盖层（呼吸照常摆） |
| P6 表情复位 | 内置表情「开心」按 `def` 值 320ms 平滑回默认（`ParamEyeLOpen 0.75 → 1.0`，其余归 0），不再硬归零、也不清掉其它参数 |
| P6 内存/体积 | 单实例常驻 **203.9MB**（原生 GL + Qt，符玄 8×4096 贴图在显存）；插件目录 136 文件 **62.7MB**（原版 8805 文件 677.9MB / 常驻 1129.5MB） |
| P6 内置动画（跟随开着，走 `_menu_play` 真定时器） | 关键帧之间按原版 `_streamTick` **逐帧 `easeInOutQuad` 插值**（点头轨迹 `0→1.5→3.3→5.9→8.9→11.2→13.8→14.0→13.5…→-8.0→…→0`，不再一格一格跳）；峰值 AngleY 14 / AngleX 15 / AngleZ 12+AngleX 4 / BodyAngleX 7+Z 4 / EyeBallX 0.9+AngleX 14 / 欢呼 8+0.5+0.8；画面采样差异 1.7–2.0 万点，`停止动画` 后 `_anim=None` |
| P7 右键菜单结构 | `menu_dump(expand_all=True)` 输出与原版同构：符玄 = 内置动画 `#1..#6` + 无模型动作段；碧蓝 `abeikelongbi_3_hx` = `模型动作（14 组 / 14 个）` 分组树；模型列表 `模型目录：…` / `★ 当前模型` / `A（29）…Z（12）` / `重新扫描模型`；`♪ bola_2 · 配音 13/15`、`♪ zhala_2 · 配音 9/15` |
| P7 配音链路 | Haru（Cubism 3 `FileReferences.Motions`）：菜单 `2 组 / 6 个 / 4 个带配音`，动作 tooltip 给 `配音：haru_talk_13.wav`；配音诊断 `声明配音 4/6、目录 4 个音频、找到 4 条`；字幕时长取 wav 头 `1.57s`（查不到时 3.6s） |
| P7 菜单耗时 | 顶层 `_build_menu` 1.9–8ms（子菜单懒填，「换装」同样懒填）；`播放动画` 15–18ms（含首次铺热区）；`切换模型` 冷 452ms → 热 16ms（后台预热线程 + 60s 扫描缓存） |
| P7 显示范围记忆 | 设为 `full` → `_pet_ui.json` 落 `display_modes[符玄.model3.json]=full`；重开同一模型窗口直接 1920×1032，ppu 与 `local` 一致（偏差 0.00%） |
| P6 菜单跨模型动作 | 右键「切换模型」换到碧蓝航线：窗口复用、位置/缩放沿用，宿主 `list_open_models` 随后报出新模型（`_adopt_from_worker` 反向纠偏） |
| P6 自动 idle（对齐原版 MotionManager） | `zhenzhuhao_2` 只靠本插件调度：30 秒内 idle 起播 4 次（0 / 9.64 / 19.28 / 28.98s，单段 ≈9.6s 播完即续）；`ParamAngleX -21.4~20.4`、`Y ±16.1`、`BodyAngleX ±18.4`，对比不播 idle 只有呼吸 `±7.5 / ±4 / ±2`；手动动作在播时 `IsMotionFinished=False` → idle 让位，动作结束或 `停止动画` 后自动回落 |

## 当前的边界

- 部件隐藏作用于 **part 粒度**（`SetPartOpacity(部件索引, 0.0)`，点中的层整组消失、父部件连子部件一起藏），
  不是原版那种"只折叠被点的那块网格顶点、同层其他网格不动"的粒度 —— 官方接口只到 part 这一级，
  要做网格级折叠得回到 Electron + Web SDK（`setPartOpacity` 之外的 drawable 级手法）。
- 「隐藏部件」的预览是**整层网格的三角线框**（半透明蓝填充 0.06 + 1.4px 描边），
  但归属是"像素上会不会消失"反推出来的：被别层完全挡住的网格不上色（它本来就画不出来），
  所以线框覆盖面 = 视觉上真正会变的那片，而不是该 part 数据上挂着的全部三角形。
- 「显示范围」在原生版没有 Stage 层，已映射成"窗口尺寸 + `SetScale`/`SetOffset` 补偿"：
  切到全屏可见后模型像素尺度不变、位置钉在原处，语义等价但不是原版的 Stage 裁剪。
- 双击的部位精度靠**剪影几何**（热区铺点时用"行内相对横向位置 + 相对高度"分部位，
  命中再走最近邻），只有热区地图建不出来时才退回纯**高度分段**。drawable 名
  （`ArtMesh217`/`TouchBody`）通常不含中文部位词，原版的"点眼睛/点手"要靠部件名命中，
  这里大多数模型走不到那条分支。原版那套程序化兜底动作
  （`_PROC`：`nod ±4`、`shake ±5`、`tilt 5`、`sway ±3.5`、`point`）在原插件里只定义、从未被调用，
  所以没有搬；本插件用关键帧内置动画覆盖同样六个动作，观感一致。
- `tts_gesture`（说话微动作偏移）保留接口返回 False，不驱动额外点头/侧倾；唱歌等待期的
  "清嗓子"垫场只搬了 `_tts/sing_wait/冰糖.wav`（231KB）与烘焙脚本 `tools/bake_sing_wait.py`，
  旧版 `_tts/` 里其余 12MB 中间产物与 `assets/piper` 60.3MB 兜底引擎没复制。
- 仍未做：`_guard_slot` 只做槽级守护未做进程级守护、`PET_ISOLATE=1`、多模型自动避让。
- 库里没有 Cubism 2 模型（`.model.json` 0 个），v2 支持未实测；真遇到交给旧插件。
- 「隐藏部件」点中的是**整层 part**：符玄上点胸口圆盘、裙摆、外衣，都是那一层连同它的子层一起消失，
  下面的层随之透出来（实测 `Part64 衣服外` 隐藏后深色马甲整片不见、露出内搭；`Part69 裙子` 隐藏后白裙整片不见）。
- 显存余量改为自适应（未设 `PET_VRAM_HEADROOM_MB` 时取空闲的 25%，下限 256MB、上限 700MB）；
  6GB 卡上同时开着浏览器时，符玄 681MB 贴图仍可能因余量不足被拒——按提示关掉占用显存的程序，
  或显式设 `PET_VRAM_HEADROOM_MB=256`。
- 黑底验收：四角 `frame_stats` alpha 采样 + `dump_frame` PNG 角点读数（本轮均为 `(0,0,0,0)`），未固化截图判定脚本。
- 菜单的两处折中：`配音诊断` 的日志提示指向 `_worker.log`（原版指向 `_js_console.log`，那是浏览器层的说法）；
  `切换模型` 只收 `.model3.json`（Cubism 2 的 `model.json` 交给旧插件）。
- 动作菜单的 `#n` 依赖"热区已铺"：原版启动就铺，本插件改成第一次展开「播放动画」时补铺（避免启动多花 15ms）。

设计与验收指标见 `docs/桌宠轻量插件方案.md`（v1.5）。
