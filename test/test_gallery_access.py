import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image, ImageChops
from fastapi import HTTPException

from src.gallery.controller.Controller import GalleryController
from src.gallery.services.DownloadAccessService import download_access_expires_at
from src.gallery.services.ImagePreviewService import create_gallery_preview
from src.storage.StorjStorage import StorjStorage


class DownloadAccessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 11, 7, 12, tzinfo=timezone.utc)

    def test_silver_download_access_expires_after_one_hour(self) -> None:
        expires_at = download_access_expires_at(
            plan_name="Silver",
            starts_at=self.now - timedelta(minutes=10),
            subscription_expires_at=self.now + timedelta(hours=5),
            now=self.now,
        )

        self.assertEqual(expires_at, self.now + timedelta(minutes=50))

    def test_gold_download_access_expires_after_three_hours(self) -> None:
        expires_at = download_access_expires_at(
            plan_name="GOLD",
            starts_at=self.now,
            subscription_expires_at=self.now + timedelta(hours=8),
            now=self.now,
        )

        self.assertEqual(expires_at, self.now + timedelta(hours=3))

    def test_download_access_does_not_outlive_subscription(self) -> None:
        subscription_expiry = self.now + timedelta(minutes=20)
        expires_at = download_access_expires_at(
            plan_name="Silver",
            starts_at=self.now - timedelta(minutes=10),
            subscription_expires_at=subscription_expiry,
            now=self.now,
        )

        self.assertEqual(expires_at, subscription_expiry)

    def test_download_access_requires_current_silver_or_gold_membership(self) -> None:
        common = {
            "starts_at": self.now,
            "subscription_expires_at": self.now + timedelta(hours=5),
            "now": self.now,
        }

        self.assertIsNone(
            download_access_expires_at(plan_name="Free", **common)
        )
        self.assertIsNone(
            download_access_expires_at(
                plan_name="Gold",
                starts_at=self.now + timedelta(minutes=1),
                subscription_expires_at=common["subscription_expires_at"],
                now=self.now,
            )
        )
        self.assertIsNone(
            download_access_expires_at(
                plan_name="Silver",
                starts_at=self.now - timedelta(hours=2),
                subscription_expires_at=self.now + timedelta(hours=2),
                now=self.now,
            )
        )


class GalleryPreviewTests(unittest.TestCase):
    @staticmethod
    def create_jpeg() -> bytes:
        image = Image.new("RGB", (1600, 800), color=(70, 100, 130))
        output = BytesIO()
        image.save(output, format="JPEG")
        return output.getvalue()

    def test_preview_is_webp_and_reduced_in_size(self) -> None:
        preview = create_gallery_preview(
            self.create_jpeg(),
            "image/jpeg",
            watermark=False,
        )

        with Image.open(BytesIO(preview)) as result:
            self.assertEqual(result.format, "WEBP")
            self.assertEqual(result.size, (512, 256))

    def test_preview_downsamples_images_above_previous_pixel_limit(self) -> None:
        image = Image.new("RGB", (3200, 2400), color=(70, 100, 130))
        output = BytesIO()
        image.save(output, format="JPEG")

        preview = create_gallery_preview(
            output.getvalue(),
            "image/jpeg",
            watermark=True,
        )

        with Image.open(BytesIO(preview)) as result:
            self.assertEqual(result.format, "WEBP")
            self.assertLessEqual(max(result.size), 512)

    def test_premium_preview_contains_watermark(self) -> None:
        source = self.create_jpeg()
        clean_preview = create_gallery_preview(
            source,
            "image/jpeg",
            watermark=False,
        )
        watermarked_preview = create_gallery_preview(
            source,
            "image/jpeg",
            watermark=True,
        )

        with (
            Image.open(BytesIO(clean_preview)) as clean,
            Image.open(BytesIO(watermarked_preview)) as watermarked,
        ):
            self.assertIsNotNone(ImageChops.difference(clean, watermarked).getbbox())

    def test_rejects_mismatched_image_content_type(self) -> None:
        with self.assertRaisesRegex(ValueError, "does not match"):
            create_gallery_preview(
                self.create_jpeg(),
                "image/png",
                watermark=True,
            )

    def test_rejects_oversized_image_dimensions(self) -> None:
        image = Image.new("RGB", (5001, 5000), color="white")
        output = BytesIO()
        image.save(output, format="JPEG")

        with self.assertRaisesRegex(ValueError, "dimensions are too large"):
            create_gallery_preview(
                output.getvalue(),
                "image/jpeg",
                watermark=True,
            )

class StorjDownloadUrlTests(unittest.IsolatedAsyncioTestCase):
    def test_public_gallery_url_uses_storj_gateway_when_base_is_unset(self) -> None:
        storage = StorjStorage()
        storage._endpoint = "https://gateway.storjshare.io"
        storage._bucket = "my-bucket"
        storage._public_base_url = ""

        self.assertEqual(
            storage.public_url("gallery/7/photo name.jpg"),
            "https://gateway.storjshare.io/my-bucket/gallery/7/photo%20name.jpg",
        )
        self.assertIsNone(storage.public_url("profile-images/7/avatar.jpg"))

    def test_public_gallery_url_prefers_working_storj_gateway(self) -> None:
        storage = StorjStorage()
        storage._endpoint = "https://gateway.storjshare.io"
        storage._bucket = "my-bucket"
        storage._public_base_url = "https://link.storjshare.io/raw/access-grant"

        self.assertEqual(
            storage.public_url("gallery/7/photo.jpg"),
            "https://gateway.storjshare.io/my-bucket/gallery/7/photo.jpg",
        )

    async def test_anonymous_preview_generates_watermarked_premium_preview(self) -> None:
        db = AsyncMock()
        db.scalar.return_value = SimpleNamespace(
            status="READY",
            is_gallery=True,
            id=1,
            is_premium=True,
            object_key="gallery/1/photo.jpg",
            content_type="image/jpeg",
        )
        storage = AsyncMock()
        storage.object_exists.return_value = False
        storage.get_object_bytes.return_value = GalleryPreviewTests.create_jpeg()
        controller = GalleryController(db=db, storage=storage)

        preview = await controller.get_preview(
            image_id=1,
            user_id=None,
            watermark=True,
        )

        with Image.open(BytesIO(preview)) as decoded:
            self.assertEqual(decoded.format, "WEBP")
            self.assertEqual(decoded.size, (512, 256))
        storage.get_object_bytes.assert_awaited_once_with("gallery/1/photo.jpg")
        storage.put_object_bytes.assert_awaited_once()

    async def test_clean_premium_preview_requires_active_membership(self) -> None:
        db = AsyncMock()
        db.scalar.side_effect = [
            SimpleNamespace(
                status="READY",
                is_gallery=True,
                id=1,
                is_premium=True,
                object_key="gallery/1/photo.jpg",
                content_type="image/jpeg",
            ),
            None,
        ]
        storage = AsyncMock()
        controller = GalleryController(db=db, storage=storage)

        with self.assertRaises(HTTPException) as raised:
            await controller.get_preview(
                image_id=1,
                user_id=42,
                watermark=False,
            )

        self.assertEqual(raised.exception.status_code, 403)
        storage.get_object_bytes.assert_not_awaited()

    async def test_member_clean_preview_uses_separate_cache_key(self) -> None:
        db = AsyncMock()
        db.scalar.side_effect = [
            SimpleNamespace(
                status="READY",
                is_gallery=True,
                id=1,
                is_premium=True,
                object_key="gallery/1/photo.jpg",
                content_type="image/jpeg",
            ),
            datetime.now(timezone.utc) + timedelta(hours=1),
        ]
        storage = AsyncMock()
        storage.object_exists.return_value = True
        storage.get_object_bytes.return_value = b"clean-preview"
        controller = GalleryController(db=db, storage=storage)

        preview = await controller.get_preview(
            image_id=1,
            user_id=42,
            watermark=False,
        )

        self.assertEqual(preview, b"clean-preview")
        storage.get_object_bytes.assert_awaited_once_with(
            "gallery-previews/clean/1.webp"
        )

    async def test_high_resolution_download_is_denied_without_eligible_plan(self) -> None:
        db = AsyncMock()
        db.scalar.return_value = SimpleNamespace(
            status="READY",
            is_gallery=True,
        )
        db.execute.return_value = SimpleNamespace(all=lambda: [])
        storage = AsyncMock()
        controller = GalleryController(db=db, storage=storage)

        with self.assertRaises(HTTPException) as raised:
            await controller.create_download(image_id=1, user_id=42)

        self.assertEqual(raised.exception.status_code, 403)
        storage.get_image_url.assert_not_awaited()

    async def test_download_url_is_attachment_and_supports_gold_window(self) -> None:
        storage = StorjStorage()
        client = MagicMock()
        client.generate_presigned_url.return_value = "https://storage.example/download"

        with patch.object(
            storage,
            "_get_client_and_bucket",
            return_value=(client, "gallery"),
        ):
            url = await storage.get_image_url(
                "gallery/full-resolution.jpg",
                expires_in=10800,
                use_public_url=False,
                download_filename="photo name.jpg",
            )

        self.assertEqual(url, "https://storage.example/download")
        client.generate_presigned_url.assert_called_once_with(
            "get_object",
            Params={
                "Bucket": "gallery",
                "Key": "gallery/full-resolution.jpg",
                "ResponseContentDisposition": (
                    "attachment; filename*=UTF-8''photo%20name.jpg"
                ),
            },
            ExpiresIn=10800,
        )


class GalleryBrowseTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_images_use_storj_url_and_premium_uses_backend(self) -> None:
        db = AsyncMock()
        db.scalar.side_effect = [None, None]
        db.execute.return_value = SimpleNamespace(all=lambda: [])
        public_image = SimpleNamespace(
            id=7,
            is_gallery=True,
            status="READY",
            is_premium=False,
            original_filename="photo.jpg",
            object_key="gallery/7/photo.jpg",
            content_type="image/jpeg",
        )
        premium_image = SimpleNamespace(
            id=8,
            is_gallery=True,
            status="READY",
            is_premium=True,
            original_filename="premium.jpg",
            object_key="gallery/7/premium.jpg",
            content_type="image/jpeg",
        )
        storage = AsyncMock()
        storage.get_image_url.side_effect = lambda key, **kwargs: (
            f"https://gateway.storjshare.io/my-bucket/{key}?AWSAccessKeyId=test"
            if kwargs.get("use_public_url") is False
            else None
        )
        db.scalars.return_value = SimpleNamespace(
            all=lambda: [public_image, premium_image]
        )
        controller = GalleryController(db=db, storage=storage)

        response = await controller.browse(
            offset=0,
            user_id=42,
            api_base_url="https://api.example",
        )

        self.assertEqual(
            response["data"]["items"][0]["image_url"],
            "https://gateway.storjshare.io/my-bucket/gallery/7/photo.jpg?AWSAccessKeyId=test",
        )
        self.assertEqual(
            response["data"]["items"][1]["image_url"],
            "https://api.example/api/v1/gallery/8/preview?variant=watermarked",
        )
        self.assertFalse(response["data"]["items"][0]["is_premium"])
        self.assertTrue(response["data"]["items"][1]["is_premium"])
        self.assertFalse(response["data"]["has_premium_access"])
        storage.get_image_url.assert_awaited_once_with(
            "gallery/7/photo.jpg",
            expires_in=3600,
            use_public_url=False,
        )
        storage.object_exists.assert_not_awaited()

    async def test_premium_member_gets_clean_premium_preview_url(self) -> None:
        db = AsyncMock()
        db.scalar.side_effect = [
            datetime.now(timezone.utc) + timedelta(hours=1),
            None,
        ]
        db.execute.return_value = SimpleNamespace(all=lambda: [])
        premium_image = SimpleNamespace(
            id=8,
            is_gallery=True,
            status="READY",
            is_premium=True,
            original_filename="premium.jpg",
            object_key="gallery/7/premium.jpg",
            content_type="image/jpeg",
        )
        db.scalars.return_value = SimpleNamespace(all=lambda: [premium_image])
        storage = AsyncMock()
        controller = GalleryController(db=db, storage=storage)

        response = await controller.browse(
            offset=0,
            user_id=42,
            api_base_url="https://api.example",
        )

        self.assertEqual(
            response["data"]["items"][0]["image_url"],
            "https://api.example/api/v1/gallery/8/preview?variant=clean",
        )


if __name__ == "__main__":
    unittest.main()
