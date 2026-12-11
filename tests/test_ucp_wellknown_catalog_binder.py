import contextlib
import io
import json
import os
import tempfile
import unittest
from ucp_wellknown_catalog_binder import (
    CartSelection,
    DiscountRule,
    UcpCatalogBinder,
    UcpValidationError,
    to_minor_units,
)
from ucp_wellknown_catalog_binder.cli import main


class TestUcpWellknownCatalogBinder(unittest.TestCase):
    def _profile(self, tax_mode="exclusive"):
        return {
            "ucpVersion": "2026-01-11",
            "merchantId": "merch-ucp",
            "taxMode": tax_mode,
            "supportedCurrencies": ["USD", "JPY"],
            "capabilities": ["dev.ucp.shopping.checkout", "dev.ucp.shopping.discount"],
            "paymentHandlers": [{"id": "pay-1", "type": "wallet", "currencies": ["USD", "JPY"]}],
            "transports": ["rest", "mcp"],
        }

    def test_minor_unit_conversion_respects_currency_exponents(self):
        self.assertEqual(to_minor_units("19.995", "USD"), 2000)
        self.assertEqual(to_minor_units("1500", "JPY"), 1500)
        self.assertEqual(to_minor_units("1.234", "BHD"), 1234)

    def test_deterministic_checkout_compilation_merges_skus_and_computes_tax(self):
        binder = UcpCatalogBinder.from_profile(self._profile("exclusive"))
        binder.register_catalog([
            {"sku": "A1", "title": "Widget", "price": "10.00", "currency": "USD", "taxBps": 1000, "stock": 10},
            {"sku": "B2", "title": "Gadget", "price": "20.00", "currency": "USD", "taxBps": 500, "stock": 10},
        ])
        c1 = binder.compile_checkout(
            [CartSelection("b2", 1), CartSelection("a1", 1), CartSelection("A1", 1)],
            currency="USD",
            payment_handler_id="pay-1",
            discount=DiscountRule("TEN", percent_bps=1000),
            shipping_minor=500,
        )
        c2 = binder.compile_checkout(
            [CartSelection("A1", 2), CartSelection("B2", 1)],
            currency="USD",
            payment_handler_id="pay-1",
            discount=DiscountRule("TEN", percent_bps=1000),
            shipping_minor=500,
        )
        self.assertEqual(c1.checkout_digest, c2.checkout_digest)
        self.assertEqual(c1.subtotal_minor, 4000)
        self.assertEqual(c1.discount_minor, 400)
        self.assertEqual(c1.tax_minor, 270)
        self.assertEqual(c1.total_minor, 4370)

    def test_inclusive_tax_extraction(self):
        binder = UcpCatalogBinder.from_profile(self._profile("inclusive"))
        binder.register_catalog([
            {"sku": "EU-1", "title": "Book", "price": "11.00", "currency": "USD", "taxBps": 1000, "stock": 5},
        ])
        c = binder.compile_checkout([CartSelection("EU-1", 1)], currency="USD", payment_handler_id="pay-1")
        self.assertEqual(c.tax_minor, 100)
        self.assertEqual(c.total_minor, 1100)

    def test_rejects_stock_overflow_and_missing_checkout_capability(self):
        bad_prof = self._profile()
        bad_prof["capabilities"] = ["dev.ucp.shopping.discount"]
        with self.assertRaises(UcpValidationError):
            UcpCatalogBinder.from_profile(bad_prof)

        binder = UcpCatalogBinder.from_profile(self._profile())
        binder.register_catalog([
            {"sku": "LTD", "title": "Limited", "price": "5.00", "currency": "USD", "stock": 2, "maxPerOrder": 1},
        ])
        with self.assertRaises(UcpValidationError):
            binder.compile_checkout([CartSelection("LTD", 2)], currency="USD", payment_handler_id="pay-1")

    def test_rejects_unsupported_handler_currency(self):
        prof = self._profile()
        prof["paymentHandlers"] = [{"id": "usd-only", "type": "card", "currencies": ["USD"]}]
        binder = UcpCatalogBinder.from_profile(prof)
        binder.register_catalog([{"sku": "JP-1", "title": "Tea", "price": "1200", "currency": "JPY", "stock": 4}])
        with self.assertRaises(UcpValidationError):
            binder.compile_checkout([CartSelection("JP-1", 1)], currency="JPY", payment_handler_id="usd-only")

    def test_cli_demo_and_custom_files(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main([])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["subtotalMinor"], 40750)

        with tempfile.TemporaryDirectory() as tmp:
            pp = os.path.join(tmp, "ucp.json")
            cp = os.path.join(tmp, "cat.json")
            with open(pp, "w", encoding="utf-8") as fh:
                json.dump(self._profile(), fh)
            with open(cp, "w", encoding="utf-8") as fh:
                json.dump([{"sku": "J1", "title": "Matcha", "price": "1500", "currency": "JPY", "taxBps": 1000, "stock": 5}], fh)
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = main(["--profile", pp, "--catalog", cp, "--sku", "J1:2", "--currency", "JPY"])
            self.assertEqual(rc2, 0)
            out2 = json.loads(buf2.getvalue())
            self.assertEqual(out2["totalMinor"], 3300)
