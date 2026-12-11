"""Widen WatchedAircraft hex/registration/type_code.

hex was 6 chars, but non-ICAO addresses carry a ``~`` prefix (7 chars) and the
rest of the schema stores icao_hex as 10; registration (10) and type_code (4)
truncated/raised on longer real-world values. Widening is metadata-only on
PostgreSQL (no table rewrite).
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("skyspy", "0050_drop_redundant_icao_time_index"),
    ]

    operations = [
        migrations.AlterField(
            model_name="watchedaircraft",
            name="hex",
            field=models.CharField(db_index=True, max_length=10, unique=True),
        ),
        migrations.AlterField(
            model_name="watchedaircraft",
            name="registration",
            field=models.CharField(blank=True, default="", max_length=20),
        ),
        migrations.AlterField(
            model_name="watchedaircraft",
            name="type_code",
            field=models.CharField(blank=True, default="", max_length=10),
        ),
    ]
