# Hermes schedules

These schedules assume the Cloud Resource Guard plugin is enabled and the
Hermes gateway is connected to Feishu.

## Daily report at 21:00

```bash
hermes cron create "0 21 * * *" \
  "Refresh Cloud Guard, then produce a concise Chinese report for OSS allowance and buckets, ECS state and billing consistency, account balance, stale/unknown state, and required actions." \
  --name cloud-guard-daily \
  --deliver feishu \
  --skill cloud-resource-guard:operations
```

## Event alerts without unnecessary model calls

The preflight script returns `wakeAgent: false` when there are no pending
events. Copy it to `~/.hermes/scripts/cloud-guard-event-gate.py` before
creating the job:

```bash
hermes cron create "every 5m" \
  "Call cloud_guard_events, report every pending event in Chinese, then acknowledge only events successfully delivered." \
  --name cloud-guard-events \
  --deliver feishu \
  --skill cloud-resource-guard:operations \
  --script ~/.hermes/scripts/cloud-guard-event-gate.py
```

Confirm the exact `hermes cron create --help` flags against the installed
Hermes version before enabling these production schedules.
