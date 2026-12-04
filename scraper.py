import csv
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse
from playwright.sync_api import sync_playwright

BASE_URL = "https://izola.vn"
OUTPUT_FILE = "data/price_history_7d.csv"
DAYS_TO_KEEP = 7

CATEGORY_PATHS = [
    "/tivi",
    "/may-lanh",
    "/may-giat",
    "/tu-lanh",
    "/tu-dong-tu-mat",
    "/may-loc-nuoc",
    "/gia-dung",
    "/noi-chien-khong-dau",
    "/noi-com-dien",
    "/bep-tu-bep-hong-ngoai",
    "/may-say-quan-ao",
    "/loa-am-thanh",
]


def get_vn_now():
    return datetime.now(timezone(timedelta(hours=7)))


def parse_price(text):
    if not text:
        return 0
    m = re.search(r"(\d{1,3}(?:[.,]\d{3})+)\s*[đ₫]", text)
    if not m:
        return 0
    val = int(re.sub(r"[^\d]", "", m.group(1)))
    return val if 100000 <= val <= 500000000 else 0


def extract_cards_from_page(page):
    items = page.evaluate("""() => {
        const out = [];
        for (const a of document.querySelectorAll('a[href]')) {
            const text = (a.innerText || '').trim();
            if (text.length >= 8 && /\\d{1,3}([.,]\\d{3})+\\s*[đ₫]/.test(text)) {
                out.push({ href: a.href, text: text });
            }
        }
        return out;
    }""")

    products = {}
    for item in items:
        url = item["href"].split("?")[0].rstrip("/")
        parsed = urlparse(url)
        if parsed.netloc not in ("izola.vn", "www.izola.vn"):
            continue
        path = parsed.path.strip("/")
        if not path or "/" in path:
            continue

        lines = [ln.strip() for ln in item["text"].splitlines() if ln.strip()]
        price = 0
        name_candidates = []
        for ln in lines:
            p = parse_price(ln)
            if p > 0 and price == 0:
                price = p
            elif not re.search(r"(^\d[\d.,]*\s*[đ₫]?$|^-\d+%$|bán chạy|trả góp|tạm hết hàng|quà tặng)", ln, re.I):
                if len(ln) >= 8:
                    name_candidates.append(ln)

        if price > 0 and name_candidates:
            name = max(name_candidates, key=len)
            sku = path.split("-")[-1].upper() if "-" in path else path
            products[url] = {
                "sku_or_slug": sku,
                "product_name": name,
                "price_vnd": price,
                "url": url,
            }
    return products


def main():
    now_vn = get_vn_now()
    today_str = now_vn.strftime("%Y-%m-%d")
    scraped_at_str = now_vn.strftime("%Y-%m-%d %H:%M:%S")
    all_products = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"]
        )
        context = browser.new_context(
            viewport={"width": 1366, "height": 900},
            locale="vi-VN",
            timezone_id="Asia/Ho_Chi_Minh",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        )
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        context.route("**/*", lambda route: route.abort() if route.request.resource_type in ("image", "media", "font") else route.continue_())
        page = context.new_page()

        pages_to_crawl = [BASE_URL] + [urljoin(BASE_URL, c) for c in CATEGORY_PATHS]
        for cat_url in pages_to_crawl:
            try:
                page.goto(cat_url, wait_until="domcontentloaded", timeout=10000)
                page.wait_for_timeout(1500)
                for _ in range(5):
                    btn = page.locator("button:has-text('Xem thêm'), a:has-text('Xem thêm')").first
                    if btn.count() > 0 and btn.is_visible():
                        btn.click()
                        page.wait_for_timeout(800)
                    else:
                        break
                found = extract_cards_from_page(page)
                all_products.update(found)
                print(f"Quét {cat_url}: gom được {len(all_products)} sản phẩm")
            except Exception:
                continue

        browser.close()

    results = list(all_products.values())
    print(f"HOÀN TẤT! Tổng cộng lấy được {len(results)} sản phẩm từ Izola.")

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

    today_rows = [
        {
            "date": today_str,
            "scraped_at": scraped_at_str,
            "sku_or_slug": item["sku_or_slug"],
            "product_name": item["product_name"],
            "price_vnd": item["price_vnd"],
            "url": item["url"],
        }
        for item in sorted(results, key=lambda x: x["product_name"])
    ]

    all_rows = existing_rows + today_rows
    fieldnames = ["date", "scraped_at", "sku_or_slug", "product_name", "price_vnd", "url"]

    with open(OUTPUT_FILE, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(all_rows)


if __name__ == "__main__":
    main()
