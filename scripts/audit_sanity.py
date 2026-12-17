"""Retroactive sanity_level (SL) monitor and purge script for Daily Pixiv."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

try:
    from scripts.fetch_pixiv import (
        CST,
        DEFAULT_EXCLUDED_CONFIG_PATH,
        ExcludedUsers,
        _extract_tags,
        fetch_illust_detail,
        is_all_ages_artwork,
        is_excluded_user,
        load_excluded_users,
        prune_expired_data,
        sanitize_text,
        save_artworks_payload,
    )
    from scripts.generate_site import (
        DEFAULT_OUTPUT_DIR,
        DEFAULT_TEMPLATE_PATH,
        build_site,
        load_artworks_payload,
    )
except ImportError:
    from fetch_pixiv import (
        CST,
        DEFAULT_EXCLUDED_CONFIG_PATH,
        ExcludedUsers,
        _extract_tags,
        fetch_illust_detail,
        is_all_ages_artwork,
        is_excluded_user,
        load_excluded_users,
        prune_expired_data,
        sanitize_text,
        save_artworks_payload,
    )
    from generate_site import (
        DEFAULT_OUTPUT_DIR,
        DEFAULT_TEMPLATE_PATH,
        build_site,
        load_artworks_payload,
    )

DetailFetcher = Callable[[int], tuple[str, dict[str, Any] | None, str]]


def audit_artworks_with_fetcher(
    output_dir: Path,
    detail_fetcher: DetailFetcher,
    dry_run: bool = False,
    sleep_seconds: float = 0.0,
    now_cst: datetime | None = None,
    excluded_users: ExcludedUsers | None = None,
) -> dict[str, Any]:
    """Audit stored artworks against live Pixiv metadata and purge restricted items."""
    output_dir = Path(output_dir)
    now_cst = now_cst or datetime.now(CST)
    checked_iso = now_cst.isoformat(timespec="seconds")
    excluded = excluded_users if excluded_users is not None else load_excluded_users()

    payload = load_artworks_payload(output_dir / "data" / "artworks.json")
    stored_artworks = list(payload.get("artworks") or [])
    if not stored_artworks:
        print("Audit summary: no stored artworks found to check.")
        return {
            "checked": 0,
            "kept": 0,
            "purged": 0,
            "errors": 0,
            "purged_items": [],
        }

    kept_records: list[dict[str, Any]] = []
    purged_records: list[dict[str, Any]] = []
    purged_items_info: list[dict[str, Any]] = []
    errors = 0

    for idx, item in enumerate(stored_artworks):
        if not isinstance(item, dict) or item.get("id") is None:
            continue

        illust_id = int(item["id"])
        old_sl = item.get("sanity_level")
        is_excl, excl_reason = is_excluded_user(item, excluded)
        if is_excl:
            print(f"[PURGE] illust={illust_id} ({excl_reason})")
            purged_records.append(item)
            purged_items_info.append(
                {
                    "id": illust_id,
                    "title": item.get("title", ""),
                    "old_sanity_level": old_sl,
                    "new_sanity_level": old_sl,
                    "reason": excl_reason,
                }
            )
            continue

        status, live_illust, detail_msg = detail_fetcher(illust_id)

        if idx < len(stored_artworks) - 1 and sleep_seconds > 0:
            time.sleep(sleep_seconds)

        if status == "unavailable":
            reason = f"unavailable:{detail_msg}"
            print(
                f"[PURGE] illust={illust_id} old_sl={old_sl} -> unavailable ({reason})"
            )
            purged_records.append(item)
            purged_items_info.append(
                {
                    "id": illust_id,
                    "title": item.get("title", ""),
                    "old_sanity_level": old_sl,
                    "new_sanity_level": None,
                    "reason": reason,
                }
            )
            continue

        if status == "ok" and live_illust is not None:
            new_sl = live_illust.get("sanity_level")
            is_excl_live, excl_live_reason = is_excluded_user(live_illust, excluded)
            if is_excl_live:
                print(f"[PURGE] illust={illust_id} ({excl_live_reason})")
                purged_records.append(item)
                purged_items_info.append(
                    {
                        "id": illust_id,
                        "title": item.get("title", ""),
                        "old_sanity_level": old_sl,
                        "new_sanity_level": new_sl,
                        "reason": excl_live_reason,
                    }
                )
                continue

            allowed, reason = is_all_ages_artwork(live_illust)
            if not allowed:
                print(
                    f"[PURGE] illust={illust_id} sanity_level {old_sl} -> {new_sl} ({reason})"
                )
                purged_records.append(item)
                purged_items_info.append(
                    {
                        "id": illust_id,
                        "title": item.get("title", ""),
                        "old_sanity_level": old_sl,
                        "new_sanity_level": new_sl,
                        "reason": reason,
                    }
                )
                continue

            updated = dict(item)
            updated["sanity_level"] = int(new_sl or 0)
            updated["sl_checked_at"] = checked_iso
            if live_illust.get("title"):
                updated["title"] = str(live_illust["title"])
            if live_illust.get("page_count") is not None:
                updated["page_count"] = max(1, int(live_illust["page_count"]))
            if live_illust.get("tags") is not None:
                updated["tags"] = _extract_tags(live_illust)
            kept_records.append(updated)
            continue

        # Transient error: preserve existing artwork so a brief network failure never wipes gallery
        errors += 1
        print(
            f"Warning: could not verify illust={illust_id} ({detail_msg}); keeping cached record.",
            file=sys.stderr,
        )
        kept_records.append(dict(item))

    if not dry_run:
        for item in purged_records:
            rel_path = str(item.get("image_path") or "").replace("\\", "/").lstrip("/")
            if rel_path:
                (output_dir / rel_path).unlink(missing_ok=True)

        kept_records = prune_expired_data(
            output_dir,
            kept_records,
            today=now_cst.date(),
        )
        save_artworks_payload(output_dir, kept_records)

    summary = {
        "checked": len(stored_artworks),
        "kept": len(kept_records),
        "purged": len(purged_items_info),
        "errors": errors,
        "purged_items": purged_items_info,
    }
    mode_tag = " (dry-run)" if dry_run else ""
    print(
        f"Audit summary{mode_tag}: checked={summary['checked']}, kept={summary['kept']}, "
        f"purged={summary['purged']}, errors={summary['errors']}"
    )
    return summary


def audit_live_artworks(
    output_dir: Path,
    dry_run: bool = False,
    sleep_seconds: float = 0.5,
    excluded_users: ExcludedUsers | None = None,
) -> dict[str, Any]:
    """Authenticate with PIXIV_REFRESH_TOKEN and audit stored artworks."""
    payload = load_artworks_payload(Path(output_dir) / "data" / "artworks.json")
    if not payload.get("artworks"):
        print("Audit summary: no stored artworks found to check.")
        return {
            "checked": 0,
            "kept": 0,
            "purged": 0,
            "errors": 0,
            "purged_items": [],
        }

    token = os.environ.get("PIXIV_REFRESH_TOKEN", "").strip()
    if not token:
        print(
            "Error: Environment variable PIXIV_REFRESH_TOKEN is not set.\n"
            "Set PIXIV_REFRESH_TOKEN (see README.md) or run with --mock for local test.",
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

    return audit_artworks_with_fetcher(
        output_dir=output_dir,
        detail_fetcher=lambda illust_id: fetch_illust_detail(api, illust_id, token),
        dry_run=dry_run,
        sleep_seconds=sleep_seconds,
        excluded_users=excluded_users,
    )


def audit_mock_artworks(
    output_dir: Path,
    dry_run: bool = False,
    excluded_users: ExcludedUsers | None = None,
) -> dict[str, Any]:
    """Simulate delayed SL escalation and R-18 tag addition on local mock data."""
    output_dir = Path(output_dir)
    payload = load_artworks_payload(output_dir / "data" / "artworks.json")
    artworks = list(payload.get("artworks") or [])
    if not artworks:
        print(
            f"Error: No artworks found in {output_dir / 'data' / 'artworks.json'}.\n"
            "Run 'python scripts/fetch_pixiv.py --mock' first.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    first_id = int(artworks[0]["id"])
    second_id = int(artworks[1]["id"]) if len(artworks) >= 2 else None
    by_id = {int(item["id"]): item for item in artworks}

    def mock_fetcher(illust_id: int) -> tuple[str, dict[str, Any] | None, str]:
        base = by_id[illust_id]
        tags = [{"name": t} for t in (base.get("tags") or [])]
        sl = 2
        if illust_id == first_id:
            sl = 4  # Simulate Pixiv retroactively bumping SL from 2 -> 4
        elif second_id is not None and illust_id == second_id:
            tags.append({"name": "R-18"})  # Simulate R-18 tag added after upload

        return (
            "ok",
            {
                "id": illust_id,
                "title": base.get("title"),
                "type": base.get("type", "illust"),
                "visible": True,
                "x_restrict": 0,
                "sanity_level": sl,
                "page_count": base.get("page_count", 1),
                "tags": tags,
            },
            "ok",
        )

    return audit_artworks_with_fetcher(
        output_dir=output_dir,
        detail_fetcher=mock_fetcher,
        dry_run=dry_run,
        sleep_seconds=0.0,
        excluded_users=excluded_users,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Audit cached Pixiv artworks for updated sanity_level / restrictions and purge matches."
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Target build directory (default: dist)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report artworks that would be purged without deleting files or modifying JSON.",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Simulate retroactive SL=4 and R-18 tag changes against existing mock dist/ data.",
    )
    parser.add_argument(
        "--skip-build",
        action="store_true",
        help="Skip rebuilding dist/index.html after auditing.",
    )
    parser.add_argument(
        "--sleep",
        type=float,
        default=0.5,
        help="Seconds to sleep between illust_detail API calls (default: 0.5)",
    )
    parser.add_argument(
        "--summary-file",
        type=Path,
        default=None,
        help="Optional path to write JSON audit summary.",
    )
    parser.add_argument(
        "--exclude-config",
        type=Path,
        default=DEFAULT_EXCLUDED_CONFIG_PATH,
        help="Path to JSON file listing excluded Pixiv users.",
    )
    parser.add_argument(
        "--exclude-user-id",
        action="append",
        default=None,
        help="Additional Pixiv user ID(s) to exclude (repeatable or comma-separated).",
    )
    parser.add_argument(
        "--exclude-user-name",
        action="append",
        default=None,
        help="Additional Pixiv artist display name(s) to exclude (repeatable or comma-separated).",
    )
    parser.add_argument(
        "--exclude-user-account",
        action="append",
        default=None,
        help="Additional Pixiv user account handle(s) to exclude (repeatable or comma-separated).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    output_dir = Path(args.output_dir)
    excluded_users = load_excluded_users(
        config_path=args.exclude_config,
        extra_ids=args.exclude_user_id,
        extra_names=args.exclude_user_name,
        extra_accounts=args.exclude_user_account,
    )

    if args.mock:
        summary = audit_mock_artworks(
            output_dir=output_dir,
            dry_run=args.dry_run,
            excluded_users=excluded_users,
        )
    else:
        summary = audit_live_artworks(
            output_dir=output_dir,
            dry_run=args.dry_run,
            sleep_seconds=args.sleep,
            excluded_users=excluded_users,
        )

    if args.summary_file is not None:
        args.summary_file.parent.mkdir(parents=True, exist_ok=True)
        args.summary_file.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    if not args.dry_run and not args.skip_build and (output_dir / "data" / "artworks.json").is_file():
        index_path = build_site(
            output_dir=output_dir,
            template_path=DEFAULT_TEMPLATE_PATH,
        )
        print(f"Rebuilt static site: {index_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
