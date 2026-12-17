"""Unit tests for Daily Pixiv fetcher, cleaner, and static site generator."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.audit_sanity import (  # noqa: E402
    audit_artworks_with_fetcher,
    audit_mock_artworks,
)
from scripts.fetch_pixiv import (  # noqa: E402
    CST,
    ExcludedUsers,
    convert_to_webp,
    fetch_live_artworks,
    generate_mock_artworks,
    is_all_ages_artwork,
    is_excluded_user,
    load_excluded_users,
    prune_expired_data,
    sanitize_text,
    save_artworks_payload,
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


class TestSanityAuditAndSettling(unittest.TestCase):
    def _seed_artworks(self, out_dir: Path, ids: list[int], date_str: str = "2026-12-17"):
        img_dir = out_dir / "images" / date_str
        img_dir.mkdir(parents=True, exist_ok=True)
        artworks = []
        for idx, illust_id in enumerate(ids):
            img_path = img_dir / f"{illust_id}.webp"
            convert_to_webp(_make_png_bytes(800, 1000), img_path)
            artworks.append(
                {
                    "id": illust_id,
                    "title": f"Work {illust_id}",
                    "artist_name": f"Artist {idx}",
                    "artist_id": 500 + idx,
                    "create_date": f"{date_str}T06:00:00+08:00",
                    "date": date_str,
                    "page_count": 1,
                    "width": 800,
                    "height": 1000,
                    "type": "illust",
                    "sanity_level": 2,
                    "sl_checked_at": f"{date_str}T08:00:00+08:00",
                    "tags": ["オリジナル"],
                    "image_path": f"images/{date_str}/{illust_id}.webp",
                    "pixiv_url": f"https://www.pixiv.net/artworks/{illust_id}",
                    "artist_url": f"https://www.pixiv.net/users/{500 + idx}",
                }
            )
        save_artworks_payload(out_dir, artworks)
        return artworks

    def test_audit_purges_escalated_sl_restricted_unavailable_and_keeps_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            self._seed_artworks(out_dir, [1001, 1002, 1003, 1004, 1005])
            now_cst = datetime(2026, 12, 17, 16, 0, tzinfo=CST)

            def fake_fetcher(illust_id: int):
                if illust_id == 1001:
                    return (
                        "ok",
                        {
                            "id": 1001,
                            "title": "Updated Title",
                            "type": "illust",
                            "visible": True,
                            "x_restrict": 0,
                            "sanity_level": 1,
                            "page_count": 2,
                            "tags": [{"name": "青空"}],
                        },
                        "ok",
                    )
                if illust_id == 1002:
                    return (
                        "ok",
                        {
                            "id": 1002,
                            "type": "illust",
                            "visible": True,
                            "x_restrict": 0,
                            "sanity_level": 4,
                            "tags": [{"name": "オリジナル"}],
                        },
                        "ok",
                    )
                if illust_id == 1003:
                    return (
                        "ok",
                        {
                            "id": 1003,
                            "type": "illust",
                            "visible": True,
                            "x_restrict": 0,
                            "sanity_level": 2,
                            "tags": [{"name": "R-18"}],
                        },
                        "ok",
                    )
                if illust_id == 1004:
                    return ("unavailable", None, "deleted")
                return ("error", None, "HTTP 503")

            summary = audit_artworks_with_fetcher(
                out_dir, fake_fetcher, dry_run=False, now_cst=now_cst
            )
            self.assertEqual(summary["checked"], 5)
            self.assertEqual(summary["purged"], 3)
            self.assertEqual(summary["kept"], 2)
            self.assertEqual(summary["errors"], 1)

            saved = json.loads((out_dir / "data" / "artworks.json").read_text(encoding="utf-8"))
            kept_ids = [item["id"] for item in saved["artworks"]]
            self.assertEqual(sorted(kept_ids), [1001, 1005])
            by_id = {item["id"]: item for item in saved["artworks"]}
            self.assertEqual(by_id[1001]["sanity_level"], 1)
            self.assertEqual(by_id[1001]["title"], "Updated Title")
            self.assertEqual(by_id[1001]["sl_checked_at"], "2026-12-17T16:00:00+08:00")
            self.assertEqual(by_id[1005]["sl_checked_at"], "2026-12-17T08:00:00+08:00")

            self.assertTrue((out_dir / "images/2026-12-17/1001.webp").is_file())
            self.assertTrue((out_dir / "images/2026-12-17/1005.webp").is_file())
            for purged_id in (1002, 1003, 1004):
                self.assertFalse((out_dir / f"images/2026-12-17/{purged_id}.webp").exists())

    def test_audit_dry_run_preserves_files_and_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            self._seed_artworks(out_dir, [2001, 2002])

            def fake_fetcher(illust_id: int):
                sl = 6 if illust_id == 2001 else 2
                return (
                    "ok",
                    {
                        "id": illust_id,
                        "type": "illust",
                        "visible": True,
                        "x_restrict": 0,
                        "sanity_level": sl,
                        "tags": [],
                    },
                    "ok",
                )

            summary = audit_artworks_with_fetcher(out_dir, fake_fetcher, dry_run=True)
            self.assertEqual(summary["purged"], 1)
            self.assertTrue((out_dir / "images/2026-12-17/2001.webp").is_file())
            saved = json.loads((out_dir / "data" / "artworks.json").read_text(encoding="utf-8"))
            self.assertEqual(len(saved["artworks"]), 2)

    def test_fetch_live_artworks_defers_fresh_and_checks_illust_detail(self):
        now_utc = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)  # 08:00 CST

        class FakeApi:
            def __init__(self):
                self.detail_calls = []

            def illust_follow(self, restrict="public", **_kwargs):
                if restrict != "public":
                    return {"illusts": [], "next_url": None}
                return {
                    "illusts": [
                        {
                            "id": 3001,
                            "title": "Too Fresh",
                            "type": "illust",
                            "visible": True,
                            "x_restrict": 0,
                            "sanity_level": 2,
                            "page_count": 1,
                            "create_date": "2026-12-17T07:30:00+08:00",  # 30m old -> defer
                            "user": {"id": 11, "name": "A"},
                            "tags": [{"name": "オリジナル"}],
                            "image_urls": {"large": "https://i.pximg.net/3001.jpg"},
                        },
                        {
                            "id": 3002,
                            "title": "Delayed SL Bump",
                            "type": "illust",
                            "visible": True,
                            "x_restrict": 0,
                            "sanity_level": 2,  # Feed still cached at SL=2
                            "page_count": 1,
                            "create_date": "2026-12-17T04:00:00+08:00",  # 4h old -> check detail
                            "user": {"id": 12, "name": "B"},
                            "tags": [{"name": "オリジナル"}],
                            "image_urls": {"large": "https://i.pximg.net/3002.jpg"},
                        },
                        {
                            "id": 3003,
                            "title": "Safe Settled Work",
                            "type": "illust",
                            "visible": True,
                            "x_restrict": 0,
                            "sanity_level": 2,
                            "page_count": 1,
                            "create_date": "2026-12-17T03:00:00+08:00",  # 5h old -> settled
                            "user": {"id": 13, "name": "C"},
                            "tags": [{"name": "青空"}],
                            "image_urls": {"large": "https://i.pximg.net/3003.jpg"},
                        },
                    ],
                    "next_url": None,
                }

            def illust_detail(self, illust_id):
                self.detail_calls.append(illust_id)
                if illust_id == 3002:
                    return {
                        "illust": {
                            "id": 3002,
                            "title": "Delayed SL Bump",
                            "type": "illust",
                            "visible": True,
                            "x_restrict": 0,
                            "sanity_level": 4,  # Live detail escalated to SL=4
                            "page_count": 1,
                            "create_date": "2026-12-17T04:00:00+08:00",
                            "user": {"id": 12, "name": "B"},
                            "tags": [{"name": "オリジナル"}],
                            "image_urls": {"large": "https://i.pximg.net/3002.jpg"},
                        }
                    }
                return {
                    "illust": {
                        "id": 3003,
                        "title": "Safe Settled Work",
                        "type": "illust",
                        "visible": True,
                        "x_restrict": 0,
                        "sanity_level": 2,
                        "page_count": 1,
                        "create_date": "2026-12-17T03:00:00+08:00",
                        "user": {"id": 13, "name": "C"},
                        "tags": [{"name": "青空"}],
                        "image_urls": {"large": "https://i.pximg.net/3003.jpg"},
                    }
                }

            @staticmethod
            def parse_qs(_next_url):
                return None

        def fake_download(_session, _url, dest_path: Path):
            return convert_to_webp(_make_png_bytes(800, 1000), dest_path)

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            fake_api = FakeApi()
            with (
                patch("scripts.fetch_pixiv.download_and_convert", side_effect=fake_download),
                patch("scripts.fetch_pixiv.time.sleep"),
            ):
                kept = fetch_live_artworks(
                    output_dir=out_dir,
                    hours=28,
                    min_age_hours=2.0,
                    restrict="all",
                    verify_detail=True,
                    api_client=fake_api,
                    now_utc=now_utc,
                )

            self.assertEqual([item["id"] for item in kept], [3003])
            self.assertEqual(fake_api.detail_calls, [3002, 3003])
            self.assertEqual(kept[0]["sanity_level"], 2)
            self.assertEqual(kept[0]["sl_checked_at"], "2026-12-17T08:00:00+08:00")
            self.assertFalse((out_dir / "images/2026-12-17/3001.webp").exists())
            self.assertFalse((out_dir / "images/2026-12-17/3002.webp").exists())
            self.assertTrue((out_dir / "images/2026-12-17/3003.webp").is_file())

    def test_audit_mock_artworks_purges_two_items_and_rebuilds_site(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            generated = generate_mock_artworks(out_dir)
            self.assertEqual(len(generated), 15)
            build_site(output_dir=out_dir, template_path=DEFAULT_TEMPLATE_PATH)

            summary = audit_mock_artworks(output_dir=out_dir, dry_run=False)
            self.assertEqual(summary["checked"], 15)
            self.assertEqual(summary["purged"], 2)
            self.assertEqual(summary["kept"], 13)

            build_site(output_dir=out_dir, template_path=DEFAULT_TEMPLATE_PATH)
            saved = json.loads((out_dir / "data" / "artworks.json").read_text(encoding="utf-8"))
            self.assertEqual(len(saved["artworks"]), 13)
            for purged in summary["purged_items"]:
                img_files = list((out_dir / "images").rglob(f"{purged['id']}.webp"))
                self.assertEqual(img_files, [])


class TestExcludedUsers(unittest.TestCase):
    def test_default_config_includes_pixiv_official_and_merges_env_and_cli(self):
        with patch.dict(
            os.environ,
            {
                "PIXIV_EXCLUDED_USER_IDS": "42, 99",
                "PIXIV_EXCLUDED_USER_NAMES": "EnvArtist",
                "PIXIV_EXCLUDED_USER_ACCOUNTS": "env_acct",
            },
            clear=False,
        ):
            excluded = load_excluded_users(
                extra_ids=["777"],
                extra_names=["CliArtist, SecondCli"],
                extra_accounts=["cli_acct"],
            )

        self.assertIn(11, excluded.user_ids)
        self.assertIn(42, excluded.user_ids)
        self.assertIn(99, excluded.user_ids)
        self.assertIn(777, excluded.user_ids)
        self.assertIn("pixiv事務局", excluded.user_names)
        self.assertIn("pixiv事务局", excluded.user_names)
        self.assertIn("envartist", excluded.user_names)
        self.assertIn("cliartist", excluded.user_names)
        self.assertIn("secondcli", excluded.user_names)
        self.assertIn("env_acct", excluded.user_accounts)
        self.assertIn("cli_acct", excluded.user_accounts)

    def test_is_excluded_user_matches_api_and_stored_metadata(self):
        excluded = ExcludedUsers(
            user_ids=frozenset({11}),
            user_names=frozenset({"pixiv事務局", "blockedartist"}),
            user_accounts=frozenset({"blocked_acct"}),
        )
        self.assertTrue(
            is_excluded_user({"user": {"id": 11, "name": "Other"}}, excluded)[0]
        )
        self.assertTrue(
            is_excluded_user({"user": {"id": 55, "name": "BlockedArtist"}}, excluded)[0]
        )
        self.assertTrue(
            is_excluded_user(
                {"user": {"id": 56, "name": "Normal", "account": "BLOCKED_ACCT"}},
                excluded,
            )[0]
        )
        self.assertTrue(
            is_excluded_user({"artist_id": 11, "artist_name": "pixiv事務局"}, excluded)[0]
        )
        self.assertFalse(
            is_excluded_user({"artist_id": 222, "artist_name": "GoodArtist"}, excluded)[0]
        )

    def test_fetch_live_artworks_skips_pixiv_official_and_purges_existing_excluded(self):
        now_utc = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)

        class FakeApi:
            def __init__(self):
                self.detail_calls = []

            def illust_follow(self, restrict="public", **_kwargs):
                if restrict != "public":
                    return {"illusts": [], "next_url": None}
                return {
                    "illusts": [
                        {
                            "id": 4001,
                            "title": "Official Notice",
                            "type": "illust",
                            "visible": True,
                            "x_restrict": 0,
                            "sanity_level": 2,
                            "page_count": 1,
                            "create_date": "2026-12-17T03:00:00+08:00",
                            "user": {"id": 11, "name": "pixiv事務局", "account": "pixiv"},
                            "tags": [{"name": "公式"}],
                            "image_urls": {"large": "https://i.pximg.net/4001.jpg"},
                        },
                        {
                            "id": 4002,
                            "title": "Allowed Artwork",
                            "type": "illust",
                            "visible": True,
                            "x_restrict": 0,
                            "sanity_level": 2,
                            "page_count": 1,
                            "create_date": "2026-12-17T03:00:00+08:00",
                            "user": {"id": 222, "name": "NiceArtist", "account": "nice"},
                            "tags": [{"name": "オリジナル"}],
                            "image_urls": {"large": "https://i.pximg.net/4002.jpg"},
                        },
                    ],
                    "next_url": None,
                }

            def illust_detail(self, illust_id):
                self.detail_calls.append(illust_id)
                return {
                    "illust": {
                        "id": illust_id,
                        "title": "Allowed Artwork",
                        "type": "illust",
                        "visible": True,
                        "x_restrict": 0,
                        "sanity_level": 2,
                        "page_count": 1,
                        "create_date": "2026-12-17T03:00:00+08:00",
                        "user": {"id": 222, "name": "NiceArtist", "account": "nice"},
                        "tags": [{"name": "オリジナル"}],
                        "image_urls": {"large": "https://i.pximg.net/4002.jpg"},
                    }
                }

            @staticmethod
            def parse_qs(_next_url):
                return None

        def fake_download(_session, _url, dest_path: Path):
            return convert_to_webp(_make_png_bytes(800, 1000), dest_path)

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            # Pre-seed an existing cached artwork from pixiv事務局 (ID 11)
            old_img = out_dir / "images" / "2026-12-16" / "3999.webp"
            convert_to_webp(_make_png_bytes(800, 1000), old_img)
            save_artworks_payload(
                out_dir,
                [
                    {
                        "id": 3999,
                        "title": "Old Official Post",
                        "artist_name": "pixiv事務局",
                        "artist_id": 11,
                        "create_date": "2026-12-16T10:00:00+08:00",
                        "date": "2026-12-16",
                        "page_count": 1,
                        "width": 800,
                        "height": 1000,
                        "type": "illust",
                        "sanity_level": 2,
                        "sl_checked_at": "2026-12-16T12:00:00+08:00",
                        "tags": ["公式"],
                        "image_path": "images/2026-12-16/3999.webp",
                        "pixiv_url": "https://www.pixiv.net/artworks/3999",
                        "artist_url": "https://www.pixiv.net/users/11",
                    }
                ],
            )

            fake_api = FakeApi()
            excluded = load_excluded_users(include_env=False)
            with (
                patch("scripts.fetch_pixiv.download_and_convert", side_effect=fake_download),
                patch("scripts.fetch_pixiv.time.sleep"),
            ):
                kept = fetch_live_artworks(
                    output_dir=out_dir,
                    hours=28,
                    min_age_hours=2.0,
                    restrict="all",
                    verify_detail=True,
                    api_client=fake_api,
                    now_utc=now_utc,
                    excluded_users=excluded,
                )

            self.assertEqual([item["id"] for item in kept], [4002])
            self.assertEqual(fake_api.detail_calls, [4002])
            self.assertFalse(old_img.exists())

    def test_audit_purges_excluded_account_without_calling_fetcher(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            img1 = out_dir / "images" / "2026-12-17" / "5001.webp"
            img2 = out_dir / "images" / "2026-12-17" / "5002.webp"
            convert_to_webp(_make_png_bytes(800, 1000), img1)
            convert_to_webp(_make_png_bytes(800, 1000), img2)
            save_artworks_payload(
                out_dir,
                [
                    {
                        "id": 5001,
                        "title": "Official Post",
                        "artist_name": "pixiv事務局",
                        "artist_id": 11,
                        "create_date": "2026-12-17T06:00:00+08:00",
                        "date": "2026-12-17",
                        "page_count": 1,
                        "width": 800,
                        "height": 1000,
                        "type": "illust",
                        "sanity_level": 2,
                        "tags": [],
                        "image_path": "images/2026-12-17/5001.webp",
                        "pixiv_url": "https://www.pixiv.net/artworks/5001",
                        "artist_url": "https://www.pixiv.net/users/11",
                    },
                    {
                        "id": 5002,
                        "title": "Normal Post",
                        "artist_name": "NormalArtist",
                        "artist_id": 888,
                        "create_date": "2026-12-17T06:00:00+08:00",
                        "date": "2026-12-17",
                        "page_count": 1,
                        "width": 800,
                        "height": 1000,
                        "type": "illust",
                        "sanity_level": 2,
                        "tags": [],
                        "image_path": "images/2026-12-17/5002.webp",
                        "pixiv_url": "https://www.pixiv.net/artworks/5002",
                        "artist_url": "https://www.pixiv.net/users/888",
                    },
                ],
            )

            called_ids = []

            def fake_fetcher(illust_id: int):
                called_ids.append(illust_id)
                return (
                    "ok",
                    {
                        "id": illust_id,
                        "title": "Normal Post",
                        "type": "illust",
                        "visible": True,
                        "x_restrict": 0,
                        "sanity_level": 2,
                        "user": {"id": 888, "name": "NormalArtist"},
                        "tags": [],
                    },
                    "ok",
                )

            excluded = load_excluded_users(include_env=False)
            summary = audit_artworks_with_fetcher(
                out_dir, fake_fetcher, dry_run=False, excluded_users=excluded
            )
            self.assertEqual(summary["purged"], 1)
            self.assertEqual(summary["kept"], 1)
            self.assertEqual(called_ids, [5002])
            self.assertFalse(img1.exists())
            self.assertTrue(img2.is_file())


if __name__ == "__main__":
    unittest.main()
