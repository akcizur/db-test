#!/usr/bin/env python3
"""Generate full-page WebP screenshots for every HTML entry in catalog.json.

Runs in GitHub Actions. Uses the locally checked-out HTML through a local HTTP
server, so screenshots do not depend on paid screenshot APIs.
"""
from __future__ import annotations

import argparse
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from PIL import Image
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "catalog.json"
THUMB_ROOT = ROOT / "thumbnails"
VIEWPORT = {"width": 1440, "height": 1000}
MAX_SIZE = (1200, 40000)
QUALITY = 76


def capture_page(page, url: str) -> tuple[bytes, int, int, str]:
    """Capture full page; stitch viewport tiles if Chromium refuses."""
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=25000)
    except Exception as exc:
        print(f"  navigation warning: {str(exc)[:180]}", flush=True)

    try:
        page.wait_for_load_state("networkidle", timeout=2500)
    except Exception:
        pass
    try:
        page.evaluate("() => document.fonts && document.fonts.ready")
    except Exception:
        pass

    # Trigger native lazy loading throughout the page.
    try:
        height = page.evaluate("() => Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)")
        step = max(600, int(VIEWPORT["height"] * 0.8))
        for y in range(0, min(height, 18000), step):
            page.evaluate("(y) => window.scrollTo(0, y)", y)
            page.wait_for_timeout(70)
        page.evaluate("() => window.scrollTo(0, 0)")
        page.wait_for_timeout(300)
    except Exception as exc:
        print(f"  lazy-load warning: {str(exc)[:120]}", flush=True)

    try:
        page.add_style_tag(content="""
            *, *::before, *::after {
                scroll-behavior: auto !important;
                transition-property: none !important;
                animation-play-state: paused !important;
                caret-color: transparent !important;
            }
        """)
    except Exception:
        pass

    try:
        raw = page.screenshot(full_page=True, animations="disabled", type="png", timeout=45000)
        with Image.open(io.BytesIO(raw)) as im:
            return raw, im.width, im.height, "full-page"
    except Exception as exc:
        print(f"  full-page screenshot warning: {str(exc)[:180]}", flush=True)

    # Full-page tile fallback: assemble the entire document without cropping.
    width = VIEWPORT["width"]
    height = max(VIEWPORT["height"], int(page.evaluate(
        "() => Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)"
    )))
    stitched = Image.new("RGB", (width, height), "#090909")
    for y in range(0, height, VIEWPORT["height"]):
        page.evaluate("(y) => window.scrollTo(0, y)", y)
        page.wait_for_timeout(100)
        tile = page.screenshot(full_page=False, type="png", timeout=20000)
        with Image.open(io.BytesIO(tile)) as img:
            img = img.convert("RGB")
            visible = min(img.height, height - y)
            stitched.paste(img.crop((0, 0, min(width, img.width), visible)), (0, y))
    output = io.BytesIO()
    stitched.save(output, format="PNG")
    stitched.close()
    with Image.open(io.BytesIO(output.getvalue())) as im:
        return output.getvalue(), im.width, im.height, "stitched-full-page"


def save_webp(raw: bytes, destination: Path) -> tuple[int, int]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(io.BytesIO(raw)) as im:
        image = im.convert("RGB")
        image.thumbnail(MAX_SIZE, Image.Resampling.LANCZOS)
        width, height = image.size
        image.save(destination, format="WEBP", quality=QUALITY, method=5)
        image.close()
    return width, height


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8765")
    parser.add_argument("--limit", type=int, default=0, help="Optional limit for local testing.")
    args = parser.parse_args()

    catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
    entries = catalog.get("items", [])
    if args.limit:
        entries = entries[: args.limit]

    generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    ok = 0
    failed = 0
    THUMB_ROOT.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=["--disable-dev-shm-usage"])
        context = browser.new_context(
            viewport=VIEWPORT,
            device_scale_factor=1,
            reduced_motion="reduce",
            ignore_https_errors=True,
        )
        for number, item in enumerate(entries, start=1):
            source_path = ROOT / item["path"]
            relative = Path("thumbnails") / Path(item["path"]).with_suffix(".webp")
            destination = ROOT / relative
            item["thumbnail"] = relative.as_posix()
            item["thumbnailGeneratedAt"] = generated_at
            item["thumbnailEngine"] = "Playwright / Chromium"
            if not source_path.is_file():
                item["thumbnailStatus"] = "missing-source"
                item["thumbnailError"] = "HTML file not found in repository checkout"
                failed += 1
                print(f"[{number}/{len(entries)}] MISSING {item['path']}", flush=True)
                continue

            page = context.new_page()
            page.set_default_timeout(10000)
            url = args.base_url.rstrip("/") + "/" + quote(item["path"], safe="/")
            try:
                raw, _, _, mode = capture_page(page, url)
                width, height = save_webp(raw, destination)
                item["thumbnailStatus"] = "generated"
                item["thumbnailMode"] = mode
                item["thumbnailWidth"] = width
                item["thumbnailHeight"] = height
                item.pop("thumbnailError", None)
                ok += 1
                print(f"[{number}/{len(entries)}] OK {item['path']} ({width}x{height}, {mode})", flush=True)
            except Exception as exc:
                item["thumbnailStatus"] = "failed"
                item["thumbnailError"] = str(exc)[:500]
                failed += 1
                print(f"[{number}/{len(entries)}] FAIL {item['path']}: {exc}", flush=True)
            finally:
                page.close()

        context.close()
        browser.close()

    catalog["thumbnailGeneration"] = {
        "engine": "Playwright / Chromium",
        "generatedAt": generated_at,
        "success": ok,
        "failed": failed,
        "scope": "full-page, no crop; WebP thumbnails saved in repository",
    }
    CATALOG.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Finished: {ok} generated, {failed} failed.")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
