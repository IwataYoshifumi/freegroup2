from django.urls import path

from tasks import member_views, template_views, views

app_name = "tasks"

urlpatterns = [
    # 詳細の「参加者」「関係者（社外）」の小窓
    path("<uuid:pk>/persons/modal/", member_views.TaskPersonModalView.as_view(), name="task_persons_modal"),
    path(
        "<uuid:pk>/persons/modal/search/",
        member_views.TaskPersonModalSearchView.as_view(),
        name="task_persons_modal_search",
    ),
    path("<uuid:pk>/users/modal/", member_views.TaskUserModalView.as_view(), name="task_users_modal"),
    path(
        "<uuid:pk>/users/modal/search/",
        member_views.TaskUserModalSearchView.as_view(),
        name="task_users_modal_search",
    ),
    path("", views.TaskListView.as_view(), name="task_list"),
    path("create/", views.TaskCreateView.as_view(), name="task_create"),
    path("person-search/", views.TaskPersonSearchView.as_view(), name="person_search"),
    path("deal-search/", views.TaskDealSearchView.as_view(), name="deal_search"),
    path("list-visibility/", views.TaskListVisibilityView.as_view(), name="list_visibility"),
    path("sidebar-order/", views.TaskListOrderView.as_view(), name="sidebar_order"),
    path("<uuid:pk>/", views.TaskDetailView.as_view(), name="task_detail"),
    path("<uuid:pk>/edit/", views.TaskUpdateView.as_view(), name="task_update"),
    path("<uuid:pk>/delete/", views.TaskDeleteView.as_view(), name="task_delete"),
    path("<uuid:pk>/complete/", views.TaskCompleteView.as_view(), name="task_complete"),
    path("<uuid:pk>/reopen/", views.TaskReopenView.as_view(), name="task_reopen"),
    path("<uuid:pk>/reorder/", views.TaskReorderView.as_view(), name="task_reorder"),
    path("<uuid:pk>/change-list/", views.TaskChangeListView.as_view(), name="task_change_list"),
    path("<uuid:pk>/change-owner/", views.TaskChangeOwnerView.as_view(), name="task_change_owner"),
    path("<uuid:pk>/menu/", views.TaskMenuView.as_view(), name="task_menu"),
    # テンプレート（§11.5）
    path("templates/", template_views.TemplateListView.as_view(), name="template_list"),
    path("templates/create/", template_views.TemplateCreateView.as_view(), name="template_create"),
    path("templates/<uuid:pk>/", template_views.TemplateDetailView.as_view(), name="template_detail"),
    path("templates/<uuid:pk>/edit/", template_views.TemplateUpdateView.as_view(), name="template_update"),
    path("templates/<uuid:pk>/delete/", template_views.TemplateDeleteView.as_view(), name="template_delete"),
    path("templates/<uuid:pk>/use/", template_views.TemplateUseView.as_view(), name="template_use"),
    path("templates/<uuid:pk>/items/create/", template_views.ItemCreateView.as_view(), name="template_item_create"),
    path("templates/items/<uuid:pk>/edit/", template_views.ItemUpdateView.as_view(), name="template_item_update"),
    path("templates/items/<uuid:pk>/delete/", template_views.ItemDeleteView.as_view(), name="template_item_delete"),
    path("templates/items/<uuid:pk>/reorder/", template_views.ItemReorderView.as_view(), name="template_item_reorder"),
]
