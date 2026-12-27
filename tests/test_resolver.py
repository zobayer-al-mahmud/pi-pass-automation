"""DB-optional P_PI_NO resolver: cache-first, DB optional, Forms-URL learning. No live DB/ERP."""
import os

import pytest

from piauto.erp import resolver


@pytest.fixture(autouse=True)
def isolate_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(resolver, "CACHE_PATH", str(tmp_path / "ppino_map.json"))
    # ensure no stray DB env makes db_configured() true
    for k in list(os.environ):
        if k.startswith("PIAUTO_"):
            monkeypatch.delenv(k, raising=False)


def test_extract_ppino_from_preview_url():
    url = "http://h:8888/reports/rwservlet?BMS&report=GR_2351&X_Emp_Id=A&P_PI_NO=141963&destype=cache"
    assert resolver.extract_ppino(url) == "141963"
    assert resolver.extract_ppino("no id here") is None


def test_learn_and_cache_roundtrip():
    resolver.learn("2400116586", 141963)
    assert resolver.cache_get("2400116586") == "141963"
    r = resolver.resolve(["2400116586", "UNKNOWN"])
    assert r["resolved"] == {"2400116586": "141963"}
    assert r["unresolved"] == ["UNKNOWN"]
    assert r["sources"]["2400116586"] == "cache"


def test_learn_from_preview_url_caches():
    url = "http://h/reports/rwservlet?report=GR_2351&P_PI_NO=999001&destype=cache"
    assert resolver.learn_from_preview_url("PI-029552/2026", url) == "999001"
    assert resolver.cache_get("PI-029552/2026") == "999001"


def test_db_optional_not_configured():
    assert resolver.db_configured() is False
    r = resolver.resolve(["X"])
    assert r["resolved"] == {} and r["unresolved"] == ["X"]


def test_db_hit_is_cached(monkeypatch):
    for k, v in {"PIAUTO_ORA_HOST": "h", "PIAUTO_ORA_SERVICE": "s", "PIAUTO_ORA_USER": "u",
                 "PIAUTO_ORA_PASSWORD": "p", "PIAUTO_PI_VIEW": "v", "PIAUTO_PI_COL_NUMBER": "c",
                 "PIAUTO_PI_COL_PPINO": "c2"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(resolver, "_db_resolve", lambda pis: {"2400115670": "141970"})
    r = resolver.resolve(["2400115670"])
    assert r["resolved"]["2400115670"] == "141970" and r["sources"]["2400115670"] == "db"
    assert resolver.cache_get("2400115670") == "141970"   # DB hit persisted for background reuse
