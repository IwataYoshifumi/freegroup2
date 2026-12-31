"""予定のテストで共通に使う、利用者・カレンダー・予定の用意。"""

import datetime

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from accounts.models import Role
from permissions.models import AclPermissionLevel
from permissions.services import AccessListService
from permissions.test_helpers import create_test_person
from contacts.models import Contact
from schedules.models import Calendar, Event, EventPerson, EventUser

User = get_user_model()


def at(day, hour=0, minute=0):
    return timezone.make_aware(datetime.datetime(2027, 1, day, hour, minute))


class ScheduleTestBase(TestCase):
    """利用者の役割は次のとおり。

    admin_user: カレンダーの ACL 管理者 / editor: 編集者 / editor2: 別の編集者 /
    viewer: 閲覧者（閲覧ロール） / outsider: ACL に入っていない営業 /
    roleless: ロールも機能の権限もない（ACL には閲覧者で入っている） /
    superuser
    """

    @classmethod
    def setUpTestData(cls):
        cls.admin_user = cls.make_user("s_admin")
        cls.editor = cls.make_user("s_editor")
        cls.editor2 = cls.make_user("s_editor2")
        cls.viewer = cls.make_user("s_viewer", role="viewer")
        cls.outsider = cls.make_user("s_outsider")
        cls.roleless = cls.make_user("s_roleless", role=None)
        cls.superuser = User.objects.create_superuser(
            username="s_super", email="", password="x"
        )
        cls.acl = cls.make_acl(
            "予定テストACL",
            admins=[cls.admin_user],
            editors=[cls.editor, cls.editor2],
            viewers=[cls.viewer, cls.roleless],
        )
        cls.calendar = cls.make_calendar("予定テストカレンダー", cls.acl)

    @staticmethod
    def make_user(username, role="sales"):
        role_obj = Role.objects.get(code=role) if role else None
        user = User.objects.create_user(username=username, password="x", role=role_obj)
        if role_obj is not None:
            user.groups.set(role_obj.default_groups.all())
        return user

    @staticmethod
    def make_acl(name, *, admins, editors=(), viewers=()):
        entries = []
        for level, users in (
            (AclPermissionLevel.ADMIN, admins),
            (AclPermissionLevel.EDITOR, editors),
            (AclPermissionLevel.VIEWER, viewers),
        ):
            for user in users:
                entries.append(
                    {"order": len(entries) + 1, "permission_level": level, "target": user}
                )
        return AccessListService.create_access_list(
            name=name,
            created_by=admins[0],
            entries=entries,
            enforce_permissions=False,
        ).access_list

    @staticmethod
    def make_calendar(name, acl, **fields):
        fields.setdefault("created_by", acl.created_by)
        return Calendar.objects.create(name=name, access_list=acl, **fields)

    def make_event(self, *, title="打ち合わせ", owner=None, calendar=None, participants=(), persons=(), **fields):
        fields.setdefault("start_at", at(10, 9))
        fields.setdefault("end_at", at(10, 10))
        owner = owner or self.editor
        event = Event.objects.create(
            calendar=calendar or self.calendar,
            title=title,
            owner=owner,
            created_by=owner,
            updated_by=owner,
            **fields,
        )
        for user in participants:
            EventUser.objects.create(event=event, user=user)
        for person in persons:
            EventPerson.objects.create(event=event, person=person)
        return event

    @staticmethod
    def make_person(full_name, **kwargs):
        person = create_test_person(**kwargs)
        contact = Contact.objects.create(
            person=person, status=Contact.Status.PRIMARY, full_name=full_name
        )
        person.primary_contact = contact
        person.save(update_fields=["primary_contact", "updated_at"])
        return person

    def make_hidden_person(self, full_name):
        """editor などには見えない（superuser と持ち主だけが見える）パーソン。"""
        from permissions.test_helpers import create_restricted_person_list

        if not hasattr(self, "_hidden_list"):
            self._hidden_list = create_restricted_person_list(
                self.superuser, name="秘密のパーソンリスト"
            )
        return self.make_person(full_name, person_list=self._hidden_list)
