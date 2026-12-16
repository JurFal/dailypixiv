"""Static HTML generator for Daily Pixiv."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

CST = timezone(timedelta(hours=8))
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "dist"
DEFAULT_TEMPLATE_PATH = PROJECT_ROOT / "templates" / "index.html"
DEFAULT_RETENTION_DAYS = 7


def _format_updated_label(updated_at_raw: str | None) -> str:
    """Format an ISO timestamp into 'YYYY-MM-DD HH:MM UTC+8'."""
    if updated_at_raw:
        try:
            dt = datetime.fromisoformat(updated_at_raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=CST)
            return dt.astimezone(CST).strftime("%Y-%m-%d %H:%M UTC+8")
        except ValueError:
            pass
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M UTC+8")


def _safe_inline_json(payload: dict[str, Any]) -> str:
    """Serialize JSON safely for embedding inside a <script> tag."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def load_artworks_payload(data_path: Path) -> dict[str, Any]:
    """Load artworks metadata JSON, returning an empty structure if missing."""
    now_iso = datetime.now(CST).isoformat(timespec="seconds")
    default_payload: dict[str, Any] = {
        "updated_at": now_iso,
        "retention_days": DEFAULT_RETENTION_DAYS,
        "artworks": [],
    }
    if not data_path.is_file():
        return default_payload

    text = data_path.read_text(encoding="utf-8").strip()
    if not text:
        return default_payload

    loaded = json.loads(text)
    if not isinstance(loaded, dict):
        return default_payload

    artworks = loaded.get("artworks")
    if not isinstance(artworks, list):
        artworks = []

    return {
        "updated_at": str(loaded.get("updated_at") or now_iso),
        "retention_days": int(loaded.get("retention_days") or DEFAULT_RETENTION_DAYS),
        "artworks": artworks,
    }


def build_site(
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    template_path: Path = DEFAULT_TEMPLATE_PATH,
) -> Path:
    """Generate dist/index.html and dist/.nojekyll from artworks metadata."""
    output_dir = Path(output_dir)
    template_path = Path(template_path)
    output_dir.mkdir(parents=True, exist_ok=True)

    payload = load_artworks_payload(output_dir / "data" / "artworks.json")
    template_html = template_path.read_text(encoding="utf-8")

    updated_label = _format_updated_label(payload.get("updated_at"))
    inline_json = _safe_inline_json(payload)

    rendered = template_html.replace("__ARTWORKS_JSON__", inline_json).replace(
        "__UPDATED_AT_LABEL__", updated_label
    )

    index_path = output_dir / "index.html"
    index_path.write_text(rendered, encoding="utf-8")

    nojekyll_path = output_dir / ".nojekyll"
    nojekyll_path.write_text("", encoding="utf-8")

    return index_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate Daily Pixiv static site.")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Target build directory (default: dist)",
    )
    parser.add_argument(
        "--template",
        type=Path,
        default=DEFAULT_TEMPLATE_PATH,
        help="Path to HTML template (default: templates/index.html)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    index_path = build_site(output_dir=args.output_dir, template_path=args.template)
    print(f"Generated static site: {index_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
