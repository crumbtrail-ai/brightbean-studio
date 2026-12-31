from django.db import migrations, models
from django.db.models.functions import Length


def fill(apps, schema_editor):
    apps.get_model("composer", "Post").objects.update(caption_length=Length("caption"))


class Migration(migrations.Migration):
    dependencies = [
        ("composer", "0023_platformpost_youtube_video_checked_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="post",
            name="caption_length",
            field=models.PositiveIntegerField(db_index=True, default=0),
        ),
        migrations.RunPython(fill, migrations.RunPython.noop),
    ]
