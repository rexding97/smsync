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

 Claude Code / Kimi Code / OpenCode ──> /mcp/<分组>（从 $SMSYNC_MCP_TOKEN 读取分组级 key）
```

## 特性

- **Hub 分组投影成本地视图**：本地有一个中央仓库，存放你用到的所有分组里的 skill，每个只存一份；每个 skill 目录都是一个“视图”，显示若干分组的 skill。比如个人目录 `~/.agents/skills` 显示 `common`，某个项目显示自己的分组再加一个共享的 `ml` 分组。分组归属在 Hub 上管理（网页或 `smsync skill groups`），各视图自动跟随。
- **在哪改都行**：在任何一个视图里改 skill，都会同步到中央仓库、Hub，以及所有显示这个 skill 的视图和电脑。三方比对（本地 / Hub / 上次同步基线），冲突自动备份，防批量误删。
- **按项目管理 skill 和 MCP**：项目根目录一个 `smsync.toml` 列出项目用的分组；项目 skill 以真实文件放在 `.agents/skills`，随代码提交。
- **客户端配置不含密钥**：为 Claude Code（`.mcp.json`）、Kimi Code（`.kimi-code/mcp.json`）、OpenCode（`opencode.json`）生成指向分组的 MCP 配置，key 从环境变量读取，文件可以放心提交。
- **每台电脑一个 key，不保存密码**：`smsync login` 用一次密码换取本机专用的 Hub key。
- **后台服务**：Linux 用 systemd，macOS 用 launchd。
- **对 Agent 友好**：自带 skill（`skills/smsync/SKILL.md`），让 AI 照着就能帮你装好、用好。
- 零运行时依赖，Python ≥ 3.11。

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
git add smsync.toml .agents .claude .mcp.json .kimi-code/mcp.json opencode.json
```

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
- `max_delete`（默认 2）限制单轮删除数量，删除类操作还要连续两轮都出现才执行；确认要批量删除时用 `smsync sync --max-delete N`。
- 所有被覆盖或删除的版本都备份在 `~/.local/share/smsync/backups/`。
- 版本历史（`history = true`，需要 git）：store 是一个本地 git 仓库，每个同步周期先提交本机修改
  （`edit NAME`），再提交同步动作（`download NAME`、`upload NAME` 等），并记录主机名，只在本地不推送。
  `smsync history [NAME] [-p]` 查看历史，`smsync restore NAME REV` 把 skill 回滚到旧版本，下次同步上传到所有机器。
- 视图模式：`sync`（双向）、`pull`（只从 Hub 拉取；视图里的修改不会发布，Hub 有更新时会覆盖，先备份）、`off`。

调整 skill 的分组（以 Hub 为准，网页上改也可以）：

```bash
smsync skill list                                  # 列出 skill、所属分组、显示它的视图
smsync skill groups data-pipeline --add ml         # 加入 ml，所有显示 ml 的视图都会出现它
smsync skill groups data-pipeline --remove common  # 移出 common
```

配置项、命令列表和限制说明见 [英文 README](README.md)。

## 许可证

MIT
