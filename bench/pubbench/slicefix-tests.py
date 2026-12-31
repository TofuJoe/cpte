#!/usr/bin/python3 -I
# SPDX-License-Identifier: GPL-2.0
"""slicefix-tests.py t1 | t2   (; python3 -I slicefix-tests.py ...)  Offline, no guest, no QEMU.

t1   the set driver on a fake STOP-SLICE outcome (the first attempt of the head): the set halts HALT STOP-SLICE (rc 4), the END is
     outcome STOP-SLICE, no attempt is counted, nothing is re-queued (one START in all), and a restart stays halted without a START.
t2   `pubbench.py run` on a stubbed run_attempt: STOP-SLICE exits with STOP-IDENTITY's code, which is not 0 (a finished run is 0).
"""
import importlib.util
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
LOGS = os.path.join(os.path.expanduser("~"), "bench-root", "logs")


def load():
    spec = importlib.util.spec_from_file_location("pubbench", os.path.join(HERE, "pubbench.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pubbench"] = mod
    spec.loader.exec_module(mod)
    return mod


def t1(pb):
    td = os.path.join(LOGS, "slicefix-t1-%d" % os.getpid())
    os.makedirs(td)
    try:
        qp = pb._set_new(td, "slice")
        hk = pb._FakeHooks(lambda k, a: ("STOP-SLICE", {"reasons": ["PUBBENCH-STOP-SLICE sched_setattr EPERM"]}))
        rc, _ = pb._set_drive("slice", hk, td)
        st = pb.read_queue(qp)
        head = hk.log[0][0] if hk.log else None
        hk2 = pb._FakeHooks(lambda k, a: "MEASURED")
        rc2, _ = pb._set_drive("slice", hk2, td)
        halts = [h["kv"]["reason"] for h in st.recs if h["tag"] == "HALT"]
        ends = [e["kv"]["outcome"] for e in st.ends[head]] if head else []
        ok = (rc == 4 and len(hk.log) == 1 and ends == ["STOP-SLICE"] and st.n_attempts() == 0 and not st.discards(head)
              and st.halt_reason() == "STOP-SLICE" and halts == ["STOP-SLICE"] and rc2 == 4 and not hk2.log)
        print("T1 %s rc=%s starts=%d ends=%s attempts=%d halt=%s halts=%s restart rc=%s starts=%d" % (
            "ok" if ok else "FAIL", rc, len(hk.log), ends, st.n_attempts(), st.halt_reason(), halts, rc2, len(hk2.log)))
        return ok
    finally:
        shutil.rmtree(td, ignore_errors=True)


def t2(pb):
    codes = {}
    for st in ("STOP-SLICE", "STOP-IDENTITY", "MEASURED"):
        pb.run_attempt = lambda args, st=st: (st, [], [], 0, None)
        codes[st] = pb.cmd_run(None)
    ok = codes["STOP-SLICE"] != 0 and codes["STOP-SLICE"] == codes["STOP-IDENTITY"] and codes["MEASURED"] == 0
    print("T2 %s exit codes %s" % ("ok" if ok else "FAIL", codes))
    return ok


if __name__ == "__main__":
    t = sys.argv[1] if len(sys.argv) > 1 else ""
    if t not in ("t1", "t2"):
        print(__doc__)
        sys.exit(2)
    sys.exit(0 if {"t1": t1, "t2": t2}[t](load()) else 1)
