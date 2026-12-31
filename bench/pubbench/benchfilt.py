#!/usr/bin/python3 -I
# SPDX-License-Identifier: GPL-2.0
"""benchfilt.py LOG CLK PIDFILE SSD   (harness/run.sh's BENCH run on the bench host: PUBBENCH_HOST=local)

QEMU's console filter of a BENCH run.  Like run.sh's PUBBENCH filter, each console line goes to LOG as it comes, and each
PUBBENCH-CLK line is stamped with this host's CLOCK_MONOTONIC in CLK.  It also writes the host-side validity samples into LOG,
each as one whole line under one lock (a console line is never split by a sample):

PUBBENCH-HOSTV t_ns=<mono> tag=<start|tick|p1.start|p5.end|end|l1.*> pid=<qemu> vcpu=<tid>:<run_ns>:<wait_ns>,...
    dsk=<SSD>:<every numeric field of its /proc/diskstats line> qio=<read_bytes>:<write_bytes> qcpu=<utime+stime ticks> hz=<ticks/s>
    memavail_kb=<MemAvailable> nodes=<node>:<busy ticks>:<steal ticks>:<total ticks>:<irq+softirq ticks>;...
  vcpu: QEMU's threads whose comm is "CPU <n>/KVM", /proc/<qemu>/task/<tid>/schedstat fields 1, 2 and 3 (the third
  is the timeslices count; pubbench.py reads both the old tid:run:wait and the new tid:run:wait:slices form).  qio: /proc/<qemu>/io.
  nodes: /proc/stat summed over each node's CPUs (busy = total - idle - iowait over the first eight fields, so it holds irq, softirq
  and steal; guest time is in user).  the fifth field is irq + softirq (older logs have four fields).  A part that cannot be read is "none" (QEMU gone: vcpu=none qio=none qcpu=none).

Samples: "start" as soon as QEMU's pidfile names a live process, then one every 30 s ("tick").  The console line PUBBENCH-CLK
p1.start takes a sample at once (tag p1.start) and restarts the 30 s cadence from it; PUBBENCH-CLK p5.end takes one too (tag
p5.end).  At the console's EOF one last sample (tag end).  pubbench.py validity reads them: V1 and V2 over p1.start .. p5.end,
V5 over every sample.  The L1 live row's boot (bench-run.sh with pub_l1=) prints PUBBENCH-L1-MARK idle|read .start|.end: each takes
a sample at once (tag l1.idle.start ...; `pubbench.py l1` reads them).  Host-wide counters and this run's own QEMU only.

(PUBBENCH_SLICE_NS, PUBBENCH_PROBE_S, both unset = nothing below happens):
  slice  PUBBENCH_SLICE_NS=n: once QEMU's threads have their names, sched_runtime = n (a custom EEVDF slice, the thread's own nice
        kept) on every "CPU <n>/KVM" thread and on "IO iot0" (PUBBENCH_AIO=native); each is read back.  A mismatch or an error
        writes `PUBBENCH-STOP-SLICE tid=.. want=.. got=..` and stops QEMU (this run's own, by the pid in its pidfile); else
        `PUBBENCH-SLICE <tid>:<comm>:<runtime_ns> ...` (a space in the comm is written as _).
  probe  PUBBENCH_PROBE_S=P (a probe boot, pubbench.py probe): the guest prints `PUBBENCH-CLK probe.<part>.start <ns>` at the start of
        each part (busy, bursts, io) of P s.  The host then switches the slice at every block boundary (4 blocks of P/4 s, A B B A:
        A = runtime 0 = the default slice, B = PUBBENCH_SLICE_NS), reads it back, and logs
        PUBBENCH-PROBE-CONF part_s=P block_s=P/4 slice_ns=n           once
        PUBBENCH-PROBE-BLOCK t_ns=<mono> part=<part> cond=A|B        t_ns = the HOSTV sample taken at the boundary (tag probe)
        PUBBENCH-PROBE-SLICE part=.. cond=.. runtime_ns=.. threads=.. readback=ok
        PUBBENCH-PROBE-PART-END t_ns=<mono> part=<part>              (also a HOSTV sample, tag probe)
        The 30 s cadence restarts at each boundary and skips a tick within 1 s of the next one, so every sample interval lies in
        one block (`pubbench.py probe-judge`).  The default slice reads back as itself (A expects each thread's first read-back).

(per stall), two more host lines:
PUBBENCH-t_ns=<mono> dsk=<SSD>:<every numeric field of its /proc/diskstats line>
  every 5 s from QEMU's start on (the HOSTV 30 s lines stay as they are).
PUBBENCH-HOSTSTALL t_ns=<mono> phase=<n>
  right after the guest's console line "PUBBENCH-STOP phase <n> reason stall ...", stamped when the line came (a line split by
  kernel text is joined first, as pubbench.py's deinterleave joins it).
  `pubbench.py stalldisk LOG` (and a local run) prints PUBBENCH-STALLDISK from them."""
import ctypes
import errno
import os
import re
import signal
import struct
import sys
import threading
import time

PERIOD_S = 30
DSK_PERIOD_S = 5
STALL_PAT = re.compile(rb"PUBBENCH-STOP phase (\d+) reason stall\b")
KTS = re.compile(rb"\[\s*\d+\.\d{6}\]")       # pubbench.py's KTS: a kernel printk splits a guest line (pubbench.py deinterleave)
CLK_PAT = re.compile(rb"PUBBENCH-CLK (\S+) (\d+)")
L1_PAT = re.compile(rb"^PUBBENCH-L1-MARK ((?:idle|read)\.(?:start|end))\s*$")
VCPU_COMM = re.compile(r"CPU \d+/KVM")

# ---- a custom EEVDF slice on QEMU's own threads (sched_setattr 314, sched_getattr 315, x86_64) ----
SA_FMT = "=IIQiIQQQ"        # struct sched_attr: size, policy, flags, nice, priority, runtime, deadline, period (48 bytes)
SA_VER0 = struct.calcsize(SA_FMT)
SA_BUF = 56                 # sched_getattr's buffer (util fields included); the kernel fills what it knows
SLICE_COMM = re.compile(r"CPU \d+/KVM|IO iot0")
SLICE_MIN_NS = 100000       # the kernel clamps the sched_runtime of a fair task to 0.1 ms .. 100 ms (T1 shows it)
SLICE_MAX_NS = 100000000
_libc = None


def _sys():
    global _libc
    if _libc is None:
        _libc = ctypes.CDLL(None, use_errno=True)
    return _libc


def sched_get(tid):
    """(policy, nice, runtime_ns) of one thread; runtime is the slice in force (the default slice when none was set).  OSError."""
    buf = ctypes.create_string_buffer(SA_BUF)
    if _sys().syscall(315, tid, buf, SA_BUF, 0) < 0:
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e))
    f = struct.unpack(SA_FMT, buf.raw[:SA_VER0])
    return f[1], f[3], f[5]


def sched_set(tid, ns):
    """sched_runtime = ns on one thread (0: the default slice); SCHED_OTHER and the thread's own nice are kept.  OSError."""
    policy, nice, _ = sched_get(tid)
    buf = ctypes.create_string_buffer(struct.pack(SA_FMT, SA_VER0, policy, 0, nice, 0, ns, 0, 0), SA_VER0)
    if _sys().syscall(314, tid, buf, 0) < 0:
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e))


def slice_threads(pid):
    """[(tid, comm)] of QEMU's vCPU and iothread threads, sorted by tid; [] when /proc/<pid>/task is gone."""
    out = []
    try:
        tids = sorted(int(t) for t in os.listdir("/proc/%d/task" % pid))
    except OSError:
        return out
    for tid in tids:
        try:
            comm = open("/proc/%d/task/%d/comm" % (pid, tid)).read().strip()
        except OSError:
            continue
        if SLICE_COMM.fullmatch(comm):
            out.append((tid, comm))
    return out


def slice_complete(threads, want_vcpus, want_iot):
    nv = sum(1 for _, c in threads if c.endswith("/KVM"))
    ni = sum(1 for _, c in threads if c == "IO iot0")
    return nv >= max(want_vcpus, 1) and ni >= (1 if want_iot else 0)


def stop_slice_line(tid, want, got):
    return "PUBBENCH-STOP-SLICE tid=%s want=%s got=%s" % (tid, want, got)


def apply_slice(threads, ns, defaults, getter=sched_get, setter=sched_set):
    """Set sched_runtime = ns on each (tid, comm) and read it back -> (results [(tid, comm, runtime_ns)], stop line or None).
    ns = 0 is the default slice, which reads back as the slice the thread had before the first set (the kernel reports the slice
    in force, never 0): defaults[tid], recorded here on first sight.  The first error or mismatch ends the call with the stop
    line (want = what the read-back had to be)."""
    res = []
    for tid, comm in threads:
        try:
            if tid not in defaults:
                defaults[tid] = getter(tid)[2]
            want = defaults[tid] if ns == 0 else ns
            setter(tid, ns)
            got = getter(tid)[2]
        except OSError as e:
            return res, stop_slice_line(tid, ns, errno.errorcode.get(e.errno, str(e.errno)))
        if got != want:
            return res, stop_slice_line(tid, want, got)
        res.append((tid, comm, got))
    return res, None


def slice_line(res):
    return "PUBBENCH-SLICE " + " ".join("%d:%s:%d" % (t, c.replace(" ", "_"), r) for t, c, r in res)


def cpulist(text):
    out = []
    for part in text.strip().split(","):
        if part:
            a, _, b = part.partition("-")
            out.extend(range(int(a), int(b or a) + 1))
    return out


def node_cpus():
    res = {}
    base = "/sys/devices/system/node"
    for d in sorted(os.listdir(base)):
        if d.startswith("node") and d[4:].isdigit():
            with open(os.path.join(base, d, "cpulist")) as f:
                res[int(d[4:])] = set(cpulist(f.read()))
    return res


class Sampler:
    def __init__(self, log, pidfile, ssd):
        self.log, self.pidfile, self.ssd = log, pidfile, ssd
        self.lock = threading.Lock()
        self.pid = None
        self.next_tick = None
        self.next_dsk = None
        self.nodes = node_cpus()
        self.hz = os.sysconf("SC_CLK_TCK")
        # 
        self.slice_ns = int(os.environ.get("PUBBENCH_SLICE_NS") or 0)
        self.probe_s = int(os.environ.get("PUBBENCH_PROBE_S") or 0)
        self.want_vcpus = int(os.environ.get("PUBBENCH_VCPUS") or 1)
        self.want_iot = os.environ.get("PUBBENCH_AIO") == "native"
        self.slice_started = not (self.slice_ns or self.probe_s)
        self.defaults = {}
        self.sched = []         # probe: [(due monotonic, "block"|"end", part, cond)]
        self.bound = None       # probe: the next due time (a tick within 1 s of it is skipped)
        self.last_t = 0
        self.stopped = False

    def qemu_pid(self):
        if self.pid is None and self.pidfile:
            try:
                p = int(open(self.pidfile).read().split()[0])
                if os.path.isdir("/proc/%d" % p):
                    self.pid = p
            except (OSError, ValueError, IndexError):
                pass
        return self.pid

    def vcpus(self, pid):
        out = []
        try:
            tids = sorted(int(t) for t in os.listdir("/proc/%d/task" % pid))
        except OSError:
            return "none"
        for tid in tids:
            try:
                comm = open("/proc/%d/task/%d/comm" % (pid, tid)).read().strip()
                if not VCPU_COMM.fullmatch(comm):
                    continue
                w = open("/proc/%d/task/%d/schedstat" % (pid, tid)).read().split()
                out.append("%d:%d:%d:%d" % (tid, int(w[0]), int(w[1]), int(w[2])))
            except (OSError, ValueError, IndexError):
                continue
        return ",".join(out) or "none"

    def qio(self, pid):
        try:
            kv = dict(l.split(":", 1) for l in open("/proc/%d/io" % pid) if ":" in l)
            return "%d:%d" % (int(kv["read_bytes"]), int(kv["write_bytes"]))
        except (OSError, ValueError, KeyError):
            return "none"

    def qcpu(self, pid):
        try:
            st = open("/proc/%d/stat" % pid).read()
            w = st[st.rindex(")") + 2:].split()
            return str(int(w[11]) + int(w[12]))
        except (OSError, ValueError, IndexError):
            return "none"

    def dsk(self):
        try:
            for l in open("/proc/diskstats"):
                w = l.split()
                if len(w) >= 14 and w[2] == self.ssd:
                    return self.ssd + ":" + ",".join(str(int(x)) for x in w[3:])
        except (OSError, ValueError):
            pass
        return "none"

    def node_stat(self):
        acc = {k: [0, 0, 0, 0] for k in self.nodes}
        try:
            for l in open("/proc/stat"):
                if not l.startswith("cpu") or l.startswith("cpu "):
                    continue
                w = l.split()
                c = int(w[0][3:])
                f = [int(x) for x in w[1:9]]
                tot = sum(f)
                for k, cs in self.nodes.items():
                    if c in cs:
                        acc[k][0] += tot - f[3] - f[4]
                        acc[k][1] += f[7]
                        acc[k][2] += tot
                        acc[k][3] += f[5] + f[6]        # irq + softirq
        except (OSError, ValueError):
            return "none"
        return ";".join("%d:%d:%d:%d:%d" % (k, v[0], v[1], v[2], v[3]) for k, v in sorted(acc.items()))

    def memavail(self):
        try:
            for l in open("/proc/meminfo"):
                if l.startswith("MemAvailable:"):
                    return l.split()[1]
        except OSError:
            pass
        return "none"

    def line(self, tag):
        pid = self.qemu_pid()
        t = self.last_t = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        if pid is not None and os.path.isdir("/proc/%d" % pid):
            v, q, c = self.vcpus(pid), self.qio(pid), self.qcpu(pid)
        else:
            v = q = c = "none"
        return "PUBBENCH-HOSTV t_ns=%d tag=%s pid=%s vcpu=%s dsk=%s qio=%s qcpu=%s hz=%d memavail_kb=%s nodes=%s\n" % (
            t, tag, pid if pid is not None else "none", v, self.dsk(), q, c, self.hz, self.memavail(), self.node_stat())

    def sample(self, lf, tag, restart=False):
        """one sample into LOG (caller holds self.lock)"""
        lf.write(self.line(tag).encode())
        lf.flush()
        if restart or self.next_tick is None:
            self.next_tick = time.monotonic() + PERIOD_S

    def emit(self, lf, text):
        """one whole line into LOG (caller holds self.lock)"""
        lf.write(text.encode() + b"\n")
        lf.flush()

    def stop_run(self, lf, stop):
        """the slice is not what was asked.  The line, then QEMU of this run (the pid its own pidfile names) is
        stopped, so the guest never reaches phase 1 (caller holds self.lock)."""
        self.emit(lf, stop)
        self.stopped = True
        self.sched = []
        self.bound = None
        pid = self.qemu_pid()
        try:
            if pid is not None and open("/proc/%d/comm" % pid).read().startswith("qemu-system"):
                os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    def startup_slice(self, lf, stop):
        """slice (and the probe's first reading): the threads' names are waited for (at most 10 s), then the slice is set and read
        back.  A probe starts in condition A (the default slice)."""
        pid = self.qemu_pid()
        end = time.monotonic() + 10
        threads = slice_threads(pid)
        while not slice_complete(threads, self.want_vcpus, self.want_iot) and time.monotonic() < end and not stop.is_set():
            time.sleep(0.1)
            threads = slice_threads(pid)
        with self.lock:
            self.slice_started = True
            if not slice_complete(threads, self.want_vcpus, self.want_iot):
                self.stop_run(lf, stop_slice_line("none", "%d vcpu + %d iothread" % (self.want_vcpus, int(self.want_iot)),
                                                  "threads " + ",".join(c.replace(" ", "_") for _, c in threads)))
                return
            res, bad = apply_slice(threads, 0 if self.probe_s else self.slice_ns, self.defaults)
            if bad:
                self.stop_run(lf, bad)
                return
            if self.probe_s:
                self.emit(lf, "PUBBENCH-PROBE-CONF part_s=%d block_s=%g slice_ns=%d" % (self.probe_s, self.probe_s / 4, self.slice_ns))
            self.emit(lf, slice_line(res))

    def switch(self, lf, part, cond):
        """one block boundary: the HOSTV sample (tag probe, the cadence restarts), the slice of this condition set and read back,
        the block line stamped with the sample's clock (caller holds self.lock)"""
        self.sample(lf, "probe", restart=True)
        t = self.last_t
        ns = 0 if cond == "A" else self.slice_ns
        pid = self.qemu_pid()
        res, bad = apply_slice(slice_threads(pid) if pid is not None else [], ns, self.defaults)
        if bad or not res:
            self.stop_run(lf, bad or stop_slice_line("none", ns, "no threads"))
            return
        self.emit(lf, "PUBBENCH-PROBE-BLOCK t_ns=%d part=%s cond=%s" % (t, part, cond))
        self.emit(lf, "PUBBENCH-PROBE-SLICE part=%s cond=%s runtime_ns=%d threads=%d readback=ok" % (part, cond, res[0][2], len(res)))

    def run_due(self, lf):
        """the probe's boundaries that are due (caller holds self.lock)"""
        while self.sched and not self.stopped and time.monotonic() >= self.sched[0][0]:
            _, kind, part, cond = self.sched.pop(0)
            if kind == "block":
                self.switch(lf, part, cond)
            else:
                self.sample(lf, "probe", restart=True)
                self.emit(lf, "PUBBENCH-PROBE-PART-END t_ns=%d part=%s" % (self.last_t, part))
        self.bound = self.sched[0][0] if self.sched else None

    def probe_begin(self, lf, part):
        """the guest's `PUBBENCH-CLK probe.<part>.start`: four blocks A B B A from now (caller holds self.lock)"""
        if not self.probe_s or self.stopped:
            return
        t0, bs = time.monotonic(), self.probe_s / 4
        self.sched = [(t0 + i * bs, "block", part, c) for i, c in enumerate("ABBA")] + [(t0 + 4 * bs, "end", part, None)]
        self.run_due(lf)

    def ticker(self, lf, stop):
        while not stop.is_set():
            if not self.slice_started and self.qemu_pid() is not None:
                self.startup_slice(lf, stop)
            with self.lock:
                self.run_due(lf)
                if self.next_tick is None:
                    if self.qemu_pid() is not None:
                        self.sample(lf, "start")
                elif time.monotonic() >= self.next_tick:
                    if self.bound is None or time.monotonic() < self.bound - 1.0:
                        self.sample(lf, "tick")
                    self.next_tick += PERIOD_S
                if self.next_tick is not None and (self.next_dsk is None or time.monotonic() >= self.next_dsk):
                    lf.write(b"PUBBENCH-DSK5 t_ns=%d dsk=%s\n" % (time.clock_gettime_ns(time.CLOCK_MONOTONIC), self.dsk().encode()))
                    lf.flush()
                    self.next_dsk = (time.monotonic() if self.next_dsk is None else self.next_dsk) + DSK_PERIOD_S
            stop.wait(0.05 if self.probe_s else 0.2)


def main():
    log, clk, pidfile, ssd = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
    s = Sampler(log, pidfile, ssd)
    stop = threading.Event()
    with open(log, "ab") as lf, open(clk, "ab") as cf:
        th = threading.Thread(target=s.ticker, args=(lf, stop), daemon=True)
        th.start()
        carry = b""
        for line in iter(sys.stdin.buffer.readline, b""):
            t = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
            with s.lock:
                lf.write(line)
                lf.flush()
            m = CLK_PAT.search(line)
            if m:
                cf.write(b"PUBBENCH-CLK %s %s %d\n" % (m.group(1), m.group(2), t))
                cf.flush()
                name = m.group(1).decode(errors="replace")
                if name in ("p1.start", "p5.end"):
                    with s.lock:
                        s.sample(lf, name, restart=(name == "p1.start"))
                elif re.fullmatch(r"probe\.(busy|bursts|io)\.start", name):
                    with s.lock:
                        s.probe_begin(lf, name.split(".")[1])
            body = line.rstrip(b"\r\n").replace(b"\r", b"")
            k = KTS.search(body)
            if k:
                carry += body[:k.start()]
                m = None
            else:
                m = STALL_PAT.search(carry + body)
                carry = b""
            if m:
                with s.lock:
                    lf.write(b"PUBBENCH-HOSTSTALL t_ns=%d phase=%s\n" % (t, m.group(1)))
                    lf.flush()
            m = L1_PAT.match(line)
            if m:
                with s.lock:
                    s.sample(lf, "l1." + m.group(1).decode())
        stop.set()
        th.join(5)
        with s.lock:
            s.sample(lf, "end")
    return 0


if __name__ == "__main__":
    sys.exit(main())
