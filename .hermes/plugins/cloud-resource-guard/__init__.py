from pathlib import Path

from . import schemas, tools


def register(ctx):
    toolset = "cloud-resource-guard"
    registrations = (
        (
            "cloud_guard_state",
            schemas.STATE_SCHEMA,
            tools.state,
            "Read normalized OSS, ECS, account, and Guard states.",
        ),
        (
            "cloud_guard_refresh",
            schemas.REFRESH_SCHEMA,
            tools.refresh,
            "Refresh selected Alibaba Cloud observations through Cloud Guard.",
        ),
        (
            "cloud_guard_check",
            schemas.CHECK_SCHEMA,
            tools.check,
            "Request a deterministic advisory decision for OSS writes or compute.",
        ),
        (
            "cloud_guard_events",
            schemas.EVENTS_SCHEMA,
            tools.events,
            "List pending Cloud Guard state-change and operational events.",
        ),
        (
            "cloud_guard_ack_event",
            schemas.ACK_EVENT_SCHEMA,
            tools.acknowledge_event,
            "Acknowledge one event after incorporating it into an outgoing report.",
        ),
    )
    for name, schema, handler, description in registrations:
        ctx.register_tool(
            name=name,
            toolset=toolset,
            schema=schema,
            handler=handler,
            description=description,
        )

    skills_directory = Path(__file__).parent / "skills"
    for skill_md in skills_directory.glob("*/SKILL.md"):
        ctx.register_skill(skill_md.parent.name, skill_md)
