"""Resized versions of the photos stored in the iqs-media bucket.

Page renders never resize images themselves: `photo_url` returns a thumbnail
only if it already exists, and otherwise returns the original and queues a
Celery job to create it. `manage.py generate_thumbnails` creates them in bulk.
"""
import logging

from django.core.cache import cache
from sorl.thumbnail import default
from sorl.thumbnail import delete as sorl_delete
from sorl.thumbnail.images import ImageFile

logger = logging.getLogger(__name__)

THUMB_WIDTH = 600    # grids, cards
LARGE_WIDTH = 1600   # hero images, slideshow
WIDTHS = (THUMB_WIDTH, LARGE_WIDTH)

OPTIONS = {"quality": 80, "upscale": False}

# How long to wait before re-queueing a photo whose thumbnail is still missing.
QUEUE_INTERVAL = 60 * 60


def _cached_thumbnail(path, width):
    """Return the existing thumbnail, or None. Never reads the image itself."""
    backend = default.backend
    # Must match the options get_thumbnail() builds, as they determine the name.
    options = {**backend.default_options, **OPTIONS}
    name = backend._get_thumbnail_filename(ImageFile(path), str(width), options)
    return default.kvstore.get(ImageFile(name, default.storage))


def photo_url(path, width=THUMB_WIDTH):
    """URL for a photo at `width` pixels, or the original until that exists."""
    if not path:
        return ""
    try:
        thumbnail = _cached_thumbnail(path, width)
        if thumbnail:
            return thumbnail.url
        queue_thumbnails(path)
    except Exception:
        # A Redis or queue problem must not take the page down.
        logger.exception("Thumbnail lookup failed for %s", path)
    return f"/media/{path}"


def queue_thumbnails(path):
    from .tasks import generate_photo_thumbnails

    if cache.add(f"photo-thumbs-queued:{path}", 1, QUEUE_INTERVAL):
        generate_photo_thumbnails.delay(path)


def create_thumbnails(path, refresh=False):
    """Create every size of a photo. Returns False if any could not be made.

    `refresh` discards existing thumbnails first, for when a new upload has
    replaced a file of the same name.
    """
    if refresh:
        sorl_delete(path, delete_file=False)
    for width in WIDTHS:
        default.backend.get_thumbnail(path, str(width), **OPTIONS)
    # sorl logs unreadable sources rather than raising, so check the result.
    return all(_cached_thumbnail(path, width) for width in WIDTHS)


def photo_sizes(path):
    """Addresses for a photo in each size, for the API.

    They start with /media/, unless the photo was saved with a full address.
    """
    if not path:
        return None
    if path.startswith(("http://", "https://")):
        return {"thumb": path, "large": path, "full": path}
    return {"thumb": photo_url(path), "large": photo_url(path, LARGE_WIDTH),
            "full": f"/media/{path}"}
