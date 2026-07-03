---
name: cloud-resource-guard-operations
description: Query cloud status, request deterministic admission decisions, and report Guard events.
---

# Cloud Resource Guard operations

Use the `cloud_guard_*` tools as the sole authority for Alibaba Cloud resource
status and admission decisions. Never call Alibaba Cloud APIs directly.

## Rules

- Treat `allowed: false`, `DENY`, and `RETRY` as not allowed.
- Never reinterpret `UNKNOWN` as healthy.
- State observations include expiry timestamps; refresh stale state before a
  high-risk decision.
- `cloud_guard_check` is advisory in phase 1. Tell callers they must enforce its
  result.
- Do not create capacity reservations through Hermes. Programs that write OSS
  must use the Cloud Guard Python SDK reservation context manager.
- Never start or stop ECS, purchase packages, recharge accounts, or delete OSS
  objects. This plugin intentionally has no mutation tools.
- Acknowledge an event only after incorporating it into the outgoing report.

## Interactive status

Call `cloud_guard_state`. Summarize resource status, age, reason codes, and
important metrics in Chinese. If the user asks for fresh data, call
`cloud_guard_refresh` first.

## Admission decision

Call `cloud_guard_check` with all estimates supplied by the caller. Report the
verdict and reason codes without weakening them.

## Event delivery

Call `cloud_guard_events`. If empty, produce no alert. Otherwise summarize each
event, incorporate it into the outgoing report, then call
`cloud_guard_ack_event` separately for every reported event.
