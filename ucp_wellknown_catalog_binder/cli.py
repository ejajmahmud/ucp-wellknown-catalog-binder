"""CLI for UCP Well-Known Catalog Binder."""
import argparse
import json
from typing import List, Optional
from .core import CartSelection, DiscountRule, UcpCatalogBinder


_DEMO_PROFILE = {
    "ucpVersion": "2026-01-11",
    "merchantId": "outdoor-hub",
    "taxMode": "exclusive",
    "supportedCurrencies": ["USD", "EUR"],
    "capabilities": ["dev.ucp.shopping.checkout", "dev.ucp.shopping.discount"],
    "paymentHandlers": [{"id": "stripe-link", "type": "delegated", "currencies": ["USD", "EUR"]}],
    "transports": ["rest", "mcp"],
}

_DEMO_CATALOG = [
    {"sku": "TENT-2P", "title": "Ultralight 2P Tent", "price": "249.50", "currency": "USD", "taxBps": 800, "stock": 5},
    {"sku": "MAT-AIR", "title": "Insulated Air Pad", "price": "79.00", "currency": "USD", "taxBps": 800, "stock": 14},
]


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Parse /.well-known/ucp profile and compile deterministic checkout")
    parser.add_argument("--profile", help="Path to /.well-known/ucp JSON file")
    parser.add_argument("--catalog", help="Path to catalog SKU list JSON file")
    parser.add_argument("--sku", action="append", default=[], help="Selection in SKU:QTY format")
    parser.add_argument("--currency", default="USD", help="Checkout ISO-4217 currency")
    parser.add_argument("--promo", default="", help="Optional discount code (DEMO10 for 10 percent off)")
    args = parser.parse_args(argv)

    if args.profile:
        with open(args.profile, "r", encoding="utf-8") as fh:
            profile_raw = json.load(fh)
    else:
        profile_raw = _DEMO_PROFILE

    if args.catalog:
        with open(args.catalog, "r", encoding="utf-8") as fh:
            catalog_raw = json.load(fh)
    else:
        catalog_raw = _DEMO_CATALOG

    binder = UcpCatalogBinder.from_profile(profile_raw)
    binder.register_catalog(catalog_raw)

    selections: List[CartSelection] = []
    if args.sku:
        for spec in args.sku:
            sku_code, qty_str = spec.split(":", 1)
            selections.append(CartSelection(sku=sku_code, quantity=int(qty_str)))
    else:
        selections = [CartSelection("TENT-2P", 1), CartSelection("MAT-AIR", 2)]

    handler_id = binder.profile.payment_handlers[0].handler_id
    discount = DiscountRule(code=args.promo, percent_bps=1000) if args.promo else None
    checkout = binder.compile_checkout(
        selections=selections,
        currency=args.currency,
        payment_handler_id=handler_id,
        discount=discount,
    )

    print(
        json.dumps(
            {
                "merchantId": checkout.merchant_id,
                "currency": checkout.currency,
                "subtotalMinor": checkout.subtotal_minor,
                "discountMinor": checkout.discount_minor,
                "taxMinor": checkout.tax_minor,
                "totalMinor": checkout.total_minor,
                "checkoutDigest": checkout.checkout_digest,
                "items": [
                    {"sku": it.sku, "qty": it.quantity, "lineTotalMinor": it.line_total_minor}
                    for it in checkout.items
                ],
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
