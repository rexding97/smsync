# smsync

**S**kill & **M**CP **sync**：以自建的 [MCPHub](https://github.com/samanhappy/mcphub) 为中心，
在多台电脑、多个项目之间同步 AI Agent 的 skill 和 MCP 客户端配置。

[English](README.md)

```
                 MCPHub 分组（分组归属以 Hub 为准）
          common        ml          proj-a          proj-b
            │            │            │               │
            └────────────┴─────┬──────┴───────────────┘
                  本地中央仓库（每个 skill 只存一份）
                  ~/.local/share/smsync/store/<skill>/
            ┌──────────────────┼───────────────────────────┐
   ~/.agents/skills     proj-a/.agents/skills       proj-b/.agents/skills
   视图：[common]       视图：[proj-a, ml]           视图：[proj-b, ml]
   软链接               真实副本（提交到 git）       真实副本（提交到 git）

 Claude Code / Codex / Cursor / Copilot / ... ──> /mcp/<分组>（从 $SMSYNC_MCP_TOKEN 读取分组级 key）
```

## 特性

- **Hub 分组投影成本地视图**：本地有一个中央仓库，存放你用到的所有分组里的 skill，每个只存一份；每个 skill 目录都是一个“视图”，显示若干分组的 skill。比如个人目录 `~/.agents/skills` 显示 `common`，某个项目显示自己的分组再加一个共享的 `ml` 分组。分组归属在 Hub 上管理（网页或 `smsync skill groups`），各视图自动跟随。
- **在哪改都行**：在任何一个视图里改 skill，都会同步到中央仓库、Hub，以及所有显示这个 skill 的视图和电脑。三方比对（本地 / Hub / 上次同步基线），冲突自动备份，防批量误删。
- **按项目管理 skill 和 MCP**：项目根目录一个 `smsync.toml` 列出项目用的分组；项目 skill 以真实文件放在 `.agents/skills`，随代码提交。
- **支持 30 多个 Agent**：Claude Code、Codex、Cursor、Copilot、Gemini CLI、Kimi Code、OpenCode、Qwen Code、Kiro、CodeBuddy、Trae、Qoder 等，见[支持的 Agent](#支持的-agent)。
- **客户端配置不含密钥**：为每个 Agent 生成指向分组的 MCP 配置，key 从环境变量读取，文件可以放心提交。
- **每台电脑一个 key，不保存密码**：`smsync login` 用一次密码换取本机专用的 Hub key。
- **后台服务**：Linux 用 systemd，macOS 用 launchd。
- **对 Agent 友好**：自带 skill（`skills/smsync/SKILL.md`），让 AI 照着就能帮你装好、用好。
- 零运行时依赖，Python ≥ 3.11。

## 项目定位：过渡方案

写 smsync 是因为目前各 Agent 对 MCP 级别的 skill 支持还不完善：Hub 虽然能托管 skill，但 Agent 仍然主要从本地目录读取 skill，通过 MCP 下发 skill 的支持既不完整，用起来也有不少瑕疵。smsync 把 Hub 上的 skill 同步到本地目录，补上这个缺口。

等 Agent 对 MCP 级别的 skill 支持完善后，本项目即停止更新。已发布的版本仍可继续使用，但之后不再开发新功能，也不再修复问题。

## 支持的 Agent

smsync 会自动检测本机装了哪些 Agent，依据是 `PATH` 里的命令，或只有该 Agent 才会创建的文件。`smsync agents --detect` 会列出检测结果和依据。`~/.config/smsync/config.toml` 里的 `agents = "auto"`（新配置的默认值）表示跟随检测结果：

- **skill 链接自动建**：新装了某个 Agent，后台服务下一轮就把 skill 链接进它自己的目录（只针对不读 `~/.agents/skills` 的 Agent）。
- **MCP 配置不自动写**：运行 `smsync clients write --user` 时，先列出要为检测到的 Agent 改哪些文件，确认后才写（`--yes` 跳过确认）。后台服务检测到新 Agent 时只在日志里提示。

检测可能漏掉（比如没装命令的 IDE），也可能检测到你已经不用的。这时可以自己列，或在检测结果上追加：`agents = ["auto", "trae"]`、`agents = ["claude", "codex"]`。项目在 `smsync.toml` 的 `[clients]` 下列出用到的 Agent（决定项目 MCP 配置和项目 skill 链接）。`smsync agents` 会打印下表在本机对应的路径。

- **Skill**：绝大多数 Agent 都读跨 Agent 通用目录 `~/.agents/skills` 和 `<项目>/.agents/skills`，这正是 smsync 的视图目录，不用额外处理；其余 Agent，smsync 会把每个 skill 软链接到它自己的目录（表中“链接”）。
- **MCP**：配置指向 `<hub>/mcp/<分组>`，key 一律通过 `$SMSYNC_MCP_TOKEN` 按各 Agent 自己的语法引用（`${VAR}`、`${env:VAR}`、`{env:VAR}`、`bearer_token_env_var` 等）。JSON、TOML 文件直接修改（只改 smsync 自己的条目，其他内容和注释保留）；YAML 或 TOML 数组格式的文件，smsync 打印一段配置让你粘贴（表中“片段”）。MCP 配置无法从环境变量读取 key 的 Agent 不写 MCP：smsync 绝不把 key 写进文件。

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

## 快速开始

```bash
smsync init --hub https://mcphub.example.com   # 生成 ~/.config/smsync/config.toml
smsync login                                   # 创建本机 Hub key，不保存密码
smsync group create common                     # 分组不存在时
smsync sync --dry-run                          # 先看计划
smsync sync
smsync service install                         # 后台常驻
smsync skill install                           # 可选：安装 smsync 自己的 skill
```

客户端访问 MCP（key 只授权你的视图用到的分组；首次 `key ensure` 之后，注册或移除项目时，后台服务会自动扩大或收窄授权）：

```bash
smsync key ensure                              # 分组级 key -> ~/.config/smsync/env（600）
echo 'eval "$(smsync env)"' >> ~/.bashrc
smsync clients write --user                    # 可选：写入三个客户端的用户级配置
```

接入一个项目：

```bash
cd my-project
smsync project init --group my-project --group ml   # groups = ["my-project", "ml"]
smsync key ensure
smsync clients write --project
smsync sync --project
git add smsync.toml .agents .claude .mcp.json .kimi-code/mcp.json opencode.json .codex/config.toml
```

Codex 只有在项目被信任后才读取项目里的 `.codex/config.toml`（第一次在项目里运行 Codex 时会询问）。

其他电脑 clone 之后执行 `smsync project add && smsync key ensure` 即可。

## 工作方式

每一轮同步分三步：

1. **视图 → 中央仓库**：把视图里的修改收进中央仓库（软链接视图改的本来就是中央仓库里的文件；副本视图和自己上次同步时的状态比对）。
   - 视图里新建的 skill 会移进中央仓库，并发布到这个视图的**主分组**（`groups` 里的第一个）。
   - 视图里删除的 skill：如果它是从主分组来的，就把它从主分组移出；如果只来自共享分组，会被恢复回来（想在这个视图里隐藏它，就加到 `exclude`）。
2. **中央仓库 ↔ Hub**：逐个 skill 三方比对。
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

调整 skill 的分组（以 Hub 为准，网页上改也可以）：

```bash
smsync skill list                                  # 列出 skill、所属分组、显示它的视图
smsync skill groups data-pipeline --add ml         # 加入 ml，所有显示 ml 的视图都会出现它
smsync skill groups data-pipeline --remove common  # 移出 common
```

配置项、命令列表和限制说明见 [英文 README](README.md)。

## 许可证

MIT
