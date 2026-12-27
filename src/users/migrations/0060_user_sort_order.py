from django.db import migrations, models


class Migration(migrations.Migration):
    """Add the sort direction preference of media lists."""

    dependencies = [
        ("users", "0059_update_italian_language_code"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="sort_order",
            field=models.CharField(
                choices=[("desc", "Descending"), ("asc", "Ascending")],
                default="desc",
                max_length=10,
            ),
        ),
    ]
