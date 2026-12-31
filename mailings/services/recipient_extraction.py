"""配信宛先抽出サービス（仕様書 v1.6 §7.3、rev14）。

`extract_recipients(campaign) -> QuerySet[Person]`：Campaign が指す mailing_list の
凍結メンバーに対し、Person/Contact 側の安全フィルタを適用して配信対象を返す。

【rev12 で確定の前提】 Campaign.mailing_list は必須 FK（NOT NULL）。タグ評価は
リスト作成時に済んでおり、配信時には MailingListMember.person をそのまま使う
（動的タグ評価は行わない、§11 章 / §7.3）。

【重大警告（§7.3 手順 5）】 SuppressedEmail フィルタは ON/OFF 不可・常時 ON 固定。
ハードバウンス済みメアドへの送信を継続するとドメインレピュテーション毀損の
重大事故になるため、apply_unsubscribe_filter の値に関係なく必ず実行する。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db.models import Subquery

from mailings.models import MailingListMember, SuppressedEmail
from persons.models import Person

if TYPE_CHECKING:
    from mailings.models import Campaign

_UNSET = object()


def extract_recipients(
    campaign: "Campaign",
    *,
    for_user=_UNSET,
    apply_acl: bool = True,
):
    """配信宛先 Person を抽出する（§7.3 の 7 手順＋ACL §8.7 / §8.8）。

    [性質] 準関数（DB 読み取りのみ、副作用なし、純関数寄り）
    [入力] campaign: Campaign
           for_user: 閲覧判定基準ユーザー（未指定時は campaign.owner）
           apply_acl: True のとき対象ユーザーが見られる Person に限定（False で全体候補）
    [出力] QuerySet[Person]（select_related("primary_contact") 済み）
    """
    if campaign.mailing_list_id is None:
        return Person.objects.none()

    # 手順 1：mailing_list の凍結メンバーから Person を取得
    member_person_ids = MailingListMember.objects.filter(
        mailing_list=campaign.mailing_list
    ).values("person_id")

    qs = Person.objects.filter(id__in=Subquery(member_person_ids))

    # 手順 3：Person.status='active' に絞る
    qs = qs.filter(status="active")

    # 手順 4：apply_unsubscribe_filter が True のときだけ is_unsubscribed=False で絞る
    if campaign.apply_unsubscribe_filter:
        qs = qs.filter(is_unsubscribed=False)

    # 手順 5：SuppressedEmail フィルタ（常時 ON、ON/OFF 不可、§7.3 重大警告）
    suppressed_emails = SuppressedEmail.objects.filter(
        cancelled_at__isnull=True
    ).values("email")
    qs = qs.exclude(primary_contact__email__in=Subquery(suppressed_emails))

    # 手順 6 / 7：primary_contact が NULL でない、email が空でない
    qs = qs.exclude(primary_contact__isnull=True).exclude(primary_contact__email="")

    # 手順 8（ACL §8.8）：担当者（または指定操作者）が見られる Person のみに絞る
    if apply_acl:
        target_user = campaign.owner if for_user is _UNSET else for_user
        visible_ids = Person.objects.visible_for(target_user).values("pk")
        qs = qs.filter(id__in=Subquery(visible_ids))

    return qs.select_related("primary_contact")


def get_campaign_recipient_stats(campaign: "Campaign") -> dict[str, int | bool]:
    """キャンペーンの全体宛先数・担当者基準宛先数・担当者不可視件数を返す（§8.7 / §8.8）。"""
    owner_active = bool(campaign.owner_id and campaign.owner.is_active)
    if campaign.mailing_list_id is None:
        return {
            "total_eligible": 0,
            "owner_sendable": 0,
            "owner_hidden": 0,
            "owner_active": owner_active,
        }
    total_eligible = extract_recipients(campaign, apply_acl=False).count()
    owner_sendable = extract_recipients(campaign).count() if owner_active else 0
    return {
        "total_eligible": total_eligible,
        "owner_sendable": owner_sendable,
        "owner_hidden": max(0, total_eligible - owner_sendable),
        "owner_active": owner_active,
    }
