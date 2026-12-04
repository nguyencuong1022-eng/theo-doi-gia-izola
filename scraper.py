import csv
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
import xml.etree.ElementTree as ET
import requests
from playwright.sync_api import sync_playwright

BASE_URL = "https://izola.vn"
OUTPUT_FILE = "data/price_history_7d.csv"
DAYS_TO_KEEP = 7


def get_vn_now():
    return datetime.now(timezone(timedelta(hours=7)))


def parse_price(text):
    if not text:
        return 0
    matches = re.findall(r"(\d{1,3}(?:[.,]\d{3})+)\s*[đ₫]?", text)
    valid_prices = []
    for m in matches:
        val = int(re.sub(r"[^\d]", "", m))
        if 200000 <= val <= 300000000:
            valid_prices.append(val)
    return min(valid_prices) if valid_prices else 0


def extract_products_from_dom(page):
    """Lấy đúng tiêu đề sản phẩm (từ thẻ a/h3/img alt) và giá bán thực tế."""
    raw_items = page.evaluate("""() => {
        const results = [];
        const links = Array.from(document.querySelectorAll('a[href]'));
        for (const a of links) {
            const href = a.href || '';
            if (!href.startsWith('https://izola.vn/')) continue;
            const path = new URL(href).pathname.replace(/^\\/|\\/$/g, '');
            if (!path || path.includes('/')) continue;
            if (!path.includes('-') || !/\\d/.test(path)) continue;

            // Ưu tiên lấy tên chuẩn từ thẻ link chữ hoặc thuộc tính title/alt của ảnh
            let cleanTitle = (a.getAttribute('title') || a.innerText || '').trim();
            if (!cleanTitle || cleanTitle.length < 8 || /^\\d/.test(cleanTitle)) {
                const img = a.querySelector('img[alt]');
                if (img) cleanTitle = (img.getAttribute('alt') || '').trim();
            }

            // Leo tối đa 4 cấp thẻ cha để lấy khối chứa giá tiền
            let card = a;
            for (let i = 0; i < 4; i++) {
                if (!card.parentElement) break;
                const parentText = card.parentElement.innerText || '';
                if (/\\d{1,3}([.,]\\d{3})+/.test(parentText) && parentText.length < 700) {
                    card = card.parentElement;
                    break;
                }
                card = card.parentElement;
            }
            const text = (card.innerText || '').trim();
            if (text.length >= 10 && text.length < 800) {
                results.push({
                    href: href.split('?')[0].replace(/\\/$/, ''),
                    title: cleanTitle,
                    text: text
                });
            }
        }
        return results;
    }""")

    products = {}
    for item in raw_items:
        url = item["href"]
        path = urlparse(url).path.strip("/")
        price = parse_price(item["text"])
        if price <= 0:
            continue

        # Chọn tên sản phẩm sạch, loại bỏ các đoạn mô tả tiện ích
        title = re.sub(r"\s+", " ", item.get("title", "")).strip()
        if len(title) < 10 or re.search(r"(^\d[\d.,]*\s*[đ₫]?$|^-\d+%$|hoạt động siêu êm|màn hình hiển thị|dưới \d+m|từ \d+ đến)", title, re.I):
            lines = [ln.strip() for ln in item["text"].splitlines() if ln.strip()]
            candidates = [
                ln for ln in lines
                if len(ln) >= 12
                and not ln.isdigit()
                and not re.search(r"(^\d[\d.,]*\s*[đ₫]?$|^-\d+%$|bán chạy|trả góp|tạm hết hàng|quà tặng|đã bán|suất|vừa mở bán|hoạt động siêu êm|màn hình hiển thị|dưới \d+m|từ \d+ đến|cửa ngang|cửa trên|có inverter|không inverter|truyền động)", ln, re.I)
            ]
            title = candidates[0] if candidates else ""

        if title:
            sku = path.split("-")[-1].upper() if "-" in path else path
            # Nếu đã có URL này, ưu tiên giữ bản có tên đầy đủ hơn
            if url not in products or len(title) > len(products[url]["product_name"]):
                products[url] = {
                    "sku_or_slug": sku,
                    "product_name": title,
                    "price_vnd": price,
                    "url": url,
                }
    return products


def get_all_category_urls_from_sitemap():
    """Lấy toàn bộ link danh mục / nhóm hàng / thương hiệu từ sitemap.xml."""
    cat_urls = set()
    try:
        resp = requests.get(f"{BASE_URL}/sitemap.xml", headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        if resp.status_code == 200 and "<" in resp.text:
            root = ET.fromstring(resp.text.encode("utf-8"))
            for elem in root.iter():
                if elem.tag.endswith("loc") and elem.text:
                    loc = elem.text.strip().rstrip("/")
                    parsed = urlparse(loc)
                    if parsed.netloc not in ("izola.vn", "www.izola.vn"):
                        continue
                    p = parsed.path.strip("/")
                    if not p:
                        continue
                    if any(k in p for k in ("tin-tuc", "meo-vat", "chinh-sach", "lien-he", "gioi-thieu", "huong-dan", "khuyen-mai/")):
                        continue
                    # Link danh mục nằm trong thư mục con hoặc không kết thúc bằng mã SKU in hoa dài
                    slug = p.split("/")[-1]
                    if "/" in p or not re.search(r"-[A-Z0-9]{4,}$", slug):
                        cat_urls.add(loc)
    except Exception:
        pass
    return sorted(cat_urls)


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

        # 1. Quét trang chủ và gom toàn bộ link danh mục trên menu + sitemap
        page.goto(BASE_URL, wait_until="domcontentloaded", timeout=15000)
        page.wait_for_timeout(2500)
        for _ in range(4):
            page.mouse.wheel(0, 1800)
            page.wait_for_timeout(600)
        all_products.update(extract_products_from_dom(page))

        dom_cats = page.evaluate("""() => {
            const set = new Set();
            for (const a of document.querySelectorAll('a[href]')) {
                const href = a.href || '';
                if (!href.startsWith('https://izola.vn/')) continue;
                const p = new URL(href).pathname.replace(/^\\/|\\/$/g, '');
                if (!p) continue;
                if (!/(tin-tuc|meo-vat|chinh-sach|lien-he|gioi-thieu|huong-dan|dang-nhap|gio-hang)/.test(p)) {
                    if (p.includes('/') || !/-[A-Z0-9]{4,}$/.test(p)) {
                        set.add(href.split('?')[0].replace(/\\/$/, ''));
                    }
                }
            }
            return Array.from(set);
        }""")

        all_cats = sorted(set(dom_cats) | set(get_all_category_urls_from_sitemap()))
        print(f"Tìm thấy tổng cộng {len(all_cats)} trang danh mục/nhóm hàng trên Izola.")

        # 2. Quét toàn bộ danh mục + tự động bấm 'Xem thêm' cho đến khi hết sản phẩm trong từng mục
        for idx, cat_url in enumerate(all_cats, 1):
            try:
                page.goto(cat_url, wait_until="domcontentloaded", timeout=10000)
                page.wait_for_timeout(1500)
                # Bấm nút "Xem thêm" tối đa 15 lần để bung hết các trang tiếp theo
                for _ in range(15):
                    btn = page.locator("button:has-text('Xem thêm'), a:has-text('Xem thêm')").first
                    if btn.count() > 0 and btn.is_visible():
                        btn.click()
                        page.wait_for_timeout(900)
                    else:
                        break
                page.mouse.wheel(0, 2000)
                page.wait_for_timeout(500)
                found = extract_products_from_dom(page)
                all_products.update(found)
                if idx % 10 == 0 or idx == len(all_cats):
                    print(f"[{idx}/{len(all_cats)}] Đã gom được {len(all_products)} sản phẩm...")
            except Exception:
                continue

        browser.close()

    results = list(all_products.values())
    print(f"HOÀN TẤT! Tổng số sản phẩm Izola lấy được: {len(results)}")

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
