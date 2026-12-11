"""Core UCP /.well-known/ucp parser, SKU normalizer, tax engine, and deterministic checkout compiler."""
import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
from enum import Enum
from typing import Any, Dict, List, Optional, Sequence, Tuple


CURRENCY_EXPONENTS: Dict[str, int] = {
    "USD": 2,
    "EUR": 2,
    "GBP": 2,
    "CAD": 2,
    "AUD": 2,
    "JPY": 0,
    "KRW": 0,
    "BHD": 3,
    "KWD": 3,
}


class TaxMode(str, Enum):
    EXCLUSIVE = "exclusive"
    INCLUSIVE = "inclusive"


class UcpValidationError(ValueError):
    """Raised on invalid /.well-known/ucp profiles, SKUs, or checkout inputs."""


def to_minor_units(amount: Any, currency: str) -> int:
    code = currency.upper().strip()
    if code not in CURRENCY_EXPONENTS:
        raise UcpValidationError(f"Unsupported ISO-4217 currency '{currency}'")
    exp = CURRENCY_EXPONENTS[code]
    try:
        dec = Decimal(str(amount))
    except InvalidOperation as exc:
        raise UcpValidationError(f"Invalid monetary amount '{amount}'") from exc
    if dec < 0:
        raise UcpValidationError("Monetary amount cannot be negative")
    scale = Decimal(10) ** exp
    quantized = (dec * scale).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(quantized)


def _round_bps(amount_minor: int, bps: int) -> int:
    val = (Decimal(amount_minor) * Decimal(bps)) / Decimal(10000)
    return int(val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class PaymentHandlerSpec:
    handler_id: str
    handler_type: str
    currencies: Tuple[str, ...]


@dataclass(frozen=True)
class UcpMerchantProfile:
    ucp_version: str
    merchant_id: str
    tax_mode: TaxMode
    supported_currencies: Tuple[str, ...]
    capabilities: Tuple[str, ...]
    payment_handlers: Tuple[PaymentHandlerSpec, ...]
    transports: Tuple[str, ...]

    @classmethod
    def parse(cls, raw: Dict[str, Any]) -> "UcpMerchantProfile":
        if not isinstance(raw, dict):
            raise UcpValidationError("UCP profile must be a JSON object")
        version = str(raw.get("ucpVersion", "")).strip()
        merchant_id = str(raw.get("merchantId", "")).strip()
        if not version or not merchant_id:
            raise UcpValidationError("UCP profile requires 'ucpVersion' and 'merchantId'")
        tax_mode = TaxMode(str(raw.get("taxMode", "exclusive")).lower())

        currencies_raw = raw.get("supportedCurrencies", ["USD"])
        if not isinstance(currencies_raw, list) or not currencies_raw:
            raise UcpValidationError("supportedCurrencies must be a non-empty list")
        currencies = tuple(sorted({str(c).upper() for c in currencies_raw}))
        for c in currencies:
            if c not in CURRENCY_EXPONENTS:
                raise UcpValidationError(f"Unsupported currency '{c}' in profile")

        caps_raw = raw.get("capabilities", [])
        if not isinstance(caps_raw, list) or "dev.ucp.shopping.checkout" not in caps_raw:
            raise UcpValidationError("UCP profile must declare 'dev.ucp.shopping.checkout' capability")
        caps = tuple(sorted({str(x) for x in caps_raw}))

        handlers_raw = raw.get("paymentHandlers", [])
        if not isinstance(handlers_raw, list) or not handlers_raw:
            raise UcpValidationError("UCP profile requires at least one paymentHandler")
        handlers: List[PaymentHandlerSpec] = []
        for h in handlers_raw:
            if not isinstance(h, dict) or not h.get("id") or not h.get("type"):
                raise UcpValidationError("Each paymentHandler requires 'id' and 'type'")
            h_cur = tuple(sorted({str(c).upper() for c in h.get("currencies", currencies)}))
            handlers.append(PaymentHandlerSpec(str(h["id"]), str(h["type"]), h_cur))

        transports = tuple(sorted({str(t).lower() for t in raw.get("transports", ["rest"])}))
        return cls(
            ucp_version=version,
            merchant_id=merchant_id,
            tax_mode=tax_mode,
            supported_currencies=currencies,
            capabilities=caps,
            payment_handlers=tuple(handlers),
            transports=transports,
        )


@dataclass(frozen=True)
class CatalogSku:
    sku: str
    title: str
    unit_price_minor: int
    currency: str
    tax_bps: int
    stock: int
    availability: str = "in_stock"
    max_per_order: Optional[int] = None


@dataclass(frozen=True)
class CartSelection:
    sku: str
    quantity: int


@dataclass(frozen=True)
class DiscountRule:
    code: str
    percent_bps: int = 0
    flat_minor: int = 0


@dataclass(frozen=True)
class CompiledLineItem:
    sku: str
    title: str
    quantity: int
    unit_price_minor: int
    line_subtotal_minor: int
    discount_minor: int
    tax_minor: int
    line_total_minor: int


@dataclass(frozen=True)
class CompiledUcpCheckout:
    ucp_version: str
    merchant_id: str
    currency: str
    tax_mode: TaxMode
    payment_handler_id: str
    discount_code: Optional[str]
    items: Tuple[CompiledLineItem, ...]
    subtotal_minor: int
    discount_minor: int
    tax_minor: int
    shipping_minor: int
    total_minor: int
    checkout_digest: str


def normalize_sku(raw: Dict[str, Any]) -> CatalogSku:
    if not isinstance(raw, dict):
        raise UcpValidationError("Catalog entry must be an object")
    sku = str(raw.get("sku", "")).strip().upper()
    title = str(raw.get("title", "")).strip()
    currency = str(raw.get("currency", "USD")).strip().upper()
    if not sku or not title:
        raise UcpValidationError("Catalog SKU requires non-empty 'sku' and 'title'")
    if "priceMinor" in raw:
        price_minor = int(raw["priceMinor"])
        if price_minor < 0:
            raise UcpValidationError("priceMinor cannot be negative")
    elif "price" in raw:
        price_minor = to_minor_units(raw["price"], currency)
    else:
        raise UcpValidationError(f"Catalog SKU '{sku}' missing 'price' or 'priceMinor'")

    tax_bps = int(raw.get("taxBps", 0))
    if not (0 <= tax_bps <= 5000):
        raise UcpValidationError(f"taxBps {tax_bps} out of valid [0, 5000] range")
    stock = int(raw.get("stock", 0))
    if stock < 0:
        raise UcpValidationError("stock cannot be negative")
    availability = str(raw.get("availability", "in_stock" if stock > 0 else "out_of_stock")).lower()
    max_per_order = raw.get("maxPerOrder")
    max_order_int = int(max_per_order) if max_per_order is not None else None
    return CatalogSku(
        sku=sku,
        title=title,
        unit_price_minor=price_minor,
        currency=currency,
        tax_bps=tax_bps,
        stock=stock,
        availability=availability,
        max_per_order=max_order_int,
    )


class UcpCatalogBinder:
    """Binds a merchant /.well-known/ucp profile and catalog to compile deterministic checkouts."""

    def __init__(self, profile: UcpMerchantProfile) -> None:
        self.profile = profile
        self._catalog: Dict[str, CatalogSku] = {}

    @classmethod
    def from_profile(cls, raw_profile: Dict[str, Any]) -> "UcpCatalogBinder":
        return cls(UcpMerchantProfile.parse(raw_profile))

    def register_catalog(self, raw_items: Sequence[Dict[str, Any]]) -> Tuple[CatalogSku, ...]:
        registered: List[CatalogSku] = []
        for entry in raw_items:
            sku_obj = normalize_sku(entry)
            if sku_obj.currency not in self.profile.supported_currencies:
                raise UcpValidationError(
                    f"SKU '{sku_obj.sku}' currency '{sku_obj.currency}' unsupported by merchant"
                )
            self._catalog[sku_obj.sku] = sku_obj
            registered.append(sku_obj)
        return tuple(registered)

    def get_sku(self, sku: str) -> CatalogSku:
        norm = sku.strip().upper()
        if norm not in self._catalog:
            raise UcpValidationError(f"Unknown SKU '{sku}'")
        return self._catalog[norm]

    def compile_checkout(
        self,
        selections: Sequence[CartSelection],
        currency: str,
        payment_handler_id: str,
        discount: Optional[DiscountRule] = None,
        shipping_minor: int = 0,
    ) -> CompiledUcpCheckout:
        cur = currency.strip().upper()
        if cur not in self.profile.supported_currencies:
            raise UcpValidationError(f"Currency '{cur}' not supported by merchant profile")
        if shipping_minor < 0:
            raise UcpValidationError("shipping_minor cannot be negative")

        handler = next((h for h in self.profile.payment_handlers if h.handler_id == payment_handler_id), None)
        if handler is None:
            raise UcpValidationError(f"Unknown paymentHandler '{payment_handler_id}'")
        if cur not in handler.currencies:
            raise UcpValidationError(f"Payment handler '{payment_handler_id}' does not support '{cur}'")

        if discount is not None:
            if "dev.ucp.shopping.discount" not in self.profile.capabilities:
                raise UcpValidationError("Merchant profile does not support dev.ucp.shopping.discount")
            if not (0 <= discount.percent_bps <= 10000) or discount.flat_minor < 0:
                raise UcpValidationError("Invalid discount rule parameters")

        if not selections:
            raise UcpValidationError("Cart selections cannot be empty")

        merged_qty: Dict[str, int] = {}
        for sel in selections:
            if sel.quantity <= 0:
                raise UcpValidationError(f"Quantity for SKU '{sel.sku}' must be positive")
            norm_sku = sel.sku.strip().upper()
            merged_qty[norm_sku] = merged_qty.get(norm_sku, 0) + sel.quantity

        compiled_items: List[CompiledLineItem] = []
        raw_subtotals: List[Tuple[CatalogSku, int, int]] = []
        for norm_sku in sorted(merged_qty.keys()):
            qty = merged_qty[norm_sku]
            item = self.get_sku(norm_sku)
            if item.currency != cur:
                raise UcpValidationError(f"SKU '{norm_sku}' priced in {item.currency}, expected {cur}")
            if item.availability == "out_of_stock" or qty > item.stock:
                raise UcpValidationError(f"Insufficient stock for SKU '{norm_sku}'")
            if item.max_per_order is not None and qty > item.max_per_order:
                raise UcpValidationError(f"Quantity {qty} exceeds maxPerOrder {item.max_per_order} for '{norm_sku}'")
            raw_subtotals.append((item, qty, item.unit_price_minor * qty))

        gross_subtotal = sum(sub for _, _, sub in raw_subtotals)
        total_discount = 0
        if discount is not None and gross_subtotal > 0:
            pct_disc = _round_bps(gross_subtotal, discount.percent_bps) if discount.percent_bps else 0
            total_discount = min(gross_subtotal, pct_disc + discount.flat_minor)

        allocated_discount = 0
        for idx, (item, qty, line_sub) in enumerate(raw_subtotals):
            if total_discount == 0:
                line_disc = 0
            elif idx == len(raw_subtotals) - 1:
                line_disc = total_discount - allocated_discount
            else:
                share = (Decimal(total_discount) * Decimal(line_sub)) / Decimal(gross_subtotal)
                line_disc = int(share.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
                allocated_discount += line_disc

            taxable_base = max(0, line_sub - line_disc)
            if self.profile.tax_mode == TaxMode.EXCLUSIVE:
                line_tax = _round_bps(taxable_base, item.tax_bps)
                line_total = taxable_base + line_tax
            else:
                # Extract included tax from gross taxable_base: base * rate / (10000 + rate)
                if item.tax_bps > 0:
                    incl_val = (Decimal(taxable_base) * Decimal(item.tax_bps)) / Decimal(10000 + item.tax_bps)
                    line_tax = int(incl_val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
                else:
                    line_tax = 0
                line_total = taxable_base

            compiled_items.append(
                CompiledLineItem(
                    sku=item.sku,
                    title=item.title,
                    quantity=qty,
                    unit_price_minor=item.unit_price_minor,
                    line_subtotal_minor=line_sub,
                    discount_minor=line_disc,
                    tax_minor=line_tax,
                    line_total_minor=line_total,
                )
            )

        total_tax = sum(ci.tax_minor for ci in compiled_items)
        grand_total = sum(ci.line_total_minor for ci in compiled_items) + shipping_minor

        canonical = {
            "ucpVersion": self.profile.ucp_version,
            "merchantId": self.profile.merchant_id,
            "currency": cur,
            "taxMode": self.profile.tax_mode.value,
            "paymentHandlerId": payment_handler_id,
            "discountCode": discount.code if discount else None,
            "shippingMinor": shipping_minor,
            "items": [
                {
                    "sku": ci.sku,
                    "qty": ci.quantity,
                    "subtotal": ci.line_subtotal_minor,
                    "discount": ci.discount_minor,
                    "tax": ci.tax_minor,
                    "total": ci.line_total_minor,
                }
                for ci in compiled_items
            ],
            "grandTotalMinor": grand_total,
        }
        digest = hashlib.sha256(
            json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        return CompiledUcpCheckout(
            ucp_version=self.profile.ucp_version,
            merchant_id=self.profile.merchant_id,
            currency=cur,
            tax_mode=self.profile.tax_mode,
            payment_handler_id=payment_handler_id,
            discount_code=discount.code if discount else None,
            items=tuple(compiled_items),
            subtotal_minor=gross_subtotal,
            discount_minor=total_discount,
            tax_minor=total_tax,
            shipping_minor=shipping_minor,
            total_minor=grand_total,
            checkout_digest=digest,
        )
