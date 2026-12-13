"""会社・パーソンのマージに伴う見積書・請求書の付け替え・復元サービス（仕様書 §12.4）。

状態・宛先文字・更新日時・更新者・帳票個別の操作ログは変更せず、
呼び出し元のトランザクション内で QuerySet.update() により一括更新する。
"""

from django.db import transaction

from quotations.models import Invoice, Quotation


def transfer_quotations_and_invoices_for_company(merged_company, surviving_company) -> None:
    """会社マージ時に、見積書・請求書の会社を統合先へ一括付け替えする（§12.4）。

    - 会社マージには復元機能がないため、元の会社は記録しない。
    - 呼び出し元の transaction.atomic() 内で実行すること。
    """
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError(
            "transfer_quotations_and_invoices_for_company は transaction.atomic() 内で呼び出してください。"
        )
    Quotation.objects.filter(company=merged_company).update(company=surviving_company)
    Invoice.objects.filter(company=merged_company).update(company=surviving_company)


def transfer_quotations_and_invoices_for_person(merged_person, surviving_person) -> None:
    """パーソンマージ時に、見積書・請求書の相手先担当者を統合先へ付け替え、
    previous_person に元のパーソンを記録する（§12.4）。

    - 呼び出し元の transaction.atomic() 内で実行すること。
    """
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError(
            "transfer_quotations_and_invoices_for_person は transaction.atomic() 内で呼び出してください。"
        )
    Quotation.objects.filter(person=merged_person).update(
        person=surviving_person,
        previous_person=merged_person,
    )
    Invoice.objects.filter(person=merged_person).update(
        person=surviving_person,
        previous_person=merged_person,
    )


def restore_quotations_and_invoices_for_person_undo(surviving_person, merged_person) -> None:
    """パーソンマージの復元時に、previous_person が merged_person で、
    現在の person が surviving_person を指している見積書・請求書だけを元に戻す（§12.4）。

    - person を previous_person（merged_person）に戻し、previous_person を空にする。
    - 呼び出し元の transaction.atomic() 内で実行すること。
    """
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError(
            "restore_quotations_and_invoices_for_person_undo は transaction.atomic() 内で呼び出してください。"
        )
    Quotation.objects.filter(
        person=surviving_person,
        previous_person=merged_person,
    ).update(
        person=merged_person,
        previous_person=None,
    )
    Invoice.objects.filter(
        person=surviving_person,
        previous_person=merged_person,
    ).update(
        person=merged_person,
        previous_person=None,
    )
