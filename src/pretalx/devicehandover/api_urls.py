from django.urls import path

from pretalx.devicehandover import api

app_name = "devicehandover_api"

urlpatterns = [
    # Query entries
    path("sheet/", api.SheetView.as_view(), name="sheet"),
    path("board/", api.BoardView.as_view(), name="board"),
    path("my-actions/", api.MyActionsView.as_view(), name="my_actions"),
    # Master control: devices and designated handlers
    path("devices/", api.DeviceListCreateView.as_view(), name="devices"),
    path("handlers/", api.HandlerListCreateView.as_view(), name="handlers"),
    path("handlers/<int:pk>/", api.HandlerDetailView.as_view(), name="handler_detail"),
    path("assignments/", api.AssignmentView.as_view(), name="assignments"),
    path("reconcile/", api.ReconcileView.as_view(), name="reconcile"),
    # Sheet rows and confirmations
    path("orders/", api.SheetView.as_view(), name="orders"),
    path("orders/<int:pk>/", api.OrderDetailView.as_view(), name="order_detail"),
    path("orders/<int:pk>/give/", api.GiveView.as_view(), name="order_give"),
    path("orders/<int:pk>/receive/", api.ReceiveView.as_view(), name="order_receive"),
    path(
        "orders/<int:pk>/continue/", api.ContinueView.as_view(), name="order_continue"
    ),
]
