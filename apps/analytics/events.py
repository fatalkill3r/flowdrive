from apps.audit.models import AuditEvent


def reel_event(job, kind, actor=None, **metadata):
    return AuditEvent.objects.create(
        event_type=kind,
        actor=actor,
        object_type="reeljob",
        object_uuid=job.uuid,
        object_name=job.title,
        metadata=metadata,
    )
