import csv
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse
from playwright.sync_api import sync_playwright

BASE_URL = "https://izola.vn"
OUTPUT_FILE = "data/price_history_7d.csv"
DAYS_TO_KEEP = 7


def get_vn_now():
    return datetime.now(timezone(timedelta(hours=7)))


def parse_price(text):
    if not text:
        return 0
    # Tìm tất cả con số dạng 3.990.000đ hoặc 3.990.000
    matches = re.findall(r"(\d{1,3}(?:[.,]\d{3})+)\s*[đ₫]?", text)
    valid_prices = []
    for m in matches:
        val = int(re.sub(r"[^\d]", "", m))
        if 200000 <= val <= 300000000:
            valid_prices.append(val)
    # Nếu có 2 mức giá (giá gốc và giá giảm), lấy giá nhỏ hơn (giá bán thực tế)
    return min(valid_prices) if valid_prices else 0


def extract_products_from_dom(page):
    """Quét mọi khối chứa link sản phẩm và giá tiền xung quanh nó."""
    raw_items = page.evaluate("""() => {
        const results = [];
        const links = Array.from(document.querySelectorAll('a[href]'));
        for (const a of links) {
            const href = a.href || '';
            if (!href.startsWith('https://izola.vn/')) continue;
            const path = new URL(href).pathname.replace(/^\\/|\\/$/g, '');
            if (!path || path.includes('/')) continue;
            if (!path.includes('-') || !/\\d/.test(path)) continue;

            // Leo lên tối đa 4 cấp thẻ cha để lấy trọn vẹn khối thẻ sản phẩm (bao gồm cả tên và giá)
            let card = a;
            for (let i = 0; i < 4; i++) {
                if (!card.parentElement) break;
                const parentText = card.parentElement.innerText || '';
                if (/\\d{1,3}([.,]\\d{3})+/.test(parentText) && parentText.length < 600) {
                    card = card.parentElement;
                    break;
                }
                card = card.parentElement;
            }
            const text = (card.innerText || '').trim();
            if (text.length >= 10 && text.length < 700) {
                results.push({ href: href.split('?')[0].replace(/\\/$/, ''), text: text });
            }
        }
        return results;
    }""")

    products = {}
    for item in raw_items:
        url = item["href"]
        path = urlparse(url).path.strip("/")
        lines = [ln.strip() for ln in item["text"].splitlines() if ln.strip()]

        price = parse_price(item["text"])
        if price <= 0:
            continue

        # Lọc lấy dòng tên sản phẩm (bỏ qua dòng giá, phần trăm giảm, thông số ngắn)
        name_candidates = []
        for ln in lines:
            if re.search(r"(^\d[\d.,]*\s*[đ₫]?$|^-\d+%$|bán chạy|trả góp|tạm hết hàng|quà tặng|đã bán|suất|vừa mở bán)", ln, re.I):
                continue
            if len(ln) >= 12 and not ln.isdigit():
                name_candidates.append(ln)

        if name_candidates:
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

        # 1. Mở trang chủ Izola, cuộn trang để kích hoạt tải sản phẩm và tự động gom các link danh mục thật
        page.goto(BASE_URL, wait_until="domcontentloaded", timeout=15000)
        page.wait_for_timeout(3000)
        for _ in range(4):
            page.mouse.wheel(0, 1500)
            page.wait_for_timeout(800)

        all_products.update(extract_products_from_dom(page))
        print(f"Trang chủ: gom được {len(all_products)} sản phẩm")

        # Tự động lấy tối đa 20 đường link danh mục / bộ sưu tập có sẵn trên trang chủ
        cat_links = page.evaluate("""() => {
            const set = new Set();
            for (const a of document.querySelectorAll('a[href]')) {
                const href = a.href || '';
                if (!href.startsWith('https://izola.vn/')) continue;
                const p = new URL(href).pathname.replace(/^\\/|\\/$/g, '');
                if (!p) continue;
                // Link danh mục thường nằm trong thư mục con hoặc không chứa số model dài
                if (p.includes('/') || (!/\\d{3,}/.test(p) && p.split('-').length <= 4)) {
                    if (!/(tin-tuc|meo-vat|chinh-sach|lien-he|gioi-thieu|huong-dan|dang-nhap|gio-hang)/.test(p)) {
                        set.add(href.split('?')[0].replace(/\\/$/, ''));
                    }
                }
            }
            return Array.from(set).slice(0, 20);
        }""")

        print(f"Tìm thấy {len(cat_links)} link danh mục thật trên Izola.")
        for cat_url in cat_links:
            try:
                page.goto(cat_url, wait_until="domcontentloaded", timeout=12000)
                page.wait_for_timeout(2000)
                page.mouse.wheel(0, 1500)
                page.wait_for_timeout(800)
                found = extract_products_from_dom(page)
                all_products.update(found)
                print(f"Quét {cat_url}: tổng gom được {len(all_products)} sản phẩm")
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
