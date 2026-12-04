import csv
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

BASE_URL = "https://izola.vn"
OUTPUT_FILE = "data/price_history_7d.csv"
DAYS_TO_KEEP = 7
MAX_URLS = 800

EXCLUDED_PATHS = (
    "/tin-tuc", "/blog", "/chinh-sach", "/lien-he", "/gioi-thieu",
    "/huong-dan", "/gio-hang", "/thanh-toan", "/tai-khoan", "/tim-kiem",
    "/khuyen-mai", "/tuyen-dung", "/he-thong-cua-hang"
)


def get_vn_now():
    return datetime.now(timezone(timedelta(hours=7)))


def is_candidate_product_url(url):
    parsed = urlparse(url)
    if parsed.netloc not in ("izola.vn", "www.izola.vn"):
        return False
    path = parsed.path.rstrip("/")
    if not path or path == "/":
        return False
    lower_path = path.lower()
    if any(lower_path.startswith(p) for p in EXCLUDED_PATHS):
        return False
    if any(lower_path.endswith(ext) for ext in (".jpg", ".png", ".webp", ".pdf", ".xml", ".css", ".js")):
        return False
    slug = path.strip("/").split("/")[-1]
    return "-" in slug and bool(re.search(r"\d", slug))


def fetch_sitemap_urls():
    urls = set()
    sitemap_candidates = [
        f"{BASE_URL}/sitemap.xml",
        f"{BASE_URL}/sitemap_products.xml",
        f"{BASE_URL}/product-sitemap.xml",
    ]
    visited = set()
    headers = {"User-Agent": "Mozilla/5.0"}

    while sitemap_candidates:
        sm_url = sitemap_candidates.pop(0)
        if sm_url in visited:
            continue
        visited.add(sm_url)
        try:
            resp = requests.get(sm_url, headers=headers, timeout=15)
            if resp.status_code != 200 or "<" not in resp.text:
                continue
            root = ET.fromstring(resp.text.encode("utf-8"))
            for elem in root.iter():
                if elem.tag.endswith("loc") and elem.text:
                    loc = elem.text.strip()
                    if loc.endswith(".xml"):
                        if loc not in visited:
                            sitemap_candidates.append(loc)
                    elif is_candidate_product_url(loc):
                        parsed = urlparse(loc)
                        urls.add(f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/"))
        except Exception:
            continue
    return sorted(urls)[:MAX_URLS]


def parse_price_number(raw):
    if not raw:
        return 0
    digits = re.sub(r"[^\d]", "", str(raw))
    if not digits:
        return 0
    val = int(digits)
    return val if 100000 <= val <= 500000000 else 0


def extract_price_from_html(html):
    soup = BeautifulSoup(html, "lxml")
    h1 = soup.find("h1")
    name = h1.get_text(" ", strip=True) if h1 else ""
    if not name:
        return "", 0

    price = 0
    selectors = [
        "[itemprop='price']",
        ".special-price .price",
        ".product-price",
        ".price-new",
        ".current-price",
        ".gia-ban",
        ".price",
        "[class*='price']",
    ]
    for sel in selectors:
        for el in soup.select(sel):
            cls_str = " ".join(el.get("class", [])).lower()
            if any(k in cls_str for k in ("old", "compare", "del", "through", "gach")):
                continue
            candidate = parse_price_number(el.get("content") or el.get_text(" ", strip=True))
            if candidate > 0:
                price = candidate
                break
        if price > 0:
            break

    if price <= 0:
        body_text = soup.get_text(" ", strip=True)
        for m in re.finditer(r"(\d{1,3}(?:[.,]\d{3})+)\s*(?:đ|₫|VND)", body_text, re.IGNORECASE):
            candidate = parse_price_number(m.group(1))
            if candidate > 0:
                price = candidate
                break

    return name, price


def main():
    now_vn = get_vn_now()
    today_str = now_vn.strftime("%Y-%m-%d")
    scraped_at_str = now_vn.strftime("%Y-%m-%d %H:%M:%S")

    print("Đang thu thập danh sách URL từ sitemap izola.vn...")
    url_list = fetch_sitemap_urls()
    print(f"Sẽ quét {len(url_list)} URL bằng trình duyệt Chromium...")

    results = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        )
        context.route("**/*", lambda route: route.abort() if route.request.resource_type in ("image", "media", "font") else route.continue_())
        page = context.new_page()

        for idx, url in enumerate(url_list, 1):
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=15000)
                page.wait_for_timeout(800)
                name, price = extract_price_from_html(page.content())
                if name and price > 0:
                    slug = urlparse(url).path.strip("/").split("/")[-1]
                    sku = slug.split("-")[-1].upper() if "-" in slug else slug
                    results.append({
                        "sku_or_slug": sku,
                        "product_name": name,
                        "price_vnd": price,
                        "url": url,
                    })
                if idx % 100 == 0:
                    print(f"Đã xử lý {idx}/{len(url_list)} URL — Lấy được {len(results)} sản phẩm...")
            except Exception:
                continue

        browser.close()

    print(f"Hoàn tất! Đã lấy giá thành công cho {len(results)} sản phẩm.")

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
