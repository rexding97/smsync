# SMsync

**S**kill & **M**CP **sync**：AI Agent 的本地 skill 与 MCP 管家。把散落在 Claude Code、Codex、Cursor、
Kimi Code、OpenCode 等 30 多个 Agent 里的 skill 和 MCP server 收拢到一处，去重、分组、开关，
并让所有 Agent 保持同步。单机即可独立使用；需要多台电脑共享时，执行 `smsync hub connect` 连上自建的
[MCPHub](https://github.com/samanhappy/mcphub)，由它作为多设备的统一来源。SMsync 是 MCPHub 的本地伴侣。

[English](README.md)

```
          分组：common     ml      proj-a      （本地；`hub connect` 之后在 MCPHub 上）
                   │         │         │
          本地中央仓库（每个 skill 只存一份）    +    ~/.config/smsync/mcp.json
          ┌────────┴──────────┬────────────┐                   │
  ~/.agents/skills   proj-a/.agents/skills  ...         网关（后台服务）
  软链接             真实副本（提交到 git）       http://127.0.0.1:27027/mcp/<分组>
                                                                │
 Claude Code / Codex / Cursor / Kimi / OpenCode / ... ── 每个 Agent 一个 `smsync` 条目 ──┘
```

## 特性

- **导入已有的一切**：`smsync import skills` 扫描 `~/.claude/skills`、`~/.codex/skills`、`~/.agents/skills` 等各 Agent 目录，同名 skill 只保留一份，内容不同时询问你选哪份（所有版本都留在 git 历史里）。`smsync import mcp` 把各 Agent 配置文件里的 MCP server 迁到 SMsync。
- **分组 + 开关**：skill 和 MCP server 都按分组管理。个人目录 `~/.agents/skills` 显示某些分组，项目显示自己的分组；`smsync group off` 隐藏整个分组，`smsync skill off` 隐藏单个 skill，都不删除。
- **在哪改都行**：在任何视图里改 skill，都会同步到中央仓库和其他视图（连了 Hub 还会同步到其他电脑）。三方比对，冲突自动备份，防批量误删。
- **来源追踪与更新**：`smsync skill add owner/repo@skill` 记录来源和 commit；`smsync skill check` / `skill update` 拉取上游更新，不会悄悄覆盖你的本地修改。导入时会识别 skills.sh CLI 记录的来源。
- **每个 Agent 只需一个 MCP 条目**：后台服务内置一个轻量 MCP 网关，每个 Agent 只配一个 `smsync` 条目，指向 `http://127.0.0.1:27027/mcp/<分组>`；stdio server 按需启动，HTTP server 直接转发。加一次 server，所有 Agent 都能用。
- **版本历史**：中央仓库是一个 git 仓库，`smsync history` 查看，`smsync restore` 回滚。
- **需要时再多设备**：`smsync hub connect URL` 把分组、skill 和你选择共享的 MCP server 迁到 MCPHub；只适合本机的 server 留在本地，网关同时提供两者（混合模式）。`smsync hub disconnect` 可随时回到本地模式。
- **支持 30 多个 Agent**：Claude Code、Codex、Cursor、Copilot、Gemini CLI、Kimi Code、OpenCode、Qwen Code、Kiro、CodeBuddy、Trae、Qoder 等，见[支持的 Agent](#支持的-agent)。
- **后台服务**：Linux 用 systemd，macOS 用 launchd。
- **对 Agent 友好**：自带 skill（`skills/smsync/SKILL.md`），让 AI 照着就能帮你装好、用好。
- 零运行时依赖，Python ≥ 3.11。

## 支持的 Agent

smsync 会自动检测本机装了哪些 Agent，依据是 `PATH` 里的命令，或只有该 Agent 才会创建的文件。`smsync agents --detect` 会列出检测结果和依据。`~/.config/smsync/config.toml` 里的 `agents = "auto"`（新配置的默认值）表示跟随检测结果：

- **skill 链接自动建**：新装了某个 Agent，后台服务下一轮就把 skill 链接进它自己的目录（只针对不读 `~/.agents/skills` 的 Agent）。
- **MCP 配置不自动写**：运行 `smsync clients write --user` 时，先列出要为检测到的 Agent 改哪些文件，确认后才写（`--yes` 跳过确认）。后台服务检测到新 Agent 时只在日志里提示。

检测可能漏掉（比如没装命令的 IDE），也可能检测到你已经不用的。这时可以自己列，或在检测结果上追加：`agents = ["auto", "trae"]`、`agents = ["claude", "codex"]`。项目在 `smsync.toml` 的 `[clients]` 下列出用到的 Agent（决定项目 MCP 配置和项目 skill 链接）。`smsync agents` 会打印下表在本机对应的路径。

- **Skill**：绝大多数 Agent 都读跨 Agent 通用目录 `~/.agents/skills` 和 `<项目>/.agents/skills`，这正是 smsync 的视图目录，不用额外处理；其余 Agent，smsync 会把每个 skill 软链接到它自己的目录（表中“链接”）。
- **MCP**：配置指向本地网关 `http://127.0.0.1:27027/mcp/<分组>`（默认无需 key），或指向 `<hub>/mcp/<分组>`，key 一律通过 `$SMSYNC_MCP_TOKEN` 按各 Agent 自己的语法引用（`${VAR}`、`${env:VAR}`、`{env:VAR}`、`bearer_token_env_var` 等）。JSON、TOML 文件直接修改（只改 smsync 自己的条目，其他内容和注释保留）；YAML 或 TOML 数组格式的文件，smsync 打印一段配置让你粘贴（表中“片段”）。需要 key 时，MCP 配置无法从环境变量读取 key 的 Agent 不写 MCP：smsync 绝不把 key 写进文件。

| Agent | 名称 | Skill | MCP（用户级） | MCP（项目级） | 说明 |
| --- | --- | --- | --- | --- | --- |
| Claude Code | `claude` | `~/.claude/skills`、`.claude/skills`（链接） | 通过 `claude mcp` | `.mcp.json` | |
| Codex | `codex` | `~/.agents/skills` | `~/.codex/config.toml` | `.codex/config.toml` | 项目文件需信任项目 |
| Kimi Code | `kimi` | `~/.agents/skills` | `~/.kimi-code/mcp.json` | `.kimi-code/mcp.json` | |
| OpenCode | `opencode` | `~/.agents/skills` | `~/.config/opencode/opencode.json` | `opencode.json` | |
| Cursor / Grok Build IDE | `cursor` | `~/.agents/skills` | `~/.cursor/mcp.json` | `.cursor/mcp.json` | 含 `cursor-agent` |
| Grok Build 终端版 | `grok` | `~/.agents/skills` | `~/.grok/config.toml` | `.grok/config.toml` | xAI 的 `grok`；项目文件需信任目录 |
| GitHub Copilot | `copilot` | `~/.agents/skills` | `~/.copilot/mcp-config.json` | `.github/mcp.json` | Copilot CLI 和 VS Code |
| Gemini CLI | `gemini` | `~/.agents/skills` | `~/.gemini/settings.json` | `.gemini/settings.json` | |
| Devin Desktop / Windsurf | `devin` | `~/.agents/skills` | `~/.config/devin/mcp_config.json` | `.devin/mcp_config.json` | |
| Cline | `cline` | `~/.agents/skills` | `~/.cline/data/settings/cline_mcp_settings.json` | – | 仅 VS Code 扩展展开 `${env:VAR}` |
| Kilo Code | `kilo` | `~/.agents/skills` | `~/.config/kilo/kilo.jsonc` | – | Kilo 不接受项目配置里的环境变量引用 |
| Augment (Auggie) | `auggie` | `~/.agents/skills` | `~/.augment/settings.json` | `.augment/settings.json` | |
| Kiro | `kiro` | `~/.kiro/skills`、`.kiro/skills`（链接） | `~/.kiro/settings/mcp.json` | `.kiro/settings/mcp.json` | Kiro IDE 需在 “Mcp Approved Env Vars” 里加上变量 |
| 通义 Qwen Code | `qwen` | `~/.agents/skills` | `~/.qwen/settings.json` | `.qwen/settings.json` | |
| 腾讯 CodeBuddy Code | `codebuddy` | `~/.codebuddy/skills`、`.codebuddy/skills`（链接） | `~/.codebuddy/.mcp.json` | `.mcp.json` | 适用于 CLI；CodeBuddy IDE 不展开环境变量 |
| 小米 MiMo Code | `mimo` | `~/.agents/skills` | `~/.config/mimocode/mimocode.jsonc` | `.mimocode/mimocode.jsonc` | |
| Pi | `pi` | `~/.agents/skills` | `~/.pi/agent/mcp.json` | `.pi/mcp.json` | 项目文件需信任项目 |
| Factory Droid | `droid` | `~/.agents/skills` | `~/.factory/mcp.json` | `.factory/mcp.json` | |
| Amp | `amp` | `~/.agents/skills` | `~/.config/amp/settings.json` | `.amp/settings.json` | |
| Crush | `crush` | `~/.agents/skills` | `~/.config/crush/crush.json` | `.crush.json` | |
| Warp | `warp` | `~/.agents/skills` | `~/.warp/.mcp.json` | `.warp/.mcp.json` | 图形界面程序要能读到这个变量 |
| Hermes Agent | `hermes` | `~/.hermes/skills`（链接） | `~/.hermes/config.yaml`（片段） | – | 也可把 `~/.agents/skills` 加进 `skills.external_dirs` |
| Goose | `goose` | `~/.agents/skills` | `~/.config/goose/config.yaml`（片段） | – | |
| Mistral Vibe | `vibe` | `~/.agents/skills` | `~/.vibe/config.toml`（片段） | `.vibe/config.toml`（片段） | |
| DeepSeek Harness | `dsh` | `~/.agents/skills` | `~/.dsh/cordis.patch.yml`（片段） | – | 开发者预览版 |
| Qoder | `qoder` | `~/.qoder/skills`、`.qoder/skills`（链接） | – | – | 文档未说明 MCP 如何引用环境变量 |
| Qoder CN（原通义灵码） | `qoder-cn` | `~/.qoder-cn/skills`、`.qoder/skills`（链接） | – | – | 同上 |
| TRAE / TRAE CN | `trae`、`trae-cn` | `~/.trae/skills` 或 `~/.trae-cn/skills`、`.trae/skills`（链接） | – | – | MCP 配置不支持环境变量 |
| 智谱 ZCode | `zcode` | `~/.zcode/skills`、`.zcode/skills`（链接） | – | – | 文档未说明 MCP 如何引用环境变量 |
| Google Antigravity | `antigravity` | `~/.gemini/config/skills`（链接） | – | – | MCP 配置不支持环境变量 |
| JetBrains Junie | `junie` | `~/.agents/skills` | – | – | 正式版 header 还不支持环境变量 |
| OpenHands CLI | `openhands` | `~/.agents/skills` | – | – | MCP 配置不支持环境变量 |
| grok-cli（社区版） | `grok-cli` | `~/.agents/skills` | – | – | MCP 配置不支持环境变量 |

注意事项：

- 有些 Agent 会顺带读取别家的配置：Grok Build 会合并 `.cursor/mcp.json`、`.mcp.json` 和 `~/.claude.json`；Warp、MiMo Code、Copilot 可能读到 Claude Code 的 `.mcp.json`，同一个服务器就可能出现两次，在 `[clients]` 里关掉其中一个即可。
- Copilot 优先读 `.mcp.json` 里的同名服务器，而且要求有 Claude Code 条目里没有的 `tools` 字段。同一个项目两者都用时，给其中一个改名，或让 Copilot 用用户级配置。
- 从桌面启动器打开的图形界面程序可能读不到 shell 配置里 export 的变量，需要把 `SMSYNC_MCP_TOKEN` 放到它们能读到的地方（Linux 如 `~/.config/environment.d/`，macOS 用 `launchctl setenv`）。
- 已停止服务、因此不支持的：iFlow CLI（2026 年 4 月停服，迁往 Qoder）、Roo Code（2026 年 5 月停服）、Continue。TRAE CLI 的远程 MCP 配置项尚无文档。

各 Agent 的路径和格式已于 2026 年 12 月对照官方文档或源码核实。Agent 更新很快，如果某个路径变了，用 `smsync clients write --dry-run` 查看涉及的文件，欢迎提 issue 或 PR。

## 安装

```bash
uv tool install smsync          # 或 pipx install smsync
uv tool install git+https://github.com/rexding97/smsync   # 最新开发版
```

也可以直接对你的 Agent 说：“读一下 https://github.com/rexding97/smsync/blob/main/skills/smsync/SKILL.md ，帮我装好 smsync”。

给 Agent 装上 smsync skill（它知道怎么安装和使用 SMsync）：

```bash
/plugin install smsync --marketplace rexding97/smsync   # Claude Code（2.1.275+）
# 或：/plugin marketplace add rexding97/smsync，再 /plugin install smsync@smsync
npx skills add rexding97/smsync                         # 任意 Agent，经 skills.sh
```

## 快速开始

```bash
smsync init                                    # 本地模式，生成 ~/.config/smsync/config.toml
smsync import skills --dry-run                 # 先看会收拢哪些 skill、哪些有冲突
smsync import skills                           # 每个 skill 只留一份，放进 common 分组
smsync import mcp                              # 把各 Agent 配置里的 MCP server 迁过来
smsync sync                                    # 更新所有视图
smsync service install                         # 后台同步 + MCP 网关
smsync clients write --user                    # 每个 Agent 写一个 `smsync` MCP 条目（先询问）
smsync skill install                           # 可选：安装 smsync 自己的 skill
```

用 `smsync import mcp --dry-run` 查看来源，加 `--keep` 可保留原条目。导入期间改动过的条目会留在客户端，命令返回 2。先对比客户端最新设置与已导入的副本，再决定如何同步。

### Skill

```bash
smsync skill add anthropics/skills@skill-creator   # 也可给 skills.sh / GitHub URL；--group G
smsync skill list                              # 分组、视图、off=、source=
smsync skill check                             # 上游有没有新 commit
smsync skill update [NAME] [--force]           # 本地改过的不会被悄悄覆盖
smsync skill off NAME [--project]              # 在视图里隐藏，仓库里保留
smsync group create ml && smsync skill groups NAME --add ml
smsync group off ml                            # 在个人视图里隐藏整个分组
```

### MCP server 与网关

```bash
smsync mcp add fetch -- uvx mcp-server-fetch   # stdio server，放进第一个分组
smsync mcp add docs --url https://example.com/mcp --group ml
smsync mcp list
smsync mcp tools common                        # 启动分组的 server 并列出工具
smsync group bind ml fetch                     # 一个 server 可以属于多个分组
smsync group bind ml fetch --tools fetch       # 工具白名单
```

server 存在 `~/.config/smsync/mcp.json`（权限 600，格式与 MCPHub 一致，每次修改前备份；`${VAR}` 从环境变量展开）。
后台服务在 `http://127.0.0.1:27027/mcp/<分组>` 提供各分组。网关只监听 127.0.0.1，校验 `Host`/`Origin`，
默认不需要 token（`[mcp]` 下设 `local_token = true` 可开启）。端口用 `port = ...` 修改；端口被占用时直接报错，不会自动换端口。
不想依赖后台服务的 Agent 可以用 `smsync mcp serve 分组`（stdio）。

用 `smsync mcp tools 分组` 检查工具。两个工具对外同名时，网关会隐藏冲突项并拒绝调用。同一网关进程里，某个上游离线或超时后，已知的重名仍会被拦截。可重命名其中一个服务或收窄工具列表。
`curl http://127.0.0.1:27027/healthz` 显示调用、错误和活跃请求数。修改过端口时使用实际端口。

### 多台电脑：连接 MCPHub

```bash
smsync hub connect https://mcphub.example.com --dry-run   # 先看会迁移什么
smsync hub connect https://mcphub.example.com             # 只问一次密码
```

`hub connect` 会登录（创建本机专用 key，不保存密码）、在 Hub 上创建分组、上传 skill（Hub 上已有不同版本时询问，或用
`--prefer local|hub`，落选的版本会备份），并列出将要共享的 MCP server。默认 HTTP server 共享、stdio server 留在本机
（`--share NAME`、`--keep-local NAME`、`--share-all`）。之后网关进入**混合模式**：同一个 `smsync` 条目里既有分组在 Hub 上的
server，也有留在本机的 server。Hub 上的 skill 修改也有版本历史（`smsync history NAME --hub`、`smsync restore NAME REV --hub`）。

历史记录会显示内容版本的前 12 位。要恢复到第 6 版，可执行
`smsync restore NAME 6 --hub --expected-version 当前版本前缀`，前缀取自标记为 `current` 的那一行。
省略该选项时，命令也会把恢复前读取的完整版本发给 Hub。遇到并发修改时会停止，需重新核对历史。

其他电脑：`smsync init --hub URL && smsync login && smsync sync`。

连接预演可能登录 Hub 读取清单，但不会创建机器密钥。交互时跳过的冲突会持续暂停，重启后仍然有效。先对比两份文件，再用
`smsync sync --dry-run --resume NAME` 确认方向。首次同步时 Hub 版本可能替换本地版本。

连接和断开前都会逐组列出同一服务的工具差异。未处理的工具冲突会返回 3，即使加了 `--yes` 也会暂停。
`--prefer-tools hub` 保留 Hub 清单，`--prefer-tools local` 保留本机清单。连接时选择本机清单会更新共享分组，影响其他电脑。`--prefer` 单独处理技能内容。

先用 `smsync hub disconnect --dry-run` 检查分组、服务配置和文件，再用 `smsync hub disconnect --yes` 复制到本地并切换模式。
如果 Hub 隐藏了请求头、环境变量或其他必要配置，预演和实际迁移都会停止。此时请保持 Hub 模式。
MCPHub v1.4.3 的 Route 服务也需要保留在 Hub 上。HTTP 客户端可在每次工具调用中通过 `X-MCP-Route` 指定路由成员，混合网关会将它转发给 Hub。
加 `--revoke` 会在切换成功后撤销本机的 Hub 密钥。迁移中断时用 `smsync status --json` 查看进度，再用相同地址和选项重跑原命令。
在后端切换前，也可以用 `smsync hub cancel --dry-run` 离线核验备份，确认后用 `smsync hub cancel --yes` 恢复本地文件。Hub 上已完成的操作会保留。
详见[迁移和恢复](docs/sync-safety.zh-CN.md#后端迁移中断)。

如果希望 Agent 直接连 Hub、不经过本地网关：在 `[mcp]` 下设 `gateway = false`，再执行
`smsync key ensure`（分组级 key 写入 `~/.config/smsync/env`）、`echo 'eval "$(smsync env)"' >> ~/.bashrc`、`smsync clients write --user`。

### 接入一个项目

```bash
cd my-project
smsync project init --group my-project --group ml   # groups = ["my-project", "ml"]
smsync clients write --project                 # 只写条目，不含密钥
smsync sync --project
git add smsync.toml .agents .claude .mcp.json .kimi-code/mcp.json opencode.json .codex/config.toml
```

Codex 只有在项目被信任后才读取项目里的 `.codex/config.toml`（第一次在项目里运行 Codex 时会询问）。

其他电脑 clone 之后执行 `smsync project add`（连了 Hub 的再加 `smsync key ensure`）。

分组是共享的：绑定 server 或收紧工具白名单会影响所有使用该分组的视图、Agent（连了 Hub 还有其他电脑）。
在 Hub 上，SMsync 创建的分组默认 `skillsDelivery = "off"`（skill 以文件方式同步）。

## 工作方式

本地模式下中央仓库就是唯一来源，分组归属记录在 `~/.local/share/smsync/state/local-registry.json`（分组和 server 在 `mcp.json`）。
连接 Hub 后，分组归属以 Hub 为准，中央仓库与 Hub 同步。每一轮同步分三步：

1. **视图 → 中央仓库**：把视图里的修改收进中央仓库（软链接视图改的本来就是中央仓库里的文件；副本视图和自己上次同步时的状态比对）。
   - 视图里新建的 skill 会移进中央仓库，并发布到这个视图的**主分组**（`groups` 里的第一个）。
   - 视图里删除的 skill：如果它是从主分组来的，就把它从主分组移出；如果只来自共享分组，会被恢复回来（想在这个视图里隐藏它，就加到 `exclude`）。
2. **中央仓库 ↔ Hub**（仅 Hub 模式）：逐个 skill 三方比对。
3. **中央仓库 → 视图**：每个视图只显示属于它那些分组的 skill。个人视图默认用软链接；项目视图固定用真实副本，方便提交到 git。

| 情况 | 动作 |
| --- | --- |
| 本地 = Hub | 不动 |
| 只有 Hub 改了 | 下载 |
| 只有本地改了 | 内容稳定一轮后上传 |
| 两边都改了 | 保留本地并上传，Hub 旧版备份 |
| 首次接触且内容不同 | 以 Hub 为准，本地旧版备份 |
| 视图里新建 | 上传并发布到视图的主分组 |
| 你的某个分组里新增 | 下载，出现在所有包含这个分组的视图里 |
| 视图里删除 | 从视图的主分组移出；没有其他分组时才真正删除 |
| 在 Hub 上移出你的分组或删除 | 从中央仓库和各视图删除（先备份） |

- 一个 skill 可以同时属于多个分组，但中央仓库里只有一份，所有视图看到的内容都一样。
- `max_delete`（默认 2）限制单轮删除数量，后台服务还要求删除类操作连续两轮都出现才执行；确认要批量删除时用 `smsync sync --max-delete N`。
- 默认备份目录为 `~/.local/share/smsync/backups/`。永久删除 Hub skill 前会校验备份，缺少匹配的二进制文件时停止删除。
- 版本历史（`history = true`，需要 git）：store 是一个本地 git 仓库，每个同步周期先提交本机修改
  （`edit NAME`），再提交同步动作（`download NAME`、`upload NAME` 等），并记录主机名，只在本地不推送。
  `smsync history [NAME] [-p]` 查看历史，`smsync restore NAME REV` 把 skill 回滚到旧版本，下次同步上传到所有机器。
- 视图模式：`sync`（双向）、`pull`（只从 Hub 拉取；视图里的修改不会发布，Hub 有更新时会覆盖，先备份）、`off`。

### 预演、删除和故障恢复

先运行 `smsync sync --dry-run`。查看逐项日志，尤其是 `DELETE HUB`。这意味着非全局 skill 将退出最后一个分组，Hub 上的 skill 副本也将被永久删除。只想在当前视图隐藏时，请保留原文件并在该视图设置 `exclude = ["skill-name"]`。已有的受管链接或未修改的项目副本会退出视图，Hub 分组保持不变。

预演会读取 Hub 和本地文件，不写入同步状态，也不锁定版本。确认后用相同范围运行 `smsync sync`。自动化脚本应检查退出码，部分操作失败返回 `2`，安全检查阻止操作返回 `3`。详情见[同步与恢复指南](docs/sync-safety.zh-CN.md)。

### 中断后继续同步

用 `smsync status` 查看未完成的传输，脚本可以读取 `smsync status --json`。先运行 `smsync sync --dry-run` 查看 `RECOVER` 记录。中断后若又修改了文件，请先另存并核对[恢复方向](docs/sync-safety.zh-CN.md#同步写到一半时中断)，再决定是否使用 `--resume`。

### MCPHub 版本历史

```bash
smsync history data-pipeline --hub -n 5   # Hub 最近 5 个版本，含当前版本
smsync history data-pipeline -p           # 本地 Git 的提交和差异
```

远端查询需要该 skill 的管理权限，只读，不依赖本地 Git。Hub 的 `r8` 等编号不能用于本地 `smsync restore`。v1.4.2 支持预览不超过 512 KiB 的文本和 PNG/JPEG。上传期间远端内容变化时，服务端可拒绝覆盖，后续同步会暂停该 skill 的上传。核对两边后使用 `smsync sync --dry-run --resume NAME` 预演，确认后去掉 `--dry-run`。详见[冲突处理](docs/sync-safety.zh-CN.md#上传期间远端发生变化)。

### 更改分组

调整 skill 的分组（本地由 SMsync 管理；连接 Hub 后以 Hub 为准，网页上改也可以）：

```bash
smsync skill add owner/repo@skill --group common   # 从 GitHub/skills.sh 导入并发布到分组
smsync skill list                                  # 列出 skill、所属分组、显示它的视图
smsync skill groups data-pipeline --add ml         # 加入 ml，所有显示 ml 的视图都会出现它
smsync skill groups data-pipeline --remove common  # 移出 common
```

配置项、命令列表和限制说明见 [英文 README](README.md)。

## 许可证

MIT
