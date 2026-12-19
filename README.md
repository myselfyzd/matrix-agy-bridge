# matrix-agy-bridge

轻量级、**零第三方依赖**（纯 Python 3.10+ 标准库）的 Matrix ↔ [Google Antigravity CLI (`agy`)](https://antigravity.google) 桥接服务。

把本机已登录的 `agy` 接入你的自建 Matrix / Synapse 服务器，在手机或桌面 Element 客户端里像发消息一样随时驱动 `agy`：支持多轮会话持久化、图片/文件双向收发、安静模式输入提示、任务排队与随时 `/cancel` 中止，常驻内存仅约 25–30 MB。

## 特性

- **零外部依赖**：仅使用 Python 标准库（`asyncio` + `urllib.request`），无需安装 `pip` 依赖或编译 `libolm`，低配 VPS / 轻量服务器也能轻松常驻。
- **按房间持久化多轮上下文**：每个 Matrix 房间自动绑定一个 `agy --conversation <id>`，重启服务不丢会话，随时 `/new` 开启新对话。
- **安静模式 + Markdown 渲染**：任务执行期间仅维持 Matrix「正在输入…」指示器，不刷中间工具日志；完成后将 Markdown 转为 Matrix HTML（标题、代码块、列表、链接、加粗等）发回，超长消息自动按段落拆分。
- **多媒体双向收发**：
  - **收**：在 Element 发图片、文件、音频或视频，自动从 Synapse 下载落盘并把本地路径传给 `agy`（无扩展名时自动按 MIME 补全）。
  - **发**：`agy` 在回复末尾单起一行写 `MEDIA:/absolute/path/to/file`，桥接会自动上传为 Matrix 原生媒体消息发回房间；也支持直接发 `/send /path/to/file`。
- **顺序队列 + 即时命令**：同房间连续发消息自动排队顺序执行；控制命令（`/cancel` `/status` `/model` `/effort` `/new` `/send` `/help`）绕过队列即时响应，`/cancel` 会整组终止 `agy` 子进程树。
- **代理隔离**：Matrix 客户端连接强制绕过系统代理（直连本机回环 `127.0.0.1:8008`），可选的 `AGY_HTTP_PROXY` / `AGY_SOCKS_PROXY` 仅作用于 `agy` 子进程。
- **白名单保护**：自动接受白名单用户邀请，忽略非白名单消息和邀请。

## 前置要求

1. **Python 3.10+**
2. 已安装并完成登录验证的 **Antigravity CLI (`agy`)**
3. 一个可访问的 **Matrix / Synapse** 服务器（未开启 E2EE 加密的房间）

## 快速上手

### 1. 在 Matrix 上为机器人建号

以 Docker 部署的 Synapse 为例：

```bash
docker exec synapse register_new_matrix_user \
  -c /data/homeserver.yaml http://localhost:8008 \
  -u agy -p '<强密码>' --no-admin
```

### 2. 克隆仓库并填写配置

```bash
git clone https://github.com/myselfyzd/matrix-agy-bridge.git
cd matrix-agy-bridge
cp config.env.example config.env
chmod 600 config.env
```

编辑 `config.env`（必填项）：

```env
MATRIX_HOMESERVER=http://127.0.0.1:8008
MATRIX_USER_ID=@agy:matrix.example.com
MATRIX_PASSWORD=你的机器人密码
MATRIX_ALLOWED_USERS=@you:matrix.example.com

AGY_BIN=~/.local/bin/agy
AGY_WORKDIR=~/workspace
AGY_EXTRA_ARGS=--dangerously-skip-permissions

# 可选：仅给 agy 子进程挂代理（直连环境留空即可）
AGY_HTTP_PROXY=
AGY_SOCKS_PROXY=
```

> **安全提醒**：`--dangerously-skip-permissions` 允许 `agy` 无确认自动执行工具与命令，务必将 `MATRIX_ALLOWED_USERS` 严格限制为你本人账号；如果需要更保守的权限，可改为 `AGY_EXTRA_ARGS=--mode auto --sandbox`。

### 3. 测试运行

```bash
python3 bridge.py
```

看到 `Bridge ready: bot=@agy:...` 后，在 Element 中新建一个**未加密**私聊房间邀请 `@agy:matrix.example.com` 即可开始对话。

### 4. 配置为 systemd 用户服务（推荐）

```bash
mkdir -p ~/.config/systemd/user
cp matrix-agy-bridge.service.example ~/.config/systemd/user/matrix-agy-bridge.service
# 按实际克隆目录和 python3 路径编辑 service 文件中的路径
systemctl --user daemon-reload
systemctl --user enable --now matrix-agy-bridge
```

常用运维命令：

```bash
systemctl --user status matrix-agy-bridge
systemctl --user restart matrix-agy-bridge
journalctl --user -u matrix-agy-bridge -f
```

## 聊天内命令

| 命令 | 说明 |
|---|---|
| `/new`（或 `/reset`） | 清空当前房间绑定的 `conversation_id`，下一条消息开启新对话 |
| `/model` | 查看当前房间模型设置 |
| `/model list` | 调用 `agy models` 列出可用模型 ID |
| `/model <模型ID>` | 为当前房间指定模型（下一条消息生效） |
| `/model default` | 恢复继承 `agy` 默认模型 |
| `/effort [level\|default]` | 查看或设置思考深度（`none\|low\|medium\|high\|xhigh\|max\|default`） |
| `/cancel`（或 `/stop`） | 立即终止当前运行中的 `agy` 进程组，并清空该房间排队消息 |
| `/status` | 查看当前运行状态、排队数、对话 ID、模型、思考深度与运行时长 |
| `/send <绝对路径>` | 直接将本机指定文件或图片上传发送到当前房间 |
| `/help` | 显示命令帮助 |

## 文件结构

```text
matrix-agy-bridge/
├── bridge.py                         # 核心桥接程序（Matrix Sync + 房间队列 + agy 子进程）
├── md_render.py                      # 轻量 Markdown → Matrix Safe HTML 渲染器
├── config.env.example                # 配置文件模板
├── matrix-agy-bridge.service.example # systemd --user 服务模板
├── .gitignore
├── LICENSE
└── README.md
```

## 注意事项

- **不要开启房间端到端加密（E2EE）**：为了保持零依赖与极低内存占用，本桥接不实现 Megolm/Olm 解密。若收到 `m.room.encrypted` 事件，机器人会提示改用未加密房间。
- **防历史重放**：首次启动且本地尚无 `state.json` 时，会以 `timeout=0` 拉取一次 `/sync` 建立游标并跳过历史时间线，只处理启动后的新消息和房间邀请。
- **状态与缓存**：默认存放在 `~/.cache/matrix-agy-bridge/`（`state.json` 权限为 `600`，`inbound/` 超过 7 天的附件自动清理）。

## License

[MIT](LICENSE)
