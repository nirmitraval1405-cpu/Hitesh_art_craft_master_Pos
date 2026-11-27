import time

from django.core.management.base import BaseCommand, CommandError

from woosync.client import WooClient, WooError
from woosync.models import SyncState
from woosync.stock_sync import run_worker_loop


class Command(BaseCommand):
    help = "Continuously processes persisted WooCommerce product synchronization jobs."

    def add_arguments(self, parser):
        parser.add_argument("--poll-interval", type=float, default=5.0)
        parser.add_argument("--once", action="store_true", help="Process the current queue once and exit.")
        parser.add_argument("--job-id", type=int, help="Process only this queued job.")

    def handle(self, *args, **options):
        if options["poll_interval"] <= 0:
            raise CommandError("--poll-interval must be greater than zero.")
        try:
            client = WooClient()
        except WooError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write("WooCommerce job worker started.")

        while True:
            if not SyncState.objects.filter(pk=1, is_enabled=True).exists():
                if options["once"]:
                    return
                time.sleep(options["poll_interval"])
                continue

            job_ids = [options["job_id"]] if options["job_id"] else None
            counts = run_worker_loop(client, job_ids=job_ids)
            if options["once"]:
                self.stdout.write(
                    f"Processed {counts['processed']} job(s): {counts['failed']} failed."
                )
                return
            time.sleep(options["poll_interval"])
