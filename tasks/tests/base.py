"""タスクのテストで共通に使う、タスクリストとタスクの用意。利用者は予定のテストと同じ。"""

from django.urls import reverse

from schedules.tests.base import ScheduleTestBase
from tasks import services
from tasks.models import Task, TaskList

WINDOW = {"HTTP_X_APP_WINDOW": "1"}


def url(name, *args, **kwargs):
    return reverse(f"tasks:{name}", args=args or None, kwargs=kwargs or None)


class TaskTestBase(ScheduleTestBase):
    """利用者の役割は ScheduleTestBase と同じ（editor・editor2 は営業、viewer は閲覧ロール）。"""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.task_list = cls.make_task_list("テストタスクリスト", cls.acl)

    @staticmethod
    def make_task_list(name, acl, **fields):
        fields.setdefault("created_by", acl.created_by)
        return TaskList.objects.create(name=name, access_list=acl, **fields)

    def make_task(self, title="作業", *, parent=None, operator=None, task_list=None, **fields):
        return services.create_task(
            operator=operator or self.editor,
            title=title,
            task_list=None if parent else (task_list or self.task_list),
            parent_id=parent.pk if parent else None,
            **fields,
        )

    def fresh(self, task) -> Task:
        return Task.objects.get(pk=task.pk)

    def save(self, task, *, operator=None, **changes):
        """今の内容を元に、指定した項目だけを変える。"""
        task = self.fresh(task)
        values = {
            "title": task.title,
            "memo": task.memo,
            "due_date": task.due_date,
            "is_sequential": task.is_sequential,
            "participants": [row.user for row in task.task_users.select_related("user")],
            "persons": [row.person for row in task.task_persons.select_related("person")],
        }
        values.update(changes)
        return services.update_task(task.pk, operator=operator or self.editor, **values)
