from django.db import migrations, models


class Migration(migrations.Migration):
    """Add the dates a show or a season can be given by hand."""

    dependencies = [
        ("app", "0066_add_anilist_source"),
    ]

    operations = [
        migrations.AddField(
            model_name="tv",
            name="manual_start_date",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="tv",
            name="manual_end_date",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="season",
            name="manual_start_date",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="season",
            name="manual_end_date",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="historicaltv",
            name="manual_start_date",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="historicaltv",
            name="manual_end_date",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="historicalseason",
            name="manual_start_date",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="historicalseason",
            name="manual_end_date",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
