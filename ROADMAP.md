# viralpipe 路线图

> 仓库位置（2026-12-20 迁移定案）：`D:\abb\教程视频制作神器\viralpipe`（原爆文工厂工作区 automation-2026-12-11-12-07-37 内的副本保留作备份，后续一切开发只在新位置进行）。

> 定位（用户 2026-12-20 定案）：**教程类干货内容的确定性生产流水线**。
> 差异化根基：PIL 确定性步骤图（编号必连续、文字必准确）+ 零成本零依赖出片（PIL/edge-tts/本地 ffmpeg）+ 60+ 篇实战踩坑固化在代码里。
> 不碰的赛道：模板库/SVG 动效/团队协同（正面刚不过壹伴/135，不做全能平庸工具）。

## 阶段清单（顺序推进）

- [x] 阶段 1：库骨架（2026-12-20，commit d20f1af）
- [x] 阶段 2：功能移植与冒烟测试 + pytest 基础用例（voice/draw/article）（2026-12-20，16 用例全过；pip install -e . 顺带验证通过）
- [x] 阶段 3（P0-A）：公众号草稿箱直发 `wechat_draft` 模块（2026-12-20，commit 63e46c1；token→封面永久素材→draft/add 三步流水 + publish_draft 一键编排；凭据只走环境变量 WECHAT_APPID/WECHAT_APPSECRET；传输层 _get_json/_post_json/_post_multipart 可 monkeypatch，13 项 mock 测试全过；**2026-12-20 真实凭据实测三步流水全通**：IP 白名单放行 36.21.224.183 后 token/封面素材/草稿箱建稿均成功）
- [x] 阶段 4（P0-B）：一稿多尺寸输出（2026-12-20，commit 4d0dd8c：draw 三函数加 size 参数，SIZE_PRESETS 三预设 16:9(1200×675)/9:16(720×1280)/3:4(900×1200) + 自定义 (宽,高) 元组校验；布局自适应——竖版标题折行居中+步骤卡纵向列表垂直居中（避免下半留白）+说明折行最多 2 行、横版行为与历史产物完全兼容；步骤图/避坑图高度内容驱动（预设约束宽度与版式，docstring 已注明）；新增 draw_all_sizes 一份步骤数据三版式一次出 9 张图（文件名自动带 _16x9/_9x16/_3x4 + _cover/_steps/_pitfalls 标签）；CLI draw 加 --size（预设名或 宽x高）；17 项新测试 53 用例全过 + CLI 双格式冒烟 + 竖版成图目视验收）
- [x] 阶段 5（P0-C）：LLM 写稿接口 `writer` 模块（2026-12-21，commit 06ed3f3：src/viralpipe/writer.py——OpenAI 兼容 chat/completions，配置走环境变量 WRITER_BASE_URL/WRITER_API_KEY/WRITER_MODEL（缺省 gpt-4o-mini，密钥零硬编码）；教程类提示词模板内嵌六段结构（痛点开场→准备工作→分步拆解→实战案例→避坑→投票）+ 去 AI 化红线（破折号≤3/无万能连接词/排比≤1/黑话换人话/亲测细节≥2）；response_format=json_object 强制 JSON + ```json 围栏剥离兜底；脚本侧结构校验 title_candidates/sections/code_blocks/narration（「让模型做判断，让脚本做测量」）；输出结构化 JSON 供 draw/article/voice/video 下游消费；CLI 加 write 子命令（缺省按标题-时间命名）；传输层 _post_json 可 monkeypatch，22 项 mock 测试 + 本地假服务真实 HTTP 端到端冒烟全过，75 用例全绿）
- [x] 阶段 5b（P0-D）：老杨音色——MOSS-TTS-Nano 零样本声音克隆作为默认可选引擎（2026-12-21，commit 见 git log：用户实测录音克隆并给出「老杨」定案；src/viralpipe/voice_clone.py 编排模块——环境变量 VP_LAOYANG_MODEL_DIR/VP_LAOYANG_PROMPT 配置模型与参考音频零硬编码，check_env 五项自检，ASCII 临时目录复制官方运行时规避 Windows sentencepiece 中文路径 bug，PYTHONPATH 注入 numpy+soundfile stub 顶替 200MB PyTorch，--disable-wetext-processing 关可选依赖，synth 单段 + synth_batch 批量（断点续传/帧上限自适应/实测时长反推/写回 voice_engine=laoyang 本地复用）；_moss/ 随包发布官方 Apache-2.0 脚本原样不改；CLI voice-clone 子命令；版本 0.1.0→0.2.0，可选依赖 voiceclone，wheel 实测 11 个运行时文件随包；6 项 mock 测试 + 库内真实合成冒烟全过，81 用例全绿。**合规：只克隆本人声音。**）
- [x] 阶段 6：打包发布（pip install -e . ✅ + twine 构建/check ✅ + **viralpipe 0.1.0 已发布 PyPI 2026-12-20 实测 pip install viralpipe 成功** + README 三渠道安装段；README 示例图待补）
- [x] 阶段 7：WorkBuddy 技能包封装（2026-12-20 提前完成——用户指令优先；技能位于 ~/.workbuddy/skills/viralpipe/：SKILL.md + references/pipeline-guide.md + scripts/check_env.py 四项自检全过 + video_config.example.json，突出零 token/零积分/确定性/断点续传四大卖点）
- [x] 阶段 8：桌面软件 MVP（2026-12-21，用户定案「开始 exe 软件制作」超出原「只写规划」边界，故规划+骨架一起做。软件名「教程视频制作神器」= 工作区目录名。desktop/PLAN.md 三层架构（桌面壳/业务层/资源层）+ 四里程碑；**技术选型取舍**：本机未装 FastAPI/uvicorn，改用标准库 http.server 做本地 API（零外部依赖、打包体积小），架构层可替换后续迁 FastAPI；main.py 启动器（跨平台开浏览器/--port/--no-browser）、server.py 后端（封装 draw 出图 + voice_clone 自检/合成三 API，产物写 ~/desktop_out）、web/index.html 单页（内联样式三功能分区）、main.spec PyInstaller 配置（datas 内嵌 web 与 _moss 运行时 + hiddenimports 声明 viralpipe 全模块与动态依赖，老杨模型外置不打包）；**冒烟四 API 全通**：健康检查/首页 200/出图 1200×430 PNG/老杨自检五项全绿/真实合成 751KB wav，81 用例全绿。**M2 打包完成（2026-12-21）**：用户成功 `pip install pyinstaller`（阿里云镜像），用 WorkBuddy Python 3.13.12（依赖齐全）执行 `python -m PyInstaller desktop/main.spec --noconfirm` 打包成功——产物 `教程视频制作神器.exe`（14.9MB）+ `_internal/`（合计 250MB，含 PIL/onnxruntime/sentencepiece/ffmpeg/_moss 运行时/web 单页）。**打包态关键修复**：exe 内 `sys.executable` 指向 exe 自身而非 python，无法子进程拉起推理脚本——voice_clone.synth 加 `getattr(sys,"frozen",False)` 分支，打包态把 ASCII 运行时与 stubs 置于 sys.path 最前后进程内直接调 `infer_onnx.main(cmd[2:])`，开发态仍走子进程（6 项 mock 测试保持全绿）。**exe 冒烟全通**：health 200 / 首页 200 / 出图 1200×430 PNG / voice-check 五项全绿 / 进程内真实合成 6.88 秒 1.3MB wav（48kHz）。产物目录 `build_exe/dist/教程视频制作神器/`（未提交，体积大）。**语音引擎双选项（2026-12-21 用户定案）**：UI 加引擎下拉——晓晓（默认，voice.synth_text 走 edge-tts 联网零配置 → mp3）/ 老杨（voice_clone.synth 本地克隆需自检 → wav）；克隆模型与参考音频不打包进软件，外置走环境变量；新增 voice.synth_text 单段接口，server 的 voice-synth 加 engine 参数，双引擎冒烟全通（晓晓 mp3 + 老杨 wav + 未知引擎报错）。**音色库升级（2026-12-21 用户再定案）**：音色从固定两引擎升级为可管理音色库——新增 voice_profile.py（音色档案存 ~/viralpipe_voices/profiles.json，内置晓晓/老杨 + 用户录音自建克隆，每音色带可调参数 rate/max_frames/sample_mode，synthesize 按 ID 分派）；新增 quick_video.py（标题+旁白+音色ID→带配音字幕 mp4，克隆音频统一转 mp3 命中本地复用避 win32com）；桌面 UI 五大功能（出图/音色库/合成试听/录音建档/生成视频选音色），server 加 /api/voices CRUD + /api/voices/enroll（MediaRecorder base64 录音建档）+ /api/voices/update 调参 + /api/video + /file 安全播放；9 项新单测，90 用例全绿，开发态音色 CRUD/双音色合成/录音建档/视频生成（4.88s 音视频流齐全）全冒烟通过。）
- [ ] 阶段 9：软著申请材料（客体：**教程类干货内容确定性生产流水线软件 V1.0**，2026-12-20 用户定案改名，原「爆文工厂内容生产软件 V1.0」作废；viralpipe 库+流水线脚本；源代码前后各 30 页×50 行 + 用户说明书提纲 + 界面截图）

## 差异化雷达（每次运行联网快搜，发现新卖点记在这里）

- 2026-12-20 首查：SaaS 阵营（壹伴/135/秀米）强模板弱确定性配图、无视频产物；开源阵营 gongzuotai 能直写公众号草稿箱（值得对齐）、text2video 只有视频段、Pixelle-Video 要显卡且停更。我们的 P0 三项即对标补强。
- 2026-12-20 二查：发现最直接的同类开源项目 **article2media**（threerocks，2026-11 v1.6.0，MIT，Claude Code Skill 形态）——一篇文章产出七种形态（长图/小红书 3:4 卡/公众号排版/AI 配音口播短视频等），21 套主题，交付前自动验收不合格报错。三点值得借鉴：① **交付前自动验收**已成该赛道公认卖点（我们 verify_html 已具备，可扩展到 draw/voice 产物验收）；② **AI 生成标识合规**（成片首帧+元数据+发布声明），国内发布合规加分项，可进 P0-B/P0-C 之后的 backlog；③ 它走 Skill 封装路线验证了阶段 7（WorkBuddy 技能包）方向正确。它依赖 Node 22+Chrome 与 Apple Silicon 做本地配音，我们的 PIL+edge-tts 零 Node 零显卡路线在其弱势环境（Windows 低配机）仍是差异化。
- 2026-12-20 三查：阿里云开发者社区开源复盘（文章→视频全自动管线：GPT-SoVITS 配音 + Whisper 逐字对齐 + Manim/Stable Diffusion 画面 + FFmpeg 合成）+ article2media 细节补充。三点收获：① **Whisper 逐字字幕对齐**（数字滚动/关键词在念到那个字的瞬间出现）远超我们 ffmpeg amix 的段级粗对齐——**2026-12-20 当日已用更优路线实现**（不引 Whisper）：edge-tts 合成时显式 `boundary="WordBoundary"` 白送字级时间戳，`voice.synth_batch` 落 sidecar `.words.json`，`video` 字幕按真实发音进度显形（标点顺延显形），无 sidecar 自动降级打字机；零模型零显卡零额外依赖，更贴「零成本零依赖」定位。Whisper 只留给非晓晓引擎（neural/sapi）兜底，维持 backlog；② article2media 的工程原则「**让模型做判断，让脚本做测量**」与我们「确定性 PIL 出图」同源，值得写进 README 卖点表述；③ 全开源管线（SoVITS/Whisper/Manim）门槛高环节碎，反衬我们「零配置一条龙」定位的受众价值。
- 2026-12-20 四查（随阶段 4 运行）：① 自媒体开源工具全景文（10 项目清单）中 **Remotion**（代码生成视频，49.8k Stars）与我们 PIL 逐帧合成同思路但走 React 技术栈——「把视频剪辑变成代码生成」的卖点表述值得借鉴，且反衬我们零 Node 零前端依赖的差异；② article2media 升至 1.6.0：新增**反向管线**（视频→逐字稿→再产出图文，双向闭环）与两条工程细节——「每镜最后一个元素出现后至少留 1.1 秒」的节奏规则、「配音逐句质检自动重做」（错字/截断/削波/音色漂移检测），后两条登记 backlog 可落到 video.py（镜头停留时长参数化）与 voice.py（合成后逐句时长/响度自检）；③ 它的「同一份内容出几版封面」思路与我们刚落地的多尺寸同源——backlog 可加「多配色主题候选」（同一数据 × 黄/蓝/绿主题一次出多版封面供挑选）。
- 2026-12-21 六查（随阶段 5b 老杨音色运行）：① **零样本克隆开源格局**——MOSS-TTS-Nano（复旦 OpenMOSS，0.1B，Apache-2.0，CPU 实时）、ZipVoice（k2-fsa，123M，ONNX CPU INT8）、CosyVoice 3（阿里，0.5B，Apache-2.0）三条纯免费可商用路线，其中 MOSS-TTS-Nano 官方 README 同时写进「CPU 实时 + 零样本 + 中文 + Apache-2.0」四项，是唯一全中的；**我们选它作老杨音色底座，与竞品 ShortDeck/article2media 的「免费配音」形成差异化——它们用固定 TTS 音色，我们是本人音色克隆**。② 竞品普遍依赖显卡或云 API 做克隆，我们靠 stub 顶替 PyTorch + ASCII 目录规避中文路径，把「零显卡零 API 费克隆本人声音」做成卖点，可写进 README 与软著材料。③ 已知边界：零样本克隆会把参考音频的发音习惯（如平翘舌口音）一起迁移，用户实测「像但口音重」——这是机制特性非 bug，解法是让用户刻意字正腔圆重录样本；已在 README 合规与音色章节说明。④ 音色与字幕的取舍：克隆音色无字级时间戳，字幕降级打字机（现有兜底），登记 backlog「非晓晓引擎的字级对齐」可用轻量 Whisper 或强制对齐工具补强，非当前必需。
- 2026-12-21 五查（随阶段 5 运行）：① **wechat-article-skills**（aiworkskills，589 Stars，Apache-2.0）把公众号选题→发布拆成 9 个可组合 Skill，其「**渐进式确认：每步停下等用户确认、不做无人值守自动发布**」与「**模型解耦：写稿/配图模型互不影响、均走 OpenAI 兼容接口**」两条设计原则值得借鉴——后者与我们刚落地的 P0-C writer 走 OpenAI 兼容接口方向一致，验证路线正确；它的多级审稿（敏感词/错别字/AI 味）可进 backlog 强化我们 verify_html。② **article-to-video**（thindor/clarkzoe2026，MIT）：文章→双人对话讲解视频，WhisperX 逐字对齐 + **截图红框识别推近** + **三道人工关卡（脚本/配音/成片）** + 自动质检（黑帧扫描/配音切点/缩略图墙）——「渲染前自动质检」与我们 verify_html 同源，红框推近/双人对话超出我们当前能力，登记 backlog 备选。③ **ShortDeck**（chenwr727，260 Stars，MIT）：文章→1080×1920 竖屏视频，Edge 免费配音 + 无需显卡 + Win 免安装内置 ffmpeg——与我们「零成本零显卡 edge-tts」定位高度重合，但它是 Electron 桌面壳 206MB，我们纯 Python 库 pip 安装更轻，差异化在「库形态可嵌入流水线」。④ **小黑怪诞配图**（12.9k Stars）/ **handraw-style**（261 种编号化手绘风格）/ **smart-illustrator**（Gemini→Excalidraw→Mermaid 三引擎按内容自动选）——AI 配图赛道共性卖点是「按内容自动选引擎/风格编号化」，我们 PIL 确定性出图在「文字必准确、编号必连续」上仍是不可替代的差异化；「固定视觉 IP 风格统一」可借鉴到多尺寸出图（同一 IP 跨 16:9/9:16/3:4 保持一致）。

## 缺陷回流（自我进化：上次产物被人工修正的地方记在这里，本轮修复）

- 2026-12-20：上轮重构 ROADMAP（定位定案+九阶段清单）后**忘记 commit**，工作区遗留未提交改动——本轮补交（docs commit），并在约定里强调「改完 ROADMAP 当轮必须 commit」。
- 2026-12-20：pyproject.toml 声明了 `viralpipe = "viralpipe.cli:main"` 入口但 **cli.py 不存在**，`pip install -e .` 后命令不可用——本轮补齐 cli.py（draw/verify/plain 三子命令）并冒烟通过。
- 2026-12-20（待修）：`video.py` vendored 代码内部仍用 `os` 库，违反「禁用 os」规范，待下一轮重构为 pathlib。
- 2026-12-20（待修）：`voice.synth_batch` 写出的带前缀段音频（`seg_{prefix}_XX.mp3`）与 `video.build` 的 `voice_reuse_local` 复用文件名（无前缀 `seg_XX.mp3`）不对齐，跨模块跑会重新在线合成一次，待统一命名。
- 2026-12-20（已修，commit 7eb5791）：上两条已修复——video.py 文件操作全部 pathlib 化（仅保留 os.environ 读字体环境变量，属规范允许的「非文件操作」用途，已加注释说明）；`video.build` 音频路径统一走 `seg_audio_path()` 约定（优先 `seg_<prefix>_XX`、旧无前缀文件兜底复用、`audio_dir` 跨模块直读），新增 4 项单元测试 + 无旁白端到端迷你渲染冒烟，36 用例全过。
- 2026-12-20 本轮自查：git status 干净，无人工修正遗留；上轮会话遗留的 5 个未推送 commit（技能发布包/专家包/README 直装说明）已在本轮随 push 同步远程。
- 2026-12-20（阶段 4 轮）自查：git status 干净、无人工修正遗留；上轮登记的两条待修（video.py os 库 / 音频段命名不对齐）已于 commit 7eb5791 修复并验证，ROADMAP 状态一致。本轮新发现的设计取舍（非缺陷，记录备查）：draw 步骤图/避坑图高度改为内容驱动（预设仅约束宽度与版式），首轮测试按「高也锁定预设值」断言而失败，判定内容驱动语义更合理后修正断言并写入 docstring。
- 2026-12-21（阶段 5 轮）自查：git status 干净、无人工修正遗留；上轮产物（阶段 4 多尺寸 draw）经 git log 与工作区比对无人工改动。本轮 writer 开发期自查发现并即时修正两处设计细节（非遗留缺陷）：① build_payload 初版 model 字段写死 None 交给 call 层回填，便于单测独立断言请求体结构；② CLI write 的异常捕获限定 RuntimeError（WriterError 父类），避免吞掉 KeyboardInterrupt/SystemExit 等控制流异常。两处均已在 writer.py/cli.py 内落定并测试覆盖。
- 2026-12-21（阶段 5b 轮）自查：老杨音色开发期即时修正三处（非遗留缺陷，已落定并测试覆盖）：① 单测断言 `--model-dir` 用字符串 "C:/fake/models" 与 Windows Path 规范化的 "C:\\fake\\models" 不符，改断言用 Path 比较消除平台差异；② `_moss/` 缺 `__init__.py` 导致 setuptools 不识别为子包，补三个 __init__.py（_moss / stubs / torchaudio）后 wheel 实测 11 文件随包；③ 参考音频从用户录音备份命名 laoyang_ref.wav 放模型目录，走环境变量缺省路径，零硬编码进库代码。POC 目录 `_poc_moss_clone/` 是独立验证区（不计入 viralpipe 库），未被人工修正；库代码与 POC 通过 voice_clone 编排层解耦，官方脚本原样复制不改。

## 备注

- 公众号直发凭据已全部实测打通（2026-12-20）：AppID `wx4f03327e594e30d5`、appsecret 存用户级环境变量（严禁入库硬编码），IP 白名单已放行 36.21.224.183（宽带重拨换 IP 需重加）；真实三步流水实测通过，草稿箱直发能力闭环。
- 字级字幕对齐已知边界（2026-12-20 用户问「能否完善」当日实现）：sidecar 仅由 `voice.synth_batch` 产出；`video.build` 内联 TTS（不经 voice 模块直接合成）暂不抓时间戳，走打字机降级，待后续把 tts_xiaoxiao 也接 stream 抓词事件；非晓晓引擎（neural/sapi/laoyang）维持 Whisper 兜底 backlog。老杨音色（阶段 5b）无字级时间戳，字幕自动降级打字机，属已知取舍。
- 竞品雷达四查新增 backlog（2026-12-20）：video 镜头停留时长参数化（借鉴 article2media「末元素至少留 1.1 秒」）、voice 合成后逐句自检重做（错字/截断/削波）、多配色主题候选封面（同一数据一次出多版）。
- push 备忘：GitHub（origin）自 2026-12-20 起持续被 TLS 拦截（schannel CRYPT_E_NO_REVOCATION_CHECK），Gitee 主远程每轮正常同步；GitHub 补推待网络环境变化时重试，本地提交均已在 Gitee 落库不丢失。

## 约定

- 代码规范：逐行注释、多日志输出、禁用 os 库（pathlib/subprocess）、密钥走环境变量不硬编码
- 产物命名：标题清理非法字符后前 30 字 + -YYYYMMDD-HHMM
- 每次运行：推进一个阶段项 → 竞品雷达快搜 → 缺陷回流检查 → 更新本文件 → git commit（ROADMAP 改动当轮必须随 commit 入库，禁止遗留脏工作区）
