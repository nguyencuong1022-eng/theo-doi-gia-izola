import csv
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse
import xml.etree.ElementTree as ET

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://izola.vn"
OUTPUT_FILE = "data/price_history_7d.csv"
DAYS_TO_KEEP = 7
MAX_URLS = 2500
MAX_WORKERS = 12
REQUEST_TIMEOUT = 15

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "vi-VN,vi;q=0.9,en;q=0.8",
}

EXCLUDED_PATHS = (
    "/tin-tuc", "/blog", "/chinh-sach", "/lien-he", "/gioi-thieu",
    "/huong-dan", "/gio-hang", "/thanh-toan", "/tai-khoan", "/tim-kiem",
    "/khuyen-mai", "/tuyen-dung", "/he-thong-cua-hang"
)


def get_vn_now():
    return datetime.now(timezone(timedelta(hours=7)))


def normalize_url(url):
    parsed = urlparse(url)
    clean = f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
    return clean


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
    # Link sản phẩm izola thường có dấu gạch ngang và chứa ít nhất 1 chữ số (kích thước, dung tích, model...)
    slug = path.strip("/").split("/")[-1]
    return "-" in slug and bool(re.search(r"\d", slug))


def fetch_sitemap_urls():
    urls = set()
    sitemap_candidates = [
        f"{BASE_URL}/sitemap.xml",
        f"{BASE_URL}/sitemap_products.xml",
        f"{BASE_URL}/product-sitemap.xml",
    ]
    visited_sitemaps = set()

    while sitemap_candidates:
        sm_url = sitemap_candidates.pop(0)
        if sm_url in visited_sitemaps:
            continue
        visited_sitemaps.add(sm_url)
        try:
            resp = requests.get(sm_url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
            if resp.status_code != 200 or "<" not in resp.text:
                continue
            root = ET.fromstring(resp.text.encode("utf-8"))
            for elem in root.iter():
                if elem.tag.endswith("loc") and elem.text:
                    loc = elem.text.strip()
                    if loc.endswith(".xml"):
                        if loc not in visited_sitemaps:
                            sitemap_candidates.append(loc)
                    elif is_candidate_product_url(loc):
                        urls.add(normalize_url(loc))
        except Exception:
            continue
    return urls


def crawl_homepage_and_categories():
    urls = set()
    to_visit = [BASE_URL]
    visited = set()

    while to_visit and len(visited) < 60:
        current = to_visit.pop(0)
        if current in visited:
            continue
        visited.add(current)
        try:
            resp = requests.get(current, headers=HEADERS, timeout=REQUEST_TIMEOUT)
            if resp.status_code != 200:
                continue
            soup = BeautifulSoup(resp.text, "lxml")
            for a in soup.find_all("a", href=True):
                full_url = normalize_url(urljoin(BASE_URL, a["href"]))
                parsed = urlparse(full_url)
                if parsed.netloc not in ("izola.vn", "www.izola.vn"):
                    continue
                if is_candidate_product_url(full_url):
                    urls.add(full_url)
                elif len(visited) < 40 and parsed.path.count("/") <= 2 and full_url not in visited:
                    if not any(parsed.path.lower().startswith(p) for p in EXCLUDED_PATHS):
                        to_visit.append(full_url)
        except Exception:
            continue
    return urls


def parse_price_number(raw):
    if raw is None:
        return 0
    if isinstance(raw, (int, float)):
        val = int(round(raw))
        return val if 50000 <= val <= 1000000000 else 0
    digits = re.sub(r"[^\d]", "", str(raw))
    if not digits:
        return 0
    val = int(digits)
    return val if 50000 <= val <= 1000000000 else 0


def extract_from_json_ld(soup):
    for script in soup.find_all("script", type="application/ld+json"):
        if not script.string:
            continue
        try:
            data = json.loads(script.string)
            items = data if isinstance(data, list) else [data]
            for item in items:
                if not isinstance(item, dict):
                    continue
                graph = item.get("@graph")
                if isinstance(graph, list):
                    items.extend(graph)
                if item.get("@type") == "Product":
                    name = (item.get("name") or "").strip()
                    sku = (item.get("sku") or item.get("mpn") or "").strip()
                    offers = item.get("offers")
                    price = 0
                    if isinstance(offers, dict):
                        price = parse_price_number(offers.get("price") or offers.get("lowPrice"))
                    elif isinstance(offers, list) and offers:
                        price = parse_price_number(offers[0].get("price") or offers[0].get("lowPrice"))
                    if name and price > 0:
                        return name, price, sku
        except Exception:
            continue
    return "", 0, ""


def scrape_product(url):
    try:
        time.sleep(0.05)
        resp = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        if resp.status_code != 200:
            return None

        soup = BeautifulSoup(resp.text, "lxml")

        # 1. Ưu tiên đọc dữ liệu chuẩn JSON-LD Schema Product
        name, price, sku = extract_from_json_ld(soup)

        # 2. Fallback đọc thẻ H1 và các thẻ giá phổ biến trên trang chi tiết sản phẩm
        if not name:
            h1 = soup.find("h1")
            if h1:
                name = h1.get_text(" ", strip=True)

        if not name:
            return None

        if price <= 0:
            meta_price = soup.find("meta", property="product:price:amount") or soup.find("meta", itemprop="price")
            if meta_price and meta_price.get("content"):
                price = parse_price_number(meta_price["content"])

        if price <= 0:
            price_selectors = [
                "[itemprop='price']",
                ".special-price .price",
                ".product-price",
                ".price-new",
                ".current-price",
                ".gia-ban",
                ".price",
                "[class*='price']",
            ]
            for sel in price_selectors:
                for el in soup.select(sel):
                    # Bỏ qua giá gạch ngang (giá niêm yết cũ)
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
            return None

        slug = urlparse(url).path.strip("/").split("/")[-1]
        if not sku:
            parts = slug.split("-")
            sku = parts[-1].upper() if parts else slug

        return {
            "sku_or_slug": sku,
            "product_name": name,
            "price_vnd": price,
            "url": url,
        }
    except Exception:
        return None


def main():
    now_vn = get_vn_now()
    today_str = now_vn.strftime("%Y-%m-%d")
    scraped_at_str = now_vn.strftime("%Y-%m-%d %H:%M:%S")

    print("Đang thu thập danh sách URL từ izola.vn...")
    urls = fetch_sitemap_urls()
    if len(urls) < 50:
        urls.update(crawl_homepage_and_categories())

    url_list = sorted(urls)[:MAX_URLS]
    print(f"Tìm thấy {len(url_list)} URL sản phẩm tiềm năng. Bắt đầu lấy giá...")

    results = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {executor.submit(scrape_product, u): u for u in url_list}
        for future in as_completed(futures):
            item = future.result()
            if item:
                results.append(item)

    print(f"Đã lấy giá thành công cho {len(results)} sản phẩm.")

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
