"""A check started by one Admin runs on that Admin's PC and leaves its traces there only. Real documents (real_pairs),
real programs and connections; saved files are checked, so no ERP is involved."""
import json
import os
import shutil

import pytest
from test_workspaces import _get, trio  # noqa: F401 - fixture

DOCS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "real_pairs")
with open(os.path.join(DOCS, "truth.json"), encoding="utf-8") as _f:
    TRUTH = json.load(_f)
PI = "MT2304426"


@pytest.mark.parametrize("trio", ["", "hub"], indirect=True)
def test_a_run_of_one_admin(trio):
    url, jar, cap = trio.url, trio.jar, trio.at / "Zed" / "logs" / "erp_capture"
    cap.mkdir()
    shutil.copy(os.path.join(DOCS, TRUTH[PI]["erp"]), cap / "pi1_erp.pdf")
    shutil.copy(os.path.join(DOCS, TRUTH[PI]["pi"]), cap / ("pi1_att" + os.path.splitext(TRUTH[PI]["pi"])[1]))
    s, r, _ = _get(url, "/api/jobs", jar["Zed"], {"selected_pis": "all"})
    assert s == 200 and r["job"]["by"] == "Zed", r
    run = trio.until(lambda: next((x for x in _get(url, "/api/executions", jar["Zed"])[1] if x["state"] == "done"), None))
    ex = run["exec_id"]
    meta = _get(url, "/api/executions/" + ex, jar["Zed"])[1]["meta"]
    assert [(p["pi_number"], p["status"]) for p in meta["pis"]] == [(PI, "matched")], meta["pis"]
    live = _get(url, "/api/stream/" + ex, jar["Zed"])[1]                    # the live view, through both programs
    assert b"event: end" in live and PI.encode() in live
    s, report, _ = _get(url, f"/api/executions/{ex}/pi/0/report", jar["Zed"])
    assert s == 200 and PI.encode() in report
    for other in ("admin", "Amy"):
        assert _get(url, "/api/executions", jar[other])[1] == []
        assert _get(url, "/api/executions/" + ex, jar[other])[0] == 404 and _get(url, f"/api/executions/{ex}/pi/0/report", jar[other])[0] == 404
        assert _get(url, "/api/dashboard", jar[other])[1]["records"] == []
    assert (trio.at / "Zed" / "logs" / "executions" / ex).is_dir() and not (trio.at / "central" / "logs" / "executions" / ex).exists()
