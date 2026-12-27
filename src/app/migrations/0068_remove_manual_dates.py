from django.db import migrations


class Migration(migrations.Migration):
    """Remove the dates a show or a season could be given by hand."""

    dependencies = [
        ("app", "0067_tv_season_manual_dates"),
    ]

    operations = [
        migrations.RemoveField(model_name="tv", name="manual_start_date"),
        migrations.RemoveField(model_name="tv", name="manual_end_date"),
        migrations.RemoveField(model_name="season", name="manual_start_date"),
        migrations.RemoveField(model_name="season", name="manual_end_date"),
        migrations.RemoveField(
            model_name="historicaltv",
            name="manual_start_date",
        ),
        migrations.RemoveField(
            model_name="historicaltv",
            name="manual_end_date",
        ),
        migrations.RemoveField(
            model_name="historicalseason",
            name="manual_start_date",
        ),
        migrations.RemoveField(
            model_name="historicalseason",
            name="manual_end_date",
        ),
    ]
