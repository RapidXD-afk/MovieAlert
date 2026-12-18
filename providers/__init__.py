from .bms import BookMyShowProvider
from .district import DistrictProvider
from .pvr import PvrInoxProvider

REGISTRY = {"pvr": PvrInoxProvider, "bms": BookMyShowProvider, "district": DistrictProvider}
