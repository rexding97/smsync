# smsync

**S**kill & **M**CP **sync**：以自建的 [MCPHub](https://github.com/samanhappy/mcphub) 为中心，
在多台电脑、多个项目之间同步 AI Agent 的 skill 和 MCP 客户端配置。

[English](README.md)

```
 笔记本                          MCPHub                         工作站
 ~/.agents/skills  <──同步──>  分组 common      <──同步──>  ~/.agents/skills
 项目/.agents/skills <─同步─>  分组 annoforge   <─同步─>  项目/.agents/skills
                                  │  + MCP 服务器
 Claude Code / Kimi Code /  ──>  /mcp/<分组>（从 $SMSYNC_MCP_TOKEN 读取分组级 key）
 OpenCode
```

## 特性

- **skill 双向同步**：本地目录 ↔ MCPHub 分组，三方比对（本地 / Hub / 上次同步基线），冲突自动备份，防批量误删。
- **按项目管理 skill 和 MCP**：项目根目录一个 `smsync.toml` 指定对应分组；项目 skill 放在 `.agents/skills` 并随代码提交。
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

客户端访问 MCP：

```bash
smsync key ensure                              # 分组级 key -> ~/.config/smsync/env（600）
echo 'eval "$(smsync env)"' >> ~/.bashrc
smsync clients write --user                    # 可选：写入三个客户端的用户级配置
```

接入一个项目：

```bash
cd my-project
smsync project init --group my-project
smsync key ensure
smsync clients write --project
smsync sync --project
git add smsync.toml .agents .claude .mcp.json .kimi-code/mcp.json opencode.json
```

其他电脑 clone 之后执行 `smsync project add && smsync key ensure` 即可。

## 同步规则

| 情况 | 动作 |
| --- | --- |
| 本地 = Hub | 不动 |
| 只有 Hub 改了 | 下载 |
| 只有本地改了 | 内容稳定一轮后上传 |
| 两边都改了 | 保留本地并上传，Hub 旧版备份 |
| 首次接触且内容不同 | 以 Hub 为准，本地旧版备份 |
| 本地新建 | 上传并发布到分组 |
| 分组里新增 | 下载 |
| 本地删除 | 从该分组移出；没有其他分组时才真正删除 |
| 在 Hub 上移出分组或删除 | 本地删除（先备份） |

- 一个 skill 可以同时属于多个分组（如 `common` 和某个项目），从任何一处修改都会同步到所有地方。
- `max_delete`（默认 2）限制单轮删除数量，防止误删；确认要批量删除时用 `smsync sync --max-delete N`。
- 所有被覆盖或删除的版本都备份在 `~/.local/share/smsync/backups/`。
- 每个目标可选模式：`sync`、`pull`（只拉）、`push`（只推）、`off`。

配置项、命令列表和限制说明见 [英文 README](README.md)。

## 许可证

MIT
