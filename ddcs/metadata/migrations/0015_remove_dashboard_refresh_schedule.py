"""Remove the hourly beat entry of the metadata dashboard refresh.

The dashboard now queues a refresh itself when its snapshot is older than
six hours (see ``ddcs.metadata.dashboard.metrics.SNAPSHOT_MAX_AGE``). Beat
runs with ``DatabaseScheduler``, which keeps entries dropped from
``CELERY_BEAT_SCHEDULE`` in the database, so the row is deleted here.
"""

from django.db import migrations
from django.utils import timezone

ENTRY = "metadata-refresh-dashboard"


def remove_entry(apps, schema_editor) -> None:
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    if not PeriodicTask.objects.filter(name=ENTRY).delete()[0]:
        return
    # A running beat reloads its schedule only when this time stamp changes
    # (the model's signals, which set it, don't run in migrations).
    PeriodicTasks = apps.get_model("django_celery_beat", "PeriodicTasks")
    PeriodicTasks.objects.update_or_create(
        ident=1, defaults={"last_update": timezone.now()}
    )


class Migration(migrations.Migration):
    dependencies = [
        ("ddcs_metadata", "0014_tiktokvideo_manual_prio_idx"),
        ("django_celery_beat", "0019_alter_periodictasks_options"),
    ]

    operations = [
        migrations.RunPython(remove_entry, migrations.RunPython.noop),
    ]
