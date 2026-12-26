from django.urls import path

from .models import OPENING
from .views import AnniversaryView

urlpatterns = [
    path('anniversary/2027/', AnniversaryView.as_view(), name='anniversary'),
    path('anniversary/2027/opening/', AnniversaryView.as_view(position=OPENING), name='anniversary_opening'),
    path('anniversary/2027/<int:position>/', AnniversaryView.as_view(), name='anniversary_chapter'),
]
