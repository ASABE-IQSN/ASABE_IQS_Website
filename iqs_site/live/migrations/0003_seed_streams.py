from django.db import migrations

# The videos that were written into the live pages until now.
STREAMS = {
    "pull": "X6kVYh22shk",
    "maneuverability": "X6kVYh22shk",
    "durability": "lu2NavrNfMA",
}


def seed(apps, schema_editor):
    LiveStream = apps.get_model("live", "LiveStream")
    for shows, youtube_id in STREAMS.items():
        LiveStream.objects.get_or_create(shows=shows, defaults={"youtube_id": youtube_id})


class Migration(migrations.Migration):

    dependencies = [("live", "0002_livestream")]

    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
