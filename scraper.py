import csv
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse
from bs4 import BeautifulSoup
import requests

BASE_URL = "https://izola.vn/"
DOMAIN = "izola.vn"
CSV_PATH = "data/price_history_7d.csv"
RETENTION_DAYS = 7
MAX_URLS = 5000
MAX_WORKERS = 4

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8",
}

VN_TZ = timezone(timedelta(hours=7))


def is_same_domain(url: str) -> bool:
    netloc = urlparse(url).netloc.lower().replace("www.", "")
    return netloc == DOMAIN


def fetch_html(url: str, timeout: int = 20) -> str | None:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=timeout)
        resp.raise_for_status()
        resp.encoding = resp.apparent_encoding or "utf-8"
        return resp.text
    except Exception:
        return None


def parse_sitemap_urls(sitemap_url: str, seen_sitemaps: set[str], out_urls: list[str]) -> None:
    if sitemap_url in seen_sitemaps or len(out_urls) >= MAX_URLS * 2:
        return
    seen_sitemaps.add(sitemap_url)

    xml_text = fetch_html(sitemap_url, timeout=20)
    if not xml_text:
        return

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return

    ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}

    for loc in root.findall(".//sm:sitemap/sm:loc", ns):
        if loc.text:
            parse_sitemap_urls(loc.text.strip(), seen_sitemaps, out_urls)

    for loc in root.findall(".//sm:url/sm:loc", ns):
        if loc.text:
            u = loc.text.strip()
            if is_same_domain(u):
                out_urls.append(u)


def is_likely_product_url(url: str) -> bool:
    parsed = urlparse(url)
    path = (parsed.path or "/").lower().strip("/")
    if not path:
        return False
    skip_prefixes = (
        "tin-tuc", "blog", "blogs", "gio-hang", "thanh-toan", "lien-he",
        "chinh-sach", "quan-diem-kinh-doanh", "tai-khoan", "account",
        "cart", "checkout", "danh-muc", "collections", "thuong-hieu",
        "tag", "page", "pages", "doi-tra", "quy-dinh", "huong-dan",
        "gioi-thieu", "bao-hanh", "khuyen-mai", "tuyen-dung", "tra-gop",
        "search", "he-thong-cua-hang"
    )
    if any(path == p or path.startswith(p + "/") for p in skip_prefixes):
        return False
    if path.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".pdf", ".xml")):
        return False
    return True


def extract_links_from_page(page_url: str) -> list[str]:
    html = fetch_html(page_url, timeout=20)
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    found: list[str] = []
    for a in soup.find_all("a", href=True):
        full_url = urljoin(page_url, a["href"]).split("#")[0].split("?")[0].rstrip("/")
        if is_same_domain(full_url) and is_likely_product_url(full_url):
            found.append(full_url)
    return found


def discover_product_urls() -> list[str]:
    urls: list[str] = []
    seen_sitemaps: set[str] = set()

    for sm in [
        urljoin(BASE_URL, "sitemap.xml"),
        urljoin(BASE_URL, "sitemap_index.xml"),
        urljoin(BASE_URL, "product-sitemap.xml"),
    ]:
        parse_sitemap_urls(sm, seen_sitemaps, urls)

    filtered: list[str] = []
    seen_urls: set[str] = set()
    for u in urls:
        clean = u.split("#")[0].split("?")[0].rstrip("/")
        if clean not in seen_urls and is_likely_product_url(clean):
            seen_urls.add(clean)
            filtered.append(clean)
            if len(filtered) >= MAX_URLS:
                break

    if len(filtered) < 50:
        home_links = extract_links_from_page(BASE_URL)
        for u in home_links:
            if u not in seen_urls:
                seen_urls.add(u)
                filtered.append(u)

        seed_categories = list(dict.fromkeys(home_links))[:45]
        for cat_url in seed_categories:
            if len(filtered) >= MAX_URLS:
                break
            for u in extract_links_from_page(cat_url):
                if u not in seen_urls:
                    seen_urls.add(u)
                    filtered.append(u)
                    if len(filtered) >= MAX_URLS:
                        break
            time.sleep(0.2)

    return filtered[:MAX_URLS]


def extract_price_vnd(text: str) -> int | None:
    matches = re.findall(r"(\d{1,3}(?:[.,]\d{3}){1,3})\s*(?:đ|vnđ|vnd|₫)?", text.lower())
    candidates: list[int] = []
    for raw in matches:
        digits = re.sub(r"[.,]", "", raw)
        if digits.isdigit():
            val = int(digits)
            if 100_000 <= val <= 500_000_000:
                candidates.append(val)
    return min(candidates) if candidates else None


def extract_jsonld_price(soup: BeautifulSoup) -> int | None:
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except Exception:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            graph = item.get("@graph", [item])
            for node in graph:
                if isinstance(node, dict) and node.get("@type") == "Product":
                    offers = node.get("offers")
                    if isinstance(offers, list) and offers:
                        offers = offers[0]
                    if isinstance(offers, dict):
                        raw_price = str(offers.get("price") or offers.get("lowPrice") or "")
                        digits = re.sub(r"[^\d]", "", raw_price)
                        if digits.isdigit():
                            val = int(digits)
                            if 100_000 <= val <= 500_000_000:
                                return val
    return None


def scrape_product(url: str, run_date: str, scraped_at: str) -> dict | None:
    time.sleep(0.15)
    html = fetch_html(url, timeout=20)
    if not html:
        return None

    soup = BeautifulSoup(html, "lxml")

    grid_cards = soup.select(".products .product, .product-list .product-item, .product-grid .item, .product-loop")
    detail_box = soup.select_one(
        ".single-product, .product-detail, .product-info, #product-detail, form.cart, .detail-product, .product-details"
    )
    if len(grid_cards) >= 3 and detail_box is None:
        return None

    h1 = soup.find("h1")
    title = h1.get_text(" ", strip=True) if h1 else ""
    if not title and soup.title:
        title = soup.title.get_text(" ", strip=True)
    if not title or title.lower() in ("chi tiết sản phẩm", "sản phẩm", "trang chủ"):
        return None

    price = extract_jsonld_price(soup)

    if price is None:
        search_root = detail_box if detail_box is not None else soup
        price_nodes = search_root.select(
            "[class*='price'], [id*='price'], [class*='gia'], [id*='gia'], .amount, ins, .special-price, .current-price"
        )
        for node in price_nodes:
            txt = node.get_text(" ", strip=True)
            val = extract_price_vnd(txt)
            if val is not None:
                price = val
                break

    if price is None:
        return None

    slug = urlparse(url).path.strip("/").split("/")[-1]
    return {
        "date": run_date,
        "scraped_at": scraped_at,
        "sku_or_slug": slug,
        "product_name": title,
        "price_vnd": price,
        "url": url,
    }


def load_and_prune_history(cutoff_date_str: str) -> list[dict]:
    if not os.path.exists(CSV_PATH):
        return []

    kept: list[dict] = []
    with open(CSV_PATH, mode="r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            row_date = (row.get("date") or "").strip()
            if row_date >= cutoff_date_str:
                kept.append({
                    "date": row_date,
                    "scraped_at": (row.get("scraped_at") or "").strip(),
                    "sku_or_slug": (row.get("sku_or_slug") or "").strip(),
                    "product_name": (row.get("product_name") or "").strip(),
                    "price_vnd": (row.get("price_vnd") or "").strip(),
                    "url": (row.get("url") or "").strip(),
                })
    return kept


def save_history(rows: list[dict]) -> None:
    os.makedirs(os.path.dirname(CSV_PATH), exist_ok=True)
    fieldnames = ["date", "scraped_at", "sku_or_slug", "product_name", "price_vnd", "url"]
    with open(CSV_PATH, mode="w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def main() -> None:
    now_vn = datetime.now(VN_TZ)
    run_date = now_vn.strftime("%Y-%m-%d")
    scraped_at = now_vn.strftime("%Y-%m-%d %H:%M:%S")
    cutoff_date = (now_vn - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d")

    existing_rows = [
        r for r in load_and_prune_history(cutoff_date)
        if r["date"] != run_date
    ]

    urls = discover_product_urls()
    print(f"Tìm thấy {len(urls)} URL ứng viên trên {BASE_URL}")

    new_rows: list[dict] = []
    done_count = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {
            executor.submit(scrape_product, url, run_date, scraped_at): url
            for url in urls
        }
        for future in as_completed(futures):
            done_count += 1
            item = future.result()
            if item:
                new_rows.append(item)
            if done_count % 200 == 0:
                print(f"Đã quét {done_count}/{len(urls)} URL, lấy được {len(new_rows)} sản phẩm...")

    all_rows = existing_rows + new_rows
    save_history(all_rows)
    print(
        f"Hoàn tất ngày {run_date}: lấy được {len(new_rows)} sản phẩm, "
        f"tổng lưu {len(all_rows)} dòng (giữ từ {cutoff_date} trở đi)."
    )


if __name__ == "__main__":
    main()
