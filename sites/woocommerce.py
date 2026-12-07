"""Geneerinen WooCommerce Store API -hakija.

cfg: {key, base, category_ids: [...], max_pages, html}
Endpoint: <base>/wp-json/wc/store/v1/products?category=<id>&orderby=date&per_page=100
Jos Store API on suljettu (403) tai html: true, luetaan kategoriasivujen HTML
(osoite haetaan /wp-json/wp/v2/product_cat/<id> -rajapinnasta).
"""
from __future__ import annotations

import html as html_mod
import re

from bs4 import BeautifulSoup

from core.models import Product

from .http import get

_TAG_RE = re.compile(r"<[^>]+>")
_PREORDER_HINT = re.compile(
    r"ennakko|julkaisup|pre-?order|tulossa|saapuu|coming soon|\b20\d\d\b.*(?:julка|ilmesty)",
    re.I,
)


def _clean(s: str) -> str:
    return html_mod.unescape(_TAG_RE.sub("", s or "")).strip()


def _price(prices: dict) -> float | None:
    if not prices:
        return None
    minor = prices.get("currency_minor_unit", 2)
    raw = prices.get("price")
    if raw in (None, ""):
        return None
    try:
        return int(raw) / (10 ** int(minor))
    except (ValueError, TypeError):
        return None


def _iter_pages_http(endpoint: str, cat_id: int, max_pages: int):
    page = 1
    while True:
        r = get(endpoint, params={
            "category": cat_id, "per_page": 100, "page": page,
            "orderby": "date", "order": "desc",
        })
        items = r.json()
        yield items
        total_pages = int(r.headers.get("x-wp-totalpages", "1") or "1")
        if not items or page >= total_pages or page >= max_pages:
            break
        page += 1


def fetch(cfg: dict) -> list[Product]:
    if cfg.get("html"):
        return _fetch_html(cfg)
    base = cfg["base"].rstrip("/")
    prefix = cfg["key"]
    endpoint = f"{base}/wp-json/wc/store/v1/products"
    max_pages = cfg.get("max_pages", 6)
    out: dict[str, Product] = {}

    try:
        for cat_id in cfg["category_ids"]:
            for items in _iter_pages_http(endpoint, cat_id, max_pages):
                for it in items or []:
                    p = _to_product(base, prefix, it)
                    out[p.key] = p
    except RuntimeError as e:
        if not str(e).startswith("403"):
            raise
        return _fetch_html(cfg)
    return list(out.values())


def _fetch_html(cfg: dict) -> list[Product]:
    base = cfg["base"].rstrip("/")
    prefix = cfg["key"]
    max_pages = cfg.get("max_html_pages", 20)
    out: dict[str, Product] = {}

    for cat_id in cfg["category_ids"]:
        link = get(f"{base}/wp-json/wp/v2/product_cat/{cat_id}",
                   headers={"Accept": "application/json"}).json()["link"].rstrip("/")
        for page in range(1, max_pages + 1):
            url = f"{link}/" if page == 1 else f"{link}/page/{page}/"
            soup = BeautifulSoup(get(url).text, "lxml")
            for li in soup.select("li.product"):
                p = _html_to_product(base, prefix, li)
                if p:
                    out[p.key] = p
            if not soup.select_one("a.next.page-numbers"):
                break
    return list(out.values())


def _html_to_product(base: str, prefix: str, li) -> Product | None:
    a = li.select_one("a[href*='/tuote/'], a[href*='/product/'], a.woocommerce-LoopProduct-link")
    if not a:
        return None
    permalink = a["href"]
    title = li.select_one(".product-title, .woocommerce-loop-product__title, h2, h3")
    name = _clean(title.get_text(" ", strip=True) if title else a.get("aria-label", ""))

    price = None
    price_el = li.select_one(".price")
    if price_el:
        for junk in price_el.select("del, small"):  # vanha hinta / ALV 0 -hinta
            junk.decompose()
        amt = price_el.select_one(".woocommerce-Price-amount")
        m = re.search(r"\d[\d\s.]*,\d{2}|\d+(?:\.\d{2})?", amt.get_text(" ", strip=True) if amt else "")
        if m:
            raw = m.group(0).replace(" ", "").replace("\xa0", "")
            raw = raw.replace(".", "").replace(",", ".") if "," in raw else raw
            price = float(raw)

    classes = set(li.get("class", []))
    backorder = "onbackorder" in classes
    in_stock = "instock" in classes
    preorder = backorder or bool(_PREORDER_HINT.search(name))
    return Product(
        key=f"{prefix}:{_key_from_permalink(permalink)}",
        name=name,
        url=permalink,
        price=price,
        in_stock=in_stock and not backorder,
        preorder=preorder,
        status=("Jälkitoimitus / ennakko" if backorder
                else "Varastossa" if in_stock else "Ei varastossa"),
    )


def _to_product(base: str, prefix: str, it: dict) -> Product:
    name = _clean(it.get("name", ""))
    permalink = it.get("permalink") or ""
    key = f"{prefix}:{_key_from_permalink(permalink) or it.get('id')}"
    in_stock = bool(it.get("is_in_stock"))
    backorder = bool(it.get("is_on_backorder"))
    preorder = backorder or bool(_PREORDER_HINT.search(name))
    avail = _clean(it.get("stock_availability", {}).get("text", "")) if isinstance(
        it.get("stock_availability"), dict
    ) else ""
    if backorder and not avail:
        avail = "Jälkitoimitus / ennakko"
    return Product(
        key=key,
        name=name,
        url=permalink or base,
        price=_price(it.get("prices") or {}),
        in_stock=in_stock and not backorder,
        preorder=preorder,
        status=avail or ("Varastossa" if in_stock else "Ei varastossa"),
    )


def _key_from_permalink(url: str) -> str:
    m = re.search(r"/(?:tuote|product|p)/([^/?#]+)", url)
    if m:
        return m.group(1)
    return url.rstrip("/").split("/")[-1] if url else ""
