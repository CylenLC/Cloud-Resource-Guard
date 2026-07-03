STATE_SCHEMA = {
    "name": "cloud_guard_state",
    "description": "Read normalized OSS, ECS, account, and Guard states.",
    "parameters": {
        "type": "object",
        "properties": {
            "resource_type": {
                "type": "string",
                "description": "Optional resource type filter.",
                "enum": ["oss_allowance", "oss_bucket", "ecs", "account", "guard"],
            },
            "resource_id": {
                "type": "string",
                "description": "Optional resource identifier filter.",
            },
        },
        "additionalProperties": False,
    },
}

REFRESH_SCHEMA = {
    "name": "cloud_guard_refresh",
    "description": "Refresh selected Alibaba Cloud observations through Cloud Guard.",
    "parameters": {
        "type": "object",
        "properties": {
            "resources": {
                "type": "array",
                "description": "Resource selectors such as all, oss, ecs, or account.",
                "items": {"type": "string"},
                "default": ["all"],
            }
        },
        "additionalProperties": False,
    },
}

CHECK_SCHEMA = {
    "name": "cloud_guard_check",
    "description": "Request a deterministic advisory decision for OSS writes or compute.",
    "parameters": {
        "type": "object",
        "required": ["operation"],
        "properties": {
            "operation": {
                "type": "string",
                "enum": ["write_oss", "run_compute"],
            },
            "bucket": {
                "type": "string",
                "description": "Managed bucket alias; required for write_oss.",
            },
            "estimated_growth_bytes": {
                "type": "integer",
                "description": "Estimated net storage growth; required for write_oss.",
                "minimum": 0,
            },
            "instance": {
                "type": "string",
                "description": "Managed instance alias; required for run_compute.",
            },
            "estimated_duration_seconds": {
                "type": "integer",
                "description": "Optional expected compute duration.",
                "minimum": 0,
            },
            "caller_id": {"type": "string", "default": "hermes"},
            "idempotency_key": {"type": "string"},
        },
        "additionalProperties": False,
    },
}

EVENTS_SCHEMA = {
    "name": "cloud_guard_events",
    "description": "List pending Cloud Guard state-change and operational events.",
    "parameters": {
        "type": "object",
        "properties": {
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 500,
                "default": 100,
            }
        },
        "additionalProperties": False,
    },
}

ACK_EVENT_SCHEMA = {
    "name": "cloud_guard_ack_event",
    "description": "Acknowledge one event after incorporating it into an outgoing report.",
    "parameters": {
        "type": "object",
        "required": ["event_id"],
        "properties": {
            "event_id": {
                "type": "string",
                "description": "Pending event identifier returned by cloud_guard_events.",
                "pattern": "^evt_[a-f0-9]+$",
            }
        },
        "additionalProperties": False,
    },
}
