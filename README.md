# Remote SSH — Claude Code Skill

让 Claude Code 通过 SSH 连接远程服务器，执行命令、读写文件、操作 Docker 容器。

## 这是什么

这是一个 Claude Code 的 Skill，让 AI 助手能够：

- 通过 SSH 密码或密钥连接远程服务器
- 查看/搜索/编辑远程文件（带行号 read、grep、glob、edit）
- 上传/下载文件或整个目录
- 在 Docker 容器内执行操作
- 支持 frp STCP 隧道（适用于 NAT/防火墙后面的服务器）
- 多线路 fallback 自动切换

## 安装

1. 将此文件夹复制到 `~/.claude/skills/remote-ssh/`

2. 安装 Python 依赖：

```bash
pip install paramiko pyyaml
```

3. 编辑 `servers.yaml`，添加你的服务器信息（参见文件中注释示例）

## 服务器配置

编辑 `servers.yaml`，支持以下配置项：

| 配置项 | 必需 | 说明 |
|--------|------|------|
| `host` | 是 | SSH 主机 IP 或域名 |
| `port` | 是 | SSH 端口 |
| `user` | 是 | SSH 用户名 |
| `password` | 否 | SSH 密码（与 `key_file` 二选一） |
| `key_file` | 否 | SSH 私钥路径（与 `password` 二选一） |
| `connection_type` | 否 | 设为 `frp_stcp` 启用 frp 隧道 |
| `frp_config` | frp 必需 | frpc visitor 配置文件路径 |
| `frpc_bin` | frp 必需 | frpc 可执行文件路径 |
| `docker` | 否 | 设为 `true` 启用 Docker 操作命令 |
| `fallback` | 否 | 备用服务器名，主线路失败时自动切换 |
| `sftp_home_map` | 否 | SFTP 用户目录映射（某些 NAS 需要） |

## 用法

```bash
# 列出所有服务器
python3 scripts/remote_tools.py list-servers

# 执行远程命令
python3 scripts/remote_tools.py --server myserver bash ls -la

# 读取远程文件
python3 scripts/remote_tools.py read /etc/hosts

# 搜索远程文件内容
python3 scripts/remote_tools.py grep "ERROR" --path /var/log --type log

# 编辑远程文件
python3 scripts/remote_tools.py edit /etc/config.yaml \
  --old "debug: false" --new "debug: true"

# 上传/下载
python3 scripts/remote_tools.py upload ./data.csv /home/user/data.csv
python3 scripts/remote_tools.py download /home/user/result.csv ./result.csv

# Docker 操作（需 docker: true）
python3 scripts/remote_tools.py --server mycloud docker ps
python3 scripts/remote_tools.py docker-bash myapp node --version
```

## 环境变量

可用环境变量覆盖服务器配置：

- `NAS_HOST` — SSH 主机
- `NAS_PORT` — SSH 端口
- `NAS_USER` — SSH 用户名
- `NAS_PASSWORD` — SSH 密码

## 文件结构

```
remote-ssh/
├── SKILL.md                  # Skill 定义文件
├── servers.yaml              # 服务器配置（需自行编辑）
├── README.md                 # 本文件
└── scripts/
    └── remote_tools.py       # 核心工具脚本
```

## 依赖

- Python 3.7+
- paramiko
- pyyaml

## 安全提醒

- `servers.yaml` 包含服务器密码，请勿分享或提交到公开仓库
- 建议将 `servers.yaml` 加入 `.gitignore`
- 优先使用 SSH 密钥认证代替密码
