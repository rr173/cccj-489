from django.urls import path

from pretalx.devicehandover import views

urlpatterns = [
    path("", views.DeviceHandoverBoardView.as_view(), name="devicehandover.board"),
    path(
        "reconcile/", views.ReconcileNowView.as_view(), name="devicehandover.reconcile"
    ),
    path("manage/", views.MasterManageView.as_view(), name="devicehandover.manage"),
    path(
        "orders/<int:pk>/give/",
        views.GiveConfirmView.as_view(),
        name="devicehandover.give",
    ),
    path(
        "orders/<int:pk>/receive/",
        views.ReceiveConfirmView.as_view(),
        name="devicehandover.receive",
    ),
    path(
        "orders/<int:pk>/continue/",
        views.ContinueConfirmView.as_view(),
        name="devicehandover.continue",
    ),
]
