"""Verificación determinista post-LLM de importes monetarios con precisión Decimal."""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from src.domain.schemas import ArithmeticVerification, ExtractedData, ReceiptItem

TWO_PLACES = Decimal("0.01")
ZERO = Decimal("0.00")
DEFAULT_TOLERANCE = Decimal("1.00")


def coerce_money(value: Decimal | int | float | str | None, default: Decimal = ZERO) -> Decimal:
    """Coerciona y normaliza un importe monetario a Decimal(0.01) sin usar punto flotante."""
    if value is None:
        return default
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return default
    if not dec.is_finite() or dec < ZERO:
        return default
    return dec.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def normalize_and_verify(
    data: ExtractedData,
    tolerance: Decimal = DEFAULT_TOLERANCE,
) -> tuple[ExtractedData, ArithmeticVerification]:
    """
    Normaliza campos Decimal de ExtractedData y ejecuta verificación aritmética determinista:
    1. Revisa consistencia por línea (quantity * unit_price ≈ total_price).
    2. Suma subtotales de ítems y contrasta contra total_amount considerando
       recibos con impuesto incluido (subtotal ≈ total) o discriminado (subtotal + tax ≈ total).
    """
    tol = coerce_money(tolerance, default=DEFAULT_TOLERANCE)
    notes: list[str] = []

    normalized_items: list[ReceiptItem] = []
    has_line_discrepancy = False

    for idx, item in enumerate(data.items, start=1):
        unit_price = coerce_money(item.unit_price)
        total_price = coerce_money(item.total_price)
        try:
            qty_dec = Decimal(str(item.quantity))
            if not qty_dec.is_finite() or qty_dec < ZERO:
                qty_dec = Decimal("0")
        except (InvalidOperation, ValueError):
            qty_dec = Decimal("0")

        expected_line = (qty_dec * unit_price).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        line_diff = abs(expected_line - total_price)
        if line_diff > tol:
            has_line_discrepancy = True
            notes.append(
                f"Ítem #{idx}: quantity*unit_price ({expected_line}) difiere de total_price ({total_price})."
            )

        normalized_items.append(
            ReceiptItem(
                description=item.description.strip(),
                quantity=float(qty_dec),
                unit_price=unit_price,
                total_price=total_price,
            )
        )

    reported_total = coerce_money(data.total_amount)
    tax_amount = coerce_money(data.tax_amount) if data.tax_amount is not None else ZERO
    normalized_tax_opt = coerce_money(data.tax_amount) if data.tax_amount is not None else None

    normalized_data = ExtractedData(
        merchant_name=data.merchant_name.strip(),
        document_type=data.document_type,
        tax_id=data.tax_id.strip() if data.tax_id else None,
        date=data.date.strip() if data.date else None,
        currency=data.currency.strip().upper(),
        total_amount=reported_total,
        tax_amount=normalized_tax_opt,
        items=normalized_items,
        confidence_score=data.confidence_score,
    )

    items_subtotal = sum(
        (item.total_price for item in normalized_items), start=ZERO
    ).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

    if tax_amount > reported_total and reported_total > ZERO:
        notes.append(
            f"El impuesto discriminado ({tax_amount}) supera el total reportado ({reported_total})."
        )

    if not normalized_items:
        has_discrepancy = bool(notes)
        verification = ArithmeticVerification(
            is_consistent=not has_discrepancy,
            has_discrepancy=has_discrepancy,
            items_subtotal=ZERO,
            tax_amount=tax_amount,
            reported_total=reported_total,
            expected_total=reported_total,
            discrepancy_amount=ZERO,
            tolerance=tol,
            tax_mode="discrepancy" if has_discrepancy else "no_items",
            notes=notes,
        )
        return normalized_data, verification

    exclusive_total = (items_subtotal + tax_amount).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    diff_inclusive = abs(reported_total - items_subtotal)
    diff_exclusive = abs(reported_total - exclusive_total)

    if tax_amount > ZERO and diff_exclusive <= tol and diff_exclusive <= diff_inclusive:
        expected_total = exclusive_total
        discrepancy_amount = diff_exclusive
        tax_mode = "exclusive"
        total_matches = True
    elif diff_inclusive <= tol:
        expected_total = items_subtotal
        discrepancy_amount = diff_inclusive
        tax_mode = "inclusive_or_zero"
        total_matches = True
    else:
        if tax_amount > ZERO and diff_exclusive < diff_inclusive:
            expected_total = exclusive_total
            discrepancy_amount = diff_exclusive
        else:
            expected_total = items_subtotal
            discrepancy_amount = diff_inclusive
        tax_mode = "discrepancy"
        total_matches = False
        notes.append(
            f"Total reportado ({reported_total}) difiere del total calculado ({expected_total}) en {discrepancy_amount}."
        )

    has_discrepancy = (not total_matches) or has_line_discrepancy or (tax_amount > reported_total)
    verification = ArithmeticVerification(
        is_consistent=not has_discrepancy,
        has_discrepancy=has_discrepancy,
        items_subtotal=items_subtotal,
        tax_amount=tax_amount,
        reported_total=reported_total,
        expected_total=expected_total,
        discrepancy_amount=discrepancy_amount.quantize(TWO_PLACES, rounding=ROUND_HALF_UP),
        tolerance=tol,
        tax_mode="discrepancy" if has_discrepancy else tax_mode,
        notes=notes,
    )
    return normalized_data, verification
