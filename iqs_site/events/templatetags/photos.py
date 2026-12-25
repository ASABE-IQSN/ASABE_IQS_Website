from django import template

from events.photos import LARGE_WIDTH, THUMB_WIDTH, photo_url

register = template.Library()


@register.filter
def photo_thumb(path):
    """Grid/card sized URL for a photo path in the media bucket."""
    return photo_url(path, THUMB_WIDTH)


@register.filter
def photo_large(path):
    """Hero/slideshow sized URL for a photo path in the media bucket."""
    return photo_url(path, LARGE_WIDTH)
