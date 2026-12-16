"""Fetch all-ages illustrations from followed Pixiv artists and prune old data."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any

import requests
from PIL import Image, ImageDraw, ImageOps

try:
    from scripts.generate_site import (
        DEFAULT_OUTPUT_DIR,
        DEFAULT_TEMPLATE_PATH,
        build_site,
        load_artworks_payload,
    )
except ImportError:
    from generate_site import (
        DEFAULT_OUTPUT_DIR,
        DEFAULT_TEMPLATE_PATH,
        build_site,
        load_artworks_payload,
    )

CST = timezone(timedelta(hours=8))
RETENTION_DAYS = 7
MAX_IMAGE_WIDTH = 1200
WEBP_QUALITY = 80
PIXIV_REFERER = "https://www.pixiv.net/"
MAX_PAGES_PER_FEED = 20
REQUEST_SLEEP_SECONDS = 0.8
REQUEST_TIMEOUT_SECONDS = 30
MAX_DOWNLOAD_RETRIES = 2

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_R18_WORD_RE = re.compile(r"\br-?18g?\b", re.IGNORECASE)
_REFRESH_TOKEN_KV_RE = re.compile(r"(refresh_token=)[^\s&'\"]+", re.IGNORECASE)
_REFRESH_TOKEN_JSON_RE = re.compile(
    r'("refresh_token"\s*:\s*")[^"]+(")', re.IGNORECASE
)
_AUTHORIZATION_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE)


def sanitize_text(text: str, secret: str = "") -> str:
    """Mask secret tokens in logs or error messages."""
    cleaned = str(text)
    if secret:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = _REFRESH_TOKEN_KV_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _REFRESH_TOKEN_JSON_RE.sub(r"\1[REDACTED]\2", cleaned)
    cleaned = _AUTHORIZATION_RE.sub(r"\1[REDACTED]", cleaned)
    return cleaned


def is_all_ages_artwork(illust: dict[str, Any]) -> tuple[bool, str]:
    """Enforce strict all-ages filtering on a Pixiv artwork dictionary."""
    if illust.get("visible", True) is not True:
        return False, "not_visible"

    artwork_type = illust.get("type")
    if artwork_type not in {"illust", "manga"}:
        return False, f"unsupported_type:{artwork_type}"

    x_restrict = illust.get("x_restrict")
    if type(x_restrict) is not int or x_restrict != 0:
        return False, f"x_restrict:{x_restrict}"

    sanity_level = illust.get("sanity_level")
    if type(sanity_level) is not int or sanity_level > 2:
        return False, f"sanity_level:{sanity_level}"

    for tag in illust.get("tags") or []:
        if not isinstance(tag, dict):
            continue
        for key in ("name", "translated_name"):
            raw_val = tag.get(key)
            if not raw_val:
                continue
            val = str(raw_val).strip()
            lowered = val.lower()
            if "r-18" in lowered or _R18_WORD_RE.search(val):
                return False, f"restricted_tag:{val}"

    return True, "ok"


def select_image_url(illust: dict[str, Any]) -> str | None:
    """Pick the primary image URL (first page for multi-page artworks)."""
    image_urls = illust.get("image_urls") or {}
    if isinstance(image_urls, dict) and image_urls.get("large"):
        return str(image_urls["large"])

    meta_pages = illust.get("meta_pages") or []
    if isinstance(meta_pages, list) and meta_pages:
        first_page = meta_pages[0] or {}
        if isinstance(first_page, dict):
            page_urls = first_page.get("image_urls") or {}
            if isinstance(page_urls, dict):
                if page_urls.get("large"):
                    return str(page_urls["large"])
                if page_urls.get("original"):
                    return str(page_urls["original"])

    meta_single = illust.get("meta_single_page") or {}
    if isinstance(meta_single, dict) and meta_single.get("original_image_url"):
        return str(meta_single["original_image_url"])

    if isinstance(image_urls, dict) and image_urls.get("medium"):
        return str(image_urls["medium"])

    return None


def convert_to_webp(
    image_bytes: bytes,
    dest_path: Path,
    max_width: int = MAX_IMAGE_WIDTH,
    quality: int = WEBP_QUALITY,
) -> tuple[int, int]:
    """Decode image bytes, resize down to max_width if wider, and save as WebP."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(BytesIO(image_bytes)) as src:
        img = ImageOps.exif_transpose(src)
        if img.mode in ("RGBA", "LA", "PA", "P"):
            img = img.convert("RGBA")
        elif img.mode != "RGB":
            img = img.convert("RGB")

        if img.width > max_width:
            new_height = max(1, round(img.height * (max_width / img.width)))
            img = img.resize((max_width, new_height), Image.Resampling.LANCZOS)

        final_size = img.size
        img.save(dest_path, format="WEBP", quality=quality, method=4)

    return final_size


def download_and_convert(
    session: requests.Session,
    url: str,
    dest_path: Path,
) -> tuple[int, int]:
    """Download an artwork image with Pixiv Referer and convert it to WebP."""
    headers = {
        "Referer": PIXIV_REFERER,
        "User-Agent": USER_AGENT,
    }
    last_error: Exception | None = None
    for attempt in range(MAX_DOWNLOAD_RETRIES + 1):
        try:
            resp = session.get(url, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS)
            if resp.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(
                    f"Transient HTTP {resp.status_code}", response=resp
                )
            resp.raise_for_status()
            return convert_to_webp(resp.content, dest_path)
        except (requests.RequestException, OSError) as exc:
            last_error = exc
            if attempt < MAX_DOWNLOAD_RETRIES:
                time.sleep(1.5 * (attempt + 1))

    raise RuntimeError(f"Failed to download image from {url}: {last_error}")


def _parse_create_datetime(raw: str) -> datetime:
    dt = datetime.fromisoformat(str(raw))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CST)
    return dt


def _extract_tags(illust: dict[str, Any]) -> list[str]:
    tags: list[str] = []
    seen: set[str] = set()
    for tag in illust.get("tags") or []:
        if not isinstance(tag, dict):
            continue
        name = str(tag.get("name") or "").strip()
        if name and name not in seen:
            seen.add(name)
            tags.append(name)
    return tags


def _build_metadata_record(
    illust: dict[str, Any],
    date_str: str,
    width: int,
    height: int,
) -> dict[str, Any]:
    illust_id = int(illust["id"])
    user = illust.get("user") or {}
    artist_id = int(user.get("id") or 0)
    artist_name = str(user.get("name") or "Unknown Artist")
    page_count = max(1, int(illust.get("page_count") or 1))
    return {
        "id": illust_id,
        "title": str(illust.get("title") or f"Illust #{illust_id}"),
        "artist_name": artist_name,
        "artist_id": artist_id,
        "create_date": str(illust.get("create_date") or ""),
        "date": date_str,
        "page_count": page_count,
        "width": int(width),
        "height": int(height),
        "type": str(illust.get("type") or "illust"),
        "tags": _extract_tags(illust),
        "image_path": f"images/{date_str}/{illust_id}.webp",
        "pixiv_url": f"https://www.pixiv.net/artworks/{illust_id}",
        "artist_url": f"https://www.pixiv.net/users/{artist_id}" if artist_id else "",
    }


def prune_expired_data(
    output_dir: Path,
    artworks: list[dict[str, Any]],
    today: date | None = None,
    retention_days: int = RETENTION_DAYS,
) -> list[dict[str, Any]]:
    """Delete >retention_days image directories, orphan images, and expired metadata."""
    output_dir = Path(output_dir)
    today = today or datetime.now(CST).date()
    images_root = output_dir / "images"

    if images_root.is_dir():
        for entry in list(images_root.iterdir()):
            if not entry.is_dir():
                continue
            try:
                dir_date = date.fromisoformat(entry.name)
            except ValueError:
                continue
            if (today - dir_date).days > retention_days:
                shutil.rmtree(entry, ignore_errors=True)
                print(f"Pruned expired image directory: {entry.name}")

    deduped: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    kept_rel_paths: set[str] = set()

    sorted_input = sorted(
        artworks,
        key=lambda item: (str(item.get("create_date") or ""), int(item.get("id") or 0)),
        reverse=True,
    )

    for item in sorted_input:
        try:
            item_id = int(item["id"])
            item_date = date.fromisoformat(str(item["date"]))
        except (KeyError, TypeError, ValueError):
            continue

        if (today - item_date).days > retention_days:
            continue

        rel_path = str(item.get("image_path") or "").replace("\\", "/").lstrip("/")
        if not rel_path:
            continue

        full_img_path = output_dir / rel_path
        if not full_img_path.is_file():
            continue

        if item_id in seen_ids:
            continue

        seen_ids.add(item_id)
        kept_rel_paths.add(rel_path)
        item_copy = dict(item)
        item_copy["id"] = item_id
        item_copy["image_path"] = rel_path
        deduped.append(item_copy)

    if images_root.is_dir():
        for date_dir in list(images_root.iterdir()):
            if not date_dir.is_dir():
                continue
            for file_path in list(date_dir.iterdir()):
                if not file_path.is_file():
                    continue
                rel = file_path.relative_to(output_dir).as_posix()
                if rel not in kept_rel_paths:
                    file_path.unlink(missing_ok=True)
            if not any(date_dir.iterdir()):
                date_dir.rmdir()

    return deduped


def save_artworks_payload(
    output_dir: Path,
    artworks: list[dict[str, Any]],
    retention_days: int = RETENTION_DAYS,
) -> Path:
    """Persist artworks metadata JSON to dist/data/artworks.json."""
    data_dir = Path(output_dir) / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    data_path = data_dir / "artworks.json"
    payload = {
        "updated_at": datetime.now(CST).isoformat(timespec="seconds"),
        "retention_days": retention_days,
        "artworks": artworks,
    }
    data_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return data_path


def fetch_live_artworks(
    output_dir: Path,
    hours: int = 24,
    restrict: str = "all",
) -> list[dict[str, Any]]:
    """Authenticate with PIXIV_REFRESH_TOKEN and fetch followed artists' recent works."""
    token = os.environ.get("PIXIV_REFRESH_TOKEN", "").strip()
    if not token:
        print(
            "Error: Environment variable PIXIV_REFRESH_TOKEN is not set.\n"
            "Set PIXIV_REFRESH_TOKEN (see README.md) or run with --mock for local preview.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    from pixivpy3 import AppPixivAPI

    api = AppPixivAPI()
    try:
        api.auth(refresh_token=token)
    except Exception as exc:
        safe_msg = sanitize_text(str(exc), token)
        raise RuntimeError(f"Pixiv authentication failed: {safe_msg}") from None

    existing_payload = load_artworks_payload(output_dir / "data" / "artworks.json")
    existing_by_id: dict[int, dict[str, Any]] = {
        int(item["id"]): item
        for item in existing_payload.get("artworks", [])
        if isinstance(item, dict) and item.get("id") is not None
    }

    now_utc = datetime.now(timezone.utc)
    cutoff_utc = now_utc - timedelta(hours=hours)
    feeds = ("public", "private") if restrict == "all" else (restrict,)

    seen_ids: set[int] = set()
    fetched_records: list[dict[str, Any]] = []
    filter_reasons: Counter[str] = Counter()
    total_scanned = 0
    passed_count = 0
    reused_count = 0
    downloaded_count = 0

    session = requests.Session()

    for feed in feeds:
        next_qs: dict[str, Any] | None = {"restrict": feed}
        for page_idx in range(1, MAX_PAGES_PER_FEED + 1):
            if not next_qs:
                break

            try:
                res = api.illust_follow(**next_qs)
            except Exception as exc:
                safe_msg = sanitize_text(str(exc), token)
                raise RuntimeError(
                    f"Pixiv API request failed on feed={feed} page={page_idx}: {safe_msg}"
                ) from None

            if isinstance(res, dict) and res.get("error"):
                safe_err = sanitize_text(str(res.get("error")), token)
                raise RuntimeError(
                    f"Pixiv API returned error on feed={feed} page={page_idx}: {safe_err}"
                )

            illusts = (res or {}).get("illusts") or []
            if not illusts:
                break

            any_recent_on_page = False
            oldest_on_page_utc: datetime | None = None

            for illust in illusts:
                if not isinstance(illust, dict) or illust.get("id") is None:
                    continue

                raw_date = illust.get("create_date")
                if not raw_date:
                    continue

                created_dt = _parse_create_datetime(str(raw_date))
                created_utc = created_dt.astimezone(timezone.utc)
                if oldest_on_page_utc is None or created_utc < oldest_on_page_utc:
                    oldest_on_page_utc = created_utc

                if created_utc < cutoff_utc:
                    continue

                any_recent_on_page = True
                illust_id = int(illust["id"])
                if illust_id in seen_ids:
                    continue
                seen_ids.add(illust_id)
                total_scanned += 1

                allowed, reason = is_all_ages_artwork(illust)
                if not allowed:
                    filter_reasons[reason] += 1
                    continue

                passed_count += 1
                date_str = created_dt.astimezone(CST).strftime("%Y-%m-%d")
                existing_item = existing_by_id.get(illust_id)
                if existing_item:
                    rel_path = str(existing_item.get("image_path") or "")
                    existing_img = output_dir / rel_path if rel_path else None
                    if existing_img and existing_img.is_file():
                        width = int(existing_item.get("width") or 0)
                        height = int(existing_item.get("height") or 0)
                        if width <= 0 or height <= 0:
                            with Image.open(existing_img) as im:
                                width, height = im.size
                        fetched_records.append(
                            _build_metadata_record(
                                illust,
                                date_str=str(existing_item.get("date") or date_str),
                                width=width,
                                height=height,
                            )
                        )
                        reused_count += 1
                        continue

                image_url = select_image_url(illust)
                if not image_url:
                    filter_reasons["missing_image_url"] += 1
                    continue

                dest_path = output_dir / "images" / date_str / f"{illust_id}.webp"
                try:
                    width, height = download_and_convert(session, image_url, dest_path)
                except Exception as exc:
                    safe_msg = sanitize_text(str(exc), token)
                    print(
                        f"Warning: skipping illust {illust_id}: {safe_msg}",
                        file=sys.stderr,
                    )
                    filter_reasons["download_error"] += 1
                    continue

                downloaded_count += 1
                fetched_records.append(
                    _build_metadata_record(illust, date_str=date_str, width=width, height=height)
                )

            if not any_recent_on_page or (
                oldest_on_page_utc is not None
                and oldest_on_page_utc < cutoff_utc - timedelta(minutes=10)
            ):
                break

            next_url = (res or {}).get("next_url")
            if not next_url:
                break
            parsed = api.parse_qs(next_url)
            if not parsed:
                break
            next_qs = parsed
            time.sleep(REQUEST_SLEEP_SECONDS)

    merged_by_id: dict[int, dict[str, Any]] = dict(existing_by_id)
    for rec in fetched_records:
        merged_by_id[int(rec["id"])] = rec

    kept = prune_expired_data(output_dir, list(merged_by_id.values()))
    save_artworks_payload(output_dir, kept)

    print(
        f"Fetch summary: scanned={total_scanned}, passed_all_ages={passed_count}, "
        f"downloaded={downloaded_count}, reused={reused_count}, "
        f"filtered={sum(filter_reasons.values())}, total_kept_7d={len(kept)}"
    )
    if filter_reasons:
        print(f"Filter breakdown: {dict(filter_reasons)}")

    return kept


def _render_mock_artwork_bytes(
    width: int,
    height: int,
    palette: tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]],
    variant: int,
) -> bytes:
    """Synthesize a clean geometric editorial illustration placeholder."""
    c_top, c_bottom, c_accent = palette
    img = Image.new("RGB", (width, height))
    draw = ImageDraw.Draw(img, "RGBA")

    for y in range(height):
        t = y / max(1, height - 1)
        r = round(c_top[0] * (1 - t) + c_bottom[0] * t)
        g = round(c_top[1] * (1 - t) + c_bottom[1] * t)
        b = round(c_top[2] * (1 - t) + c_bottom[2] * t)
        draw.line([(0, y), (width, y)], fill=(r, g, b))

    min_dim = min(width, height)
    cx = int(width * (0.32 + (variant % 3) * 0.18))
    cy = int(height * (0.34 + (variant % 2) * 0.14))
    radius = int(min_dim * 0.24)
    draw.ellipse(
        [cx - radius, cy - radius, cx + radius, cy + radius],
        fill=(c_accent[0], c_accent[1], c_accent[2], 210),
    )

    ring_r = int(min_dim * 0.36)
    draw.ellipse(
        [cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r],
        outline=(255, 255, 255, 130),
        width=max(3, min_dim // 160),
    )

    horizon_y = int(height * 0.68)
    wave_points = [
        (0, horizon_y),
        (int(width * 0.28), horizon_y - int(height * 0.08)),
        (int(width * 0.56), horizon_y + int(height * 0.03)),
        (int(width * 0.82), horizon_y - int(height * 0.06)),
        (width, horizon_y + int(height * 0.02)),
        (width, height),
        (0, height),
    ]
    draw.polygon(wave_points, fill=(20, 26, 40, 95))

    step = max(60, min_dim // 10)
    for x in range(step, width, step):
        draw.line([(x, 0), (x, height)], fill=(255, 255, 255, 18), width=1)
    for y in range(step, height, step):
        draw.line([(0, y), (width, y)], fill=(255, 255, 255, 18), width=1)

    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def generate_mock_artworks(output_dir: Path) -> list[dict[str, Any]]:
    """Generate 15 realistic all-ages mock artworks over the last 7 days."""
    now_cst = datetime.now(CST)
    today_cst = now_cst.date()

    # Verify strict filter rejects restricted candidates before generating gallery items
    restricted_candidates = [
        {
            "id": 99990001,
            "title": "Restricted Sample 1",
            "type": "illust",
            "visible": True,
            "x_restrict": 1,
            "sanity_level": 2,
            "tags": [{"name": "オリジナル"}],
        },
        {
            "id": 99990002,
            "title": "Restricted Sample 2",
            "type": "illust",
            "visible": True,
            "x_restrict": 0,
            "sanity_level": 2,
            "tags": [{"name": "風景"}, {"name": "R-18"}],
        },
    ]
    filtered_reasons: list[str] = []
    for candidate in restricted_candidates:
        allowed, reason = is_all_ages_artwork(candidate)
        if not allowed:
            filtered_reasons.append(f"{candidate['id']}:{reason}")
    print(f"Mock safety check filtered restricted samples: {filtered_reasons}")

    samples = [
        ("夏空の境界線", "蒼井ミナト", 1042101, 0, "08:15", 1, (900, 1280), ["オリジナル", "青空", "背景"]),
        ("雨上がりのプラットフォーム", "Kurokawa", 1042102, 0, "06:40", 4, (1600, 1000), ["風景", "駅", "日常"]),
        ("星降るアトリエ", "雪野ひなた", 1042103, 0, "01:20", 1, (1000, 1000), ["女の子", "ファンタジー", "夜空"]),
        ("黄昏時の喫茶店", "Mochizuki", 1042104, 1, "21:50", 3, (840, 1360), ["オリジナル", "カフェ", "夕暮れ"]),
        ("碧海のポートレート", "橘れん", 1042105, 1, "17:30", 1, (1400, 920), ["海", "夏", "少女"]),
        ("機械仕掛けの庭園", "Natsuki_S", 1042106, 1, "11:05", 8, (960, 1280), ["SF", "背景", "植物"]),
        ("白昼夢の温室", "浅葱ゆう", 1042107, 2, "22:10", 1, (1100, 1450), ["光", "花", "透明感"]),
        ("深夜二時のコンビニ", "Hoshino", 1042108, 2, "14:45", 2, (1500, 960), ["街並み", "夜景", "漫画"]),
        ("薄荷色の風", "白石ことり", 1042109, 3, "19:20", 1, (920, 1240), ["キャラクター", "春", "爽やか"]),
        ("水面の記憶", "Takahashi", 1042110, 3, "09:15", 5, (1080, 1080), ["水面", "反射", "青"]),
        ("秋風と図書館", "森下あおい", 1042111, 4, "20:00", 1, (860, 1320), ["読書", "秋", "室内"]),
        ("雪国の灯り", "Kisaragi", 1042112, 4, "12:35", 3, (1480, 940), ["冬", "雪", "夜景"]),
        ("硝子越しの朝", "水瀬はる", 1042113, 5, "18:10", 1, (940, 1260), ["朝", "窓辺", "イラスト"]),
        ("雲の上の郵便局", "Fujimoto", 1042114, 5, "10:05", 4, (1360, 960), ["空", "ファンタジー", "旅"]),
        ("静かな日曜日のスケッチ", "桜庭みお", 1042115, 6, "16:25", 1, (980, 1340), ["日常", "水彩", "オリジナル"]),
    ]

    palettes = [
        ((32, 92, 178), (154, 214, 245), (255, 224, 150)),
        ((46, 56, 98), (222, 136, 124), (255, 212, 163)),
        ((20, 32, 68), (82, 102, 168), (242, 236, 184)),
        ((104, 62, 86), (235, 166, 122), (255, 238, 200)),
        ((18, 114, 146), (168, 232, 224), (255, 244, 196)),
        ((48, 78, 72), (174, 214, 186), (246, 206, 138)),
    ]

    records: list[dict[str, Any]] = []
    for idx, (
        title,
        artist_name,
        artist_id,
        days_ago,
        hhmm,
        page_count,
        (src_w, src_h),
        tags,
    ) in enumerate(samples):
        illust_id = 128500100 + idx
        target_date = today_cst - timedelta(days=days_ago)
        date_str = target_date.isoformat()
        hh, mm = map(int, hhmm.split(":"))
        created_cst = datetime(
            target_date.year,
            target_date.month,
            target_date.day,
            hh,
            mm,
            tzinfo=CST,
        )
        illust = {
            "id": illust_id,
            "title": title,
            "type": "manga" if "漫画" in tags else "illust",
            "visible": True,
            "x_restrict": 0,
            "sanity_level": 2,
            "page_count": page_count,
            "create_date": created_cst.isoformat(timespec="seconds"),
            "user": {"id": artist_id, "name": artist_name},
            "tags": [{"name": t} for t in tags],
        }
        allowed, _ = is_all_ages_artwork(illust)
        if not allowed:
            continue

        png_bytes = _render_mock_artwork_bytes(
            src_w, src_h, palettes[idx % len(palettes)], idx
        )
        dest_path = output_dir / "images" / date_str / f"{illust_id}.webp"
        final_w, final_h = convert_to_webp(png_bytes, dest_path)
        records.append(
            _build_metadata_record(illust, date_str=date_str, width=final_w, height=final_h)
        )

    kept = prune_expired_data(output_dir, records, today=today_cst)
    save_artworks_payload(output_dir, kept)
    print(f"Generated {len(kept)} mock artworks in {output_dir}")
    return kept


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch followed Pixiv all-ages artworks and generate static gallery."
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Generate local mock data and placeholder WebP images without Pixiv token.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Output directory for static site and data (default: dist)",
    )
    parser.add_argument(
        "--hours",
        type=int,
        default=24,
        help="Lookback window in hours for live fetching (default: 24)",
    )
    parser.add_argument(
        "--restrict",
        choices=("all", "public", "private"),
        default="all",
        help="Followed artists visibility feed to fetch (default: all)",
    )
    parser.add_argument(
        "--skip-build",
        action="store_true",
        help="Skip generating dist/index.html after fetching.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    output_dir = Path(args.output_dir)

    if args.mock:
        generate_mock_artworks(output_dir)
    else:
        fetch_live_artworks(
            output_dir=output_dir,
            hours=args.hours,
            restrict=args.restrict,
        )

    if not args.skip_build:
        index_path = build_site(
            output_dir=output_dir,
            template_path=DEFAULT_TEMPLATE_PATH,
        )
        print(f"Generated static site: {index_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
