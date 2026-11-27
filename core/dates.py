from datetime import datetime, time, timedelta

from django.utils import timezone


def local_day_start(day):
    """Return the timezone-aware start of a local calendar day."""
    return timezone.make_aware(datetime.combine(day, time.min))


def local_day_bounds(start_date, end_date=None):
    """Return [start, end_exclusive) aware datetimes for local calendar dates."""
    end_date = start_date if end_date is None else end_date
    return local_day_start(start_date), local_day_start(end_date + timedelta(days=1))
