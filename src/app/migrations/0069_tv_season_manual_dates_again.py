from django.db import migrations, models


class Migration(migrations.Migration):
    """Let a show or a season keep dates set by hand."""

    dependencies = [
        ("app", "0068_remove_manual_dates"),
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
