from django.urls import path

from .views import GuestbookView, MySignaturesView, ReportView, WithdrawView

urlpatterns = [
    path('anniversary/2027/guestbook/<int:position>/', GuestbookView.as_view(), name='guestbook'),
    path('anniversary/2027/guestbook/mine/', MySignaturesView.as_view(), name='guestbook_mine'),
    path('anniversary/2027/guestbook/mine/<int:pk>/withdraw/', WithdrawView.as_view(), name='guestbook_withdraw'),
    path('anniversary/2027/guestbook/report/<int:pk>/', ReportView.as_view(), name='guestbook_report'),
]
