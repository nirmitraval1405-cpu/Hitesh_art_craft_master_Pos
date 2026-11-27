from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from woosync.client import WooError
from woosync.sync import SyncBusy, SyncOff, run_sync


class Command(BaseCommand):
    help = "Brings in new website orders, then sends stock to the website."
    def handle(self, *args, **options):
        stamp = timezone.localtime().strftime("%Y-%m-%d %H:%M:%S")
        try:
            run = run_sync("scheduled")
        except (SyncOff, SyncBusy) as exc:
            self.stdout.write(f"{stamp} skipped: {exc}")
            return
        except WooError as exc:
            raise CommandError(f"{stamp} {exc}")

        self.stdout.write(f"{stamp} {'OK' if run.ok else 'FAILED'}: {run.summary}")
        if not run.ok:
            raise CommandError("The sync reported a problem.")