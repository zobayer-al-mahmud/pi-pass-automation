"""The worker and its agent with a simulated ERP screen, as programs of their own (test_server_workspaces.py). Real documents
are copied instead of downloaded; reading, checking, deciding, recording and sending are the real program.

    fake_erp.py agent URL        the agent, connected with config/worker.yaml
    fake_erp.py worker --once    what the agent starts for a job
The folder FAKE_ERP holds user.txt (who is signed in), slow.txt (seconds per PI) and gets saves.txt (one line per Save).
"""
import os
import shutil
import sys
import time

HERE = os.environ["FAKE_ERP"]
sys.path.insert(0, os.environ["FAKE_PROGRAM"])


def said(name, default=""):
    try:
        with open(os.path.join(HERE, name), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return default


def main():
    from piauto import control, desktop
    from piauto.erp import approve, capture
    capture.erp_user = lambda: said("user.txt")
    capture.session_trouble = lambda: ""
    capture.session_ready = lambda: capture.wrong_user()
    capture.give_back = lambda: None
    desktop.pc = lambda: "WORKER-PC"
    desktop.report = lambda: {"pc": "WORKER-PC", "erp": True, "ready": True, "trouble": said("trouble.txt"), "say": []}
    desktop.look = lambda: {"pc": "WORKER-PC", "erp": True, "ready": True, "say": ["looked"]}
    if sys.argv[1] == "agent":
        import logging
        from piauto import agent
        logging.basicConfig(stream=sys.stdout, level=logging.INFO, format="%(asctime)s %(message)s")
        agent.PAUSE_AFTER = float(said("pause_after.txt", "8"))
        agent.Agent(agent.config(), program=[sys.executable, os.path.abspath(__file__), "worker", "--once"]).run()
        return
    import json
    from piauto import worker
    with open(os.path.join(HERE, "docs.json"), encoding="utf-8") as f:
        docs = json.load(f)

    def capture_one(settings, cap_dir, item, log, cap=None, failures=None):
        pi, cb, out = item["pi_number"], worker._mk_cb(log, item["pi_number"], failures), {}
        if said("crash.txt") == pi:
            raise ValueError("no window handle, password=hunter2-secret")
        cb(step="located", state="done")
        end = control.clock.time() + float(said("slow.txt", "0"))
        while control.clock.time() < end:
            control.clock.sleep(0.05)
        os.makedirs(cap_dir, exist_ok=True)
        for side, key in (("preview", "erp"), ("attachment", "pi")):
            cb(step=f"{side}_opening", state="done")
            out[key] = os.path.join(cap_dir, f"{pi}-{side}{os.path.splitext(docs[pi][key])[1]}")
            shutil.copy(docs[pi][key], out[key])
            cb(step=f"{side}_opened", state="done", message=f"Saved as {os.path.basename(out[key])}")
        return {"erp_pdf": out["erp"], "att_pdf": out["pi"]}

    def act(action, pi_number, amount, remark="", *, saving=None, **k):
        saving()
        with open(os.path.join(HERE, "saves.txt"), "a", encoding="utf-8") as f:
            f.write(f"{said('user.txt')} {action} {pi_number}\n")
        time.sleep(0.2)
        return "No longer in the list of submitted PIs"
    worker._capture_one, approve.act = capture_one, act
    worker.main(sys.argv[2:])


if __name__ == "__main__":
    main()
