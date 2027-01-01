from django.urls import path

from tasks import views

app_name = "tasks"

urlpatterns = [
    path("", views.TaskListView.as_view(), name="task_list"),
    path("create/", views.TaskCreateView.as_view(), name="task_create"),
    path("person-search/", views.TaskPersonSearchView.as_view(), name="person_search"),
    path("list-visibility/", views.TaskListVisibilityView.as_view(), name="list_visibility"),
    path("<uuid:pk>/", views.TaskDetailView.as_view(), name="task_detail"),
    path("<uuid:pk>/edit/", views.TaskUpdateView.as_view(), name="task_update"),
    path("<uuid:pk>/delete/", views.TaskDeleteView.as_view(), name="task_delete"),
    path("<uuid:pk>/complete/", views.TaskCompleteView.as_view(), name="task_complete"),
    path("<uuid:pk>/reopen/", views.TaskReopenView.as_view(), name="task_reopen"),
    path("<uuid:pk>/reorder/", views.TaskReorderView.as_view(), name="task_reorder"),
    path("<uuid:pk>/change-list/", views.TaskChangeListView.as_view(), name="task_change_list"),
    path("<uuid:pk>/change-owner/", views.TaskChangeOwnerView.as_view(), name="task_change_owner"),
]
