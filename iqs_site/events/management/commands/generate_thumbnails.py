from itertools import chain

from django.core.management.base import BaseCommand

from events.models import EventTeamPhoto, PerformanceEventMedia, TractorMedia
from events.photos import create_thumbnails


class Command(BaseCommand):
    help = "Create any missing thumbnails for all uploaded photos. Safe to re-run."

    def handle(self, *args, **options):
        paths = sorted({p for p in chain(
            EventTeamPhoto.objects.values_list("photo_path", flat=True),
            TractorMedia.objects.filter(media_type=TractorMedia.MediaTypes.IMAGE).values_list("link", flat=True),
            PerformanceEventMedia.objects.filter(media_type=PerformanceEventMedia.MediaTypes.IMAGE).values_list("link", flat=True),
        ) if p})

        failed = []
        for i, path in enumerate(paths, 1):
            try:
                ok = create_thumbnails(path)
            except Exception as exc:
                self.stderr.write(f"{path}: {exc}")
                ok = False
            if not ok:
                failed.append(path)
            self.stdout.write(f"[{i}/{len(paths)}] {'ok' if ok else 'FAILED'} {path}")

        self.stdout.write(f"Done: {len(paths) - len(failed)} ok, {len(failed)} failed.")
