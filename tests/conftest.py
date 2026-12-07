"""Cache TV (scan / response) dùng chung trong tiến trình -> xoá trước mỗi test."""
import pytest

from app import mes_scope, tv


@pytest.fixture(autouse=True)
def _clear_tv_caches():
    tv.clear_scan_caches()
    tv._CLUSTER6_QC_CACHE.clear()
    mes_scope.clear_cache()
    yield
