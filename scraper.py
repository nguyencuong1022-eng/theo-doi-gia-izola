import asyncio
import csv
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

import requests
from playwright.async_api import async_playwright

BASE_URL = "https://izola.vn"
OUTPUT_FILE = "data/price_history_7d.csv"
DAYS_TO_KEEP = 7
CONCURRENCY = 5  # Mở 5 tab song song để quét cực nhanh (~2-3 phút cho toàn bộ web)


def get_vn_now():
    return datetime.now(timezone(timedelta(hours=7)))


def get_all_product_urls_from_sitemap():
    """Lọc chính xác 100% link sản phẩm thật của izola.vn từ sitemap (kết thúc bằng mã SKU)."""
    urls = set()
    sitemap_queue = [f"{BASE_URL}/sitemap.xml"]
    visited = set()

    while sitemap_queue:
        sm_url = sitemap_queue.pop(0)
        if sm_url in visited:
            continue
        visited.add(sm_url)
        try:
            resp = requests.get(sm_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            if resp.status_code != 200 or "<" not in resp.text:
                continue
            root = ET.fromstring(resp.text.encode("utf-8"))
            for elem in root.iter():
                if elem.tag.endswith("loc") and elem.text:
                    loc = elem.text.strip().rstrip("/")
                    if loc.endswith(".xml"):
                        if loc not in visited:
                            sitemap_queue.append(loc)
                        continue
                    parsed = urlparse(loc)
                    if parsed.netloc not in ("izola.vn", "www.izola.vn"):
                        continue
                    path = parsed.path.strip("/")
                    if not path or "/" in path:
                        continue
                    if any(k in path for k in ("tin-tuc", "meo-vat", "chinh-sach", "lien-he", "gioi-thieu", "huong-dan")):
                        continue
                    # Link sản phẩm thật của izola.vn luôn có dấu '-' và kết thúc bằng mã SKU chứa chữ/số
                    slug_end = path.split("-")[-1]
                    if "-" in path and len(slug_end) >= 3 and re.search(r"\d", slug_end):
                        urls.add(f"https://izola.vn/{path}")
        except Exception:
            continue

    return sorted(urls)


async def scrape_one(context, sem, url):
    async with sem:
        page = await context.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=12000)
            # Đợi tối đa 3.5 giây cho giá tiền (dạng x.xxx.000đ) render xong
            try:
                await page.wait_for_selector("text=/\\d{1,3}([.,]\\d{3})+\\s*[đ₫]/", timeout=3500)
            except Exception:
                pass

            h1 = page.locator("h1").first
            name = (await h1.inner_text()).strip() if await h1.count() > 0 else ""
            if not name:
                title = await page.title()
                name = title.split("|")[0].split("- iZola")[0].strip()

            body_text = await page.inner_text("body")
            # Ưu tiên bắt đúng giá ngay sau cụm "Mua ngay với giá"
            m = re.search(r"Mua ngay với giá\s*(\d{1,3}(?:[.,]\d{3})+)\s*[đ₫]", body_text)
            if not m:
                m = re.search(r"(\d{1,3}(?:[.,]\d{3})+)\s*[đ₫]", body_text)

            price = int(re.sub(r"[^\d]", "", m.group(1))) if m else 0
            if name and 150000 <= price <= 500000000:
                path = urlparse(url).path.strip("/")
                sku = path.split("-")[-1].upper()
                return {
                    "sku_or_slug": sku,
                    "product_name": re.sub(r"\s+", " ", name),
                    "price_vnd": price,
                    "url": url,
                }
        except Exception:
            pass
        finally:
            await page.close()
        return None


async def run_all(urls):
    results = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"]
        )
        context = await browser.new_context(
            viewport={"width": 1280, "height": 800},
            locale="vi-VN",
            timezone_id="Asia/Ho_Chi_Minh",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        )
        await context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        await context.route("**/*", lambda route: route.abort() if route.request.resource_type in ("image", "media", "font", "stylesheet") else route.continue_())

        sem = asyncio.Semaphore(CONCURRENCY)
        tasks = [scrape_one(context, sem, u) for u in urls]
        for idx, coro in enumerate(asyncio.as_completed(tasks), 1):
            item = await coro
            if item:
                results.append(item)
            if idx % 100 == 0 or idx == len(urls):
                print(f"Đã quét {idx}/{len(urls)} sản phẩm — Lấy thành công {len(results)} giá...")

        await browser.close()
    return results


def main():
    now_vn = get_vn_now()
    today_str = now_vn.strftime("%Y-%m-%d")
    scraped_at_str = now_vn.strftime("%Y-%m-%d %H:%M:%S")

    urls = get_all_product_urls_from_sitemap()
    print(f"Tìm thấy {len(urls)} link sản phẩm thật của Izola trong sitemap. Bắt đầu quét song song {CONCURRENCY} luồng...")

    results = asyncio.run(run_all(urls))
    print(f"HOÀN TẤT! Đã lấy sạch {len(results)}/{len(urls)} sản phẩm Izola.")

    os.makedirs(os.path.dirname(OUTPUT_FILE), exist_ok=True)
    cutoff_date = (now_vn - timedelta(days=DAYS_TO_KEEP)).strftime("%Y-%m-%d")

    existing_rows = []
    if os.path.exists(OUTPUT_FILE):
        with open(OUTPUT_FILE, "r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                d = (row.get("date") or "").strip()
                if d and d >= cutoff_date and d != today_str:
                    existing_rows.append(row)

    seen_urls = set()
    today_rows = []
    for item in sorted(results, key=lambda x: x["product_name"]):
        if item["url"] in seen_urls:
            continue
        seen_urls.add(item["url"])
        today_rows.append({
            "date": today_str,
            "scraped_at": scraped_at_str,
            "sku_or_slug": item["sku_or_slug"],
            "product_name": item["product_name"],
            "price_vnd": item["price_vnd"],
            "url": item["url"],
        })

    all_rows = existing_rows + today_rows
    fieldnames = ["date", "scraped_at", "sku_or_slug", "product_name", "price_vnd", "url"]

    with open(OUTPUT_FILE, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(all_rows)


if __name__ == "__main__":
    main()
