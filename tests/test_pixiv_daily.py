"""Unit tests for Daily Pixiv fetcher, cleaner, and static site generator."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path

from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.fetch_pixiv import (  # noqa: E402
    convert_to_webp,
    is_all_ages_artwork,
    prune_expired_data,
    sanitize_text,
)
from scripts.generate_site import DEFAULT_TEMPLATE_PATH, build_site  # noqa: E402


def _make_png_bytes(width: int, height: int, mode: str = "RGB") -> bytes:
    color = (60, 140, 220, 200) if mode == "RGBA" else (60, 140, 220)
    img = Image.new(mode, (width, height), color)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class TestAllAgesFilter(unittest.TestCase):
    def _base_illust(self, **overrides):
        base = {
            "id": 1001,
            "title": "Blue Sky",
            "type": "illust",
            "visible": True,
            "x_restrict": 0,
            "sanity_level": 2,
            "tags": [{"name": "オリジナル", "translated_name": "original"}],
        }
        base.update(overrides)
        return base

    def test_accepts_all_ages_illust_and_manga(self):
        self.assertEqual(is_all_ages_artwork(self._base_illust(type="illust"))[0], True)
        self.assertEqual(
            is_all_ages_artwork(self._base_illust(type="manga", sanity_level=1))[0],
            True,
        )

    def test_rejects_non_illust_or_invisible(self):
        self.assertFalse(is_all_ages_artwork(self._base_illust(type="novel"))[0])
        self.assertFalse(is_all_ages_artwork(self._base_illust(type="ugoira"))[0])
        self.assertFalse(is_all_ages_artwork(self._base_illust(visible=False))[0])

    def test_rejects_x_restrict_and_sanity_level(self):
        self.assertFalse(is_all_ages_artwork(self._base_illust(x_restrict=1))[0])
        self.assertFalse(is_all_ages_artwork(self._base_illust(x_restrict=2))[0])
        self.assertFalse(is_all_ages_artwork(self._base_illust(x_restrict=None))[0])
        self.assertFalse(is_all_ages_artwork(self._base_illust(sanity_level=3))[0])
        self.assertFalse(is_all_ages_artwork(self._base_illust(sanity_level=6))[0])
        self.assertFalse(is_all_ages_artwork(self._base_illust(sanity_level=None))[0])

    def test_rejects_r18_tags_in_name_or_translated_name(self):
        for bad_tag in [
            {"name": "R-18"},
            {"name": "R-18G"},
            {"name": "R-18イラスト"},
            {"name": "R18"},
            {"name": "r18g"},
            {"name": "作品", "translated_name": "R-18"},
            {"name": "作品", "translated_name": "R18G"},
        ]:
            illust = self._base_illust(tags=[bad_tag])
            allowed, _ = is_all_ages_artwork(illust)
            self.assertFalse(allowed, f"Expected tag {bad_tag} to be rejected")


class TestSanitizeText(unittest.TestCase):
    def test_masks_tokens_and_auth_strings(self):
        secret = "super-secret-refresh-token-value"
        raw = (
            f"Error token={secret} refresh_token=abc123def "
            '{"refresh_token": "xyz999"} Authorization: Bearer tok_456'
        )
        cleaned = sanitize_text(raw, secret=secret)
        self.assertNotIn(secret, cleaned)
        self.assertNotIn("abc123def", cleaned)
        self.assertNotIn("xyz999", cleaned)
        self.assertNotIn("tok_456", cleaned)
        self.assertIn("[REDACTED]", cleaned)


class TestImageAndPruning(unittest.TestCase):
    def test_convert_to_webp_resizes_only_when_wider_than_1200(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            wide_dest = tmp_dir / "wide.webp"
            w1, h1 = convert_to_webp(_make_png_bytes(2000, 1000), wide_dest)
            self.assertEqual((w1, h1), (1200, 600))
            with Image.open(wide_dest) as im:
                self.assertEqual(im.format, "WEBP")
                self.assertEqual(im.size, (1200, 600))

            narrow_dest = tmp_dir / "narrow.webp"
            w2, h2 = convert_to_webp(_make_png_bytes(800, 1000, mode="RGBA"), narrow_dest)
            self.assertEqual((w2, h2), (800, 1000))
            with Image.open(narrow_dest) as im:
                self.assertEqual(im.format, "WEBP")
                self.assertEqual(im.size, (800, 1000))

    def test_prune_expired_data_removes_old_dirs_and_orphans(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            today = date(2026, 12, 17)
            valid_date = (today - timedelta(days=7)).isoformat()
            expired_date = (today - timedelta(days=8)).isoformat()

            (out_dir / "images" / valid_date).mkdir(parents=True)
            (out_dir / "images" / expired_date).mkdir(parents=True)

            valid_img = out_dir / "images" / valid_date / "101.webp"
            orphan_img = out_dir / "images" / valid_date / "999.webp"
            expired_img = out_dir / "images" / expired_date / "102.webp"

            valid_img.write_bytes(b"webp")
            orphan_img.write_bytes(b"orphan")
            expired_img.write_bytes(b"old")

            artworks = [
                {
                    "id": 101,
                    "date": valid_date,
                    "create_date": f"{valid_date}T10:00:00+08:00",
                    "image_path": f"images/{valid_date}/101.webp",
                },
                {
                    "id": 101,
                    "date": valid_date,
                    "create_date": f"{valid_date}T10:00:00+08:00",
                    "image_path": f"images/{valid_date}/101.webp",
                },
                {
                    "id": 102,
                    "date": expired_date,
                    "create_date": f"{expired_date}T10:00:00+08:00",
                    "image_path": f"images/{expired_date}/102.webp",
                },
            ]

            kept = prune_expired_data(out_dir, artworks, today=today, retention_days=7)
            self.assertEqual([item["id"] for item in kept], [101])
            self.assertTrue(valid_img.is_file())
            self.assertFalse(orphan_img.exists())
            self.assertFalse((out_dir / "images" / expired_date).exists())


class TestSiteGenerator(unittest.TestCase):
    def test_build_site_escapes_script_tag_and_writes_nojekyll(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            data_dir = out_dir / "data"
            data_dir.mkdir(parents=True)
            payload = {
                "updated_at": "2026-12-17T08:00:00+08:00",
                "retention_days": 7,
                "artworks": [
                    {
                        "id": 55555,
                        "title": "Test </script><script>alert(1)</script>",
                        "artist_name": "Artist",
                        "artist_id": 777,
                        "create_date": "2026-12-17T07:30:00+08:00",
                        "date": "2026-12-17",
                        "page_count": 3,
                        "width": 800,
                        "height": 1000,
                        "type": "illust",
                        "tags": ["sky"],
                        "image_path": "images/2026-12-17/55555.webp",
                        "pixiv_url": "https://www.pixiv.net/artworks/55555",
                        "artist_url": "https://www.pixiv.net/users/777",
                    }
                ],
            }
            (data_dir / "artworks.json").write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )

            index_path = build_site(output_dir=out_dir, template_path=DEFAULT_TEMPLATE_PATH)
            self.assertTrue(index_path.is_file())
            self.assertTrue((out_dir / ".nojekyll").is_file())

            html = index_path.read_text(encoding="utf-8")
            self.assertNotIn("__ARTWORKS_JSON__", html)
            self.assertNotIn("__UPDATED_AT_LABEL__", html)
            self.assertIn("2026-12-17 08:00 UTC+8", html)
            self.assertIn("<\\/script>", html)
            self.assertNotIn("<script>alert(1)</script>", html)
            self.assertIn("https://www.pixiv.net/artworks/55555", html)


if __name__ == "__main__":
    unittest.main()
