"""お客様向け公開ページ（発注確認ページ・Web 発注・PDF 配信・ロゴ配信、仕様書 §8.2 / §16.2 P1〜P5）。

ログイン不要・トークン対応専用（社内権限判定・セッション・インライン CSS/JS は一切使わない）。
"""

from decimal import Decimal
import mimetypes
from urllib.parse import quote, urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.http import FileResponse, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import ensure_csrf_cookie

from accounts.login_security.client_ip import get_client_ip
from deals.models import Stage
from quotations.currencies import format_currency_amount
from quotations.forms import PublicWebOrderForm
from quotations.models import (
    CompanyProfile,
    DocumentItemType,
    Quotation,
    QuotationStatus,
)
from quotations.services import (
    build_order_form_pdf_filename,
    build_quotation_item_tree_rows,
    build_quotation_pdf_filename,
    calculate_document_totals,
    generate_order_form_pdf_bytes,
    get_canonical_quotation_pdf_attachment,
    register_web_quotation_order,
)

PUBLIC_QUOTATION_CSP = (
    "default-src 'self'; "
    "style-src 'self'; "
    "script-src 'self'; "
    "img-src 'self'; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "form-action 'self'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)


def _apply_public_security_headers(response):
    """公開ページの全応答へ漏えい対策ヘッダを付与する（§8.2 / §17）。

    Referrer-Policy は Chrome 等のブラウザがフォーム POST で Origin: null を送って
    CSRF 検証に失敗するのを防ぐため、same-origin（外部サイトへは送らない）にする。
    """
    response["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    response["Referrer-Policy"] = "same-origin"
    response["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    response["Pragma"] = "no-cache"
    response["Content-Security-Policy"] = PUBLIC_QUOTATION_CSP
    return response


def render_public_csrf_failure(request, *, token: str = ""):
    """公開ページ（/q/ 配下）専用の CSRF 検証失敗応答（403）を返す。"""
    detail_url = ""
    quotation = _get_quotation_by_token_or_none(token)
    if quotation is not None:
        detail_url = reverse(
            "quotations:public_quotation_detail",
            kwargs={"token": quotation.order_token},
        )
    response = render(
        request,
        "quotations/public/public_csrf_failure.html",
        {"detail_url": detail_url},
        status=403,
    )
    return _apply_public_security_headers(response)


def _get_quotation_by_token_or_none(token: str) -> Quotation | None:
    clean_token = (token or "").strip()
    if not clean_token:
        return None
    return (
        Quotation.objects.select_related("deal", "company", "person")
        .filter(order_token=clean_token)
        .exclude(status=QuotationStatus.DRAFT)
        .first()
    )


def evaluate_public_quotation_state(quotation: Quotation) -> dict:
    """公開ページにおける見積状態・表示案内・許可操作を判定する（§8.2）。

    確定・提出済で失効と案件クローズが同時のときは、失効の表示を優先する（v0.6.14）。
    """
    st = quotation.status
    if quotation.is_archived:
        return {
            "mode": "unavailable",
            "message": "この見積は現在ご利用いただけません。担当者にお問い合わせください。",
            "show_content": False,
            "allow_quotation_pdf": False,
            "allow_order_form_pdf": False,
            "allow_order_button": False,
        }
    if st == QuotationStatus.WON:
        if quotation.closed_at is not None:
            closed_str = timezone.localtime(quotation.closed_at).strftime(
                "%Y年%m月%d日 %H:%M"
            )
            msg = f"ご発注を受け付けました（{closed_str}）。"
        else:
            msg = "ご発注を受け付けました。"
        return {
            "mode": "won",
            "message": msg,
            "show_content": True,
            "allow_quotation_pdf": True,
            "allow_order_form_pdf": False,
            "allow_order_button": False,
        }

    if st == QuotationStatus.REVISED:
        return {
            "mode": "revised",
            "message": "この見積には改訂版があります。担当者にお問い合わせください。",
            "show_content": False,
            "allow_quotation_pdf": False,
            "allow_order_form_pdf": False,
            "allow_order_button": False,
        }

    if st in (QuotationStatus.LOST, QuotationStatus.CANCELLED):
        return {
            "mode": "unavailable",
            "message": "この見積は現在ご利用いただけません。担当者にお問い合わせください。",
            "show_content": False,
            "allow_quotation_pdf": False,
            "allow_order_form_pdf": False,
            "allow_order_button": False,
        }

    if st in (QuotationStatus.FINALIZED, QuotationStatus.SUBMITTED):
        if (
            Quotation.objects.filter(
                number=quotation.number,
                status=QuotationStatus.WON,
            )
            .exclude(pk=quotation.pk)
            .exists()
        ):
            return {
                "mode": "unavailable",
                "message": "この見積は現在ご利用いただけません。担当者にお問い合わせください。",
                "show_content": False,
                "allow_quotation_pdf": False,
                "allow_order_form_pdf": False,
                "allow_order_button": False,
            }
        if quotation.is_expired:
            return {
                "mode": "expired",
                "message": "有効期限を過ぎています。担当者にお問い合わせください。",
                "show_content": True,
                "allow_quotation_pdf": True,
                "allow_order_form_pdf": False,
                "allow_order_button": False,
            }
        if quotation.deal_id is not None and (
            quotation.deal.stage in (Stage.WON, Stage.LOST)
            or quotation.deal.is_archived
        ):
            return {
                "mode": "deal_closed",
                "message": "この見積については担当者にお問い合わせください。",
                "show_content": True,
                "allow_quotation_pdf": True,
                "allow_order_form_pdf": False,
                "allow_order_button": False,
            }
        return {
            "mode": "orderable",
            "message": "",
            "show_content": True,
            "allow_quotation_pdf": True,
            "allow_order_form_pdf": True,
            "allow_order_button": True,
        }

    return {
        "mode": "unavailable",
        "message": "この見積は現在ご利用いただけません。担当者にお問い合わせください。",
        "show_content": False,
        "allow_quotation_pdf": False,
        "allow_order_form_pdf": False,
        "allow_order_button": False,
    }


def _format_quantity(value: Decimal | None) -> str:
    if value is None:
        return "-"
    text = format(Decimal(value).normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _normalize_external_url(raw_url: str) -> str:
    """外部リンク用 URL を正規化する（スキームなしは https:// を補完、http/https 以外は拒否）。"""
    val = (raw_url or "").strip()
    if not val:
        return ""
    if "://" in val:
        scheme = urlsplit(val).scheme.lower()
        return val if scheme in ("http", "https") else ""
    if ":" in val.split("/", 1)[0]:
        return ""
    return f"https://{val.lstrip('/')}"


def _build_public_context(quotation: Quotation) -> dict:
    """公開テンプレート用に原価・社内メモ・社内担当者を一切含まない表示辞書を構築する（§8.2 / §14）。"""
    profile = CompanyProfile.load()
    has_logo = bool(
        profile.logo
        and getattr(profile.logo, "name", "")
        and profile.logo.storage.exists(profile.logo.name)
    )
    website_url = _normalize_external_url(profile.website)
    company_profile = {
        "name": (profile.company_name or "").strip() or "FreeGroup2",
        "has_logo": has_logo,
        "website": website_url,
    }

    if quotation.total is not None and quotation.subtotal is not None and quotation.tax_amount is not None:
        subtotal_disp = format_currency_amount(quotation.subtotal, quotation.currency)
        tax_disp = format_currency_amount(quotation.tax_amount, quotation.currency)
        total_disp = format_currency_amount(quotation.total, quotation.currency)
        raw_breakdown = quotation.tax_breakdown or []
        totals = None
    else:
        totals = calculate_document_totals(quotation)
        subtotal_disp = format_currency_amount(totals.subtotal, quotation.currency)
        tax_disp = format_currency_amount(totals.tax_amount, quotation.currency)
        total_disp = format_currency_amount(totals.total, quotation.currency)
        raw_breakdown = totals.tax_breakdown

    tax_breakdown = [
        {
            "label": entry.get("label", ""),
            "taxable_display": format_currency_amount(
                Decimal(entry["taxable_amount"]), quotation.currency
            ),
            "tax_display": format_currency_amount(
                Decimal(entry["tax_amount"]), quotation.currency
            ),
        }
        for entry in raw_breakdown
    ]

    recipient_display = " ".join(
        part
        for part in (
            (quotation.recipient_name or quotation.display_recipient or "").strip(),
            (quotation.recipient_title or "").strip(),
        )
        if part
    )
    quote_dict = {
        "display_number": quotation.display_number,
        "title": quotation.title,
        "recipient_display": recipient_display,
        "recipient_address": quotation.recipient_address or "",
        "issued_on_display": quotation.issued_on.strftime("%Y-%m-%d"),
        "valid_until_display": (
            quotation.valid_until.strftime("%Y-%m-%d") if quotation.valid_until else "-"
        ),
        "delivery_term": quotation.delivery_term or "",
        "payment_terms": quotation.payment_terms or "",
        "note": quotation.note or "",
        "subtotal_display": subtotal_disp,
        "tax_display": tax_disp,
        "total_display": total_disp,
    }

    tree_rows = build_quotation_item_tree_rows(quotation)
    if totals is None:
        try:
            calc = calculate_document_totals(quotation)
            line_amounts = calc.line_amounts
        except ValidationError:
            line_amounts = {}
    else:
        line_amounts = totals.line_amounts

    item_rows = []
    for trow in tree_rows:
        it = trow.item
        depth_clamped = max(0, min(trow.depth - 1, 4))
        if it.item_type == DocumentItemType.HEADING:
            qty_disp = "-"
            unit_disp = "-"
            up_disp = "-"
            amt_disp = (
                format_currency_amount(trow.subtotal, quotation.currency)
                if trow.subtotal is not None
                else "-"
            )
            tax_label = "-"
        elif it.item_type == DocumentItemType.DISCOUNT:
            qty_disp = "-"
            unit_disp = "-"
            up_disp = "-"
            amt_disp = (
                format_currency_amount(it.amount, quotation.currency)
                if it.amount is not None
                else "-"
            )
            tax_label = it.tax_category.name if it.tax_category_id else "-"
        elif it.item_type == DocumentItemType.NOTE:
            qty_disp = "-"
            unit_disp = "-"
            up_disp = "-"
            amt_disp = "-"
            tax_label = "-"
        else:
            line_amt = line_amounts.get(it.id, it.amount)
            qty_disp = _format_quantity(it.quantity)
            unit_disp = it.unit or "-"
            up_disp = (
                format_currency_amount(it.unit_price, quotation.currency)
                if it.unit_price is not None
                else "-"
            )
            amt_disp = (
                format_currency_amount(line_amt, quotation.currency)
                if line_amt is not None
                else "-"
            )
            tax_label = it.tax_category.name if it.tax_category_id else "-"

        item_rows.append(
            {
                "id": str(it.pk),
                "parent_id": str(it.parent_id) if it.parent_id else "",
                "item_type": it.item_type,
                "depth_clamped": depth_clamped,
                "name": it.name,
                "note": it.note or "",
                "quantity_display": qty_disp,
                "unit_display": unit_disp,
                "unit_price_display": up_disp,
                "amount_display": amt_disp,
                "tax_label": tax_label,
            }
        )

    return {
        "token": quotation.order_token,
        "quote": quote_dict,
        "item_rows": item_rows,
        "tax_breakdown": tax_breakdown,
        "company_profile": company_profile,
        "freegroup_homepage_url": _normalize_external_url(
            getattr(settings, "FREEGROUP_HOMEPAGE_URL", "")
        ),
    }


class _PublicQuotationMixin:
    """公開ページ共通のトークン解決・404 応答・セキュリティヘッダ付与 Mixin。"""

    def _render_not_found(self, request):
        return _apply_public_security_headers(
            render(request, "quotations/public/public_not_found.html", status=404)
        )

    def dispatch(self, request, *args, **kwargs):
        token = (kwargs.get("token") or "").strip()
        quotation = _get_quotation_by_token_or_none(token)
        if quotation is None:
            return self._render_not_found(request)
        self.token = token
        self.quotation = quotation
        response = super().dispatch(request, *args, **kwargs)
        return _apply_public_security_headers(response)


class PublicQuotationOrderDetailView(_PublicQuotationMixin, View):
    """P1: 公開発注確認ページ（GET /q/<token>/、§8.2 / §16.2）。"""

    template_name = "quotations/public/public_quotation_detail.html"

    def get(self, request, token):
        state = evaluate_public_quotation_state(self.quotation)
        ctx = _build_public_context(self.quotation)
        ctx["state"] = state
        return render(request, self.template_name, ctx)


@method_decorator(ensure_csrf_cookie, name="get")
class PublicQuotationOrderInputView(_PublicQuotationMixin, View):
    """P2(入力): Web 発注フォーム入力・確認画面遷移（/q/<token>/order/、§8.2 / §16.2）。"""

    input_template = "quotations/public/public_order_input.html"
    confirm_template = "quotations/public/public_order_confirm.html"

    def _redirect_if_not_orderable(self):
        state = evaluate_public_quotation_state(self.quotation)
        if not state["allow_order_button"]:
            return redirect(
                reverse(
                    "quotations:public_quotation_detail",
                    kwargs={"token": self.token},
                )
            )
        return None

    def get(self, request, token):
        redir = self._redirect_if_not_orderable()
        if redir is not None:
            return redir
        form = PublicWebOrderForm(quotation=self.quotation)
        ctx = _build_public_context(self.quotation)
        ctx["form"] = form
        ctx["order_error"] = ""
        return render(request, self.input_template, ctx)

    def post(self, request, token):
        redir = self._redirect_if_not_orderable()
        if redir is not None:
            return redir

        ctx = _build_public_context(self.quotation)
        ctx["order_error"] = ""

        # 確認画面の「入力画面へ戻る」ボタン：値を保ったまま入力画面を再表示
        if request.POST.get("submit_step") == "back":
            initial = {
                "orderer_name": request.POST.get("orderer_name", ""),
                "orderer_organization": request.POST.get("orderer_organization", ""),
                "orderer_email": request.POST.get("orderer_email", ""),
                "orderer_phone": request.POST.get("orderer_phone", ""),
                "customer_order_number": request.POST.get("customer_order_number", ""),
                "orderer_comment": request.POST.get("orderer_comment", ""),
                "confirm_checked": request.POST.get("confirm_checked") in ("on", "true", "True", "1"),
            }
            ctx["form"] = PublicWebOrderForm(initial=initial, quotation=self.quotation)
            return render(request, self.input_template, ctx)

        form = PublicWebOrderForm(request.POST, quotation=self.quotation)
        if form.is_valid():
            ctx["confirmed"] = form.cleaned_data
            return render(request, self.confirm_template, ctx)

        ctx["form"] = form
        return render(request, self.input_template, ctx)


class PublicQuotationOrderConfirmView(_PublicQuotationMixin, View):
    """P2(確認→実行): 隠し項目から再検証し、Web 受注処理を実行する（/q/<token>/order/confirm/、§8.2）。"""

    input_template = "quotations/public/public_order_input.html"

    def get(self, request, token):
        return redirect(
            reverse(
                "quotations:public_quotation_order",
                kwargs={"token": self.token},
            )
        )

    def post(self, request, token):
        ctx = _build_public_context(self.quotation)
        form = PublicWebOrderForm(request.POST, quotation=self.quotation)
        if not form.is_valid():
            ctx["form"] = form
            ctx["order_error"] = "入力内容に不備があります。ご確認のうえ再度お試しください。"
            return render(request, self.input_template, ctx)

        cd = form.cleaned_data
        try:
            register_web_quotation_order(
                self.quotation,
                orderer_name=cd["orderer_name"],
                orderer_organization=cd["orderer_organization"],
                orderer_email=cd["orderer_email"],
                orderer_phone=cd["orderer_phone"],
                customer_order_number=cd["customer_order_number"],
                orderer_comment=cd["orderer_comment"],
                order_ip=get_client_ip(request),
                base_url=request.build_absolute_uri("/"),
            )
        except ValidationError as exc:
            ctx["form"] = form
            ctx["order_error"] = " / ".join(exc.messages)
            return render(request, self.input_template, ctx)

        return redirect(
            reverse(
                "quotations:public_quotation_order_done",
                kwargs={"token": self.token},
            )
        )


class PublicQuotationOrderDoneView(_PublicQuotationMixin, View):
    """P2(完了): Web 発注完了画面（GET /q/<token>/order/done/、§8.2 / §16.2）。"""

    template_name = "quotations/public/public_order_done.html"

    def get(self, request, token):
        if self.quotation.status != QuotationStatus.WON:
            return redirect(
                reverse(
                    "quotations:public_quotation_detail",
                    kwargs={"token": self.token},
                )
            )
        ctx = _build_public_context(self.quotation)
        ctx["closed_at_display"] = (
            timezone.localtime(self.quotation.closed_at).strftime("%Y年%m月%d日 %H:%M")
            if self.quotation.closed_at
            else "-"
        )
        ctx["orderer_name"] = self.quotation.orderer_name
        ctx["customer_order_number"] = self.quotation.customer_order_number
        canonical_att = get_canonical_quotation_pdf_attachment(self.quotation)
        ctx["has_canonical_pdf"] = bool(
            canonical_att
            and canonical_att.file
            and canonical_att.file.storage.exists(canonical_att.file.name)
        )
        return render(request, self.template_name, ctx)


class PublicQuotationPdfView(_PublicQuotationMixin, View):
    """P3: 確定時に保存した見積書 PDF 配信口（GET /q/<token>/pdf/、§8.2 / §16.2）。"""

    def get(self, request, token):
        state = evaluate_public_quotation_state(self.quotation)
        if not state["allow_quotation_pdf"]:
            return self._render_not_found(request)

        canonical_att = get_canonical_quotation_pdf_attachment(self.quotation)
        if (
            canonical_att is None
            or not canonical_att.file
            or not canonical_att.file.storage.exists(canonical_att.file.name)
        ):
            return self._render_not_found(request)

        filename = build_quotation_pdf_filename(self.quotation)
        quoted_filename = quote(filename)
        response = FileResponse(
            canonical_att.file.open("rb"),
            content_type="application/pdf",
        )
        response["Content-Disposition"] = (
            f'inline; filename="quotation.pdf"; filename*=UTF-8\'\'{quoted_filename}'
        )
        return response


class PublicQuotationOrderFormPdfView(_PublicQuotationMixin, View):
    """P4: 印刷用発注書 PDF 配信口（GET /q/<token>/order-form/、§8.2 / §16.2）。"""

    def get(self, request, token):
        state = evaluate_public_quotation_state(self.quotation)
        if not state["allow_order_form_pdf"]:
            return self._render_not_found(request)

        pdf_bytes = generate_order_form_pdf_bytes(self.quotation)
        filename = build_order_form_pdf_filename(self.quotation)
        quoted_filename = quote(filename)
        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = (
            f'inline; filename="order_form.pdf"; filename*=UTF-8\'\'{quoted_filename}'
        )
        return response


class PublicQuotationLogoView(_PublicQuotationMixin, View):
    """P5: 自社ロゴ画像専用配信口（GET /q/<token>/logo/、§8.2 / §16.2）。"""

    def get(self, request, token):
        profile = CompanyProfile.load()
        if (
            not profile.logo
            or not getattr(profile.logo, "name", "")
            or not profile.logo.storage.exists(profile.logo.name)
        ):
            return self._render_not_found(request)

        content_type, _ = mimetypes.guess_type(profile.logo.name)
        return FileResponse(
            profile.logo.open("rb"),
            content_type=content_type or "image/png",
        )
