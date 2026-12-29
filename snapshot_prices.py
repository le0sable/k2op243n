"""
Снимок цен: только то, что меняется за день.

Полный пищевой срез обходит карточку каждого товара (19 тысяч GET-запросов,
около 19 минут) ради состава, КБЖУ и характеристик. Но всё это неделями не
меняется, а цена, скидка и остаток — меняются, и они целиком лежат уже
в листинге категории. Отсюда дешёвый ежедневный режим: один POST на страницу
категории, около 40 секунд на весь пищевой каталог.

Такие снимки и есть история цен — они дополняют полные срезы. Полный срез нужен реже, раз в неделю, чтобы
подтянуть состав новых товаров.

В самом снимке у товара только код. Название, бренд, фасовка и категория
приходят в том же листинге и попутно вливаются в справочник
`output/products.csv` (см. products.py) — новые товары размечаются в день,
когда впервые попали в снимок, без отдельных запросов.

Использование:
    python snapshot_prices.py                   # output/snapshots/ГГГГ-ММ-ДД.parquet
    python snapshot_prices.py --no-alcohol
    python snapshot_prices.py -o путь.parquet

Требует pandas и pyarrow:  pip install pandas pyarrow
"""

from __future__ import annotations

import argparse
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path

from auchan_parser import MERCHANT_ID, MERCHANT_NAME, WORKERS, APIBlockedError, AuchanAPI
from parse_all_categories import fetch_tree_checked
from parse_food import ALCOHOL_ROOT, FOOD_ROOTS
from products import PRODUCTS_PATH, catalog_record
from products import update as update_products


def snapshot_record(item: dict) -> dict:
    """Плоская запись из элемента листинга.

    Поля читаются ровно так же, как в `build_record` для карточки товара,
    иначе история цен склеится из несопоставимых значений. Цена 0 у API
    означает «в этом магазине товар не продаётся», а не «бесплатно».
    """
    price = item.get("price") or {}
    old_price = item.get("oldPrice") or {}
    stock = item.get("stock") or {}
    discount = item.get("discount") or {}

    return {
        "code": item.get("code"),
        "price": price.get("value") or None,
        "old_price": old_price.get("value") or None,
        "price_per": price.get("per"),
        "in_stock": not stock.get("not_available", True) and bool(stock.get("qty")),
        "stock_qty": stock.get("qty"),
        "discount_percent": discount.get("size"),
        "discount_start": discount.get("date_start"),
        "discount_end": discount.get("date_end"),
    }


def _fetch_categories(api: AuchanAPI, nodes: list[dict], total: int = 0,
                       verbose: bool = True) -> tuple[dict[str, dict], dict[str, dict], list[dict]]:
    """Один проход по списку узлов дерева.
    Возвращает (цены, описания товаров для справочника, узлы с ошибкой)."""
    records: dict[str, dict] = {}
    catalog: dict[str, dict] = {}
    failed: list[dict] = []
    done = 0

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {
            pool.submit(api.list_category, node["code"], MERCHANT_ID): node
            for node in nodes
        }
        for future in as_completed(futures):
            node = futures[future]
            done += 1
            try:
                items = future.result()
            except APIBlockedError:
                raise
            except Exception as exc:  # сеть, 5xx после ретраев самого HTTP-клиента
                failed.append(node)
                print(f"  ! {node.get('code')}: {exc}", file=sys.stderr)
                continue
            for item in items:
                code = item.get("code")
                if code and code not in records:
                    records[code] = snapshot_record(item)
                    catalog[code] = catalog_record(item)
            if verbose and done % 50 == 0:
                print(f"  [{done}/{total or len(futures)}] уникальных товаров: {len(records)}")

    return records, catalog, failed


def collect(api: AuchanAPI, leaves: list,
            verbose: bool = True) -> tuple[dict[str, dict], dict[str, dict]]:
    """Обход листингов в потоках. Товар встречается в нескольких категориях —
    остаётся первая запись, они по цене и остатку совпадают.

    Категория, упавшая с первой попытки, почти всегда отваливается вместе
    с соседями от одного и того же временного сбоя (Qrator, перегрузка) —
    поэтому упавшие обходятся вторым проходом через паузу, а не сразу же."""
    nodes = [node for node, _ in leaves]
    records, catalog, failed = _fetch_categories(api, nodes, total=len(nodes), verbose=verbose)

    if failed:
        codes = [n.get("code") or "?" for n in failed]
        print(f"\n! не удалось обойти категорий с первой попытки: {len(failed)} "
              f"({', '.join(codes[:10])}) — повторяю через 10 секунд", file=sys.stderr)
        time.sleep(10)
        retried, retried_catalog, still_failed = _fetch_categories(api, failed, verbose=False)
        for code, record in retried.items():
            records.setdefault(code, record)
            catalog.setdefault(code, retried_catalog[code])

        recovered = len(failed) - len(still_failed)
        if recovered:
            print(f"  повтор дособрал {recovered} из {len(failed)} категорий", file=sys.stderr)
        if still_failed:
            codes = [n.get("code") or "?" for n in still_failed]
            print(f"::error::снимок цен: {len(still_failed)} категорий не собрались "
                  f"даже после повторного прогона — {', '.join(codes)}", file=sys.stderr)

    return records, catalog


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Снимок цен пищевого каталога АШАН Симферополь")
    parser.add_argument("-o", "--out", help="файл вывода (по умолчанию output/snapshots/ГГГГ-ММ-ДД.parquet)")
    parser.add_argument("--no-alcohol", action="store_true", help="исключить раздел «Алкоголь»")
    parser.add_argument("--date", help="дата снимка ГГГГ-ММ-ДД (по умолчанию сегодня)")
    args = parser.parse_args()

    try:
        import pandas as pd
    except ImportError:
        sys.exit("нужен pandas: pip install pandas pyarrow")

    day = args.date or date.today().isoformat()
    out = Path(args.out) if args.out else Path("output/snapshots") / f"{day}.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)

    roots = set(FOOD_ROOTS)
    if not args.no_alcohol:
        roots.add(ALCOHOL_ROOT)

    api = AuchanAPI()
    started = time.time()
    print(f"Магазин: {MERCHANT_NAME} (merchantId={MERCHANT_ID})")
    print(f"Снимок:  {day} | разделов: {len(roots)}" + (" (без алкоголя)" if args.no_alcohol else ""))
    print("\nЗагружаю дерево категорий...")

    tree, leaves = fetch_tree_checked(api, False, "food", roots, typical=not args.no_alcohol)
    print(f"Разделов: {len(tree)} | категорий к обходу: {len(leaves)}\n")

    records, catalog = collect(api, leaves)
    if not records:
        sys.exit("не собрано ни одного товара — снимок не записан")

    df = pd.DataFrame(list(records.values()))
    df.insert(1, "date", day)
    df.to_parquet(out, index=False, compression="zstd")
    added, renamed = update_products(list(catalog.values()), day)

    priced = int(df.price.notna().sum())
    in_stock = int(df.in_stock.sum())
    on_sale = int(df.discount_percent.notna().sum())
    print(f"\nГотово за {(time.time() - started) / 60:.1f} мин")
    print(f"  товаров:      {len(df)} (с ценой {priced}, в наличии {in_stock}, со скидкой {on_sale})")
    print(f"  файл:         {out} ({out.stat().st_size / 1024:.0f} КБ)")
    print(f"  справочник:   {PRODUCTS_PATH} (новых {added}, обновлено {renamed})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
