from .master_urls import urlpatterns as master_urlpatterns
from .quotation_urls import urlpatterns as quotation_urlpatterns
from .search_urls import urlpatterns as search_urlpatterns

app_name = "quotations"

urlpatterns = [
    *master_urlpatterns,
    *search_urlpatterns,
    *quotation_urlpatterns,
]
