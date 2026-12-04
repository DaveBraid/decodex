# DeCodex 2.0

> **解码 Codex**：用你顺手的对话式 Agent（如 Antigravity、Claude Code 等）作为 GPT/Codex 的**人话转译层、低 Token 调度层与统一沟通入口**。

[English](./README.md)

## 为什么做 DeCodex？

GPT / Codex 非常适合承担真正繁重的工程与实验执行（改代码、跑脚本、连远端工作站与 GPU 集群），但它的原始输出往往冗长晦涩，人类阅读成本极高。

**DeCodex** 将职责清晰拆分：
- **你的主力对话 Agent**：负责与你讨论收敛方案、匹配已有项目、下发与调整指令、以极低 Token 盯工，并把 GPT 的晦涩过程、运行中提问、安全拦截与第一手执行结果转译为清爽可读的汇报。
- **Codex（`app-server` 守护进程）**：负责在本机或无人值守远端 SSH 工作站上实际干活；所有会话与 **Codex / ChatGPT Desktop App** 原生同源，随时打开 App 即可完整回看或手动续聊。

## 核心特性

- **零第三方依赖**：单文件 Python 3 标准库 CLI（`bin/decodex`），原生通过 RFC 6455 WebSocket JSON-RPC 直连 Codex 共享 `app-server` 守护进程。
- **原生复用已有项目 + 无需常开 GUI**：自动读取本地与远端已有 Codex App 项目目录，默认冠以 `✦` 标题前缀（支持通过环境变量自定义）。平时可以完全关闭 ChatGPT App，想看记录或接管时再打开，全部线程自动出现在原项目树下。
- **等待期 0 Token 的事件驱动唤醒**：告别 `sleep` 轮询与海量日志灌上下文。`decodex start` / `watch` 在本地静默过滤事件流，只在关键节点吐出 `< 2 KB` 精简 JSON 唤醒你的 Agent：
  - `MID_TURN_QUESTION`：Codex 在工作途中抛出非阻塞提问后往往不会停下，而是继续执行其他可执行步骤；`decodex` 会在 Turn 未结束前**提前唤醒**转译提问，拿到你的回复后再实时喂回。
  - `GUARDIAN_DENIED`：捕获 Codex Guardian（`auto_review`）自动审批拦截及原因，经你拍板后可用 `decodex approve` 原生放行并自动续跑。
  - `TURN_DONE` / `FAILED`：返回精简终态摘要、`git status --short` 及本地缓存的一手完整文本路径。
  - `DISCONNECTED`：电脑合盖休眠或 SSH 断连后，远端任务继续在远端 `codex app-server daemon` 中安全运行，重连 `decodex watch` 自动补拉离线结果。
- **工作时双向消息控制**：
  - `decodex steer`：运行中不中断实时引导（`turn/steer`；若当前回合恰好已结束则自动降级为 `turn/start`）。
  - `decodex queue`：原生排队下一回合任务（`codex queue`）。
  - `decodex approve`：原生放行 Guardian 驳回动作（`thread/approveGuardianDeniedAction`）并自动衔接执行。
- **按智商得分自主选型（`decodex models --iq`）**：读取本地 `models_cache.json` 可用模型，并可选挂载 [CodexRadar](https://codexradar.com/#iq) 最新各档位智商得分（6 小时本地缓存），让总控 Agent 按任务难度自主挑选 `--model` / `--effort`，并支持在 `decodex steer` 续聊时随时升/降档。
- **内置升级自检**：`decodex doctor` 一键检查本地/远端 daemon 版本对齐情况，并对照 `codex app-server generate-json-schema` 校验全部关键 RPC 与字段契约。

## 架构概览

```mermaid
flowchart LR
    U["你"] <-->|"自然语言讨论 / 拍板 / 随时插话"| A["总控与转译 Agent<br/>(Antigravity / Claude Code / ...)"]
    U <-->|"实时线程、文件及项目"| P["Antigravity Sidecar"]
    A -->|"单入口 CLI"| D["decodex"]
    P -->|"复用 app-server 传输"| D
    D <-->|"Unix WebSocket"| LD["本机 codex app-server daemon"]
    D <-->|"SSH + codex app-server proxy"| RD["远端 codex app-server daemon<br/>(本机合盖不中断)"]
    LD <--> APP["Codex / ChatGPT Desktop App<br/>(按需打开，天然同源)"]
    RD <--> APP
```

## 快速开始

### 环境要求
- Python 3.9+
- Codex CLI（建议 `0.169+`，或 macOS ChatGPT.app 内置 Codex CLI）
- 如需调度远端工作站：本机 `~/.ssh/config` 配好免密 SSH 别名，且远端已安装并登录 `codex`
- 使用 Sidecar 通过 SSH 读取媒体和文件时，远端还需安装 `python3`。

### 安装

```bash
git clone https://github.com/DaveBraid/decodex.git
cd decodex
./install.sh
```

安装后跑一次自检，确认本机 daemon 与协议契约正常：

```bash
decodex doctor --fix
# 如需同时检查远端工作站：
decodex doctor --hosts local,my-gpu-box
```

### 安装配套 Agent Skill（可选）

[公开版 Skill](skills/decodex/SKILL.md) 要求外层 Agent 在派活时交代目标与范围、只读边界、验收口径和回传依据，由 Codex 完成摸底与自检。外层会话接近 100k 上下文时，提醒用户运行 `/compact` 或在新会话中用 `decodex watch` 接管原线程。

可将仓库内已脱敏的通用版 `skills/decodex` 放入你的 Agent Skills 目录（或通过你的 Skill 管理工具安装）：

```bash
cp -r skills/decodex ~/.gemini/config/skills/decodex
```

## Antigravity Sidecar

**DeCodex** 基于 MIT 许可的 [Codex WebUI](https://github.com/lezi-fun/codex-webui)
打造原生 Antigravity 2.37 多机面板。面板直连本机和 SSH 主机现有的 Codex daemon，
额外 Gemini Token 消耗为零。发送、引导和排队触发的推理按 Codex 计量。

1. 在仓库中运行 `bash install.sh --sidecar`，安装到独立插件目录
   `~/.gemini/config/plugins/decodex-panel`。
2. 在 Antigravity 的 **Customizations → Installed** 启用 **DeCodex**。宿主如有
   单独的 Sidecar 开关，一并启用。新目录尚未显示时重新启动 Antigravity。
3. 在对话右侧的 **+** 菜单打开 **DeCodex**。支持该入口的宿主也可从左侧
   **Plugins** 打开全页视图。更新时重跑安装命令即可。

- **多机总控。** 支持搜索和按主机筛选，范围为本机与 Codex 登记的 SSH 主机。
  「最近」将运行中线程置顶，默认再显示四条空闲线程。自动过滤内部 Guardian review 子线程。
  窄屏用返回箭头回到列表，达到 760 CSS px 时展开双栏。
- **原生项目双向同步。** 按主机和最接近的项目根目录归类线程。面板读取 Codex 项目目录，
  新增、改名、换图标和移除均写回原生 SQLite 或原子更新 JSON。移除项目条目会保留目录和对话。
  若 Codex Desktop 已打开，重启应用可重新读取项目设置。
- **实时会话控制。** 支持实时流、统一 Diff 和原生队列。运行中可点「引导」调整当前任务，
  或按方形「停止」图标中断。闪电 Fast 默认关闭，daemon 确认生效后才点亮。
  审批、Guardian 拦截和提问在面板中仅作只读标注，由用户在主对话中处理。
- **媒体与文件。** 消息图片滚入可视区后加载，可放大查看。本机视频直接播放，SSH 视频点击加载，
  两者均可拖动进度。普通文件交给系统浏览器下载。读取范围为会话工作目录或该会话明确引用的文件，
  凭据路径始终屏蔽。SSH 文件缓存在 `~/.decodex/cache/media`，离线仍可读取已缓存副本。
  所有主机共用 500 MiB 缓存，单图上限 20 MiB，视频或普通文件上限 200 MiB。
- **账号剩余额度。** 从摘要条或窄栏入口打开详卡，按账号和主机查看剩余额度及重置时间。
  额度变化实时推送。
- **v2.1.0 界面动效。** 控件和视图切换支持减少动态效果设置。运行中标题带扫光，
  流式新增文字渐显。悬停标题时，鼠标旁显示完整线程 ID。以秒为单位的耗时四舍五入到整数。

依赖及许可见[插件第三方声明](plugins/decodex-panel/THIRD_PARTY_NOTICES.md)。

独立预览可运行
`python3 -B plugins/decodex-panel/sidecars/decodex_panel/main.py --preview --local-only`，
打开终端输出的完整地址。原生面板将快照存放在宿主分配的 Sidecar 数据目录，断线
后从 Codex 补齐持久历史和仍有效的请求。断线期间未保存的增量可能缺失。

## 常用命令

```bash
# 1. 查看本地与远端已有 Codex App 项目及可用模型/智商得分
decodex projects
decodex projects --host my-gpu-box --query training
decodex models --iq

# 2. 在已有项目中发起新任务并静默等待事件唤醒
decodex start \
  --host my-gpu-box \
  --project training \
  --model gpt-6.2-sol \
  --effort xhigh \
  --title "跑消融实验基线" \
  --prompt-file /tmp/plan.md

# 3. 工作时不中断实时引导（新回合可顺带切 --model / --effort）
decodex steer --host my-gpu-box --thread <thread-id> --prompt "学习率改成 3e-4"

# 4. 工作时排队下一回合衔接任务
decodex queue --host my-gpu-box --thread <thread-id> --prompt "跑完后顺便生成对比表"

# 5. 人工拍板后原生放行 Guardian 拦截动作并自动续跑
decodex approve --host my-gpu-box --thread <thread-id>

# 6. 查看状态摘要或按需抽查完整原文 / 最近步骤
decodex status --host my-gpu-box --thread <thread-id>
decodex inspect --host my-gpu-box --thread <thread-id> --saved
decodex inspect --host my-gpu-box --thread <thread-id> --limit 10
```

### Fast 模式

`decodex start` 默认以标准档创建线程，即使目标 daemon 默认开启 Fast。仅在用户明确要求或任务特别紧急时开启 Fast。`steer` 省略档位参数时沿用已有线程的档位。

- 在 `start` 或 `steer` 上加 `--fast`，将线程默认档位设为 Fast。发送提示词时可用 `--service-tier default` 切回标准速度。
- 在 `start` 或线程空闲时的 `steer` 上加 `--fast-once`，通过 `serviceTierForTurn` 给新回合临时提速。`start` 只加 `--fast-once` 时，首轮使用 Fast，后续回合使用标准档。Fast 线程可用 `--turn-service-tier default` 单回合使用标准速度。如果 `steer` 发现已有活动回合，会在发送提示词前报错。
- 用 `decodex fast` 可以在回合运行中更新线程默认档位。命令不发送提示词，运行中的回合沿用原有设置继续执行。

```bash
decodex fast --host local --thread <thread-id> --on
decodex fast --host local --thread <thread-id> --off
```

`--service-tier`、`--turn-service-tier` 和 `fast --tier` 接受 `default`、`fast` 或 `priority`。DeCodex 用 `priority` 请求 Fast，用 `default` 请求标准速度。`start`、`steer` 和 `status` 返回线程的 `serviceTier`。CLI 指定过单回合档位时，对应回合的输出也包含 `turnServiceTier`。缓存 `meta.json` 用 `turnServiceTierTurnId` 标明最近一次单回合覆盖对应的回合。原生设置 RPC 已在 Codex 0.171 验证。

## 环境变量配置

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `DECODEX_TITLE_PREFIX` | `✦` | Codex App 中线程标题的默认前缀 |
| `DECODEX_HOME` | `~/.decodex` | 本地缓存目录（存放线程元数据、`last_message.md` 及待放行 Guardian 载荷） |
| `CODEX_HOME` | `~/.codex` | Codex 状态目录 |
| `DECODEX_CODEX_BIN` | 自动探测 | 显式指定本地 `codex` 可执行文件路径 |
| `DECODEX_DOCTOR_HOSTS` | `local` | `decodex doctor` 默认检查的主机列表（逗号分隔） |

## Codex 更新后的跟进方式

每次升级 Codex CLI 或 macOS ChatGPT App 后，执行一次：

```bash
decodex doctor --fix --hosts local,my-gpu-box
```

`decodex doctor` 会自动检查：
1. 本机与远端运行中的 `app-server` daemon 版本是否落后于最新 CLI（`--fix` 会自动执行 `app-server daemon update --from-cli --yes` 对齐本机 daemon）。
2. `decodex` 依赖的全部关键 RPC、通知事件及字段在最新 `codex app-server generate-json-schema` 中是否依然兼容。

## 开源协议

[MIT](./LICENSE)
