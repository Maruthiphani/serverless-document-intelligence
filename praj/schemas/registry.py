"""In-process schema registry.

The book (Ch.5, Phase 3) moves schemas into Aurora. For dev + Phase 0 we
hold them in memory with a small API that the extraction + verifier layers
already use; the Phase 3 implementation swaps the backing store without
changing callers.

The registry is the single source of truth for
the extractor prompt, the canonical-name mapping, the verifier and the
recovery ladder. Every consumer resolves the schema through
``SchemaRegistry.resolve`` so all four see the same versioned field set.

Field metadata added in an earlier fix (all defaulted, so pre-existing
``FieldSpec``/``KindSchema`` constructions are unchanged):

- ``description`` -- what the field means. Sent to the model so it maps
  document labels to canonical fields by meaning, not by position.
- ``aliases`` -- alternative names a model or upstream system may use for
  the field (``company_name`` -> ``vendor_name``). Data, not code: tenants
  extend them via ``register_extension``.
- ``KindSchema.line_item_columns`` -- column specs for structured line
  items, addressed as ``line_items[<i>].<column>``.
- ``KindSchema.consistency_rules`` -- advisory arithmetic cross-checks
  (sum of line amounts vs subtotal, subtotal + tax vs total).
- ``KindSchema.allow_additional`` -- whether document-specific fields
  outside the schema are preserved (with evidence) as ``additional``.

Tenant isolation: an extension registered for tenant A is only ever
merged into schemas resolved for tenant A.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace

LINE_ITEMS = "line_items"


@dataclass(frozen=True)
class FieldSpec:
    """Minimum per-field metadata the pipeline needs."""

    name: str
    tier: str  # strict | relaxed
    kind: str  # money | date | identifier | enum | free_text | number | currency
    # B2 locality — neighbour-label candidates (lowercase match).
    neighbour_labels: tuple[str, ...] = ()
    # Allowed join rules for B3 (empty means any rule is acceptable).
    allowed_joins: tuple[str, ...] = ()
    required: bool = True
    tolerance: float = 0.0  # relaxed-tier numeric tolerance, absolute
    # Semantic mapping metadata.
    description: str = ""
    aliases: tuple[str, ...] = ()
    # Party/entity fields. ``header_entity`` lets an
    # UNLABELLED value satisfy B2 when the verifier's header-entity evidence
    # holds (header section, not a counterparty section, organisation-like,
    # unique). ``counterparty_labels`` name the OTHER parties' sections
    # (bill to, ship to, ...); a value cited from one of them always fails.
    header_entity: bool = False
    counterparty_labels: tuple[str, ...] = ()
    # Phase 0 (doc-type expansion): closed vocabulary for enum-like fields
    # (payment method, transaction type ...). Empty = any value.
    allowed_values: tuple[str, ...] = ()
    # Phase 3: money printed with a DR / CR marker (see normalize()):
    # "" | "credit_positive" | "debit_positive".
    dr_cr: str = ""


@dataclass(frozen=True)
class ConsistencyRule:
    """Arithmetic check: ``target`` ≈ sum(operands) (or their product).

    ``operands`` name schema fields, or ``<table>.<column>`` for the sum of
    a table column (``line_items.amount``). A leading ``-`` subtracts the
    operand (``-discounts``). The rule is evaluated only when the target and
    every operand are present -- an absent operand is never treated as 0,
    because that would be fabricating a value.

    Phase 0 additions (defaulted, so existing rules are unchanged):
    ``op="product"`` multiplies the operands; ``scope="row"`` evaluates the
    rule on every row of ``table`` with target and operands naming columns
    of that row (quantity x unit_price = amount); ``severity="blocking"``
    makes a mismatch or an unverifiable rule stop auto-acceptance.
    """

    target: str
    operands: tuple[str, ...]
    tolerance: float = 0.01
    # Phase 2: "count" = number of rows citing each operand column; column
    # operands may filter rows: ``transactions.amount[type=refund|return]``.
    op: str = "sum"  # sum | product | count
    scope: str = "document"  # document | row
    table: str = "line_items"  # the table a row-scope rule runs over
    severity: str = "advisory"  # advisory | blocking
    # Phase 1: compare absolute values (credit notes print amounts with
    # either sign). Operands written ``?name`` are optional: printed only
    # when they apply, so an absent one contributes nothing.
    magnitude: bool = False
    # Phase 3: evaluate only when at least one of these operands is present
    # (closing = opening + ?credits - ?debits says nothing when neither
    # total is printed). ``scope="running"``: every row of ``table`` whose
    # ``target`` column is cited must equal the previous cited balance (or
    # the ``seed`` field for the first) plus the operand columns of the rows
    # since -- the running-balance check of a statement.
    requires_any: tuple[str, ...] = ()
    seed: str = ""
    # Shared fix: a subtracted operand that may be a charge OR a credit (tax).
    # Normally "-x" deducts abs(x); with ``expense_sign_from`` it keeps its
    # printed sign, read under the statement's own convention: if any listed
    # expense operand is printed negative, expenses are printed in
    # parentheses ("(4,770)" = charge, "1,350" = credit); otherwise they are
    # printed positive ("4,770" = charge, "(1,350)" = credit).
    expense_sign_from: tuple[str, ...] = ()
    # Phase 3 staging: summary figures the rows may leave out (a card issuer
    # listing fees or interest only in the summary). The rule passes when the
    # target equals the operands' total plus any combination of these printed
    # figures -- so a missing or duplicated row still fails.
    summary_only: tuple[str, ...] = ()


@dataclass(frozen=True)
class KindSchema:
    """One document kind within a tenant's registry."""

    kind: str
    version: int
    pii_structural: bool
    fields: Mapping[str, FieldSpec]
    # Additions (defaulted => backward compatible).
    description: str = ""
    line_item_columns: Mapping[str, FieldSpec] = field(default_factory=dict)
    consistency_rules: tuple[ConsistencyRule, ...] = ()
    allow_additional: bool = True
    # Extension provenance: "" for a base schema, else "<tenant>.v<n>".
    extension_id: str = ""
    # Phase 0: business data category for downstream consumers (accounting,
    # pos, banking, financial_statement, procurement, operations).
    category: str = ""
    # Phase 0: further named tables besides ``line_items`` (payments,
    # transactions, ...), addressed as ``<table>[<i>].<column>``.
    tables: Mapping[str, Mapping[str, FieldSpec]] = field(default_factory=dict)
    # Phase 3: read documents longer than this many rows (lines / spreadsheet
    # rows) in parts of this size -- long statements overflow one response.
    # 0 = always one call (every pre-Phase-3 kind).
    table_chunk_units: int = 0
    # Shared fix: show CSV / spreadsheet cells with their row, column number
    # and header title in the prompt. Off for the invoice family (prompts
    # unchanged until an invoice E2E validates it); on for Phase 2-4 kinds.
    grid_cells: bool = False

    def table_columns(self, table: str) -> Mapping[str, FieldSpec] | None:
        """Columns of a declared table; ``line_items`` is always declared."""
        if table == LINE_ITEMS:
            return self.line_item_columns
        return self.tables.get(table)

    @property
    def all_tables(self) -> dict[str, Mapping[str, FieldSpec]]:
        out: dict[str, Mapping[str, FieldSpec]] = {LINE_ITEMS: self.line_item_columns}
        out.update(self.tables)
        return out

    @property
    def schema_id(self) -> str:
        """Stable identifier recorded with every extraction."""
        base = f"{self.kind}:v{self.version}"
        return f"{base}+{self.extension_id}" if self.extension_id else base


@dataclass(frozen=True)
class SchemaExtension:
    """Tenant-specific additions layered over a base schema.

    ``fields`` add new fields or replace a base field of the same name
    (e.g. make ``po_number`` required for one tenant). ``aliases`` adds
    tenant vocabulary to existing fields without redefining them.
    """

    kind: str
    version: int
    fields: Mapping[str, FieldSpec] = field(default_factory=dict)
    aliases: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    line_item_columns: Mapping[str, FieldSpec] = field(default_factory=dict)
    # Phase 0: columns added to / replacing columns of named tables.
    tables: Mapping[str, Mapping[str, FieldSpec]] = field(default_factory=dict)


class SchemaRegistry:
    """Threadsafe (read-mostly) per-tenant schema store."""

    def __init__(self) -> None:
        # (tenant_id, kind) -> KindSchema
        self._store: dict[tuple[str, str], KindSchema] = {}
        # (tenant_id, kind) -> SchemaExtension
        self._extensions: dict[tuple[str, str], SchemaExtension] = {}

    def register(self, tenant_id: str, schema: KindSchema) -> None:
        self._store[(tenant_id, schema.kind)] = schema

    def register_extension(self, tenant_id: str, ext: SchemaExtension) -> None:
        if not tenant_id or tenant_id == "__default__":
            raise ValueError("schema extensions are tenant-scoped; tenant_id required")
        self._extensions[(tenant_id, ext.kind)] = ext

    def get(self, tenant_id: str, kind: str) -> KindSchema:
        key = (tenant_id, kind)
        if key not in self._store:
            raise KeyError(f"no schema registered for tenant={tenant_id!r} kind={kind!r}")
        return self._store[key]

    def has(self, tenant_id: str, kind: str) -> bool:
        return (tenant_id, kind) in self._store

    def kinds(self, tenant_id: str) -> tuple[str, ...]:
        return tuple(k for (tid, k) in self._store if tid == tenant_id)

    def resolve(self, tenant_id: str, kind: str) -> KindSchema:
        """The one lookup every pipeline consumer uses.

        Order: the tenant's own full schema, else ``__default__``; then the
        tenant's extension (if any) is merged on top. Raises ``KeyError``
        when neither a tenant nor a default schema exists for ``kind``.
        """
        if self.has(tenant_id, kind):
            base = self.get(tenant_id, kind)
        else:
            base = self.get("__default__", kind)
        ext = self._extensions.get((tenant_id, kind))
        if ext is None:
            return base
        return _merge(base, ext, tenant_id)


def _merge(base: KindSchema, ext: SchemaExtension, tenant_id: str) -> KindSchema:
    fields: dict[str, FieldSpec] = dict(base.fields)
    for name, extra in ext.aliases.items():
        if name in fields:
            spec = fields[name]
            merged = tuple(dict.fromkeys((*spec.aliases, *extra)))
            fields[name] = replace(spec, aliases=merged)
    fields.update(ext.fields)
    columns = dict(base.line_item_columns)
    columns.update(ext.line_item_columns)
    tables = {name: dict(cols) for name, cols in base.tables.items()}
    for name, cols in ext.tables.items():
        tables.setdefault(name, {}).update(cols)
    return replace(
        base,
        fields=fields,
        line_item_columns=columns,
        tables=tables,
        extension_id=f"{tenant_id}.v{ext.version}",
    )


_REGISTRY: SchemaRegistry | None = None


def get_registry() -> SchemaRegistry:
    """Process-wide singleton. Tests build their own via ``SchemaRegistry()``."""
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = SchemaRegistry()
        _install_defaults(_REGISTRY)
    return _REGISTRY


# ---------- Default schemas ------------------------------------------------
#
# The invoice schema keeps version 1 and its four original strict, required
# fields byte-for-byte compatible (same names, tiers, labels, joins), so
# documents already stored under invoice:v1 and the dedupe key
# (tenant_id, file_hash, schema_version) are unaffected. An earlier fix only
# ADDS optional fields, descriptions and aliases.

_MONEY_JOINS = ("concat_none", "sum")

# Section labels that introduce a party OTHER than the invoice issuer.
_COUNTERPARTY_LABELS = (
    "bill to", "billed to", "invoice to", "ship to", "shipped to", "sold to",
    "deliver to", "delivery to", "customer", "buyer", "client", "consignee",
    "attention", "attn",
)


def _money(name: str, desc: str, labels: tuple[str, ...], aliases: tuple[str, ...] = (),
           *, required: bool = False, tier: str = "relaxed") -> FieldSpec:
    return FieldSpec(
        name=name, tier=tier, kind="money", neighbour_labels=labels,
        allowed_joins=_MONEY_JOINS, required=required, tolerance=0.01,
        description=desc, aliases=aliases,
    )


def _optional(name: str, kind: str, desc: str, labels: tuple[str, ...] = (),
              aliases: tuple[str, ...] = ()) -> FieldSpec:
    return FieldSpec(
        name=name, tier="relaxed", kind=kind, neighbour_labels=labels,
        required=False, description=desc, aliases=aliases,
    )


_LINE_ITEM_COLUMNS: dict[str, FieldSpec] = {
    "description": _optional(
        "description", "free_text", "Item / service description of the line.",
        aliases=("item", "item_description", "product", "service", "particulars"),
    ),
    "quantity": _optional(
        "quantity", "number", "Quantity of units on the line.",
        aliases=("qty", "units", "count"),
    ),
    "unit_price": _money(
        "unit_price", "Price per single unit on the line.", (),
        aliases=("rate", "price", "unit_cost", "price_each"),
    ),
    "amount": _money(
        "amount", "Line total (quantity x unit price) for this line.", (),
        aliases=("line_total", "total", "extended_price", "line_amount", "net_amount"),
    ),
}


def _install_defaults(reg: SchemaRegistry) -> None:
    """Seed the registry with the default document kinds."""
    invoice = KindSchema(
        kind="invoice",
        version=1,
        pii_structural=True,
        category="accounting",
        description="A bill issued by a seller (vendor) to a buyer requesting payment.",
        fields={
            "invoice_number": FieldSpec(
                name="invoice_number",
                tier="strict",
                kind="identifier",
                neighbour_labels=("invoice no.", "invoice #", "inv #", "bill #",
                                  "invoice no", "invoice number", "bill no", "inv no"),
                allowed_joins=("concat_none",),
                description="The seller's unique identifier for this invoice.",
                aliases=("invoice_no", "invoice_id", "inv_no", "bill_number", "document_number"),
            ),
            "invoice_date": FieldSpec(
                name="invoice_date",
                tier="strict",
                kind="date",
                neighbour_labels=("invoice date", "date", "dated"),
                allowed_joins=("concat_none",),
                description="The date the invoice was issued (not the due date).",
                aliases=("date", "issue_date", "date_of_issue", "billing_date"),
            ),
            "vendor_name": FieldSpec(
                name="vendor_name",
                tier="strict",
                kind="free_text",
                neighbour_labels=("vendor", "supplier", "from"),
                allowed_joins=("concat_whitespace",),
                description=(
                    "Legal or trading name of the party ISSUING the invoice and "
                    "receiving payment (seller/supplier) -- usually the letterhead. "
                    "Never the bill-to / customer party."
                ),
                aliases=("company_name", "supplier_name", "seller_name", "vendor",
                         "supplier", "seller", "issuer_name", "from_name", "biller_name"),
                header_entity=True,
                counterparty_labels=_COUNTERPARTY_LABELS,
            ),
            "total_amount": FieldSpec(
                name="total_amount",
                tier="strict",
                kind="money",
                neighbour_labels=("total", "amount due", "grand total", "amount payable",
                                  "balance due", "balance"),
                allowed_joins=("concat_none", "sum"),
                description=(
                    "Final amount payable for the invoice including tax "
                    "(the grand total / balance due)."
                ),
                aliases=("total_due", "amount_due", "grand_total", "invoice_total",
                         "balance_due", "total", "total_payable", "amount_payable"),
            ),
            # Optional fields. Absent on the document => absent
            # in the result; never inferred.
            "due_date": _optional(
                "due_date", "date", "Date by which payment is due.",
                ("due date", "payment due", "due"), ("payment_due_date", "pay_by"),
            ),
            "customer_name": _optional(
                "customer_name", "free_text",
                "Name of the party being billed (bill-to / buyer / customer).",
                ("bill to", "billed to", "customer", "sold to"),
                ("bill_to", "bill_to_name", "buyer_name", "client_name", "sold_to"),
            ),
            "vendor_address": _optional(
                "vendor_address", "free_text", "Postal address of the issuing vendor.",
                aliases=("supplier_address", "seller_address", "company_address"),
            ),
            "purchase_order_number": _optional(
                "purchase_order_number", "identifier",
                "Buyer's purchase-order reference quoted on the invoice.",
                ("po", "p.o.", "purchase order"), ("po_number", "po_no", "order_number"),
            ),
            "currency": _optional(
                "currency", "currency",
                "Currency the amounts are in, as printed on its own: an ISO 4217 code "
                "(USD, EUR) or a currency symbol. Cite only that code/symbol, never an "
                "amount; omit when the currency appears only inside amounts.",
                aliases=("currency_code",),
            ),
            "subtotal": _money(
                "subtotal", "Sum of line amounts before tax, shipping and discounts.",
                ("subtotal", "sub-total", "sub total", "net total"),
                ("sub_total", "net_amount", "amount_before_tax", "taxable_amount"),
            ),
            "tax_amount": _money(
                "tax_amount", "Total tax charged (VAT / GST / sales tax).",
                ("tax", "vat", "gst", "sales tax"),
                ("tax", "vat", "gst", "sales_tax", "vat_amount", "gst_amount", "total_tax"),
            ),
        },
        line_item_columns=_LINE_ITEM_COLUMNS,
        consistency_rules=(
            ConsistencyRule(target="subtotal", operands=("line_items.amount",)),
            ConsistencyRule(target="total_amount", operands=("subtotal", "tax_amount")),
        ),
    )
    reg.register("__default__", invoice)

    # ---- Phase 1 (doc-type expansion): accounting & procurement kinds ----
    #
    # receipt and purchase_order move to v2 (rules corrected, fields added);
    # the dedupe key carries the version, so v1 extractions stay as stored.
    # credit_note, debit_note and quotation are new. All reuse the invoice
    # line-item columns, the Phase 0 rule engine and header-entity evidence.

    reg.register("__default__", KindSchema(
        kind="purchase_order",
        version=2,
        pii_structural=True,
        category="procurement",
        description=(
            "A buyer's order to a supplier for goods or services, titled Purchase Order / "
            "PO; it commits to buy, it is not a bill."
        ),
        fields={
            "po_number": FieldSpec(
                name="po_number", tier="strict", kind="identifier",
                neighbour_labels=("po", "p.o.", "purchase order", "order no"),
                allowed_joins=("concat_none",),
                description="The buyer's unique purchase-order number.",
                aliases=("purchase_order_number", "order_number", "po_no", "po_id"),
            ),
            "order_date": FieldSpec(
                name="order_date", tier="strict", kind="date",
                neighbour_labels=("date", "order date", "po date"),
                allowed_joins=("concat_none",),
                description="Date the purchase order was issued.",
                aliases=("po_date", "date", "issue_date"),
            ),
            "buyer_name": FieldSpec(
                name="buyer_name", tier="strict", kind="free_text",
                neighbour_labels=("buyer", "bill to", "ship to", "from"),
                allowed_joins=("concat_whitespace",),
                description="Organisation placing the order (the issuer of the PO).",
                aliases=("company_name", "customer_name", "purchaser", "ordered_by"),
            ),
            "supplier_name": FieldSpec(
                name="supplier_name", tier="relaxed", kind="free_text",
                neighbour_labels=("vendor", "supplier", "to"),
                allowed_joins=("concat_whitespace",), required=False,
                description="Supplier the order is addressed to.",
                aliases=("vendor_name", "vendor", "supplier", "seller_name"),
            ),
            "total_amount": _money(
                "total_amount", "Total order value.", ("total", "grand total", "order total"),
                ("total", "order_total", "grand_total", "po_total"),
                required=True, tier="strict",
            ),
            "delivery_date": _optional(
                "delivery_date", "date", "Requested delivery date.",
                ("delivery date", "deliver by", "ship date"), ("ship_date", "required_by"),
            ),
            **_adjustment_fields(),
        },
        line_item_columns=_LINE_ITEM_COLUMNS,
        consistency_rules=_totals_rules(),
    ))

    reg.register("__default__", KindSchema(
        kind="receipt",
        version=2,
        pii_structural=True,
        category="accounting",
        description=(
            "Proof of a payment already made, issued by a merchant at the point of sale "
            "(till / POS receipt, cash or card slip, sales receipt); nothing is still owed."
        ),
        fields={
            "merchant_name": FieldSpec(
                name="merchant_name", tier="strict", kind="free_text",
                neighbour_labels=("merchant", "store", "sold by"),
                allowed_joins=("concat_whitespace",),
                description=(
                    "Store or business that issued the receipt -- usually the name at the "
                    "top. Never the customer, cardholder or member."
                ),
                aliases=("company_name", "store_name", "vendor_name", "seller_name", "merchant",
                         "shop_name", "business_name"),
                header_entity=True,
                counterparty_labels=("customer", "cardholder", "card holder", "bill to",
                                     "sold to"),
            ),
            "transaction_date": FieldSpec(
                name="transaction_date", tier="strict", kind="date",
                # Till receipts print the date unlabelled beside the time, so
                # no label is required; value_format still validates it.
                neighbour_labels=(),
                allowed_joins=("concat_none",),
                description="Date of the purchase.",
                aliases=("date", "purchase_date", "receipt_date", "sale_date"),
            ),
            "total_amount": _money(
                "total_amount", "Total amount of the sale, including tax.",
                ("total", "amount paid", "paid", "grand total", "amount due"),
                ("total", "total_paid", "amount_paid", "grand_total", "sale_total"),
                required=True, tier="strict",
            ),
            "subtotal": _money(
                "subtotal", "Sum of item amounts before tax, tip and discounts.",
                ("subtotal", "sub-total", "sub total"), ("sub_total", "net_amount"),
            ),
            "discount_amount": _money(
                "discount_amount", "Total discount / savings applied to the sale.",
                ("discount", "savings", "you saved", "coupon"),
                ("discount", "discounts", "savings", "total_savings"),
            ),
            "tax_amount": _money(
                "tax_amount", "Tax charged on the sale.", ("tax", "vat", "gst"),
                ("tax", "vat", "gst", "sales_tax"),
            ),
            "tip_amount": _money(
                "tip_amount", "Tip / gratuity added by the customer.", ("tip", "gratuity"),
                ("tip", "gratuity"),
            ),
            "amount_tendered": _money(
                "amount_tendered", "Amount handed over by the customer (cash tendered).",
                ("tendered", "received", "cash"), ("tendered", "cash_tendered", "amount_received"),
            ),
            "change_due": _money(
                "change_due", "Change returned to the customer.", ("change",),
                ("change", "change_given"),
            ),
            "payment_method": _optional(
                "payment_method", "enum", "How the receipt was paid (cash, card, ...).",
                ("paid by", "payment", "card", "tender"), ("tender", "paid_by", "tender_type"),
            ),
            "receipt_number": _optional(
                "receipt_number", "identifier", "Receipt / transaction reference.",
                ("receipt", "rcpt", "trans", "txn", "ref", "order", "order #", "order no", "ticket"),
                ("transaction_id", "receipt_no", "reference", "order_number"),
            ),
            "merchant_address": _optional(
                "merchant_address", "free_text", "Postal address of the store.",
                aliases=("store_address", "address"),
            ),
            "currency": _CURRENCY,
        },
        line_item_columns=_LINE_ITEM_COLUMNS,
        # Advisory: many receipts print tax-INCLUSIVE totals (VAT included),
        # where subtotal + tax != total is correct for that receipt.
        consistency_rules=(
            *_totals_rules(extra=("?tip_amount",)),
            ConsistencyRule(target="change_due", operands=("amount_tendered", "-total_amount")),
        ),
    ))

    reg.register("__default__", KindSchema(
        kind="credit_note",
        version=1,
        pii_structural=True,
        category="accounting",
        description=(
            "A seller's document titled Credit Note / Credit Memo that reduces or refunds an "
            "amount previously invoiced to a customer (returns, overcharges, discounts); it "
            "usually references the original invoice. Not an invoice."
        ),
        fields={
            "credit_note_number": _identifier(
                "credit_note_number", "The issuer's unique identifier for this credit note.",
                ("credit note no", "credit note #", "credit note number", "credit memo no",
                 "credit memo #", "credit memo number", "cn no", "cn #", "credit no"),
                ("credit_note_no", "credit_memo_number", "cn_number", "document_number"),
            ),
            "credit_note_date": _date(
                "credit_note_date", "The date the credit note was issued.",
                ("date", "credit note date", "issue date"),
                ("date", "issue_date", "credit_date", "credit_memo_date"),
            ),
            "vendor_name": _issuer(
                "vendor_name",
                "Party ISSUING the credit note (the seller granting the credit) -- usually the "
                "letterhead. Never the customer being credited.",
                ("vendor", "supplier", "from"),
                ("company_name", "supplier_name", "seller_name", "issuer_name", "vendor"),
            ),
            "total_amount": _money(
                "total_amount", "Total amount credited, including tax.",
                ("total credit", "credit total", "total", "amount credited", "total amount"),
                ("total", "total_credit", "credit_total", "amount_credited", "grand_total"),
                required=True, tier="strict",
            ),
            "customer_name": _counterparty(
                "customer_name", "Customer receiving the credit.",
                ("bill to", "credit to", "customer", "sold to"),
                ("bill_to", "buyer_name", "client_name"),
            ),
            "original_invoice_number": _reference(
                "original_invoice_number", "Number of the invoice this credit note adjusts.",
                ("original invoice", "against invoice", "invoice no", "invoice #",
                 "invoice ref", "reference invoice", "ref invoice"),
                ("invoice_number", "reference_invoice", "related_invoice", "invoice_reference"),
            ),
            "reason": _optional(
                "reason", "free_text", "Reason for the credit as printed.", ("reason",),
                ("credit_reason", "remarks"),
            ),
            **_adjustment_fields(),
        },
        line_item_columns=_LINE_ITEM_COLUMNS,
        # Blocking total: a credit note posts a ledger adjustment, so a total
        # that does not reconcile must not be auto-accepted.
        consistency_rules=_totals_rules(blocking=True, magnitude=True),
    ))

    reg.register("__default__", KindSchema(
        kind="debit_note",
        version=1,
        pii_structural=True,
        category="accounting",
        description=(
            "A document titled Debit Note / Debit Memo that increases an amount owed or claims "
            "an amount back (extra charges, price differences, a buyer's claim for returned "
            "goods); it usually references an original invoice. Not an invoice."
        ),
        fields={
            "debit_note_number": _identifier(
                "debit_note_number", "The issuer's unique identifier for this debit note.",
                ("debit note no", "debit note #", "debit note number", "debit memo no",
                 "debit memo #", "debit memo number", "dn no", "dn #", "debit no"),
                ("debit_note_no", "debit_memo_number", "dn_number", "document_number"),
            ),
            "debit_note_date": _date(
                "debit_note_date", "The date the debit note was issued.",
                ("date", "debit note date", "issue date"),
                ("date", "issue_date", "debit_date", "debit_memo_date"),
            ),
            "issuer_name": _issuer(
                "issuer_name",
                "Party ISSUING the debit note -- usually the letterhead (a seller charging more, "
                "or a buyer claiming back). Never the party it is addressed to.",
                ("from", "issued by"),
                ("company_name", "vendor_name", "supplier_name", "from_name", "issuer"),
            ),
            "total_amount": _money(
                "total_amount", "Total amount of the debit, including tax.",
                ("total debit", "debit total", "total", "amount debited", "total amount"),
                ("total", "total_debit", "debit_total", "amount_debited", "grand_total"),
                required=True, tier="strict",
            ),
            "recipient_name": _counterparty(
                "recipient_name", "Party the debit note is addressed to.",
                ("to", "debit to", "bill to", "supplier", "customer"),
                ("customer_name", "supplier_name", "addressee", "bill_to"),
            ),
            "original_invoice_number": _reference(
                "original_invoice_number", "Number of the invoice this debit note adjusts.",
                ("original invoice", "against invoice", "invoice no", "invoice #",
                 "invoice ref", "reference invoice", "ref invoice"),
                ("invoice_number", "reference_invoice", "related_invoice", "invoice_reference"),
            ),
            "reason": _optional(
                "reason", "free_text", "Reason for the debit as printed.", ("reason",),
                ("debit_reason", "remarks"),
            ),
            **_adjustment_fields(),
        },
        line_item_columns=_LINE_ITEM_COLUMNS,
        consistency_rules=_totals_rules(blocking=True, magnitude=True),
    ))

    reg.register("__default__", KindSchema(
        kind="quotation",
        version=1,
        pii_structural=True,
        category="procurement",
        description=(
            "A seller's price offer titled Quotation / Quote / Estimate, listing proposed prices "
            "for goods or services, often with a validity date; not a demand for payment."
        ),
        fields={
            "quote_number": _identifier(
                "quote_number", "The seller's unique identifier for this quotation.",
                ("quotation no", "quotation #", "quotation number", "quote no", "quote #",
                 "quote number", "estimate no", "estimate #", "estimate number"),
                ("quotation_number", "quote_no", "estimate_number", "quote_id",
                 "proposal_number"),
            ),
            "quote_date": _date(
                "quote_date", "The date the quotation was issued.",
                ("date", "quote date", "quotation date", "estimate date"),
                ("date", "quotation_date", "issue_date", "estimate_date"),
            ),
            "vendor_name": _issuer(
                "vendor_name",
                "Party ISSUING the quotation (the seller offering the prices) -- usually the "
                "letterhead. Never the prospective customer.",
                ("vendor", "supplier", "from"),
                ("company_name", "supplier_name", "seller_name", "issuer_name", "vendor"),
            ),
            "total_amount": _money(
                "total_amount", "Total quoted amount, including tax.",
                ("total", "grand total", "quote total", "total amount", "estimated total"),
                ("total", "quote_total", "grand_total", "estimate_total"),
                required=True, tier="strict",
            ),
            "valid_until": _optional(
                "valid_until", "date", "Date until which the quoted prices are valid.",
                ("valid until", "valid till", "validity", "expires", "expiry"),
                ("expiry_date", "valid_till", "validity_date", "expiration_date"),
            ),
            "customer_name": _counterparty(
                "customer_name", "Prospective customer the quotation is addressed to.",
                ("bill to", "quote to", "prepared for", "customer", "to"),
                ("client_name", "buyer_name", "prepared_for"),
            ),
            **_adjustment_fields(),
        },
        line_item_columns=_LINE_ITEM_COLUMNS,
        consistency_rules=_totals_rules(),
    ))

    _install_pos_reports(reg)
    _install_statements(reg)
    _install_financial_statements(reg)
    _install_operations(reg)
    _install_payroll(reg)


# ---- Phase 1 shared builders ----------------------------------------------

_CURRENCY = _optional(
    "currency", "currency",
    "Currency the amounts are in, as printed on its own: an ISO 4217 code (USD, EUR) or a "
    "currency symbol. Cite only that code/symbol, never an amount; omit when the currency "
    "appears only inside amounts.",
    aliases=("currency_code",),
)


def _identifier(name: str, desc: str, labels: tuple[str, ...],
                aliases: tuple[str, ...]) -> FieldSpec:
    return FieldSpec(name=name, tier="strict", kind="identifier", neighbour_labels=labels,
                     allowed_joins=("concat_none",), description=desc, aliases=aliases)


def _date(name: str, desc: str, labels: tuple[str, ...], aliases: tuple[str, ...]) -> FieldSpec:
    return FieldSpec(name=name, tier="strict", kind="date", neighbour_labels=labels,
                     allowed_joins=("concat_none",), description=desc, aliases=aliases)


def _issuer(name: str, desc: str, labels: tuple[str, ...], aliases: tuple[str, ...]) -> FieldSpec:
    """Strict issuing party: the letterhead may be unlabelled (header entity)."""
    return FieldSpec(name=name, tier="strict", kind="free_text", neighbour_labels=labels,
                     allowed_joins=("concat_whitespace",), description=desc, aliases=aliases,
                     header_entity=True, counterparty_labels=_COUNTERPARTY_LABELS)


def _counterparty(name: str, desc: str, labels: tuple[str, ...],
                  aliases: tuple[str, ...]) -> FieldSpec:
    return _optional(name, "free_text", desc, labels, aliases)


def _reference(name: str, desc: str, labels: tuple[str, ...],
               aliases: tuple[str, ...]) -> FieldSpec:
    return _optional(name, "identifier", desc, labels, aliases)


def _adjustment_fields() -> dict[str, FieldSpec]:
    """Optional amounts between the line items and the total."""
    return {
        "subtotal": _money(
            "subtotal", "Sum of line amounts before tax, shipping and discounts.",
            ("subtotal", "sub-total", "sub total", "net total"),
            ("sub_total", "net_amount", "amount_before_tax", "taxable_amount"),
        ),
        "discount_amount": _money(
            "discount_amount", "Document-level discount deducted from the subtotal.",
            ("discount", "less discount", "rebate"), ("discount", "discounts", "rebate"),
        ),
        "tax_amount": _money(
            "tax_amount", "Total tax charged (VAT / GST / sales tax).",
            ("tax", "vat", "gst", "sales tax"),
            ("tax", "vat", "gst", "sales_tax", "vat_amount", "gst_amount", "total_tax"),
        ),
        "shipping_amount": _money(
            "shipping_amount", "Freight / shipping / delivery charge.",
            ("shipping", "freight", "delivery", "carriage", "handling"),
            ("shipping", "freight", "delivery_charge", "freight_amount", "shipping_and_handling"),
        ),
        "currency": _CURRENCY,
    }


def _totals_rules(*, blocking: bool = False, magnitude: bool = False,
                  extra: tuple[str, ...] = ("?shipping_amount",)) -> tuple[ConsistencyRule, ...]:
    """Lines -> subtotal -> total, plus quantity x unit price per row.

    Only the total rule can block: line sums and row products stay advisory
    because partially extracted or discounted lines are common.
    """
    return (
        ConsistencyRule(target="subtotal", operands=("line_items.amount",), magnitude=magnitude),
        ConsistencyRule(
            target="total_amount",
            operands=("subtotal", "-?discount_amount", "?tax_amount", *extra),
            severity="blocking" if blocking else "advisory", magnitude=magnitude,
        ),
        ConsistencyRule(target="amount", operands=("quantity", "unit_price"), op="product",
                        scope="row", magnitude=magnitude),
    )


# ---- Phase 2: point-of-sale reports ------------------------------------------
#
# Amounts on reports and statements are PRINTED figures: a total must be read
# from the document, never computed by joining cells (join="sum"), otherwise a
# cross-check against the cells it was summed from would pass by construction.
# allowed_joins=("concat_none",) declares that (enforced by the verifier).
_PRINTED_JOINS = ("concat_none",)


def _printed(name: str, desc: str, labels: tuple[str, ...], aliases: tuple[str, ...] = (),
             *, required: bool = False, tier: str = "relaxed", dr_cr: str = "") -> FieldSpec:
    """A printed amount (header total or table cell)."""
    return FieldSpec(
        name=name, tier=tier, kind="money", neighbour_labels=labels,
        allowed_joins=_PRINTED_JOINS, required=required, tolerance=0.01,
        description=desc, aliases=aliases, dr_cr=dr_cr,
    )


def _count(name: str, desc: str, labels: tuple[str, ...], aliases: tuple[str, ...] = ()) -> FieldSpec:
    return _optional(name, "count", desc, labels, aliases)


def _text_col(name: str, desc: str, aliases: tuple[str, ...] = ()) -> FieldSpec:
    return _optional(name, "free_text", desc, aliases=aliases)


_STORE = (
    ("store", "location", "outlet", "branch", "site"),
    ("store_name", "merchant_name", "location_name", "outlet_name", "business_name",
     "company_name"),
)
# POS reports often print the date in the title ("Transaction Report
# 2026-12-04"), so no label is required; value_format still validates it.
_REPORT_DATE = ((), ("business_date", "date", "sales_date", "trading_date", "report_date"))
_TXN_TYPES = ("sale", "refund", "return", "void", "exchange", "no sale", "payout")


def _install_pos_reports(reg: SchemaRegistry) -> None:
    """Phase 2: POS sales summary, transaction journal and refund report."""
    reg.register("__default__", KindSchema(
        kind="pos_sales_report",
        version=1,
        pii_structural=False,
        category="pos",
        grid_cells=True,
        description=(
            "End-of-day or shift sales summary printed by a point-of-sale system (Z report, "
            "X report, daily sales report): gross sales, discounts, refunds, net sales, tax "
            "and the totals taken per payment method. One summary, not a single sale."
        ),
        fields={
            "store_name": _issuer(
                "store_name", "Store / outlet the report is for -- usually the header.",
                *_STORE),
            "report_date": _date(
                "report_date", "Business date the report covers.", *_REPORT_DATE),
            "report_number": _reference(
                "report_number", "Report / Z number.",
                ("z report", "z #", "z no", "report #", "report no", "report number"),
                ("z_number", "z_report_number", "report_no")),
            "terminal_id": _reference(
                "terminal_id", "Register / terminal / till the report is for.",
                ("terminal", "register", "till", "pos", "reg"), ("register", "till", "pos_id")),
            "gross_sales": _printed(
                "gross_sales", "Sales before discounts and refunds.",
                ("gross sales", "gross", "total sales", "sales"),
                ("gross", "gross_sales_amount", "total_gross_sales"), required=True,
                tier="strict"),
            "discounts_total": _printed(
                "discounts_total", "Total discounts / comps / promotions given.",
                ("discount", "discounts", "comps", "promotions", "promo"),
                ("discounts", "total_discounts", "comps")),
            "refunds_total": _printed(
                "refunds_total", "Total refunds / returns.", ("refund", "refunds", "returns"),
                ("refunds", "returns", "total_refunds", "returns_total")),
            "net_sales": _printed(
                "net_sales", "Sales after discounts and refunds, before tax.",
                ("net sales", "net"), ("net", "net_sales_amount", "total_net_sales"),
                required=True, tier="strict"),
            "tax_total": _printed(
                "tax_total", "Tax collected.", ("tax", "vat", "gst", "sales tax"),
                ("tax", "sales_tax", "vat", "gst", "total_tax")),
            "total_collected": _printed(
                "total_collected", "Total taken across all payment methods (net sales + tax).",
                ("total collected", "total tendered", "total payments", "total receipts",
                 "total taken", "grand total", "total"),
                ("total_tendered", "total_payments", "grand_total", "total_receipts")),
            "transaction_count": _count(
                "transaction_count", "Number of sales transactions.",
                ("transactions", "trans count", "# of sales", "customer count", "tickets"),
                ("transactions", "sales_count", "ticket_count", "customer_count")),
            "currency": _CURRENCY,
        },
        tables={
            "payments": {
                "method": _text_col("method", "Payment method / tender (cash, card, Visa ...).",
                                    ("tender", "payment_method", "type")),
                "count": _count("count", "Number of payments with this method.", ()),
                "amount": _printed("amount", "Amount taken with this method.", ()),
            },
            "sales_categories": {
                "category": _text_col("category", "Department / category / item group.",
                                      ("department", "group", "name")),
                "quantity": _optional("quantity", "number", "Units sold.", aliases=("qty",)),
                "amount": _printed("amount", "Sales for this category.", ()),
            },
        },
        consistency_rules=(
            ConsistencyRule(target="net_sales",
                            operands=("gross_sales", "-?discounts_total", "-?refunds_total"),
                            severity="blocking"),
            # payment-method totals: every tender together is what was taken
            ConsistencyRule(target="total_collected", operands=("payments.amount",),
                            severity="blocking"),
            # advisory: tax-inclusive layouts print total = net sales
            ConsistencyRule(target="total_collected", operands=("net_sales", "?tax_total")),
            ConsistencyRule(target="transaction_count", operands=("payments.count",), op="sum"),
            ConsistencyRule(target="gross_sales", operands=("sales_categories.amount",)),
        ),
    ))

    reg.register("__default__", KindSchema(
        kind="pos_transaction_report",
        version=1,
        pii_structural=False,
        category="pos",
        grid_cells=True,
        description=(
            "Point-of-sale transaction report / sales journal: one row per sale, refund or "
            "void with time, receipt number, payment method and amount, plus period totals."
        ),
        fields={
            "store_name": _issuer(
                "store_name", "Store / outlet the report is for -- usually the header.",
                *_STORE),
            "report_date": _date(
                "report_date", "Date (or first date) the report covers.", *_REPORT_DATE),
            "total_sales": _printed(
                "total_sales", "Total of the SALE rows.", ("total sales", "sales total", "sales"),
                ("sales_total", "gross_sales"), required=True, tier="strict"),
            "total_refunds": _printed(
                "total_refunds", "Total of the refund / return rows.",
                ("total refunds", "refunds", "returns"), ("refunds_total", "returns_total")),
            "net_total": _printed(
                "net_total", "Sales minus refunds.", ("net total", "net sales", "net"),
                ("net_sales", "net_amount")),
            "transaction_count": _count(
                "transaction_count", "Number of transactions listed.",
                ("transactions", "count", "# of transactions"), ("transactions",)),
            "currency": _CURRENCY,
        },
        tables={
            "transactions": {
                "time": _text_col("time", "Date / time of the transaction.", ("date", "datetime")),
                "receipt_number": _optional(
                    "receipt_number", "identifier", "Receipt / transaction number.",
                    aliases=("transaction_id", "receipt", "ticket", "txn")),
                "type": FieldSpec(
                    name="type", tier="relaxed", kind="enum", required=False,
                    description="Transaction type as printed.", allowed_values=_TXN_TYPES,
                    aliases=("transaction_type", "kind")),
                "payment_method": _text_col("payment_method", "Tender used.", ("tender", "method")),
                "amount": _printed("amount", "Transaction amount as printed.", ()),
            },
        },
        consistency_rules=(
            ConsistencyRule(target="total_sales", operands=("transactions.amount[type=sale]",),
                            severity="blocking"),
            ConsistencyRule(target="total_refunds",
                            operands=("transactions.amount[type=refund|return]",),
                            severity="blocking", magnitude=True),
            ConsistencyRule(target="net_total", operands=("total_sales", "-?total_refunds"),
                            severity="blocking"),
            ConsistencyRule(target="transaction_count", operands=("transactions.amount",),
                            op="count"),
        ),
    ))

    reg.register("__default__", KindSchema(
        kind="pos_refund_report",
        version=1,
        pii_structural=True,
        category="pos",
        grid_cells=True,
        description=(
            "Point-of-sale refund / return report: one row per refunded or returned sale or "
            "item, with the original receipt, reason and refunded amount, and the total refunded."
        ),
        fields={
            "store_name": _issuer(
                "store_name", "Store / outlet the report is for -- usually the header.",
                *_STORE),
            "report_date": _date(
                "report_date", "Date (or first date) the report covers.", *_REPORT_DATE),
            "total_refunds": _printed(
                "total_refunds", "Total amount refunded.",
                ("total refunds", "total refunded", "refund total", "total returns", "total"),
                ("refunds_total", "returns_total", "total_refunded"), required=True,
                tier="strict"),
            "refund_count": _count(
                "refund_count", "Number of refunds listed.",
                ("refunds", "count", "# of refunds", "returns"), ("returns_count",)),
            "currency": _CURRENCY,
        },
        tables={
            "refunds": {
                "date": _optional("date", "date", "Date of the refund."),
                "receipt_number": _optional(
                    "receipt_number", "identifier", "Original receipt / transaction number.",
                    aliases=("original_receipt", "receipt", "transaction_id")),
                "item": _text_col("item", "Item or sale refunded.", ("description", "product")),
                "reason": _text_col("reason", "Refund / return reason.", ("return_reason",)),
                "amount": _printed("amount", "Amount refunded.", ()),
            },
        },
        consistency_rules=(
            ConsistencyRule(target="total_refunds", operands=("refunds.amount",),
                            severity="blocking", magnitude=True),
            ConsistencyRule(target="refund_count", operands=("refunds.amount",), op="count"),
        ),
    ))


# ---- Phase 3: bank and credit card statements --------------------------------
#
# Balances are printed figures (concat_none, never a join=sum). Bank balances
# may carry CR (in credit, +) / DR (overdrawn, -) markers; card balances DR
# (owed, +) / CR (in credit, -). Long statements are read in parts.
_STATEMENT_CHUNK_UNITS = 40
# No "bank" label: it matches the value itself ("Riverside Federal Bank").
_BANK = (("issued by",), ("bank", "issuer", "institution"))
_BANK_COLUMNS: dict[str, FieldSpec] = {
    "date": _optional("date", "date", "Transaction / value date.",
                      aliases=("transaction_date", "value_date", "posting_date", "txn_date")),
    "description": _text_col("description", "Transaction description as printed.",
                             ("narration", "details", "particulars", "transaction_details",
                              "memo")),
    "reference": _optional("reference", "identifier", "Cheque / reference number.",
                           aliases=("ref", "cheque_number", "chq_ref_no", "reference_number")),
    "debit": _printed("debit", "Money out (withdrawal) as printed.", (),
                      ("withdrawal", "withdrawals", "paid_out", "money_out", "dr")),
    "credit": _printed("credit", "Money in (deposit) as printed.", (),
                       ("deposit", "deposits", "paid_in", "money_in", "cr")),
    "amount": _printed("amount", "Signed amount, when one column holds money in and out "
                       "(money out negative).", (), ("transaction_amount", "value")),
    "balance": _printed("balance", "Running balance after the transaction.", (),
                        ("running_balance", "closing_balance", "balance_after"),
                        dr_cr="credit_positive"),
}


def _install_statements(reg: SchemaRegistry) -> None:
    """Phase 3: bank account and credit card statements."""
    reg.register("__default__", KindSchema(
        kind="bank_statement",
        version=1,
        pii_structural=True,
        category="banking",
        grid_cells=True,
        table_chunk_units=_STATEMENT_CHUNK_UNITS,
        description=(
            "Bank account statement for a period: opening and closing balance, money in and "
            "out, and one row per transaction with its running balance."
        ),
        fields={
            "bank_name": _issuer("bank_name", "Bank that issued the statement -- usually the "
                                 "letterhead.", *_BANK),
            "account_holder": _optional(
                "account_holder", "free_text", "Account holder / customer name.",
                ("account holder", "account name", "customer name", "name"),
                ("customer_name", "account_name", "holder")),
            "account_number": _optional(
                "account_number", "identifier", "Account number as printed (often masked).",
                ("account number", "account no", "a/c no", "account #", "acct"),
                ("account_no", "acct_number", "iban")),
            "statement_date": _optional(
                "statement_date", "date", "Date the statement was issued.",
                ("statement date", "date of issue", "issued"), ("issue_date",)),
            "period_start": _optional(
                "period_start", "date", "First day of the statement period.",
                ("statement period", "period", "from"), ("from_date", "start_date")),
            "period_end": _optional(
                "period_end", "date", "Last day of the statement period.",
                ("statement period", "period", "to"), ("to_date", "end_date")),
            "opening_balance": _printed(
                "opening_balance", "Balance at the start of the period.",
                ("opening balance", "balance brought forward", "brought forward",
                 "previous balance", "beginning balance", "balance b/f", "opening"),
                ("balance_brought_forward", "beginning_balance", "previous_balance"),
                required=True, tier="strict", dr_cr="credit_positive"),
            "total_credits": _printed(
                "total_credits", "Total money in during the period.",
                ("total credits", "total deposits", "money in", "paid in", "credits"),
                ("total_deposits", "money_in", "credits_total")),
            "total_debits": _printed(
                "total_debits", "Total money out during the period.",
                ("total debits", "total withdrawals", "money out", "paid out", "debits"),
                ("total_withdrawals", "money_out", "debits_total")),
            "closing_balance": _printed(
                "closing_balance", "Balance at the end of the period.",
                ("closing balance", "balance carried forward", "carried forward",
                 "ending balance", "balance c/f", "closing"),
                ("balance_carried_forward", "ending_balance", "new_balance"),
                required=True, tier="strict", dr_cr="credit_positive"),
            "currency": _CURRENCY,
        },
        tables={"transactions": _BANK_COLUMNS},
        consistency_rules=(
            ConsistencyRule(target="closing_balance",
                            operands=("opening_balance", "?total_credits", "-?total_debits"),
                            severity="blocking", requires_any=("total_credits", "total_debits")),
            ConsistencyRule(target="total_credits", operands=("transactions.credit",),
                            severity="blocking", magnitude=True),
            ConsistencyRule(target="total_debits", operands=("transactions.debit",),
                            severity="blocking", magnitude=True),
            ConsistencyRule(target="closing_balance",
                            operands=("opening_balance", "?transactions.credit",
                                      "-?transactions.debit", "?transactions.amount"),
                            severity="blocking",
                            requires_any=("transactions.credit", "transactions.debit",
                                          "transactions.amount")),
            ConsistencyRule(target="balance", operands=("?credit", "-?debit", "?amount"),
                            scope="running", table="transactions", seed="opening_balance",
                            severity="blocking"),
        ),
    ))

    reg.register("__default__", KindSchema(
        kind="credit_card_statement",
        version=1,
        pii_structural=True,
        category="banking",
        grid_cells=True,
        table_chunk_units=_STATEMENT_CHUNK_UNITS,
        description=(
            "Credit card statement: previous and new balance, payments, purchases, fees and "
            "interest, minimum payment and due date, and one row per card transaction."
        ),
        fields={
            "issuer_name": _issuer("issuer_name", "Card issuer -- usually the letterhead.",
                                   ("issuer", "issued by"),
                                   ("card_issuer", "bank_name", "bank")),
            "cardholder_name": _optional(
                "cardholder_name", "free_text", "Cardholder name.",
                ("cardholder", "card holder", "name", "account holder"),
                ("card_holder", "customer_name", "account_holder")),
            "card_number": _optional(
                "card_number", "identifier", "Card / account number as printed (masked).",
                ("card number", "card no", "account number", "card ending", "account ending"),
                ("account_number", "card_last4", "masked_card_number")),
            "statement_date": _optional(
                "statement_date", "date", "Statement / closing date.",
                ("statement date", "closing date", "statement closing date"),
                ("closing_date",)),
            "payment_due_date": _optional(
                "payment_due_date", "date", "Payment due date.",
                ("payment due date", "due date", "pay by"), ("due_date",)),
            "previous_balance": _printed(
                "previous_balance", "Balance owed at the start of the period.",
                ("previous balance", "opening balance", "balance brought forward",
                 "last statement balance"), ("opening_balance", "balance_brought_forward"),
                required=True, tier="strict", dr_cr="debit_positive"),
            "payments_credits": _printed(
                "payments_credits", "Payments and credits received.",
                ("payments", "payments and credits", "payments/credits", "credits"),
                ("payments", "payments_total", "credits_total")),
            "purchases_total": _printed(
                "purchases_total", "New purchases.", ("purchases", "new purchases", "debits"),
                ("purchases", "new_purchases")),
            "cash_advances_total": _printed(
                "cash_advances_total", "Cash advances.", ("cash advances", "cash advance"),
                ("cash_advances",)),
            "fees_total": _printed(
                "fees_total", "Fees charged.", ("fees", "fees charged", "other charges"),
                ("fees", "fees_charged")),
            "interest_total": _printed(
                "interest_total", "Interest charged.", ("interest", "interest charged",
                                                        "finance charge"),
                ("interest", "interest_charged", "finance_charges")),
            "new_balance": _printed(
                "new_balance", "Balance owed at the end of the period.",
                ("new balance", "statement balance", "closing balance", "balance due",
                 "total balance"), ("statement_balance", "closing_balance"),
                required=True, tier="strict", dr_cr="debit_positive"),
            "minimum_payment": _printed(
                "minimum_payment", "Minimum payment due.",
                ("minimum payment", "minimum payment due", "minimum due", "min payment"),
                ("minimum_due", "minimum_amount_due")),
            "credit_limit": _printed(
                "credit_limit", "Credit limit.", ("credit limit", "credit line"),
                ("credit_line",)),
            "available_credit": _printed(
                "available_credit", "Available credit.", ("available credit",
                                                          "available to spend"),
                ("available_to_spend",)),
            "currency": _CURRENCY,
        },
        tables={"transactions": {
            "date": _optional("date", "date", "Transaction date.",
                              aliases=("transaction_date", "trans_date")),
            "posting_date": _optional("posting_date", "date", "Posting date.",
                                      aliases=("post_date",)),
            "description": _text_col("description", "Merchant / transaction description.",
                                     ("merchant", "details", "transaction_details")),
            "reference": _optional("reference", "identifier", "Reference number.",
                                   aliases=("ref", "reference_number")),
            "amount": _printed("amount", "Amount: purchases, fees and interest positive; "
                               "payments and credits negative or marked CR.", (),
                               ("transaction_amount",), dr_cr="debit_positive"),
        }},
        consistency_rules=(
            ConsistencyRule(target="new_balance",
                            operands=("previous_balance", "-?payments_credits",
                                      "?purchases_total", "?cash_advances_total", "?fees_total",
                                      "?interest_total"),
                            severity="blocking",
                            requires_any=("payments_credits", "purchases_total",
                                          "cash_advances_total", "fees_total", "interest_total")),
            # Phase 3 staging: blocking, so a missing or duplicated transaction
            # stops the statement; fees / interest some issuers list only in
            # the summary may complete the rows' total.
            ConsistencyRule(target="new_balance",
                            operands=("previous_balance", "transactions.amount"),
                            severity="blocking", summary_only=("fees_total", "interest_total")),
            ConsistencyRule(target="available_credit", operands=("credit_limit", "-new_balance")),
        ),
    ))


# ---- Phase 4: financial statements -------------------------------------------
#
# Totals and subtotals are printed figures (concat_none). Section rows are the
# printed lines of a section, never its subtotal; ``prior_amount`` is the
# comparative column, read but not reconciled. Negative amounts are usually
# printed in parentheses, so section sums are signed (no magnitude).
_ENTITY = (("company", "entity", "registrant"),
           ("company_name", "entity_name", "reporting_entity", "issuer"))


def _section(what: str) -> dict[str, FieldSpec]:
    return {
        "description": _text_col("description", f"Line caption of a {what} line.",
                                 ("caption", "line_item", "item", "account")),
        "amount": _printed("amount", "Current-period amount as printed ((1,200) = -1200).", (),
                           ("current", "current_year", "current_period", "value")),
        "prior_amount": _printed("prior_amount", "Comparative (prior-period) amount.", (),
                                 ("prior", "prior_year", "previous_year", "comparative")),
    }


def _total(name: str, desc: str, labels: tuple[str, ...], aliases: tuple[str, ...] = (),
           *, required: bool = False) -> FieldSpec:
    return _printed(name, desc, labels, aliases, required=required,
                    tier="strict" if required else "relaxed")


def _blocking(target: str, *operands: str, **kw: object) -> ConsistencyRule:
    return ConsistencyRule(target=target, operands=operands, severity="blocking", **kw)


def _install_financial_statements(reg: SchemaRegistry) -> None:
    """Phase 4: balance sheet, income statement, cash flow statement."""
    head = {
        "company_name": _issuer("company_name", "Reporting entity -- usually the heading.",
                                *_ENTITY),
        "currency": _CURRENCY,
    }
    period_end = _optional(
        "period_end", "date", "Last day of the period reported.",
        ("year ended", "period ended", "months ended", "for the year", "for the period"),
        ("year_end", "period_end_date", "fiscal_year_end"))

    reg.register("__default__", KindSchema(
        kind="balance_sheet",
        version=1,
        pii_structural=False,
        category="financial_statement",
        grid_cells=True,
        description=(
            "Balance sheet / statement of financial position at a date: assets, liabilities "
            "and equity with section totals, usually with a comparative column."
        ),
        fields={
            **head,
            "statement_date": _optional(
                "statement_date", "date", "Balance sheet date.", ("as at", "as of", "at"),
                ("balance_sheet_date", "as_of_date", "reporting_date")),
            "total_current_assets": _total("total_current_assets", "Total current assets.",
                                           ("total current assets",)),
            "total_non_current_assets": _total(
                "total_non_current_assets", "Total non-current (long-term) assets.",
                ("total non-current assets", "total noncurrent assets",
                 "total long-term assets", "total fixed assets"),
                ("total_long_term_assets", "total_fixed_assets")),
            "total_assets": _total("total_assets", "Total assets.", ("total assets",),
                                   required=True),
            "total_current_liabilities": _total(
                "total_current_liabilities", "Total current liabilities.",
                ("total current liabilities",)),
            "total_non_current_liabilities": _total(
                "total_non_current_liabilities", "Total non-current (long-term) liabilities.",
                ("total non-current liabilities", "total noncurrent liabilities",
                 "total long-term liabilities"), ("total_long_term_liabilities",)),
            "total_liabilities": _total("total_liabilities", "Total liabilities.",
                                        ("total liabilities",)),
            "total_equity": _total(
                "total_equity", "Total equity.",
                ("total equity", "total shareholders' equity", "total stockholders' equity",
                 "total shareholders equity", "net assets"),
                ("total_shareholders_equity", "total_stockholders_equity"), required=True),
            "total_liabilities_and_equity": _total(
                "total_liabilities_and_equity", "Total liabilities and equity.",
                ("total liabilities and equity", "total liabilities and shareholders' equity",
                 "total liabilities and stockholders' equity", "total equity and liabilities"),
                ("total_equity_and_liabilities",)),
        },
        tables={
            "current_assets": _section("current assets"),
            "non_current_assets": _section("non-current assets"),
            "current_liabilities": _section("current liabilities"),
            "non_current_liabilities": _section("non-current liabilities"),
            "equity": _section("equity"),
        },
        consistency_rules=(
            _blocking("total_current_assets", "current_assets.amount"),
            _blocking("total_non_current_assets", "non_current_assets.amount"),
            _blocking("total_current_liabilities", "current_liabilities.amount"),
            _blocking("total_non_current_liabilities", "non_current_liabilities.amount"),
            _blocking("total_equity", "equity.amount"),
            _blocking("total_assets", "?total_current_assets", "?total_non_current_assets",
                      requires_any=("total_current_assets", "total_non_current_assets")),
            _blocking("total_liabilities", "?total_current_liabilities",
                      "?total_non_current_liabilities",
                      requires_any=("total_current_liabilities",
                                    "total_non_current_liabilities")),
            # the accounting equation, with or without a printed L+E line
            _blocking("total_assets", "total_liabilities", "total_equity"),
            _blocking("total_liabilities_and_equity", "total_liabilities", "total_equity"),
            _blocking("total_assets", "total_liabilities_and_equity"),
        ),
    ))

    reg.register("__default__", KindSchema(
        kind="income_statement",
        version=1,
        pii_structural=False,
        category="financial_statement",
        grid_cells=True,
        description=(
            "Income statement / profit and loss account / statement of operations for a "
            "period: revenue, cost of sales, operating expenses, profit before tax, tax and "
            "net income."
        ),
        fields={
            **head,
            "period_end": period_end,
            "revenue": _total("revenue", "Total revenue / turnover / net sales.",
                              ("total revenue", "revenue", "turnover", "net sales", "sales",
                               "total revenues"),
                              ("total_revenue", "turnover", "net_sales", "sales"),
                              required=True),
            "cost_of_sales": _total("cost_of_sales", "Cost of sales / cost of goods sold.",
                                    ("cost of sales", "cost of goods sold", "cost of revenue"),
                                    ("cogs", "cost_of_goods_sold", "cost_of_revenue")),
            "gross_profit": _total("gross_profit", "Gross profit.", ("gross profit",
                                                                     "gross margin"),
                                   ("gross_margin",)),
            "total_operating_expenses": _total(
                "total_operating_expenses", "Total operating expenses.",
                ("total operating expenses", "total expenses", "total overheads",
                 "total administrative expenses"),
                ("operating_expenses_total", "total_expenses")),
            "operating_income": _total(
                "operating_income", "Operating profit / income from operations.",
                ("operating income", "operating profit", "income from operations",
                 "profit from operations", "operating loss"),
                ("operating_profit", "ebit", "income_from_operations")),
            "other_income": _total("other_income", "Other income / (expense), net.",
                                   ("other income", "other income (expense)",
                                    "other gains"), ("other_income_expense",)),
            "interest_expense": _total("interest_expense", "Interest / finance costs.",
                                       ("interest expense", "finance costs", "interest"),
                                       ("finance_costs",)),
            "income_before_tax": _total(
                "income_before_tax", "Profit / income before income tax.",
                ("income before income taxes", "profit before tax", "income before tax",
                 "earnings before tax", "loss before tax", "loss before income taxes"),
                ("profit_before_tax", "pre_tax_income", "pbt")),
            "income_tax": _total("income_tax", "Income tax expense.",
                                 ("income tax expense", "income tax", "tax expense",
                                  "provision for income taxes", "taxation"),
                                 ("income_tax_expense", "tax_expense")),
            "net_income": _total("net_income", "Net income / profit for the period.",
                                 ("net income", "net profit", "profit for the year",
                                  "profit for the period", "net loss", "net earnings"),
                                 ("net_profit", "profit_after_tax", "net_earnings"),
                                 required=True),
        },
        tables={
            "revenue_lines": _section("revenue"),
            "operating_expenses": _section("operating expense"),
        },
        consistency_rules=(
            _blocking("revenue", "revenue_lines.amount"),
            _blocking("gross_profit", "revenue", "-cost_of_sales"),
            _blocking("total_operating_expenses", "operating_expenses.amount", magnitude=True),
            _blocking("operating_income", "gross_profit", "-total_operating_expenses"),
            _blocking("net_income", "income_before_tax", "-?income_tax",
                      expense_sign_from=("cost_of_sales", "total_operating_expenses",
                                         "operating_expenses.amount")),
            # the same chain without a gross-profit line (service companies)
            _blocking("operating_income", "revenue", "-?cost_of_sales",
                      "-total_operating_expenses"),
            # advisory: items between operating profit and profit before tax vary
            # (associates, exceptional items)
            ConsistencyRule(target="income_before_tax",
                            operands=("operating_income", "?other_income", "-?interest_expense")),
        ),
    ))

    reg.register("__default__", KindSchema(
        kind="cash_flow_statement",
        version=1,
        pii_structural=False,
        category="financial_statement",
        grid_cells=True,
        description=(
            "Statement of cash flows for a period: operating, investing and financing "
            "activities, net change in cash and cash at the beginning and end."
        ),
        fields={
            **head,
            "period_end": period_end,
            "net_cash_operating": _total(
                "net_cash_operating", "Net cash from (used in) operating activities.",
                ("net cash provided by operating activities",
                 "net cash from operating activities", "net cash used in operating activities",
                 "cash generated from operations", "operating activities"),
                ("cash_from_operations", "operating_cash_flow"), required=True),
            "net_cash_investing": _total(
                "net_cash_investing", "Net cash from (used in) investing activities.",
                ("net cash used in investing activities",
                 "net cash from investing activities", "investing activities"),
                ("cash_from_investing",)),
            "net_cash_financing": _total(
                "net_cash_financing", "Net cash from (used in) financing activities.",
                ("net cash used in financing activities",
                 "net cash from financing activities", "net cash provided by financing activities",
                 "financing activities"), ("cash_from_financing",)),
            "fx_effect": _total("fx_effect", "Effect of exchange rate changes on cash.",
                                ("effect of exchange rate", "exchange differences",
                                 "foreign exchange"), ("exchange_rate_effect",)),
            "net_change_in_cash": _total(
                "net_change_in_cash", "Net increase (decrease) in cash.",
                ("net increase in cash", "net decrease in cash", "net change in cash",
                 "net increase (decrease) in cash"),
                ("net_increase_in_cash", "change_in_cash"), required=True),
            "cash_beginning": _total(
                "cash_beginning", "Cash and cash equivalents at the beginning of the period.",
                ("beginning of year", "beginning of period", "beginning of the year",
                 "at start of year", "opening cash"), ("opening_cash", "cash_at_beginning")),
            "cash_end": _total(
                "cash_end", "Cash and cash equivalents at the end of the period.",
                ("end of year", "end of period", "end of the year", "at end of year",
                 "closing cash"), ("closing_cash", "cash_at_end")),
        },
        tables={
            "operating_activities": _section("operating activities"),
            "investing_activities": _section("investing activities"),
            "financing_activities": _section("financing activities"),
        },
        consistency_rules=(
            _blocking("net_cash_operating", "operating_activities.amount"),
            _blocking("net_cash_investing", "investing_activities.amount"),
            _blocking("net_cash_financing", "financing_activities.amount"),
            _blocking("net_change_in_cash", "net_cash_operating", "?net_cash_investing",
                      "?net_cash_financing", "?fx_effect"),
            _blocking("cash_end", "cash_beginning", "net_change_in_cash"),
        ),
    ))


# ---- Phase 5: inventory and operations -----------------------------------------
#
# Quantities are printed figures of kind "quantity": signed ("(5)" / "-5" is
# a negative adjustment), optionally with their unit ("45.5 kg"). Rules never
# add quantities in different units (verifier). Rows are read in parts when a
# report runs over many lines (multi-page tables).
_OPS_CHUNK_UNITS = 40
_YES_NO = ("yes", "no", "y", "n")
# Phase 6 staging: how pay is paid, as printed (a sentence citing it is narrowed
# to these words). shortcut: closed list; a method not listed blocks -> add it.
_PAY_METHODS = ("BACS", "ACH", "Direct Deposit", "Direct Credit", "Bank Transfer",
                "Credit Transfer", "Faster Payments", "CHAPS", "Wire Transfer", "Wire",
                "SEPA", "EFT", "NEFT", "RTGS", "IMPS", "UPI", "Giro", "Cheque", "Check",
                "Cash", "Card", "Payroll Card", "Pay Card")


def _qty(name: str, desc: str, aliases: tuple[str, ...] = (),
         labels: tuple[str, ...] = ()) -> FieldSpec:
    return FieldSpec(name=name, tier="relaxed", kind="quantity", neighbour_labels=labels,
                     allowed_joins=_PRINTED_JOINS, required=False, description=desc,
                     aliases=aliases)


def _unit_col() -> FieldSpec:
    return _text_col("unit", "Unit of measure of the row's quantities (EA, KG, BOX, L ...).",
                     ("uom", "unit_of_measure", "units", "measure"))


def _period() -> dict[str, FieldSpec]:
    return {
        "period_start": _optional("period_start", "date", "First day of the period covered.",
                                  ("period", "from", "period from"), ("from_date", "start_date")),
        "period_end": _optional("period_end", "date", "Last day of the period covered.",
                                ("period", "to", "period to", "period ending"),
                                ("to_date", "end_date")),
    }


def _install_operations(reg: SchemaRegistry) -> None:
    """Phase 5: inventory report, delivery note, expense report."""
    reg.register("__default__", KindSchema(
        kind="inventory_report",
        version=1,
        pii_structural=False,
        category="operations",
        grid_cells=True,
        table_chunk_units=_OPS_CHUNK_UNITS,
        description=(
            "Inventory / stock report: stock on hand, a stock movement report (opening stock, "
            "receipts, issues, returns, adjustments, closing stock) or a stock valuation "
            "(quantity x unit cost = value) per item / SKU, with the total inventory value."
        ),
        fields={
            "company_name": _issuer(
                "company_name", "Business the report is for -- usually the heading.",
                ("company", "business"), ("business_name", "organisation", "owner")),
            "location": _optional(
                "location", "free_text", "Warehouse / store / site whose stock is reported.",
                ("warehouse", "location", "site", "depot", "store", "branch"),
                ("warehouse", "site", "store", "depot", "warehouse_name")),
            "report_date": _date(
                "report_date", "Date the stock position is reported at (as at / as of).",
                ("as at", "as of", "stock date", "report date", "valuation date", "date"),
                ("as_of_date", "stock_date", "valuation_date", "date")),
            **_period(),
            "report_number": _reference(
                "report_number", "Report / stock count number.",
                ("report no", "report #", "report number", "count no", "count #"),
                ("report_no", "count_number")),
            "valuation_method": _optional(
                "valuation_method", "free_text", "Costing method (FIFO, weighted average ...).",
                ("valuation method", "costing method", "valuation", "costing"),
                ("costing_method",)),
            "total_inventory_value": _printed(
                "total_inventory_value", "Total value of the stock listed.",
                ("total inventory value", "total stock value", "total value",
                 "inventory value", "total valuation", "total"),
                ("total_value", "total_stock_value", "inventory_total", "stock_value_total"),
                required=True, tier="strict"),
            "currency": _CURRENCY,
        },
        tables={
            "items": {
                "sku": _optional("sku", "identifier", "Item code / SKU / part number.",
                                 aliases=("item_code", "code", "part_number", "product_code",
                                          "item_no", "article")),
                "description": _text_col("description", "Item description.",
                                         ("item", "product", "item_description", "name")),
                "unit": _unit_col(),
                "opening_qty": _qty("opening_qty", "Stock at the start of the period.",
                                    ("opening", "opening_stock", "beginning_qty", "begin",
                                     "opening_balance", "b_f", "brought_forward")),
                "received_qty": _qty("received_qty", "Units received into stock (purchases).",
                                     ("received", "receipts", "purchases", "stock_in", "in",
                                      "goods_received")),
                "returned_qty": _qty("returned_qty",
                                     "Units returned INTO stock (customer returns); returns "
                                     "to a supplier are issues.",
                                     ("returns", "returned", "customer_returns", "returns_in")),
                "issued_qty": _qty("issued_qty", "Units issued / sold / consumed / shipped out.",
                                   ("issued", "issues", "sold", "sales", "consumed", "stock_out",
                                    "out", "shipped", "dispatched")),
                "adjustment_qty": _qty("adjustment_qty",
                                       "Stock adjustment as printed, with its sign "
                                       "((3) or -3 = a reduction: damage, shrinkage, count "
                                       "variance).",
                                       ("adjustment", "adjustments", "adj", "write_off",
                                        "shrinkage", "variance", "count_variance")),
                "closing_qty": _qty("closing_qty", "Stock at the end of the period / on hand.",
                                    ("closing", "closing_stock", "on_hand", "qty_on_hand",
                                     "quantity", "qty", "ending_qty", "balance", "stock",
                                     "c_f", "carried_forward")),
                "unit_cost": _printed("unit_cost", "Cost per unit.", (),
                                      ("cost", "unit_price", "cost_per_unit", "avg_cost",
                                       "average_cost", "rate")),
                "inventory_value": _printed("inventory_value", "Stock value of the row "
                                            "(closing quantity x unit cost).", (),
                                            ("value", "total_value", "extended_cost",
                                             "stock_value", "amount", "valuation")),
            },
        },
        consistency_rules=(
            _blocking("closing_qty", "opening_qty", "?received_qty", "?returned_qty",
                      "-?issued_qty", "?adjustment_qty", scope="row", table="items"),
            _blocking("inventory_value", "closing_qty", "unit_cost", op="product",
                      scope="row", table="items"),
            _blocking("total_inventory_value", "items.inventory_value"),
        ),
    ))

    reg.register("__default__", KindSchema(
        kind="delivery_note",
        version=1,
        pii_structural=True,
        category="operations",
        grid_cells=True,
        table_chunk_units=_OPS_CHUNK_UNITS,
        description=(
            "Delivery note / packing slip / dispatch note / goods received note sent with a "
            "shipment: the items and quantities ordered, delivered, back-ordered or rejected, "
            "with the order reference -- quantities, usually no prices."
        ),
        fields={
            "supplier_name": _issuer(
                "supplier_name", "Supplier / shipper sending the goods -- usually the heading.",
                ("supplier", "shipper", "vendor", "dispatched by", "from"),
                ("vendor_name", "shipper_name", "seller_name", "company_name")),
            "delivery_note_number": _identifier(
                "delivery_note_number", "Delivery note / packing slip / dispatch note number.",
                ("delivery note no", "delivery note #", "delivery note number", "dn no",
                 "dn #", "delivery no", "packing slip no", "packing slip #", "dispatch note no",
                 "despatch note no", "grn no", "note no"),
                ("delivery_number", "dn_number", "packing_slip_number", "dispatch_number",
                 "grn_number")),
            "delivery_date": _date(
                "delivery_date", "Date the goods were dispatched / delivered.",
                ("delivery date", "dispatch date", "despatch date", "ship date", "date shipped",
                 "date delivered", "date"),
                ("dispatch_date", "ship_date", "shipment_date", "date")),
            "po_number": _reference(
                "po_number", "Purchase order / customer order the delivery fulfils.",
                ("po number", "po no", "po #", "purchase order", "order no", "order #",
                 "your order", "customer order"),
                ("purchase_order_number", "order_number", "customer_po")),
            "customer_name": _counterparty(
                "customer_name", "Customer / consignee receiving the goods.",
                ("deliver to", "ship to", "customer", "consignee", "delivered to"),
                ("consignee", "ship_to_name", "recipient", "buyer_name")),
            "delivery_address": _optional(
                "delivery_address", "free_text", "Address the goods are delivered to.",
                ("delivery address", "ship to address", "deliver to"), ("ship_to_address",)),
            "carrier": _optional("carrier", "free_text", "Carrier / courier / transporter.",
                                 ("carrier", "courier", "shipped via", "transporter", "via"),
                                 ("courier", "shipping_method", "transporter")),
            "tracking_number": _reference(
                "tracking_number", "Tracking / waybill / consignment number.",
                ("tracking", "tracking no", "waybill", "awb", "consignment no"),
                ("waybill_number", "awb_number", "consignment_number")),
            "total_packages": _count(
                "total_packages", "Number of packages / cartons / pallets.",
                ("packages", "no of packages", "cartons", "parcels", "total packages",
                 "pallets"), ("packages", "cartons", "package_count")),
            "total_quantity": _qty(
                "total_quantity", "Total quantity delivered, as printed.",
                ("total_qty", "total_units", "quantity_total"),
                labels=("total quantity", "total qty", "total units", "total delivered",
                        "total shipped")),
            "received_by": _optional("received_by", "free_text",
                                     "Person who signed for the delivery.",
                                     ("received by", "signed by", "receiver"), ("signed_by",)),
        },
        tables={
            "items": {
                "item_code": _optional("item_code", "identifier", "Item code / SKU / part no.",
                                       aliases=("sku", "code", "part_number", "product_code",
                                                "item_no", "article")),
                "description": _text_col("description", "Item description.",
                                         ("item", "product", "item_description", "name")),
                "unit": _unit_col(),
                "ordered_qty": _qty("ordered_qty", "Quantity ordered.",
                                    ("ordered", "qty_ordered", "order_qty", "quantity_ordered")),
                "delivered_qty": _qty("delivered_qty", "Quantity delivered / shipped in this "
                                      "delivery.",
                                      ("delivered", "shipped", "qty_shipped", "qty_delivered",
                                       "dispatched", "despatched", "quantity", "qty", "supplied")),
                "backordered_qty": _qty("backordered_qty", "Quantity still to follow.",
                                        ("backorder", "back_ordered", "backordered",
                                         "outstanding", "to_follow", "remaining", "balance")),
                "rejected_qty": _qty("rejected_qty", "Quantity rejected / returned on receipt "
                                     "(damaged, wrong item).",
                                     ("rejected", "returned", "damaged", "refused")),
                "accepted_qty": _qty("accepted_qty", "Quantity accepted on receipt.",
                                     ("accepted", "qty_accepted", "received", "good")),
                "batch_number": _optional("batch_number", "identifier", "Batch / lot / serial.",
                                          aliases=("batch", "lot", "lot_number", "serial",
                                                   "serial_number")),
            },
        },
        consistency_rules=(
            _blocking("ordered_qty", "delivered_qty", "backordered_qty", scope="row",
                      table="items"),
            _blocking("accepted_qty", "delivered_qty", "-?rejected_qty", scope="row",
                      table="items"),
            _blocking("total_quantity", "items.delivered_qty"),
        ),
    ))

    reg.register("__default__", KindSchema(
        kind="expense_report",
        version=1,
        pii_structural=True,
        category="accounting",
        grid_cells=True,
        table_chunk_units=_OPS_CHUNK_UNITS,
        description=(
            "Employee expense report / expense claim: one row per expense (date, category, "
            "merchant, amount, tax) with the report total, advances and the amount to be "
            "reimbursed to the employee."
        ),
        fields={
            "employee_name": FieldSpec(
                name="employee_name", tier="strict", kind="free_text",
                neighbour_labels=("employee", "employee name", "name", "submitted by",
                                  "claimant", "prepared by"),
                allowed_joins=("concat_whitespace",),
                description="Employee claiming the expenses.",
                aliases=("claimant", "submitter", "staff_name", "employee")),
            # Phase 5 staging: the employer is usually the form's unlabelled
            # letterhead ("Ashdown Consulting Ltd"), as on a payslip.
            "company_name": replace(
                _issuer("company_name", "Employer the report is submitted to -- usually the "
                        "heading.", ("company", "employer"), ("employer", "organisation")),
                tier="relaxed", required=False),
            "employee_id": _reference(
                "employee_id", "Employee / staff number.",
                ("employee id", "employee no", "employee #", "emp id", "staff no", "staff id"),
                ("employee_number", "staff_number", "emp_id")),
            "report_number": _reference(
                "report_number", "Expense report / claim number.",
                ("report no", "report #", "report number", "claim no", "claim #",
                 "claim number", "report id"), ("claim_number", "report_id")),
            "report_date": _date(
                "report_date", "Date the report was submitted.",
                ("date submitted", "submission date", "submitted", "report date", "date"),
                ("submission_date", "submitted_date", "date")),
            **_period(),
            "department": _optional("department", "free_text", "Department / cost centre.",
                                    ("department", "dept", "cost centre", "cost center"),
                                    ("cost_centre", "cost_center", "dept")),
            "approver": _optional("approver", "free_text", "Manager who approved the report.",
                                  ("approved by", "approver", "manager"), ("approved_by",)),
            "purpose": _optional("purpose", "free_text", "Business purpose of the trip / claim.",
                                 ("purpose", "business purpose", "trip"), ("business_purpose",)),
            "currency": _CURRENCY,
            "subtotal": _printed(
                "subtotal", "Total of the expense amounts before tax.",
                ("subtotal", "sub-total", "net total", "total before tax", "total net"),
                ("net_total", "total_before_tax")),
            "tax_total": _printed(
                "tax_total", "Total tax (VAT / GST) included in the claim.",
                ("total tax", "total vat", "total gst", "vat", "tax", "gst"),
                ("total_tax", "vat_total", "gst_total", "tax")),
            "total_expenses": _printed(
                "total_expenses", "Total of all expenses claimed (after tax).",
                ("total expenses", "total claimed", "total claim", "report total",
                 "grand total", "total"),
                ("total", "total_claimed", "grand_total", "report_total", "total_amount"),
                required=True, tier="strict"),
            "non_reimbursable_total": _printed(
                "non_reimbursable_total",
                "Expenses not reimbursed to the employee (paid by company card, personal).",
                ("non-reimbursable", "non reimbursable", "company paid", "paid by company",
                 "corporate card", "less company paid"),
                ("company_paid", "corporate_card_total", "non_reimbursable")),
            "advance_amount": _printed(
                "advance_amount", "Cash advance already paid to the employee.",
                ("advance", "cash advance", "less advance", "advances", "less cash advance"),
                ("cash_advance", "advances")),
            "amount_due": _printed(
                "amount_due", "Amount to be reimbursed to the employee.",
                ("amount due", "reimbursement due", "amount reimbursable", "due to employee",
                 "net reimbursement", "balance due", "total reimbursement", "amount payable"),
                ("reimbursement_due", "amount_reimbursable", "reimbursement", "balance_due")),
        },
        tables={
            "expenses": {
                "date": _optional("date", "date", "Date the expense was incurred.",
                                  aliases=("expense_date", "transaction_date")),
                "category": _text_col("category", "Expense category / type / account.",
                                      ("type", "expense_type", "account", "nature")),
                "description": _text_col("description", "Merchant / details of the expense.",
                                         ("merchant", "vendor", "details", "supplier", "item")),
                "amount": _printed("amount", "Expense amount BEFORE tax (net). When only a "
                                   "tax-inclusive amount is printed, cite it as total.", (),
                                   ("net_amount", "amount_excl_tax", "net")),
                "tax": _printed("tax", "Tax (VAT / GST) on the expense.", (),
                                ("vat", "gst", "tax_amount", "vat_amount")),
                "total": _printed("total", "Expense amount including tax (gross).", (),
                                  ("gross", "amount_incl_tax", "total_amount", "gross_amount")),
                "reimbursable": FieldSpec(
                    name="reimbursable", tier="relaxed", kind="enum", required=False,
                    description="Whether the expense is reimbursed to the employee (yes / no).",
                    allowed_values=_YES_NO, aliases=("reimburse", "claimable", "billable")),
                "paid_by": _text_col("paid_by", "Who paid (employee, company card ...).",
                                     ("payment_method", "paid_with", "method")),
            },
        },
        consistency_rules=(
            _blocking("total", "amount", "?tax", scope="row", table="expenses"),
            _blocking("subtotal", "expenses.amount"),
            _blocking("tax_total", "expenses.tax"),
            _blocking("total_expenses", "subtotal", "?tax_total"),
            _blocking("total_expenses", "expenses.total"),
            _blocking("total_expenses", "expenses.amount", "?expenses.tax"),
            _blocking("non_reimbursable_total", "expenses.total[reimbursable=no|n]"),
            _blocking("amount_due", "total_expenses", "-?non_reimbursable_total",
                      "-?advance_amount"),
        ),
    ))


# ---- Phase 6: payroll ------------------------------------------------------------
#
# Payslips and payroll summaries are PII kinds: masked before persist and
# before any model call (PRAJ_PII_DEFAULT_ON_KINDS). Identifiers are read as
# printed -- usually already masked ("XXX-XX-4821", "****6612") -- and never
# reconstructed. Current-period and year-to-date figures live in separate
# columns and separate rules, so one is never reconciled against the other.
# Employer contributions are their own table and never enter net pay.


def _pay_line(what: str, *, hours: bool = False) -> dict[str, FieldSpec]:
    cols = {
        "description": _text_col("description", f"{what} line as printed.",
                                 ("item", "type", "code", "name")),
    }
    if hours:
        cols |= {
            "hours": _optional("hours", "number", "Hours / units paid.",
                               aliases=("units", "hrs", "qty", "quantity")),
            "rate": _printed("rate", "Rate per hour / unit.", (),
                             ("hourly_rate", "pay_rate", "unit_rate")),
        }
    return cols | {
        "amount": _printed("amount", f"Current-period {what.lower()} amount.", (),
                           ("current", "this_period", "current_period", "this_pay",
                            "amount_current")),
        "ytd_amount": _printed("ytd_amount", f"Year-to-date {what.lower()} amount.", (),
                               ("ytd", "year_to_date", "ytd_total", "to_date")),
    }


def _install_payroll(reg: SchemaRegistry) -> None:
    """Phase 6: employee payslip and payroll summary report."""
    employer = _issuer("employer_name", "Employer -- usually the heading.",
                       ("employer", "company"), ("company_name", "employer"))
    period = {
        "pay_period_start": _optional("pay_period_start", "date",
                                      "First day of the pay period.",
                                      ("pay period", "period", "period from", "from"),
                                      ("period_start", "period_from")),
        "pay_period_end": _optional("pay_period_end", "date", "Last day of the pay period.",
                                    ("pay period", "period", "period to", "to",
                                     "period ending"), ("period_end", "period_to")),
        "pay_date": _date("pay_date", "Date the pay is paid (pay date / payment date).",
                          ("pay date", "payment date", "paid on", "date paid", "check date",
                           "pay day", "date"), ("payment_date", "check_date", "paid_date")),
    }
    reg.register("__default__", KindSchema(
        kind="payslip",
        version=1,
        pii_structural=True,
        category="payroll",
        grid_cells=True,
        description=(
            "Employee payslip / pay stub / earnings statement / pay advice for one employee "
            "and one pay period: earnings (hours x rate, overtime, bonus, allowances), gross "
            "pay, employee taxes and deductions, net pay, employer contributions and "
            "year-to-date amounts."
        ),
        fields={
            "employer_name": employer,
            "employer_tax_id": _reference(
                "employer_tax_id", "Employer EIN / PAYE reference, as printed.",
                ("ein", "employer id", "paye reference", "paye ref", "employer reference"),
                ("ein", "paye_reference", "employer_reference")),
            "employee_name": FieldSpec(
                name="employee_name", tier="strict", kind="free_text",
                neighbour_labels=("employee", "employee name", "name", "pay to"),
                allowed_joins=("concat_whitespace",), description="Employee paid.",
                aliases=("employee", "name", "staff_name")),
            "employee_id": _reference(
                "employee_id", "Employee / payroll / staff number.",
                ("employee id", "employee no", "emp no", "emp id", "payroll no", "staff no",
                 "works no", "employee #"), ("employee_number", "payroll_number", "staff_number")),
            "employee_tax_id": _reference(
                "employee_tax_id",
                "SSN / NI number / SIN exactly as printed -- normally masked (XXX-XX-1234). "
                "Never complete or unmask it.",
                ("ssn", "ni number", "ni no", "national insurance", "sin", "tax id"),
                ("ssn", "ni_number", "national_insurance_number", "sin")),
            "tax_code": _optional("tax_code", "free_text", "Tax code / filing status.",
                                  ("tax code", "filing status", "tax status"),
                                  ("filing_status",)),
            "department": _optional("department", "free_text", "Department / cost centre.",
                                    ("department", "dept", "cost centre", "cost center"),
                                    ("dept", "cost_centre")),
            "job_title": _optional("job_title", "free_text", "Job title / position.",
                                   ("job title", "position", "title"), ("position",)),
            "pay_frequency": _optional("pay_frequency", "free_text",
                                       "Weekly / bi-weekly / semi-monthly / monthly.",
                                       ("pay frequency", "frequency", "pay cycle"),
                                       ("frequency",)),
            **period,
            "currency": _CURRENCY,
            "gross_pay": _printed(
                "gross_pay", "Current-period gross pay (total earnings).",
                ("gross pay", "gross earnings", "total earnings", "total gross", "gross"),
                ("gross", "total_earnings", "gross_earnings"), required=True, tier="strict"),
            "total_taxes": _printed(
                "total_taxes", "Current-period total of the employee tax lines only.",
                ("total taxes", "total tax", "taxes total", "total statutory"),
                ("taxes_total", "total_tax", "employee_taxes")),
            "total_deductions": _printed(
                "total_deductions",
                "Current-period total of the NON-tax deductions only (pension, benefits, "
                "loans). When the printed total also includes taxes, cite it as "
                "total_withholdings instead.",
                ("total deductions", "deductions total", "total other deductions"),
                ("deductions_total", "other_deductions_total")),
            "total_withholdings": _printed(
                "total_withholdings",
                "Current-period total of ALL employee taxes and deductions together (a UK "
                "'Total deductions' that includes PAYE tax and NI).",
                ("total deductions", "total withholdings", "total taxes and deductions"),
                ("total_taxes_and_deductions",)),
            "net_pay": _printed(
                "net_pay", "Current-period net pay (take-home).",
                ("net pay", "net amount", "take home", "net salary", "amount paid",
                 "net payment", "net"), ("net", "take_home_pay", "net_amount"),
                required=True, tier="strict"),
            "total_employer_contributions": _printed(
                "total_employer_contributions",
                "Current-period total of employer contributions (not deducted from pay).",
                ("total employer contributions", "employer contributions total",
                 "total employer costs"), ("employer_contributions_total",)),
            "ytd_gross": _printed("ytd_gross", "Year-to-date gross pay.",
                                  ("ytd gross", "gross pay ytd", "taxable pay to date",
                                   "gross to date"), ("gross_ytd", "year_to_date_gross")),
            "ytd_taxes": _printed("ytd_taxes", "Year-to-date employee taxes.",
                                  ("ytd taxes", "tax to date", "taxes ytd"), ("taxes_ytd",)),
            "ytd_deductions": _printed("ytd_deductions", "Year-to-date non-tax deductions.",
                                       ("ytd deductions", "deductions ytd"),
                                       ("deductions_ytd",)),
            "ytd_net": _printed("ytd_net", "Year-to-date net pay.",
                                ("ytd net", "net pay ytd", "net to date"), ("net_ytd",)),
            "ytd_employer_contributions": _printed(
                "ytd_employer_contributions", "Year-to-date employer contributions.",
                ("ytd employer",), ("employer_contributions_ytd",)),
            "payment_method": replace(_optional("payment_method", "enum",
                                                "Direct deposit / BACS / cheque.",
                                                ("payment method", "paid by", "pay method"),
                                                ("paid_by", "method")),
                                      allowed_values=_PAY_METHODS),
            "bank_name": _optional("bank_name", "free_text", "Bank paid into.",
                                   ("bank", "bank name"), ("bank",)),
            "payment_account": _reference(
                "payment_account",
                "Account paid into, exactly as printed -- masked (****6612). Never unmask.",
                ("account", "account no", "account number", "deposit account", "acct"),
                ("account_number", "deposit_account", "masked_account")),
        },
        tables={
            "earnings": _pay_line("Earnings", hours=True),
            "taxes": _pay_line("Employee tax"),
            "deductions": _pay_line("Deduction"),
            "employer_contributions": _pay_line("Employer contribution"),
        },
        consistency_rules=(
            _blocking("amount", "hours", "rate", op="product", scope="row", table="earnings"),
            _blocking("gross_pay", "earnings.amount"),
            _blocking("total_taxes", "taxes.amount"),
            _blocking("total_deductions", "deductions.amount"),
            _blocking("total_withholdings", "taxes.amount", "?deductions.amount"),
            _blocking("net_pay", "gross_pay", "-taxes.amount", "-?deductions.amount"),
            _blocking("net_pay", "gross_pay", "-total_withholdings"),
            _blocking("total_employer_contributions", "employer_contributions.amount"),
            _blocking("ytd_gross", "earnings.ytd_amount"),
            _blocking("ytd_taxes", "taxes.ytd_amount"),
            _blocking("ytd_deductions", "deductions.ytd_amount"),
            _blocking("ytd_net", "ytd_gross", "-taxes.ytd_amount", "-?deductions.ytd_amount"),
            _blocking("ytd_employer_contributions", "employer_contributions.ytd_amount"),
        ),
    ))

    reg.register("__default__", KindSchema(
        kind="payroll_summary",
        version=1,
        pii_structural=True,
        category="payroll",
        grid_cells=True,
        table_chunk_units=40,
        description=(
            "Payroll summary / payroll register / payroll journal for one pay run: one row "
            "per employee (gross, taxes, deductions, net, employer contributions) with the "
            "run totals and employer cost."
        ),
        fields={
            "employer_name": employer,
            "payroll_number": _reference(
                "payroll_number", "Pay run / payroll batch number.",
                ("pay run", "payroll run", "run no", "batch", "payroll no", "run id"),
                ("pay_run", "run_number", "batch_number")),
            **period,
            "currency": _CURRENCY,
            "employee_count": _count("employee_count", "Number of employees paid.",
                                     ("employees", "employee count", "headcount",
                                      "number of employees", "no of employees"),
                                     ("headcount", "employees_paid")),
            "total_gross": _printed("total_gross", "Total gross pay of the run.",
                                    ("total gross", "gross pay", "total"),
                                    ("gross_total", "total_gross_pay"),
                                    required=True, tier="strict"),
            "total_taxes": _printed("total_taxes", "Total employee taxes of the run.",
                                    ("total taxes", "employee taxes", "taxes"),
                                    ("taxes_total",)),
            "total_deductions": _printed("total_deductions",
                                         "Total employee non-tax deductions of the run.",
                                         ("total deductions", "deductions"),
                                         ("deductions_total",)),
            "total_net": _printed("total_net", "Total net pay of the run.",
                                  ("total net", "net pay", "net"),
                                  ("net_total", "total_net_pay"), required=True, tier="strict"),
            "total_employer_contributions": _printed(
                "total_employer_contributions", "Total employer contributions of the run.",
                ("employer contributions", "total employer contributions", "employer taxes"),
                ("employer_contributions_total", "employer_taxes")),
            "total_employer_cost": _printed(
                "total_employer_cost", "Total cost to the employer (gross + contributions).",
                ("total employer cost", "total payroll cost", "total cost", "employer cost"),
                ("payroll_cost", "total_cost")),
        },
        tables={
            "employees": {
                "employee_id": _optional("employee_id", "identifier", "Employee number.",
                                         aliases=("emp_id", "employee_no", "emp_no", "id",
                                                  "staff_no", "payroll_no")),
                "employee_name": _text_col("employee_name", "Employee name.",
                                           ("name", "employee")),
                "employee_tax_id": _optional(
                    "employee_tax_id", "identifier",
                    "SSN / NI number as printed (masked); never unmask.",
                    aliases=("ssn", "ni_number", "ni_no", "sin")),
                "department": _text_col("department", "Department / cost centre.",
                                        ("dept", "cost_centre", "cost_center")),
                "gross_pay": _printed("gross_pay", "Employee's gross pay.", (),
                                      ("gross", "gross_earnings", "total_earnings")),
                "taxes": _printed("taxes", "Employee's taxes withheld.", (),
                                  ("employee_taxes", "tax", "taxes_withheld", "paye")),
                "deductions": _printed("deductions", "Employee's non-tax deductions.", (),
                                       ("other_deductions", "deductions_total")),
                "net_pay": _printed("net_pay", "Employee's net pay.", (),
                                    ("net", "take_home", "net_amount")),
                "employer_contributions": _printed(
                    "employer_contributions", "Employer contributions for the employee.", (),
                    ("employer_taxes", "employer_cost", "er_contributions", "employer")),
            },
        },
        consistency_rules=(
            _blocking("net_pay", "gross_pay", "-taxes", "-?deductions", scope="row",
                      table="employees"),
            _blocking("total_gross", "employees.gross_pay"),
            _blocking("total_taxes", "employees.taxes"),
            _blocking("total_deductions", "employees.deductions"),
            _blocking("total_net", "employees.net_pay"),
            _blocking("total_employer_contributions", "employees.employer_contributions"),
            _blocking("total_net", "total_gross", "-?total_taxes", "-?total_deductions"),
            _blocking("total_employer_cost", "total_gross", "?total_employer_contributions"),
            _blocking("employee_count", "employees.net_pay", op="count"),
        ),
    ))

