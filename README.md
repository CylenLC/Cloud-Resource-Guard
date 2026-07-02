# Cloud Resource Guard

阿里云 OSS、ECS 与账户状态的只读采集和准入决策服务。MVP 不启动或停止
ECS、不购买资源包、不删除对象，也不代理 OSS 上传。

## 安全边界

- 生产 API 只监听 Unix socket。
- AccessKey 和飞书密钥只从环境变量或 systemd credential 读取。
- `config.yaml` 仅保存资源标识、白名单和策略阈值。
- RAM 策略只允许读取资源元数据，不允许读取对象内容或修改云资源。
- 状态缺失、过期、矛盾或数据库异常时，准入不会返回 `ALLOW`。

支持的秘密变量：

```text
ALIBABA_CLOUD_ACCESS_KEY_ID
ALIBABA_CLOUD_ACCESS_KEY_SECRET
FEISHU_APP_ID
FEISHU_APP_SECRET
```

使用 systemd `LoadCredential=` 时，文件名使用上述名称的小写形式；程序会通过
`CREDENTIALS_DIRECTORY` 自动读取。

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

## 飞书命令

指定私有群中的所有成员可以使用：

```text
/status
/status oss
/status ecs
/status account
/refresh
/help
```

`/refresh` 每个群限制为每 60 秒一次。飞书长连接不需要校园网入站端口。

## 生产部署

1. 安装 Python 3.12 和 `uv`，执行 `uv sync --extra aliyun --extra feishu`。
2. 创建 `cloud-guard` 与 `cloud-guard-clients` 系统组/用户。
3. 将配置复制到 `/etc/cloud-guard/config.yaml`。
4. 将阿里云两个秘密分别保存到 `/etc/cloud-guard/credentials/`，目录 `0700`、
   文件 `0600`，归属 root。启用飞书时再保存飞书两个秘密，并把
   `deploy/cloud-guard-feishu.conf.example` 安装为 systemd drop-in。
5. 安装 `deploy/cloud-guard.service` 和备份 timer。
6. 将需要调用 SDK 的本机用户加入 `cloud-guard-clients`。
7. 先运行只读集成验证，再启用服务。

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now cloud-guard.service
sudo systemctl enable --now cloud-guard-backup.timer
```

资源包扩容只有连续两次采集一致后才放宽内部上限；容量降低或失效会立即收紧。
