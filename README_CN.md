# ComfyUI MiniMax H3 时间线导演台

简体中文 · [English](README.md)

首选入口是 [**MiniMaxH3 全功能合一完全体导演台工作流**](example_workflows/MiniMaxH3全功能合一完全体导演台工作流.json)：
一套轻量工作流同时覆盖文生视频、参考图生视频、参考音频驱动、视频编辑、人物替换、动作迁移、数字人以及手动分段长视频生成，无需为不同任务更换节点图。

## 核心能力：轻量级无限时长视频生成

插件可以把任意目标时长拆成多个连续片段，在一次 ComfyUI 执行中自动完成逐段生成、
所有分段使用同一个种子、上一段 AV Latent 尾部续接、自适应 Drift-Control 视频遮罩、Soft AV 音频连续性、重叠帧去除以及最终音画合并。
只需增加分段数量即可继续延长视频，不依赖已被关闭的通用 Loop PR，也不需要在画布上
手工复制多套采样节点。实际可生成长度只受本机显存、内存、磁盘空间及 ComfyUI 单次执行能力限制。

长视频数字人可将独立音频设为**原音锁定**。插件会按时间线切分原始波形，并通过原生 AV Latent
的 mask/sigma 路径逐段注入，让人物口型继续受音频驱动，同时最终成片完整保留上传的原始音频，不重新生成或改写声音。

[下载全功能合一工作流](example_workflows/MiniMaxH3全功能合一完全体导演台工作流.json) ·
[使用说明](docs/FINITE_SEGMENT_EXPANSION_CN.md) ·
[分段提示词 Agent 规范](docs/MiniMax_H3_循环分段提示词_Agent规范.md)

[![轻量级无限时长工作流](https://github.com/Songssx/ComfyUI-MiniMaxH3-TimelineDirector/releases/download/v0.6.0/infinite-workflow.webp)](example_workflows/MiniMaxH3全功能合一完全体导演台工作流.json)

## SelfLift 二采：75% 低清 + 25% 高清高速生成

素材规划台已经集成适用于 MiniMax H3 的 SelfLift 渐进分辨率二采。勾选 **开启二采**，选择
`ComfyUI/models/latent_upscale_models/` 中的 H3 Latent Upscaler，再填写 **高清采样步数**即可。
推荐让高清阶段约占总采样步数的 `25%`：例如总步数为 8 时设置高清采样步数为 2，实际执行
`6 步低分辨率 + Latent 放大 + 2 步高分辨率`。高清采样步数必须大于 0 且小于调度器总步数。

![素材规划台二采开关、模型和高清采样步数](docs/images/two-stage-controls.png)

二采不是简单地对每段单独放大：段与段之间会同时延续上一段的原生低清 Latent 尾部和最终
高清 Latent 上下文，并在低清、高解析度两个阶段分别执行 Drift-Control。这样可以避免长视频
逐段缩放、反复编解码造成的清晰度劣化，并消除多段生成常见的模糊、闪白和可见接缝。

作者实测案例：`1536×832 / 29 秒`视频约 `10 分钟`直出，使用 `75%` 低清采样与 `25%`
高清采样；实际速度会随显卡、显存、模型、步数和参考素材复杂度变化。锁定独立音频或开启
参考视频原声后，音频进入原生 AV 零去噪锁定路径并以连续原波形作为最终主轨，实测内容与
时序保持 `99%+` 一致；最终 MP4 封装仍可能按保存节点设置重新编码音频。

同一套工作流可以完成文生视频、参考图生视频、参考音频生视频、图片加音频、参考视频编辑、
人物替换、动作迁移、数字人对口型以及无明显劣化、无可见接缝的多段长视频生成。

## Tela 内部加速支持（无感知兼容原有工作流）

插件现已在内部采样链路中原生支持 [Tela](https://github.com/sfumato-ai/tela) 加速引擎：

- **零工作流改动**：用户无需更换节点、重新连线或修改原有示例工作流，原有全功能合一工作流与低内存视频输出工作流均可原样使用。
- **完整覆盖一采与 SelfLift 二采**：同时支持普通一采与 SelfLift 两阶段采样（例如总 8 步、`6 步低清 + Latent 放大 + 2 步高清`），完整保留分段 Drift-Control 动态前缀遮罩、Soft AV 音频续接以及原音锁定语义。
- **LoRA 原生透传与专用加载节点**：
  - 新增 **MiniMax H3 加载 LoRA**（`MiniMaxH3LoraLoader`）节点：支持 `auto`（默认推荐，自动区分纯低秩 LoRA 与 Acc-8Step/pi-H3 加速 LoRA 并在 `branch`/`fold` 间切换）、`branch`（在线旁路）、`fold`（合并权重）、`ref`（仅参考 token）四种 Tela 模式，可串联多个节点叠加多个 LoRA，并同步保留 ComfyUI 原生回退兼容性。
  - 原有工作流中直接使用的 ComfyUI 内置 **LoraLoader** / **LoraLoaderModelOnly** 也会自动被插件识别并透传给 Tela 加速引擎，无需更换节点即可加速。
- **自动回退**：未检测到带交接接口的 Tela 运行时库，或当前模型挂载了未知自定义补丁 / 不支持的采样器时，自动无缝回退到 ComfyUI 原生采样，不影响原有功能。
- **显存规划与安装启用（已适配 Tela `v0.5.26`，支持 RTX 20/30/40/50 系）**：
  - **Windows x64 预编译包（推荐，开箱即用）**：从 GitHub Release 下载 [**tela-director-windows-x86_64-cu13.zip**](https://github.com/Songssx/ComfyUI-MiniMaxH3-TimelineDirector/releases/download/tela-runtime-v0.5.26/tela-director-windows-x86_64-cu13.zip)（基于 Tela `v0.5.26`，全架构支持 **RTX 20/30/40/50 系、T4 及 A100/H100**，`sm_75/80/86/89/90/120`，适配 PyTorch `cu130` 或 CUDA 13 Toolkit；新增 `:branch` LoRA 融合 INT8 `quant_norm`/`swiglu_quant` 与共享下投影、RTX 4090 再提速 ~23.6% / RTX 3090 再提速 ~18%，启用 CUDA Graph、PDL 与未裁剪 Comfy-Org 底模支持），直接解压到插件根目录 `ComfyUI/custom_nodes/ComfyUI-MiniMaxH3-TimelineDirector/`（使 `tela_runtime/director/tela.dll` 就位；同时向后兼容旧版 `h3.dll`），重启 ComfyUI 即自动生效。
  - **自行编译 / Linux**：可基于上游 [sfumato-ai/tela](https://github.com/sfumato-ai/tela) `v0.5.26` 应用本仓库 [tela_handoff.patch](tela_handoff.patch) 编译 `tela.dll` / `libtela.so`，放入 `tela_runtime/director/` 或通过环境变量 `TIMELINE_DIRECTOR_TELA_LIB` 指定完整路径。
  - 默认自动根据当前剩余显存规划常驻 DiT block 数量与流式换页；如需手动设定显存上限，可在启动 ComfyUI 前设置 `TELA_VRAM_BUDGET`（例如 `16gb`、`12gb`）。
  - 如需临时关闭 Tela 做原生对比，可设置 `TIMELINE_DIRECTOR_DISABLE_TELA=1`。

### Tela 避坑与生效检查（必看）

以下任意一项不满足时，插件都会**自动静默回退到 ComfyUI 原生采样**（不会报错中断，但吃不到 Tela 加速）：

- **底模格式（最常见坑点）**：Tela `v0.5.26` 支持 **`int8`（含 `int8_convrot`）、`bf16`、`w4a4`/`w4a8`（INT4）、`nvfp4`** 格式的 `.safetensors` 底模（包括未裁剪的 Comfy-Org 官方底模），**不支持 `fp8_scaled`（`F8_E4M3`）**。
  - 若底模选了 `*_fp8_scaled.safetensors`，日志会提示 `has dtype F8_E4M3, expected I8` 并回退原生采样；请直接改用同体积的 `*_int8_convrot.safetensors`（如 `minimax_h3_ref2va_pruned_int8_convrot.safetensors`）。
- **LoRA 加载器与权重键限制**：
  - 请使用本插件的 **MiniMax H3 加载 LoRA**（默认 `apply_mode=auto`）或 ComfyUI 内置的 **LoraLoader / LoraLoaderModelOnly**；使用第三方 LoRA 加载器（如 Power Lora Loader 等未追踪补丁）或其他会改动模型权重的插件补丁时，会自动回退原生采样。
  - 少数与目标 linear 维度不匹配或含非标准键的社区裁剪 LoRA 暂不被 Tela 底层支持，会自动无缝回退原生采样；绝大多数标准 MiniMax H3 LoRA（如 `pika_h3_flex_turbo_8step`、`dmad_minimax_h3_4step`、`open_h3_regenerate_2k`、`singularity` 等）均可直接走 Tela 加速。
- **采样器与参数限制**：
  - 当前 Tela 桥接支持 **`euler`**（`s_churn=0`）、**`dpmpp_2m`**、**`res_multistep`**（`eta=0`）、**`res_2s`**（`eta=0`），且要求 **`cfg = 1.0`**、未开启 `highres_tiling`、正向条件为单条且不含区域遮罩/Hook。
- **运行环境与显卡架构**：
  - 预编译 Windows `tela.dll` 现已全架构支持 **RTX 20 / 30 / 40 / 50 系、Tesla T4 及 A100 / H100**（`sm_75/80/86/89/90/120`），需要 **NVIDIA 驱动 R580+（CUDA 13.0+）** 以及 **PyTorch `cu130`**（或本机已安装 **CUDA 13 Toolkit**）；RTX 20 系显卡请确保驱动已更新到 R580 以上。
- **如何确认 Tela 真正生效**：
  - 观察 ComfyUI 控制台日志：看到 `[TimelineDirector Tela] two-stage low-res complete` / `two-stage high-res complete` 或 `single-stage complete`（且中间没有出现 `fallback to ComfyUI`）即表示已全程走 Tela 加速；如果出现 `fallback to ComfyUI (...)`，括号内的原因就是触发回退的具体项。

### 约一分钟直接生成案例

下面两段均为插件一次执行直接生成的 `52.625 秒 / 1263 帧 / 24fps` 成片。点击缩略图播放或下载原始 MP4；
视频和缩略图存放在 GitHub Release，不会增加插件克隆与安装体积。

| 案例一：有限分段 Latent 续写 | 案例二：参考素材 + 48 帧重叠续写 |
| --- | --- |
| [![播放案例一](https://github.com/Songssx/ComfyUI-MiniMaxH3-TimelineDirector/releases/download/v0.6.0/case-finite-segments-60s.webp)](https://github.com/Songssx/ComfyUI-MiniMaxH3-TimelineDirector/releases/download/v0.6.0/H3_finite_segments_60s.mp4) | [![播放案例二](https://github.com/Songssx/ComfyUI-MiniMaxH3-TimelineDirector/releases/download/v0.6.0/case-reference-overlap-60s.webp)](https://github.com/Songssx/ComfyUI-MiniMaxH3-TimelineDirector/releases/download/v0.6.0/H3_reference_overlap48_60s.mp4) |

<p align="center">
  <img src="docs/images/creator-wecom.webp" alt="创作者企业微信联系卡片" width="360">
</p>

<p align="center">
  作者：<strong>石兄松 / Shi Xiongsong</strong><br>
  <a href="https://space.bilibili.com/219572544?spm_id_from=333.40164.0.0">哔哩哔哩</a>
  ·
  <a href="https://www.youtube.com/@shixiongsong">YouTube</a>
</p>

## 功能更新时间线

- **2026-08**：发布素材时间线、参考素材编排、分段提示词与有限分段长视频基础能力。
- **2026-09**：加入全功能合一工作流、原音锁定数字人、SelfLift 二采、低清/高清双层续接、本地预设和 ComfyUI 原生 Loop 节点组。
- **2026-09-15**：合并社区 [PR #9](https://github.com/Songssx/ComfyUI-MiniMaxH3-TimelineDirector/pull/9)，修复 Nodes 2.0 下时间线 DOM 控件宽度同步；感谢 `permissionnine9` 的贡献。
- **2026-10-08**：合并社区 [PR #17](https://github.com/Songssx/ComfyUI-MiniMaxH3-TimelineDirector/pull/17)（`spill-seg-offload`），加入逐段帧卸载及可选 FP16 合并缓存；感谢 `FangZhangTNS` 的贡献。
- **2026-10-14**：新增“MiniMax H3 有限分段采样(低内存版本)”与配套示例工作流，逐段解码、编码和清理后再合并视频；同时修复图片/音频删除按钮被拖拽层遮挡的问题。
- **2026-12-25**：升级至上游 Tela **`v0.5.26`**，预编译 `tela.dll` 新增 **RTX 20 系显卡（Turing `sm_75`）**支持（覆盖 `sm_75/80/86/89/90/120`），并带来 `:branch` LoRA 融合 INT8 量化、RTX 4090/3090 显著提速与多项音频/显存稳定性修复。
- **2026-12-16**：适配上游 Tela **`v0.5.22`**（`tela.dll` / `tela_*` C API、原生 UTF-8 中文路径、CUDA Graph + PDL 加速、Windows WDDM 显存保护、未裁剪 Comfy-Org 底模与 `res_2s` 采样器），同时向后兼容旧版 `h3.dll`。
- **2026-12-10**：在插件内部透明接入 Tela 加速引擎，支持一采及 SelfLift 6+2 二采、分段 Drift-Control 动态前缀遮罩、原音锁定以及 LoRA 透传；新增 **MiniMax H3 加载 LoRA** 节点并自动兼容 ComfyUI 内置 LoRA 加载器，未启用或遇到不支持配置时自动回退 ComfyUI 原生采样。

一个为 ComfyUI 原生 **MiniMax H3 Reference to Video** 工作流设计的可视化参考素材时间线。它将参考视频、视频原声、固定 Guide、独立图片和独立音频集中到一个类似剪辑软件的界面中。

> 视频生成 Agent 请阅读：[长视频分段生成 Agent 操作规范](docs/AGENT_LONG_VIDEO_GUIDE_CN.md)

## 主要功能

- 多视频时间线：移动、裁剪、分段、删除、吸附和精确数值定位。
- 每个上传视频可独立设置参考宽高；参考尺寸自动对齐到 32，可在不改变最终生成分辨率的情况下减少参考 Latent 计算量。新上传视频默认使用“可编辑参考”。
- 青色生成选区：只有与选区重叠的素材区间参与本次视频参考或 Guide。
- 三种视频用途：`固定Guide`、`可编辑参考`、`仅固定边界`。
- 纯文生视频：不上传任何素材且不启用分段时，素材规划台的全局提示词与当前 GEN 时长会由有限分段采样内部创建标准 H3 空 AV latent；启用手动时间框后也可生成文生长视频。
- 原声同步：视频移动和裁剪时原声保持绑定；无论一采还是二采，“视频原声”开启都会自动进入原声锁定的原生 AV 路径，并在最终输出中使用连续原波形；关闭后固定为静音，不生成替代声音。显式上传的锁定音频优先级更高。
- 低清预览：最高 `480×270 / 12fps` 无声代理，红色播放头可拖动预览。
- 独立素材箱：图片和音频支持多选、外部拖入、删除及拖拽排序；全局图片库与音频库不限制上传总数，
  每个实际生成分段仍遵循 MiniMax H3 的上限，最多使用 9 张参考图和 3 段参考音频。
- 原音锁定：支持长视频数字人和人物唱歌，按分段锁定 AV Latent，并在最终合并时保持源音频内容不变。
- 稳定编号：界面中的 `<Picture 1>`、`<Video 1>`、`<Audio 1>` 与 H3 输入顺序一致。
- 全局与分段提示词：全局提示词可复用于全部片段；任意分段提示词启用后，全局提示词自动失效且要求补全每一段。
- 显存保护：素材在解码时按节点 `width × height` 调整分辨率。
- 内置二采：每个分段可先低清采样、再通过 H3 Latent Upscaler 放大并完成高清采样；长视频会同时延续上一段原生低清尾部和高清 Drift-Control 上下文，无需安装 `comfyui-SelfLift`。
- 内部 Tela 加速：放置支持边界交接补丁的 Tela 运行库后，一采与 SelfLift 二采自动走 Tela 高速推理，原有工作流和界面无需任何调整，且支持 `TELA_VRAM_BUDGET` 显存上限控制与自动原生回退。
- 长视频数字人：锁定原声走原生 AV mask/sigma 路径，在分段和二采模式下保持音频内容及口型引导。
- 音频输出：可分别输出时间线视频原声合并结果和独立参考音频合并结果。
- 状态保存：时间线编辑状态会写入 ComfyUI 工作流 JSON。

## 长视频主工作流节点

| 节点 | 用途 |
| --- | --- |
| **MiniMax H3 素材规划台** | 编辑素材并输出紧凑的 `素材规划` 与 `Omni素材包`。 |
| **MiniMax H3 Omni 素材包提示词桥** | 将规划台素材送入已安装的 Prompt Rewriter Omni，并只输出 `rewritten_prompt`。 |
| **MiniMax H3 有限分段采样** | 展开普通无环执行图，完成直接 Latent 续写、时间遮罩、采样、去重和合并。 |
| **MiniMax H3 有限分段采样(低内存版本)** | 每段单独解码并写入 ComfyUI 临时目录，最终直接合并为 `VIDEO`；不保存 Latent，也不提供片段重跑。 |
| **MiniMax H3 原生循环分段节点组** | 把分段选择、续接准备、采样和结果合并拆开，可在 ComfyUI `Start Loop / End Loop` 中自由组合一采、二采和自定义处理。 |
| **MiniMax H3 加载 LoRA** | 为模型加载 MiniMax H3 LoRA（支持 `auto`/`branch`/`fold`/`ref` 模式与多 LoRA 串联），自动透传给 Tela 加速并兼容 ComfyUI 原生回退。 |
| **MiniMax H3 导出预设** | 连接“素材规划”或“分段规划”，保存纯配置预设，或保存包含引用视频、图片和音频的完整预设文件夹。 |
| **MiniMax H3 本地预设加载器** | 检索本地预设并连接到素材规划台新增的“导入预设”输入。 |
| **MiniMax H3 时间线导演台（兼容）** | 保留原先的一体化工作流和旧工作流兼容性。 |

长视频生成只需连接 **素材规划台「分段规划」→ 有限分段采样「有限分段规划」**。
`MiniMax H3 规划编码器`现在作为公开节点显示，可用于原生 Loop 循环体；旧的一键采样器仍会在内部复用它。

超长或高分辨率视频建议改用 **MiniMax H3 有限分段采样(低内存版本)**，并把它的 `Final Video`
直接连接 `SaveVideo`。该节点不会构造整条 RGB 帧张量：每段解码完成后立即编码为临时 MP4，释放帧内存，
最后在编码层合并。分段临时文件会在合并后删除，最终临时文件在 VIDEO 对象释放时清理；超过 24 小时的
异常遗留目录也会在下次运行时自动清理。可直接打开
[全功能合一低内存视频输出工作流](example_workflows/MiniMaxH3全功能合一低内存视频输出工作流.json)。

### 本地预设

“导出预设”提供两种保存模式：`configuration` 只保存时间线与创作配置；`complete` 还会把引用的
视频、图片和音频复制到同一预设文件夹。结果保存在 `ComfyUI/output/MiniMaxH3_Presets/预设名/`，
不打包 ZIP。把整个文件夹复制到另一套安装的同名目录后，刷新“本地预设加载器”即可使用；
将其输出连接到素材规划台的“导入预设”后运行一次，完整素材、分段、时长和逐段分配会自动写回
规划台并显示在界面中。随后可以断开预设加载器，规划台会保留已经导入的状态并允许继续修改；
也可以在运行前点击规划台顶部“导入预设”立即预览和编辑。

预设只记录可移植的素材编排、提示词、分段、音频锁定和二采开关等创作信息，不记录工作流、
模型/LoRA 选择、插件版本或 ComfyUI 版本。完整预设在载入时会把素材安全复制到固定的
`ComfyUI/input/minimax_h3_timeline_director/presets/` 子目录；原预设文件夹保持不变。

### 使用 ComfyUI 原生 Loop

新版 ComfyUI 可使用下面的拆分路径。`初始化分段循环`输出的分段数量连接 `Start Loop`
的 `num_iterations`，初始状态连接 `initial_iteration_value`；`合并循环分段`输出的下一循环状态
同时连接 `End Loop` 的 `next_iteration_value` 和 `output_value`，最后由 `完成分段循环`取出结果。

```text
分段规划 ──> 初始化分段循环 ──初始状态──> Start Loop
                  └─分段数量───────────> num_iterations

Start Loop.iteration_index ──> 选择循环分段 ──> 规划编码器
Start Loop.current_iteration_value ───────────────┐
规划编码器 + 模型 + Sigmas ──> 准备循环分段 ──> 用户自选采样/二采 ──> VAE 解码
                                                  └─> 合并循环分段 ──下一状态─> End Loop

End Loop.outputs ──> 完成分段循环 ──> 完整画面 / 音频 / 末段 Latent
```

循环体中的采样可以使用普通 `SamplerCustomAdvanced`，也可以使用插件内置的 H3 二采节点，
还可以插入预览、保存和用户自己的处理节点。原来的 **有限分段采样** 继续保留，旧工作流无需修改。

拆分节点可以避免“素材输出连接到前置提示词重写器，再返回同一编码节点”产生的循环：

```text
素材规划台 ──Omni素材包──> Omni提示词桥 ──rewritten_prompt──> 规划编码器
     └────────────────素材规划──────────────────────────────> 规划编码器
```

## 安装

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/Songssx/ComfyUI-MiniMaxH3-TimelineDirector.git
```

重启 ComfyUI 后，搜索 `MiniMax H3` 即可找到节点。

二采运行模块已经内置在本插件中，不需要另外安装 `comfyui-SelfLift`。开启二采仍需自行把兼容的 MiniMax H3 Latent Upscaler 模型放入 `ComfyUI/models/latent_upscale_models/`，素材规划台会自动列出该目录中的模型。

插件以英文作为基础 UI，并通过 ComfyUI 官方本地化机制提供简体中文。它会跟随 ComfyUI
设置中选择的界面语言；切换语言后请刷新前端或重启 ComfyUI。

### 环境要求

- 较新的 ComfyUI，包含原生 MiniMax H3 节点；使用固定 Guide 时还需 `MiniMaxH3AddGuide`。
- MiniMax H3 Ref2VA 对应模型、CLIP、视频 VAE 和音频 VAE。
- Python 3.10 或更高版本。
- 低清代理依赖 ComfyUI 环境中的 `imageio-ffmpeg`。

插件不额外声明 pip 依赖，使用兼容 ComfyUI 通常已经包含的 PyAV、Pillow、NumPy、PyTorch、torchaudio、aiohttp 和 imageio-ffmpeg。

## 示例工作流

插件内置下面四个示例工作流：日常全功能入口、低内存长视频输出、Omni 自动扩写提示词，以及使用 ComfyUI 原生 Loop 自由搭建有限分段生成。

### 1. 全功能合一完全体导演台（推荐）

[下载工作流](example_workflows/MiniMaxH3全功能合一完全体导演台工作流.json)

这是一套 **全任务、轻量级、无需换图** 的主工作流，仅通过素材规划台的素材、时间框和提示词配置，即可完成：

- 无素材单段文生视频。
- 无素材多段文生长视频。
- 图片参考单段生成。
- 图片参考多段生成。
- 图片 + 音频单段参考生成。
- 图片 + 音频多段参考生成及数字人对口型。
- 视频单段可编辑参考、人物替换和动作迁移。
- 长视频手动分段参考生成、人物替换、动作迁移及最终音画合并。

素材规划台的 **分段规划** 直接连接 **MiniMax H3 有限分段采样**。未上传素材时会建立空 AV Latent；上传素材后则按每段分配关系编码参考。用户可以拖动 GEN 时间框定义各段长度与接缝重叠，使用全局提示词复用同一要求，也可以为每段填写独立提示词。插件负责合法帧数对齐、Drift-Control、Soft AV、重叠去除、尾部裁剪和最终合并。

> 插件不会按参考媒体时长自动分段，也不会替用户判断角色是否应当续接。分段范围、相邻段重叠和每段素材均由时间线配置决定；人物替换通常应把原视频设为 `可编辑参考`。

### 2. 全功能合一低内存视频输出

[下载工作流](example_workflows/MiniMaxH3全功能合一低内存视频输出工作流.json)

保留全功能规划台与一采/二采接缝逻辑，但改用 **MiniMax H3 有限分段采样(低内存版本)**。每段完成后立即解码、编码为临时视频并释放帧内存，最终直接输出 `VIDEO` 给 `SaveVideo`，适合长时长或高分辨率生成。

### 3. 时间规划 + Prompt 提示词生成

[下载工作流](example_workflows/MiniMax_H3时间规划+Prompt提示词生成.json)

在素材规划台基础上加入 **MiniMax H3 Omni 素材包提示词桥**，让 Prompt Rewriter Omni 同时读取有序图片、视频和音频，为当前任务扩写 H3 提示词。适合先由多模态模型理解素材，再进入 H3 生成的工作方式。

> 使用该工作流前必须安装 [MiniMax-H3-Prompt-Rewriter-ComfyUI](https://github.com/pytraveler/MiniMax-H3-Prompt-Rewriter-ComfyUI)。模型、量化方式及显存要求请参考该项目说明。

### 4. 原生 Loop 有限分段示例

[下载工作流](example_workflows/MiniMaxH3原生Loop有限分段示例工作流.json)

使用拆分后的分段节点和 ComfyUI 原生 `Start Loop / End Loop` 组合有限分段生成，便于在循环体中插入自定义处理。该文件是插件随附的只读示例，保留用户配置的原始内容。

## 基本使用方法

1. 设置 `width`、`height` 和 `generation_seconds`。
2. 用 `+ 视频`、`+ 图片`、`+ 音频` 添加素材；也可以把文件直接拖入控件。
3. 移动、裁剪或分段视频，并把青色选区放到本次需要生成的区间。
4. 为每段视频选择用途：
   - `固定Guide`：重叠部分按生成时间位置固定，适合续写和保持运动。
   - `可编辑参考`：只作为 `<Video N>` 参考，不硬锁原人物，适合人物或风格替换。
   - `仅固定边界`：仅固定重叠区首尾帧。
5. 按需设置“视频原声”：开启即在一采和二采中锁定原音，关闭即静音输出。
6. 检查底部提示词编号，再连接对应编码或提示词工作流运行。

视频编号按照青色选区内重叠片段在时间线上的从左到右顺序生成。独立图片和独立音频按素材箱显示顺序生成编号，拖拽排序后会同步更新底层输入顺序。

## 长视频分段

推荐分段生成并保留短重叠区：下一段使用上一段末尾镜头作为开头 Guide，提示词中的 `Shot 1` 必须先描述这段重叠参考，再描述新内容。合并时删除后一段重复的固定 Guide 区域。完整规则见 [Agent 操作规范](docs/AGENT_LONG_VIDEO_GUIDE_CN.md)。

### 有限分段直接 Latent 续写

有限分段采样会把上一段 sampled AV Latent 的尾部直接放到下一段开头，避开
`RGB Decode → VAE Encode` 往返。有限分段采样固定使用 Drift-Control，不再提供续接模式
选项。用户填写的重叠帧会向下对齐到 H3 合法时间网格，例如24变成22、48变成39；Latent
续接、解码后裁剪和最终合并始终使用同一个实际重叠值。视频遮罩会同时适配实际重叠对应的
Latent 时间步数量和外部采样器的真实 sigma 调度，可用于加速模型常用的4步、8步以及常规20步：仅对临时视频前缀按采样步动态匹配噪声，保持接缝侧 latent 干净；开启音频
续接时，重叠音频前部保持完全保护，最后8个音频 latent tick 使用半余弦 Soft AV 遮罩逐渐
释放到新生成声音。合并时由后一段的 Soft AV 重叠音频替换前一段末尾，因此渐变会保留在
最终音轨中。所有分段始终使用采样节点设置的同一个种子。旧的
`循环分段提示词`、`Latent 循环续段`、`循环片段去重`以及对 PR #15923 的依赖已经移除。

Drift-Control AV 基于 GPL-3.0 项目
[ComfyUI-MiniMaxH3-Contex-Loop](https://github.com/ethanfel/ComfyUI-MiniMaxH3-Contex-Loop)
的实验实现进行适配，目前仅建议用于同镜头长链对照测试。

## 致谢与参考

- 特别感谢 [facok/comfyui-SelfLift](https://github.com/facok/comfyui-SelfLift) 提供的 SelfLift 渐进分辨率二采技术。本插件在其思路和实现基础上针对 MiniMax H3 AV Latent、原生音频 mask/sigma、低清/高清长视频续接及接缝处理进行了深度适配，并将运行模块内置到插件中。
- 感谢 [sfumato-ai/tela](https://github.com/sfumato-ai/tela) 提供的 MiniMax H3 高性能推理引擎；本插件通过 [tela_handoff.patch](tela_handoff.patch) 扩展了阶段边界交接与动态前缀遮罩接口，实现与 SelfLift 二采及 Drift-Control 分段续接的无缝融合。
- MiniMax H3 学习型 Latent Upscaler 的结构兼容参考了 [LBH-123-AI/Comfyui_Minimax_h3_latent_Upscaler](https://github.com/LBH-123-AI/Comfyui_Minimax_h3_latent_Upscaler)。
- 本项目的 Omni 提示词桥及提示词工作流参考并适配了 [pytraveler/MiniMax-H3-Prompt-Rewriter-ComfyUI](https://github.com/pytraveler/MiniMax-H3-Prompt-Rewriter-ComfyUI)。
- MiniMax H3 提示词结构与模型使用方式请参考 [MiniMax-AI/MiniMax-H3](https://github.com/MiniMax-AI/MiniMax-H3)。
- 感谢 ComfyUI 原生 MiniMax H3 与 Guide 节点的维护者。

## 许可

[GPL-3.0](LICENSE)
