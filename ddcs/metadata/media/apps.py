from django.apps import AppConfig


class DDCSMediaConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "ddcs.metadata.media"
    verbose_name = "DDCS Media"
    label = "ddcs_metadata_media"
