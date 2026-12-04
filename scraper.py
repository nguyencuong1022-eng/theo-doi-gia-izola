import csv
import json
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

BASE_URL = "https://izola.vn"
OUTPUT_FILE = "data/price_history_7d.csv"
DAYS_TO_KEEP = 7
MAX_CATEGORIES = 200
MAX_LOAD_MORE_CLICKS = 20
MIN_PRICE = 200_000
MAX_PRICE = 300_000_000


def get_vn_now():
    return datetime.now(timezone(timedelta(hours=7)))


def parse_price(value):
    """Return a plausible VND price from displayed or structured price text."""
    if value is None:
        return 0

    text = str(value).strip()
    if not text:
        return 0

    # JSON-LD often stores prices as a plain number (for example, "2990000").
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        amount = int(float(text))
        return amount if MIN_PRICE <= amount <= MAX_PRICE else 0

    # Match formatted VND amounts such as 2.990.000₫ or 2,990,000 đ.
    matches = re.findall(r"\d{1,3}(?:[.,]\d{3})+", text)
    for match in matches:
        amount = int(re.sub(r"\D", "", match))
        if MIN_PRICE <= amount <= MAX_PRICE:
            return amount

    # Some pages show the amount without separators.
    if re.search(r"[₫đ]|VND|VNĐ", text, re.IGNORECASE):
        matches = re.findall(r"\d{6,9}", text)
        for match in matches:
            amount = int(match)
            if MIN_PRICE <= amount <= MAX_PRICE:
                return amount
    return 0


def is_product_url(url):
    parsed = urlparse(url)
    if parsed.hostname not in {"izola.vn", "www.izola.vn"}:
        return False
    path = parsed.path.strip("/")
    if not path or ".c" in path.lower() or "/" in path:
        return False
    # Izola product URLs end in a SKU after the final hyphen; category URLs
    # commonly end in .c and are filtered above.
    sku = path.rsplit("-", 1)[-1]
    return "-" in path and bool(re.search(r"\d", sku))


def clean_title(value):
    title = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(title) < 8 or len(title) > 250:
        return ""
    if re.fullmatch(r"[\d.,\s₫đ%-]+", title):
        return ""
    if re.search(
        r"(^-?\d+%$|bán chạy|trả góp|tạm hết hàng|quà tặng|đã bán|"
        r"xem thêm|vừa mở bán|hoạt động siêu êm|màn hình hiển thị)",
        title,
        re.IGNORECASE,
    ):
        return ""
    return title


def product_from_jsonld(value, page_url):
    """Extract Product objects from JSON-LD, including @graph and offers."""
    found = []
    if isinstance(value, list):
        for item in value:
            found.extend(product_from_jsonld(item, page_url))
        return found
    if not isinstance(value, dict):
        return found

    types = value.get("@type", [])
    if isinstance(types, str):
        types = [types]
    if any(str(item).lower() == "product" for item in types):
        offers = value.get("offers", {})
        if isinstance(offers, list):
            offers = next((offer for offer in offers if isinstance(offer, dict)), {})
        if not isinstance(offers, dict):
            offers = {}

        price = parse_price(
            offers.get("price")
            or offers.get("lowPrice")
            or value.get("price")
        )
        title = clean_title(value.get("name"))
        url = value.get("url") or page_url
        if isinstance(url, dict):
            url = url.get("@id") or page_url
        if url:
            url = urlparse(str(url))._replace(query="", fragment="").geturl().rstrip("/")
        if title and price and is_product_url(url):
            sku = str(value.get("sku") or urlparse(url).path.strip("/").rsplit("-", 1)[-1]).upper()
            found.append({
                "sku_or_slug": sku,
                "product_name": title,
                "price_vnd": price,
                "url": url,
            })

    # Product data may be nested inside @graph or ItemList.
    for key, child in value.items():
        if key in {"@graph", "itemListElement", "item", "mainEntity"}:
            found.extend(product_from_jsonld(child, page_url))
    return found


def extract_jsonld_products(page):
    products = {}
    scripts = page.locator('script[type="application/ld+json"]').all_inner_texts()
    for raw in scripts:
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        for item in product_from_jsonld(data, page.url):
            products[item["url"]] = item
    return products


def extract_page_data(page):
    """Read product cards and category links without relying on fixed CSS classes."""
    data = page.evaluate("""() => {
      const products = [];
      const categories = new Set();
      const priceSelector = '[class*="price"], [class*="Price"], [class*="gia"], [itemprop="price"]';
      const cleanUrl = (value) => {
        try {
          const url = new URL(value, location.href);
          url.search = '';
          url.hash = '';
          return url.href.replace(/\\/$/, '');
        } catch (_) { return ''; }
      };

      for (const a of document.querySelectorAll('a[href]')) {
        const href = cleanUrl(a.href);
        if (!href) continue;
        const url = new URL(href);
        const path = url.pathname.replace(/^\\/+|\\/+$/g, '');
        if ((url.hostname === 'izola.vn' || url.hostname === 'www.izola.vn') && /\\.c(?:$|\\/)/i.test(path)) {
          categories.add(href);
        }
        if (url.hostname !== 'izola.vn' && url.hostname !== 'www.izola.vn') continue;
        const parts = path.split('/');
        if (parts.length !== 1 || !path.includes('-') || !/\\d/.test(path.split('-').pop())) continue;

        // Find the closest compact card containing a price, rather than taking
        // text from a large parent that may include neighboring products.
        let card = a;
        let bestCard = a;
        for (let depth = 0; depth < 7 && card.parentElement; depth++) {
          card = card.parentElement;
          const text = (card.innerText || '').trim();
          if (text.length > 1000) break;
          if (/\\d{1,3}(?:[.,]\\d{3})+/.test(text)) bestCard = card;
        }
        card = bestCard;

        let title = a.getAttribute('title') || '';
        if (!title) {
          const image = a.querySelector('img[alt]');
          if (image) title = image.getAttribute('alt') || '';
        }
        if (!title) {
          const heading = card.querySelector('h2, h3, h4, [class*="name"], [class*="title"]');
          if (heading) title = heading.innerText || heading.getAttribute('title') || '';
        }

        const priceTexts = [];
        for (const el of card.querySelectorAll(priceSelector)) {
          const text = (el.getAttribute('content') || el.innerText || el.textContent || '').trim();
          if (text && text.length < 100) priceTexts.push(text);
        }
        products.push({
          href,
          title,
          priceTexts,
          cardText: (card.innerText || '').trim().slice(0, 1000)
        });
      }
      return {products, categories: Array.from(categories)};
    }""")
    return data


def extract_products_from_page(page):
    # Prefer official structured product data when Izola provides it.
    products = extract_jsonld_products(page)
    page_data = extract_page_data(page)

    for item in page_data["products"]:
        url = item["href"]
        if not is_product_url(url):
            continue

        title = clean_title(item.get("title"))
        if not title:
            lines = [line.strip() for line in item.get("cardText", "").splitlines() if line.strip()]
            title = next((clean_title(line) for line in lines if clean_title(line)), "")

        price = 0
        for price_text in item.get("priceTexts", []):
            price = parse_price(price_text)
            if price:
                break
        if not price:
            price = parse_price(item.get("cardText", ""))

        if not title or not price:
            continue
        path = urlparse(url).path.strip("/")
        sku = path.rsplit("-", 1)[-1].upper()
        candidate = {
            "sku_or_slug": sku,
            "product_name": title,
            "price_vnd": price,
            "url": url,
        }
        current = products.get(url)
        if current is None or len(candidate["product_name"]) > len(current["product_name"]):
            products[url] = candidate

    return products, page_data["categories"]


def click_load_more(page):
    """Load additional products when a category uses a 'Xem thêm' button."""
    for _ in range(MAX_LOAD_MORE_CLICKS):
        button = page.get_by_text(re.compile(r"Xem thêm", re.IGNORECASE), exact=False).first
        try:
            if not button.count() or not button.is_visible():
                break
            before = page.locator("a[href]").count()
            button.scroll_into_view_if_needed(timeout=3000)
            button.click(timeout=5000)
            page.wait_for_timeout(900)
            after = page.locator("a[href]").count()
            if after <= before:
                break
        except (PlaywrightTimeoutError, Exception):
            break


def main():
    now_vn = get_vn_now()
    today_str = now_vn.strftime("%Y-%m-%d")
    scraped_at_str = now_vn.strftime("%Y-%m-%d %H:%M:%S")
    all_products = {}
    category_queue = []
    visited_categories = set()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        context = browser.new_context(
            viewport={"width": 1366, "height": 900},
            locale="vi-VN",
            timezone_id="Asia/Ho_Chi_Minh",
        )
        page = context.new_page()
        page.set_default_navigation_timeout(30_000)
        page.set_default_timeout(8_000)

        try:
            page.goto(BASE_URL, wait_until="domcontentloaded")
            page.wait_for_timeout(1500)
            products, categories = extract_products_from_page(page)
            all_products.update(products)
            category_queue.extend(categories)
            print(f"Trang chủ: {len(products)} sản phẩm, {len(categories)} danh mục")

            while category_queue and len(visited_categories) < MAX_CATEGORIES:
                category_url = category_queue.pop(0)
                if category_url in visited_categories:
                    continue
                visited_categories.add(category_url)
                try:
                    page.goto(category_url, wait_until="domcontentloaded")
                    page.wait_for_timeout(900)
                    click_load_more(page)
                    products, categories = extract_products_from_page(page)
                    all_products.update(products)
                    category_queue.extend(
                        category for category in categories
                        if category not in visited_categories and category not in category_queue
                    )
                    print(
                        f"[{len(visited_categories)}] {category_url}: "
                        f"{len(products)} sản phẩm; tổng {len(all_products)}"
                    )
                except PlaywrightTimeoutError:
                    print(f"Bỏ qua danh mục do hết thời gian tải: {category_url}")
                except Exception as error:
                    print(f"Lỗi danh mục {category_url}: {error}")
        finally:
            browser.close()

    results = list(all_products.values())
    print(f"Hoàn tất: lấy được {len(results)} sản phẩm từ Izola.")
    if not results:
        # Do not replace good history with an empty file if the site layout changes
        # or blocks the request; let the GitHub Actions run fail visibly instead.
        raise RuntimeError("Không lấy được sản phẩm nào; giữ nguyên dữ liệu CSV hiện có.")

    os.makedirs(os.path.dirname(OUTPUT_FILE), exist_ok=True)
    cutoff_date = (now_vn - timedelta(days=DAYS_TO_KEEP)).strftime("%Y-%m-%d")
    existing_rows = []
    if os.path.exists(OUTPUT_FILE):
        with open(OUTPUT_FILE, "r", encoding="utf-8", newline="") as file:
            for row in csv.DictReader(file):
                date = (row.get("date") or "").strip()
                if date and date >= cutoff_date and date != today_str:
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
        for item in sorted(results, key=lambda product: product["product_name"].casefold())
    ]

    fieldnames = ["date", "scraped_at", "sku_or_slug", "product_name", "price_vnd", "url"]
    with open(OUTPUT_FILE, "w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(existing_rows + today_rows)


if __name__ == "__main__":
    main()
