import io
import tempfile
from unittest import mock

from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.test import SimpleTestCase, override_settings
from PIL import Image
from sorl.thumbnail import default
from sorl.thumbnail.kvstores.base import KVStoreBase

from events import photos


class DictKVStore(KVStoreBase):
    def __init__(self):
        super().__init__()
        self.data = {}

    def _get_raw(self, key):
        return self.data.get(key)

    def _set_raw(self, key, value):
        self.data[key] = value

    def _delete_raw(self, *keys):
        for key in keys:
            self.data.pop(key, None)

    def _find_keys_raw(self, prefix):
        return [k for k in self.data if k.startswith(prefix)]


class PhotoThumbnailTests(SimpleTestCase):
    path = "photos/tractor.jpg"

    def setUp(self):
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        overrides = override_settings(MEDIA_ROOT=media.name, MEDIA_URL="/media/")
        overrides.enable()
        self.addCleanup(overrides.disable)
        self.storage = FileSystemStorage()
        for patcher in (
            mock.patch.object(default, "storage", self.storage),
            mock.patch.object(default, "kvstore", DictKVStore()),
            # sorl opens source images through Django's default storage.
            mock.patch("sorl.thumbnail.images.default_storage", self.storage),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch("events.photos.queue_thumbnails")
        self.queue = patcher.start()
        self.addCleanup(patcher.stop)

    def save_photo(self, color, size=(3000, 2000)):
        buf = io.BytesIO()
        Image.new("RGB", size, color).save(buf, "JPEG")
        self.storage.delete(self.path)
        self.storage.save(self.path, ContentFile(buf.getvalue()))

    def open_url(self, url):
        return Image.open(self.storage.open(url.removeprefix("/media/")))

    def test_serves_original_and_queues_until_thumbnail_exists(self):
        self.save_photo("red")
        self.assertEqual(photos.photo_url(self.path), f"/media/{self.path}")
        self.queue.assert_called_once_with(self.path)

    def test_serves_each_size_once_created(self):
        self.save_photo("red")
        self.assertTrue(photos.create_thumbnails(self.path))
        for width in photos.WIDTHS:
            self.assertEqual(self.open_url(photos.photo_url(self.path, width)).width, width)
        self.queue.assert_not_called()

    def test_small_photo_is_not_upscaled(self):
        self.save_photo("red", (300, 200))
        self.assertTrue(photos.create_thumbnails(self.path))
        self.assertEqual(self.open_url(photos.photo_url(self.path)).width, 300)

    def test_missing_source_reports_failure_and_serves_original(self):
        self.assertFalse(photos.create_thumbnails(self.path))
        self.assertEqual(photos.photo_url(self.path), f"/media/{self.path}")

    def test_refresh_replaces_thumbnail_of_overwritten_photo(self):
        self.save_photo("red")
        photos.create_thumbnails(self.path)
        self.save_photo("blue")
        photos.create_thumbnails(self.path, refresh=True)
        r, _, b = self.open_url(photos.photo_url(self.path)).getpixel((5, 5))
        self.assertGreater(b, r)

    def test_page_survives_thumbnail_store_failure(self):
        with mock.patch.object(default.kvstore, "get", side_effect=ConnectionError):
            self.assertEqual(photos.photo_url(self.path), f"/media/{self.path}")

    def test_blank_path(self):
        self.assertEqual(photos.photo_url(None), "")
