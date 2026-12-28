from django.core.management.base import BaseCommand, CommandError

from app_main.ddg import ImportProblem
from app_main.importer import Importer, queue_job
from app_main.models import ImportJob


class Command(BaseCommand):
    help = "Sync viix's following list, add a profile or import gallery pages."

    def add_arguments(self, parser):
        parser.add_argument("mode", choices=ImportJob.Mode.values)
        parser.add_argument("profile", nargs="?", default="")

    def handle(self, mode, profile, **kwargs):
        try:
            job = queue_job(mode, profile)
        except ImportProblem as exc:
            raise CommandError(str(exc)) from exc
        Importer(job, self.stdout.write).run()
        self.stdout.write(f"{job.status}: {job.message} New: {job.added}, existing: {job.skipped}")
        if job.status not in ("Done", "Partial"):
            raise CommandError("Import did not finish.")
