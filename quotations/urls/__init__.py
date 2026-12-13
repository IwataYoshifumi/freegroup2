from .invoice_urls import urlpatterns as invoice_urlpatterns
from .master_urls import urlpatterns as master_urlpatterns
from .public_urls import urlpatterns as public_urlpatterns
from .quotation_urls import urlpatterns as quotation_urlpatterns
from .search_urls import urlpatterns as search_urlpatterns

app_name = "quotations"

urlpatterns = [
    *public_urlpatterns,
    *master_urlpatterns,
    *search_urlpatterns,
    *quotation_urlpatterns,
    *invoice_urlpatterns,
]
