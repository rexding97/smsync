# SMsync 本地优先设计稿（草案）

> 状态：讨论稿，2026-12-17；2026-12-18 定了 §8 的 1–3 项。定稿后再拆分到 `design.md`（英文）和 README。
> 命名：产品名写作 **SMsync**；命令、包名、路径、skill 名保持小写 `smsync`。

## 1. 定位

**SMsync 是 MCPHub 的本地伴侣：单机开箱即用，连上 MCPHub 就变多设备。**

- 单机：一个工具把本机所有 agent 的 skill 和 MCP 收拢到一处，按分组管理，在哪改都同步，改坏能回滚。
- 多设备/团队：`smsync hub connect`，分组、skill、共享 MCP server 推到 MCPHub，其他机器接入即同步。

英文一句话：*Local-first skills & MCP manager for every AI agent — connect MCPHub when you need more than one machine.*

### 1.1 与同类工具的区别（竞品调研 2026-12）

单项能力别人都有：收拢/去重（Skills Manager、agent-sync）、开关（Skills Manager）、来源与更新（skills.sh CLI 的 `skills-lock.json`）、MCP 配置分发（rulesync、ruler、agent-sync）、本地 MCP 网关（1MCP、MetaMCP、Docker MCP Gateway）。

SMsync 的差异在**组合**：

1. skill 与 MCP 一个工具、一套分组；
2. **双向**同步加安全网：任意 agent 目录里的修改回流；三方比对、防抖、备份、删除限额、history/restore；
3. 一份 store 投影多个视图（个人 / 各项目），项目 skill 以真实文件随代码提交；
4. 平滑升级到 MCPHub（多设备、团队、Web 界面、权限），本地配置格式就是 MCPHub 的子集。

不拼 agent 数量（我们 33 个，别家声称约 78），强调"每个路径都对照官方文档核实"。

### 1.2 不做（这些是"连 MCPHub"的理由）

Web 界面、多用户与权限、OAuth、工具白名单、智能路由/向量检索、市场、事件。本地版的界面 = CLI + SMsync 自带的 skill（让 agent 操作它）。

## 2. 总体架构

```
agents (30+) ──每个 agent 一条配置──> http://127.0.0.1:<port>/mcp/<group>   (smsync daemon)
                                        │        或 stdio: smsync mcp serve <group>
                 ┌──────────────────────┼─────────────────────────┐
           本机 server（localOnly）   共享 server              Hub 组（connect 后的上游）
                 └── ~/.config/smsync/mcp.json（MCPHub mcpServers + groups 子集）──┘

skill:  agent 目录 ⇄ 视图 ⇄ store（每个 skill 一份）⇄ Backend
                                                     ├─ LocalBackend（默认，单机）
                                                     └─ HubBackend（connect 后，即现有 hub.py）
```

核心原则：**同一套命令在两种后端下行为一致**（`group create/list`、`skill groups`、`skill list`、`history` …），用户换后端不用重新学。

## 3. 后端抽象：LocalBackend

同步引擎（`sync.py` / `store.py` / `views.py`）只通过以下方法访问 Hub，抽成 `Backend` 协议：

| 方法 | HubBackend | LocalBackend |
|---|---|---|
| `list_skills()` → `[{id,name,groupIds,files:[{path,digest}]}]` | `GET /api/skills` | 扫描 store 目录现算 sha256；分组取自本地注册表 |
| `get_file(id, path)` | `GET .../file` | 读 store 文件 |
| `upload_skill(name, files)` | multipart 上传 | 无需拷贝（文件已在 store），只登记 id |
| `set_publication(skill, groupIds=…)` | `PUT /api/skills/:id` | 改本地注册表 |
| `delete_skill(id)` | `DELETE` | 从注册表删除 |
| `list_groups / create_group / update_group` | `/api/groups` | 本地注册表 |
| `list_servers` | `/api/servers` | 读 `mcp.json` |

**关键决定：store 本身就是本地"Hub"的内容，不再存第二份。** 由于 LocalBackend 报告的内容就是 store 的内容，三方比对永远落在 `S == H → 记录 base`，所以合并逻辑不用改；新建、发布、移出分组、删除仍走现有的 intent 流程，备份、删除限额、history 全部复用。

本地注册表：`~/.local/share/smsync/state/local-registry.json`（工具维护，不手改）

```json
{
  "groups": [{"id": "uuid", "name": "common", "description": "", "instructions": null}],
  "skills": {"grilling": {"id": "uuid", "groupIds": ["…"]}}
}
```

配置（`config.toml`）新增：

```toml
backend = "local"          # local | hub；init 默认 local，hub connect 后改为 hub
# hub_url 仅 backend = "hub" 时需要
```

待验证：view 的 copy 模式 ingest 写 store 后，同一轮里 LocalBackend 是否需要重新扫描（倾向：`cycle()` 已在有动作后重拉一次 `list_skills`，足够）。

## 4. 本地 skill 四项能力

### 4.1 一键收拢：`smsync import skills`

痛点实例：2026-12-15 本机手工合并过 `kimi-*`、`opencode-*`、`agents-*` 多份同名副本。

1. 扫描：`~/.agents/skills` + 所有已检测 agent 的 skill 目录 + 已知的历史目录（`~/.codex/skills`、`~/.kimi-code/skills`、`~/.config/opencode/skills` 等，表放在 `agents.py`）。跳过指向 store 的软链。
2. 按名字归并：内容相同 → 一份；内容不同 → 取最新修改的为准，其余进 `backups/` 并在结果里列出（`--prefer <agent>` 可指定以谁为准）。
3. 移入 store，发布到主分组；原位置：读 `~/.agents/skills` 的 agent 删掉重复副本（先备份），其余换成软链。
4. 读取 skills.sh 的 `skills-lock.json`（若存在），把来源与 commit 写入来源记录（见 4.3）。
5. 默认先打印计划，`--yes` 执行。非 SMsync 写入的条目标为"外部"，不动（借鉴 agent-sync）。

### 4.2 本地分组与按需开关

- `smsync group create/list/delete`、`smsync skill groups NAME --add/--remove`：LocalBackend 下照常工作。
- 视图新增 `disabled_groups = ["work"]`：分组仍在 store（不删、不重下载），只是不出现在该视图。
  - `smsync group off work [--project]` / `smsync group on work`
  - 用途：按场景/项目开关，顺带省 agent 上下文（每个 skill 描述都占 token）。

### 4.3 来源追踪与更新

- `~/.local/share/smsync/state/sources.json`：`{name: {source: "github:owner/repo@path", commit, base_digest}}`。
- 来源写入时机：`skill add`、`import`（读 `skills-lock.json`）、手动 `smsync skill source NAME <url>`。
- `smsync skill check`：比较上游最新 commit；`smsync skill update [NAME]`：三方比对（来源 base / 本地 / 上游），本地没改 → 直接更新；本地改过 → 生成冲突备份并提示，不静默覆盖。
- Hub 模式：`skill add` 走 MCPHub 远程导入（0.5.0 已有），来源记录照写，更新仍由 SMsync 发起。

### 4.4 停用不删除

- `smsync skill off NAME [--project]` / `smsync skill on NAME`：写入视图的 `exclude`（已有机制），命令只是快捷方式。
- `smsync skill list` 标出 off 状态。

## 5. 本地 MCP 统一入口

### 5.1 配置：MCPHub 子集

`~/.config/smsync/mcp.json`（600，允许明文密钥）：

```json
{
  "mcpServers": {
    "github":     {"type": "streamable-http", "url": "https://api.githubcopilot.com/mcp/", "headers": {"Authorization": "Bearer ghp_…"}},
    "filesystem": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "~/work"]}
  },
  "groups": [
    {"name": "common", "servers": [{"name": "github"}, {"name": "filesystem"}]}
  ],
  "smsync": {"localOnly": ["filesystem"]}
}
```

- 字段与 MCPHub `mcp_settings.json` 的 `mcpServers` / `groups` 一致，connect 时直接调 API 推送。
- SMsync 自己的扩展放 `smsync` 键下，不往 server 条目里塞未知字段（待验证 MCPHub 对未知字段的容忍度后再定）。
- 命令：`smsync mcp add/remove/list`、`smsync group bind/unbind`（0.5.0 已有，LocalBackend 下改本地文件）。
- `smsync import mcp`：从各 agent 已有配置（大多是 `mcpServers` 格式）收集、去重，写进 `mcp.json`，之后把各 agent 里的这些条目替换成一条 SMsync 入口（先备份，默认先看计划）。

### 5.2 入口：daemon 内置 HTTP，stdio 兜底

- 已有 daemon 顺带监听 `127.0.0.1:<port>`，路径与 Hub 一致：`/mcp/<group>`。
  - agent 配置形状与现在 Hub 模式相同（URL），30+ agent 的写法全部复用；本地无 key 时去掉 Authorization 头（`entry_for` 支持 `env_var=None`）。
  - 一套 server 进程被所有 agent 会话共用。
- `smsync mcp serve <group>`：stdio 版本，同一核心，给不开 daemon 的场景。
- 端口：公开默认值待定（避开常见端口）；本机按登记规则用 50008，并更新 `~/software/SERVICES.md`。

### 5.3 协议实现（标准库，零依赖）

- 支持：`initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`、`notifications/tools/list_changed`。第一版不转发 resources/prompts/sampling/elicitation。
- HTTP 侧：streamable HTTP 的无状态 JSON 响应模式（不需要 SSE）。
- 工具命名：`<server>-<tool>`，与 MCPHub 默认 `nameSeparator = "-"` 一致 → **connect 前后工具名不变，agent 的权限规则不用改**。
- 上游：
  - stdio：首次使用时启动，常驻复用，崩溃自动重启（带退避），空闲 N 分钟关闭；
  - streamable HTTP：POST，兼容 JSON 与 SSE 响应；带 `Mcp-Session-Id` 会话保持，断开自动重连。**与 stdio 同在第一版（0.7）**，混合模式的 Hub 上游也复用它。
- 安全：只监听回环；校验 `Host` 为 `127.0.0.1/localhost`，有 `Origin` 头则拒绝（防 DNS rebinding，MCP 规范要求）。**默认不要 token**（已定）；`[mcp] local_token = true` 可开启，此时 agent 配置回到环境变量引用写法。

### 5.4 agent 覆盖面的意外收获

Trae、Qoder、Antigravity、Junie、OpenHands 现在因"header 不能读环境变量"不写 MCP。本地无 key 的入口不需要环境变量，这些 agent 只要支持 HTTP（或 stdio）MCP 就能接上 —— 需逐个核实后在 `agents.py` 补上。

## 6. 连接 MCPHub：`smsync hub connect <url>`

1. `login`（沿用一次性密码换本机 key）。
2. 分组映射：本地分组在 Hub 上不存在则创建（`skillsDelivery = off`）。
3. skill：本地有、Hub 没有 → 上传并发布；两边同名且内容不同 → **不套用现有"首次接触 Hub 优先"规则**，而是列出冲突让用户选（`--prefer local|hub`），落选方备份。
4. MCP server：非 `localOnly` 的推到 Hub 并绑定分组；推送前列出将上传的密钥字段，确认后执行。
5. 切换：`backend = "hub"`；本地入口进入**混合模式（默认，已定）**：本机 `localOnly` server + Hub 组作为上游，agent 配置不变。
   - 备选"迁移模式"：agent 直接改连 Hub URL（等于现有行为），本机专属 server 失效。
6. `smsync hub disconnect`：把 Hub 当前状态拉回本地注册表和 `mcp.json`，`backend = "local"`，继续单机工作。

其他机器：`smsync init --hub <url>` 即现有流程；它们拿到的是共享 server，本机专属的不会出现。

跨机 stdio server 的坑：同一 `command` 别的机器可能没有。共享 server 若为 stdio，优先由 Hub 运行；本地入口不在别的机器上启动 Hub 推下来的 stdio 定义。

## 7. 分阶段

| 版本 | 内容 |
|---|---|
| 0.5.0 | 提交现有改动（group bind/unbind、skill add、skillsDelivery 默认 off）；README 改名 SMsync、重写"过渡方案"一节 |
| 0.6 | `Backend` 抽象 + LocalBackend + `init --local`；skill 四项：import、本地分组与开关、来源与更新、off/on |
| 0.7 | 本地 MCP：`mcp.json`、`import mcp`、daemon HTTP 入口 + `mcp serve`、stdio 与 HTTP 上游；`clients write` 支持本地入口 |
| 0.8 | `hub connect/disconnect`、混合模式（Hub 组作为 HTTP 上游）；`history/restore` 优先用 MCPHub 修订记录（#1832/#1833） |
| 宣传 | `.claude-plugin/marketplace.json`、skills.sh（`npx skills add rexding97/smsync`）、MCPHub 上游文档 PR、awesome 列表 |

## 8. 决定记录

已定（2026-12-18）：

- 第一版 MCP 上游 stdio 与 HTTP 一起做（0.7）。
- 连接 Hub 后默认混合模式。
- 本地入口默认不要 token，可选开启。

再定（2026-12-18）：

- `mcp.json` 放 `~/.config/smsync/mcp.json`（600，不进 store 的 git 历史）；每次经 `mcp add/remove`、`import mcp` 修改前在 `backups/` 留副本。项目 `smsync.toml` 只引用分组，不放 server 定义；项目专用 server 定义在用户 `mcp.json` 并绑定到项目分组。（以后可选：项目内不含密钥的 `.smsync/mcp.json`，第一版不做。）
- 公开默认端口：32768 以下的不常见数字（避开 Linux 32768–60999、macOS 49152–65535 的临时端口范围，也避开 MCPHub 3000、1MCP 3050），实现时查 IANA 注册表核实后定。端口占用时报错并提示改 `[mcp] port` 后重跑 `clients write`，不自动换端口。本机配置为 50008 并登记 `SERVICES.md`。
- `import` 冲突（同名不同内容）：不按修改时间自动选（复制、clone、解压会重置 mtime）。终端交互时逐个列出来源 agent、修改时间、差异文件让用户选；非交互时跳过并原地保留、在结果中列出，`--prefer newest|<agent>` 统一处理。落选版本先依次提交进 store 的 git 历史、最后提交选中版本，事后可 `smsync history` / `smsync restore` 换回。

当前无待决问题。
