#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""SPILLWERR-CONSOLE helpers of spillwerr-console.sh.

  spillwerr-console.py ctl MODE LOGGLOB SOCK OFFSET OUT TIMEOUT
      The controller, started next to run.sh.  It holds one HMP connection to the guest's QEMU monitor (unix socket SOCK) for the
      whole run and follows the console log (LOGGLOB, made by run.sh).  When the guest prints the p5.start sample (phase 5 has
      begun: the fill is over and the disk tier has spilled) it arms the blkdebug rule: MODE inject sends a 4 KiB WRITE ZEROES
      of the (never used, all zero) disk bytes at OFFSET through the monitor's `qemu-io`; that request is the blkdebug event
      `pwritev_zero`, which moves the rule's state 1 -> 2, and the next device write after it fails once with EIO (blkdebug.cfg).
      MODE control only asks `info block`.  Every step goes to OUT with the controller's clock; QEMU's exit ends the run.
  spillwerr-console.py report MODE CONSOLE CTL
      The result lines of one run from its console log.
"""
import glob
import os
import re
import select
import socket
import sys
import time

TRIGGER = re.compile(rb"PUBBENCH-SAMPLE n=\d+ .* phase=5 edge=p5\.start")
# the block layer's line (block/blk-core.c blk_print_req_error): "I/O error, dev vda, sector 123 op 0x1:(WRITE) flags 0x... phys_seg N prio class N"
BLK = re.compile(r"I/O error, dev (\S+), sector (\d+) op (0x[0-9a-f]+):\((\w+)\)")
ANY_ERR = re.compile(r"I/O error|blk_update_request|Buffer I/O|EXT4-fs (error|warning)|JBD2|ext4_|cpte[: ].*(err|fail)", re.I)


def ctl(argv):
    mode, logglob, sockpath, off, out, tmo = argv[0], argv[1], argv[2], int(argv[3]), argv[4], float(argv[5])
    t0 = time.time()
    of = open(out, "a", buffering=1)

    def say(s):
        of.write("%.3f %s\n" % (time.time() - t0, s))

    say("ctl start mode=%s" % mode)
    log = None
    while time.time() - t0 < tmo and log is None:
        g = sorted(glob.glob(logglob))
        if g:
            log = g[-1]
        else:
            time.sleep(0.2)
    if log is None:
        say("ctl: no console log within %d s" % tmo)
        return 3
    say("ctl: console log %s" % log)
    s = None
    while time.time() - t0 < tmo and s is None:
        if os.path.exists(sockpath):
            try:
                c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                c.connect(sockpath)
                s = c
            except OSError:
                time.sleep(0.2)
        else:
            time.sleep(0.2)
    if s is None:
        say("ctl: no monitor socket within %d s" % tmo)
        return 3
    say("ctl: monitor connected")
    mon = b""

    def pump(wait):
        nonlocal mon
        r, _, _ = select.select([s], [], [], wait)
        if not r:
            return True
        d = s.recv(65536)
        if not d:
            return False
        mon += d
        return True

    def hmp(cmd):
        nonlocal mon
        mon = b""
        s.sendall(cmd.encode() + b"\n")
        t = time.time()
        while time.time() - t < 30:
            if not pump(0.1):
                return None
            if mon.endswith(b"(qemu) ") and cmd.encode() in mon:
                break
        txt = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", mon.decode(errors="replace")).replace("\r", "")
        return txt

    fh = open(log, "rb")
    buf = b""
    fired = False
    alive = True
    while alive and time.time() - t0 < tmo:
        alive = pump(0.05)
        d = fh.read()
        if d and not fired:
            buf += d
            m = TRIGGER.search(buf)
            if m:
                fired = True
                say("ctl: trigger line seen (%s)" % m.group(0)[:60].decode(errors="replace"))
                blk = hmp("info block")
                say("ctl: info block -> %r" % (blk,))
                dev = re.search(r"^(?:\(qemu\) )?info block\n(\S+) ", blk or "", re.M)
                dev = dev.group(1) if dev else "virtio0"
                if mode == "inject":
                    cmd = 'qemu-io %s "write -z %d 4096"' % (dev, off)
                    say("ctl: send %s" % cmd)
                    resp = hmp(cmd)
                    say("ctl: response %r" % (resp,))
                else:
                    say("ctl: control: no write sent")
    say("ctl end fired=%s alive=%s" % (fired, alive))
    return 0 if fired else 4


def tok(line, key):
    m = re.search(r"\b%s=(-?\d+)" % re.escape(key), line)
    return int(m.group(1)) if m else None


def form_of(line):
    """The line with timestamp and numbers made N: the 'form' of an error line."""
    x = re.sub(r"^\[\s*[0-9.]+\]\s*", "", line.strip())
    return re.sub(r"0x[0-9a-f]+|\d+", "N", x)


def report(argv):
    mode, console, ctlf = argv[0], argv[1], argv[2]
    text = open(console, errors="replace").read()
    lines = text.splitlines()
    rc = 0
    # preconditions: the fill spilled before the error (p1.end sample: the disk tier holds data, the guest wrote to vda)
    samples = [l for l in lines if l.startswith("PUBBENCH-SAMPLE ")]
    p1 = [l for l in samples if "edge=p1.end" in l]
    p5s = [l for l in samples if "edge=p5.start" in l]
    spilled = None
    if p1:
        live = tok(p1[0], "cpte_spill_live_bytes")
        wr = tok(p1[0], "vda_wr_sec")
        commit = tok(p1[0], "cpte_store_commit")
        chunks = tok(p1[0], "cpte_chunks")
        spilled = bool(live and live > 0 and wr and wr > 0)
        print("SPILLWERR-CONSOLE-PRE: spilled %s at p1.end: cpte_spill_live_bytes=%s cpte_store_commit=%s cpte_chunks=%s vda_wr_sec=%s" % (
            "yes" if spilled else "NO", live, commit, chunks, wr))
    else:
        print("SPILLWERR-CONSOLE-PRE: spilled UNKNOWN (no p1.end sample in the console)")
    werr = [int(m) for m in re.findall(r"^PUBBENCH-SPILL-WERR (\d+)\s*$", text, re.M)]
    n = werr[-1] if werr else None
    bl = [(i, l) for i, l in enumerate(lines) if BLK.search(l)]
    wl = [(i, l) for i, l in bl if BLK.search(l).group(4) == "WRITE"]
    forms = sorted({form_of(l) for _, l in wl})
    other = [l for l in lines if ANY_ERR.search(l) and not BLK.search(l)]
    cpte_print = [l for l in lines if re.search(r"\bcpte\b", l) and re.match(r"^\[\s*[0-9.]+\]", l)]
    # kernel timestamp of the first injected-error line against the p5.start sample's position
    first = wl[0][1] if wl else None
    print("SPILLWERR-CONSOLE: mode %s write_err %s console_lines %d forms %s" % (
        mode, "none" if n is None else n, len(wl), "; ".join('"%s"' % f for f in forms) if forms else "none"))
    for i, l in wl[:6]:
        print("SPILLWERR-CONSOLE-LINE: %d: %s" % (i + 1, l.strip()))
    if bl and len(bl) != len(wl):
        print("SPILLWERR-CONSOLE-NOTE: %d block-layer error lines are not WRITE (read etc.): %s" % (len(bl) - len(wl), bl[0][1].strip()))
    if other:
        print("SPILLWERR-CONSOLE-OTHER: %d more error-ish lines (ext4/jbd2/etc.), first 6:" % len(other))
        for l in other[:6]:
            print("SPILLWERR-CONSOLE-OTHER:   " + l.strip())
    print("SPILLWERR-CONSOLE-CPTE-PRINTK: %d kernel lines mentioning cpte%s" % (len(cpte_print), "" if not cpte_print else ", first: " + cpte_print[0].strip()[:200]))
    print("SPILLWERR-CONSOLE-RATELIMIT: %d block-layer write line(s) in the console for write_err %s (the blk line is ratelimited: any line, not a count, is the test)" % (
        len(wl), "none" if n is None else n))
    ctl_txt = open(ctlf, errors="replace").read() if os.path.exists(ctlf) else ""
    print("SPILLWERR-CONSOLE-CTL: " + " | ".join(l.strip()[:160] for l in ctl_txt.splitlines() if "send" in l or "trigger" in l or "control" in l))
    # qemu-io's own output goes to QEMU's stdout, which the bench keeps in the same console file: the arming request's answer
    arm = [l.strip() for l in lines if re.match(r"^(wrote \d+/\d+ bytes at offset \d+|write failed: .*)$", l.strip())]
    print("SPILLWERR-CONSOLE-ARM: %s" % (arm[0] if arm else "none (no answer of the monitor's write-zeroes in the console)"))
    # verdict
    if mode == "inject":
        if n is None:
            print("SPILLWERR-CONSOLE-RESULT: SETUP-FAIL no PUBBENCH-SPILL-WERR line (the run did not reach the end of the drive)")
            rc = 2
        elif spilled is not True:
            print("SPILLWERR-CONSOLE-RESULT: SETUP-FAIL cpte did not spill before the error (%s)" % spilled)
            rc = 2
        elif n < 1:
            print("SPILLWERR-CONSOLE-RESULT: SETUP-FAIL write_err 0 after the injection (the error did not reach cpte as a spill write error)")
            rc = 2
        elif len(wl) >= 1:
            print("SPILLWERR-CONSOLE-RESULT: CLAIM HOLDS (write_err %d, %d console line(s))" % (n, len(wl)))
        else:
            print("SPILLWERR-CONSOLE-RESULT: CLAIM-FAILS (write_err %d and no block-layer WRITE error line in the console)" % n)
            rc = 1
    else:
        if n == 0 and not wl:
            print("SPILLWERR-CONSOLE-RESULT: CONTROL OK (write_err 0, no block-layer write error line)")
        else:
            print("SPILLWERR-CONSOLE-RESULT: CONTROL BAD (write_err %s, %d line(s))" % (n, len(wl)))
            rc = 1
    return rc


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "ctl":
        sys.exit(ctl(sys.argv[2:]))
    if len(sys.argv) >= 2 and sys.argv[1] == "report":
        sys.exit(report(sys.argv[2:]))
    print(__doc__)
    sys.exit(2)
