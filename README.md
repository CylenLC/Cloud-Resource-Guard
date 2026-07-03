# Cloud Resource Guard

阿里云 OSS、ECS 与账户状态的只读采集和准入决策服务。Cloud Guard 负责
确定性的采集、归一化、策略、容量预留和审计；Hermes Agent 负责飞书交互、
自然语言解释、日报和告警编排。

MVP 是 Decision Authority，不是强制 Enforcement Gateway。调用方必须执行
`Decision`，但具备阿里云凭证的程序仍可能绕过 Guard。

## 安全边界

- 生产 API 只监听 Unix socket。
- 阿里云引导 AccessKey 或临时 STS 三元组只从环境变量、Docker secret 或
  systemd credential 读取。
- `config.yaml` 仅保存资源标识、白名单和策略阈值。
- RAM 策略只允许读取资源元数据，不允许读取对象内容或修改云资源。
- 状态缺失、过期、矛盾或数据库异常时，准入不会返回 `ALLOW`。
- Hermes 不持有阿里云 AccessKey，只能访问 Guard 的 Unix socket。
- Hermes 插件没有启动/停止 ECS、购买、充值、删除 OSS 或容量预留工具。

支持的秘密变量：

```text
ALIBABA_CLOUD_ACCESS_KEY_ID
ALIBABA_CLOUD_ACCESS_KEY_SECRET
ALIBABA_CLOUD_SECURITY_TOKEN
```

使用 systemd `LoadCredential=` 时，文件名使用上述名称的小写形式；程序会通过
`CREDENTIALS_DIRECTORY` 自动读取。

支持三种认证模式：

```text
access_key    直接使用 RAM 用户长期 AccessKey（兼容模式）
sts           使用外部签发和轮换的临时 STS 三元组
ram_role_arn  使用仅可 AssumeRole 的引导 AccessKey，自动获取并刷新 STS
```

校园服务器长期运行推荐 `ram_role_arn`。引导 RAM 用户只授予
`sts:AssumeRole`；被扮演的 `cloud-guard-readonly` 角色才持有
`deploy/ram-policy-readonly.json` 中的云资源只读权限。参考策略在
`deploy/ram-policy-assume-role.json.example` 和
`deploy/ram-role-trust-policy.json.example`。

## 本地开发

```bash
cp config.example.yaml config.yaml
# 将 collector 改为 mock，路径改到当前目录或 /tmp
uv sync --extra dev
uv run cloud-guard validate-config
uv run cloud-guard serve
```

开发时可把 `server.transport` 改为 `tcp`。生产环境保持 `unix`。

## 客户端

普通检查不会预留容量：

```python
from cloud_guard import GuardClient

guard = GuardClient()
decision = guard.check(
    "run_compute",
    instance="gpu-main",
    estimated_duration_seconds=6 * 3600,
)
if not decision.allowed:
    raise RuntimeError(decision.reason_codes)
```

可估算的 OSS 净增长必须使用预留：

```python
from cloud_guard import GuardClient

guard = GuardClient()
with guard.reserve_write(
    bucket="primary-data",
    estimated_growth_bytes=20 * 1024**3,
    idempotency_key="pipeline-run-20260701",
) as permit:
    uploaded = upload_batch()
    permit.commit(actual_growth_bytes=uploaded)
```

参数是存储净增长，不是上传流量。覆盖已有对象时，应减去旧对象大小。

## Hermes Agent

Hermes 取代项目内自建的飞书机器人和自然语言处理代码。这样 Cloud Guard
保持可测试的确定性服务，Hermes 复用其原生模型、飞书 Gateway、cron 和工具
插件能力。

项目插件位于：

```text
.hermes/plugins/cloud-resource-guard/
├── plugin.yaml
├── client.py
├── schemas.py
├── tools.py
└── skills/operations/SKILL.md
```

开发时启用项目插件。项目插件是可信代码入口，必须显式允许发现，并在 Hermes
`config.yaml` 已有的 `plugins.enabled` 列表中加入 `cloud-resource-guard`：

```bash
export HERMES_ENABLE_PROJECT_PLUGINS=1
export CLOUD_GUARD_SOCKET=/run/cloud-guard/guard.sock
```

生产环境把插件和 cron 预检脚本复制到 Hermes 用户目录，再通过 CLI 启用：

```bash
mkdir -p ~/.hermes/plugins
mkdir -p ~/.hermes/scripts
cp -R .hermes/plugins/cloud-resource-guard ~/.hermes/plugins/
cp deploy/hermes-event-gate.py ~/.hermes/scripts/cloud-guard-event-gate.py
hermes plugins enable cloud-resource-guard --no-allow-tool-override
```

Hermes 运行用户必须加入 `cloud-guard-clients` 组。Guard socket 的默认权限允许
该组访问，不向校园网开放 TCP 端口。

Hermes 的模型密钥、DeepSeek 配置、飞书 App ID/Secret 和目标会话保存在
Hermes 自己的配置或环境变量中，不写入本仓库。使用：

```bash
hermes setup
hermes gateway setup
```

完成模型和飞书 Gateway 配置。群内权限由 Hermes Gateway 管理；当前策略允许
目标群内所有成员调用所有 Cloud Guard 工具，但插件本身没有云资源变更能力。

可用工具：

```text
cloud_guard_state
cloud_guard_refresh
cloud_guard_check
cloud_guard_events
cloud_guard_ack_event
```

日报和事件告警示例见 `deploy/hermes-cron.example.md`。日报每天 21:00 运行；
事件预检脚本在没有事件时返回 `wakeAgent: false`，不会产生无意义模型调用。

业务程序的 OSS 写入不能由 Hermes 代替。仍须使用 `GuardClient.reserve_write()`，
确保并发写入在同一容量账本中预留、续租、提交或释放。

## 生产部署

### Docker Compose（推荐）

`compose.yaml` 运行两个隔离容器：

```text
cloud-guard  → 持有阿里云只读凭证、SQLite 和 Guard socket
hermes       → 持有模型/飞书配置，只读挂载 Guard socket 和插件
```

准备本地文件：

```bash
cp config.example.yaml config.yaml
chmod 0644 config.yaml
mkdir -p secrets
install -m 0600 /dev/null secrets/alibaba_cloud_access_key_id
install -m 0600 /dev/null secrets/alibaba_cloud_access_key_secret
install -m 0600 /dev/null secrets/alibaba_cloud_security_token
chown root:10001 secrets secrets/*
chmod 0750 secrets
chmod 0440 secrets/*
```

使用 `ram_role_arn` 时，前两个文件写入只具备 `sts:AssumeRole` 权限的引导
RAM 用户凭证，Security Token 文件保持为空；服务会在 STS 到期前自动刷新。
使用 `sts` 时，三个文件分别写入外部签发的临时 AccessKey ID、Secret 和
Security Token，外部轮换器必须在令牌过期前更新它们。不要把凭证写进
`compose.yaml`、镜像或 Git；`config.yaml` 和 `secrets/` 均被 Git 忽略。
默认容器组 GID 是 `10001`；如果通过 `CLOUD_GUARD_GID` 修改了它，上述 `chown`
也必须使用相同 GID。这样宿主机 root 保留所有权，容器只能读取。

首次配置 Hermes：

```bash
docker compose build
docker compose --profile setup run --rm hermes-setup
docker compose run --rm hermes \
  plugins enable cloud-resource-guard --no-allow-tool-override
docker compose up -d
```

Hermes 的 DeepSeek、飞书 Gateway、会话、记忆和 cron 配置持久化在
`hermes-data` volume。阿里云 secrets 只挂载到 `cloud-guard`，不会进入 Hermes。
飞书使用出站长连接，因此 Compose 默认不映射宿主机端口。

检查：

```bash
docker compose ps
docker compose logs --tail=100 cloud-guard
docker compose logs --tail=100 hermes
docker compose exec hermes hermes plugins list --plain --no-bundled
```

配置日报与事件任务时使用 [Hermes cron 示例](deploy/hermes-cron.example.md)。
生产环境应把 `HERMES_IMAGE` 固定到经过验证的版本或 digest，而不是长期跟随
`latest`。

Hermes 容器虽然无法读取宿主机文件和阿里云凭证，但只要启用 terminal，它仍可
直接访问挂载的 Guard socket。生产配置应禁用不需要的 terminal、代码执行、
浏览器和 SSH 工具，只启用 Cloud Guard、cron、memory 与飞书所需能力。

### systemd

1. 安装 Python 3.12 和 `uv`，执行 `uv sync --extra aliyun`。
2. 创建 `cloud-guard` 与 `cloud-guard-clients` 系统组/用户。
3. 将配置复制到 `/etc/cloud-guard/config.yaml`。
4. 将阿里云三个 credential 文件保存到 `/etc/cloud-guard/credentials/`，
   目录 `0700`、文件 `0600`，归属 root；不使用静态 STS 时 token 文件为空。
5. 安装 `deploy/cloud-guard.service` 和备份 timer。
6. 将需要调用 SDK 的本机用户和 Hermes 运行用户加入 `cloud-guard-clients`。
7. 先运行只读集成验证，再启用服务。
8. 独立安装 Hermes，配置模型与飞书 Gateway，然后启用本项目插件和 cron。

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now cloud-guard.service
sudo systemctl enable --now cloud-guard-backup.timer
```

资源包扩容只有连续两次采集一致后才放宽内部上限；容量降低或失效会立即收紧。

## 责任边界

```text
Alibaba Cloud APIs
        ↓
Cloud Guard collectors → normalized state → policy decision → SQLite audit
                                                   ↑
business SDK (reservation)                         │
Hermes plugin (state/check/events) ─────────────────┘
        ↓
Hermes model + Feishu Gateway + cron
```

用 Hermes 可以删除重复的飞书连接、命令解析、格式化和定时通知代码，但不能替代
collector、policy engine、TTL、容量账本和 fail-closed 规则。后者必须保持确定性，
不能交给大模型判断。
