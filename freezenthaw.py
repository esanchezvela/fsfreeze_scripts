#!/usr/bin/env python3
# freeze_loop.py - repeated FIFREEZE/FITHAW across mounted filesystems (run as root, lab VM only)
import argparse, atexit, errno, fcntl, os, select, signal, sys, time

FIFREEZE = 0xC0045877   # _IOWR('X', 119, int)
FITHAW   = 0xC0045878   # _IOWR('X', 120, int)
ALLOWED  = {"ext4", "ext3", "xfs", "btrfs"}

STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
FROZEN = []             # (fd, mountpoint) frozen by THIS process, in freeze order
STOP = None             # name of the signal that requested a stop

def on_signal(signum, _frame):
    # Never raise here: an exception could land between FIFREEZE and FITHAW.
    # Just flag the request; the loop thaws and exits at a safe point.
    global STOP
    STOP = signal.Signals(signum).name

def thaw_all(errs=None):
    """Thaw everything this process froze, in reverse order. Safe to call repeatedly."""
    while FROZEN:
        fd, m = FROZEN.pop()
        try:
            fcntl.ioctl(fd, FITHAW, 0)
        except OSError as e:
            if e.errno != errno.EINVAL and errs is not None:   # EINVAL = already thawed
                errs.append(f"thaw {m}: {e.strerror}")

def get_mounts(skip):
    seen, out = set(), []
    with open("/proc/self/mountinfo") as f:
        for line in f:
            left, right = line.split(" - ", 1)
            l, r = left.split(), right.split()
            dev, mnt, fstype = l[2], l[4].encode().decode("unicode_escape"), r[0]
            if fstype not in ALLOWED or mnt in skip or dev in seen:
                continue
            seen.add(dev)
            out.append(mnt)
    return out

def watchdog(fds, rpipe, timeout):
    # Ctrl-C / Ctrl-Z go to the whole process group: the watchdog must survive them.
    for s in STOP_SIGNALS + (signal.SIGTSTP,):
        signal.signal(s, signal.SIG_IGN)
    ready, _, _ = select.select([rpipe], [], [], timeout)
    if not ready or os.read(rpipe, 1) != b"k":          # timeout, or parent died (pipe EOF)
        for fd in reversed(fds):
            try: fcntl.ioctl(fd, FITHAW, 0)
            except OSError: pass
        os.write(2, b"WATCHDOG: forced thaw\n")
    os._exit(0)

def hold(seconds):
    """Sleep, but return early if a stop signal arrives."""
    end = time.monotonic() + seconds
    while STOP is None:
        left = end - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(left, 0.05))

def main():
    p = argparse.ArgumentParser()
    p.add_argument("-n", "--iterations", type=int, default=100)
    p.add_argument("--hold-ms", type=int, default=500, help="time frozen (simulated snapshot)")
    p.add_argument("--gap-ms", type=int, default=1000, help="time thawed between cycles")
    p.add_argument("--timeout", type=float, default=30.0, help="watchdog forced-thaw seconds")
    p.add_argument("--skip", nargs="*", default=[], help="mount points to skip")
    p.add_argument("--log", default="/dev/shm/freeze_loop.log")
    a = p.parse_args()

    # Install handlers BEFORE anything is frozen.
    for s in STOP_SIGNALS:
        signal.signal(s, on_signal)
    signal.signal(signal.SIGTSTP, signal.SIG_IGN)   # Ctrl-Z while frozen would stop us AND the watchdog
    atexit.register(thaw_all)                        # last-resort net for unexpected exceptions

    mnts = get_mounts(set(a.skip))
    fds = [os.open(m, os.O_RDONLY | os.O_DIRECTORY) for m in mnts]   # open BEFORE any freeze
    print("Targets:", mnts, flush=True)

    with open(a.log, "a") as log:
        for i in range(1, a.iterations + 1):
            if STOP:
                break
            r, w = os.pipe()
            pid = os.fork()
            if pid == 0:
                os.close(w); watchdog(fds, r, a.timeout)
            os.close(r)

            errs = []
            t0 = t1 = t2 = time.monotonic()
            try:
                for fd, m in zip(fds, mnts):
                    if STOP:
                        break                           # stop requested mid-freeze: go thaw now
                    try:
                        fcntl.ioctl(fd, FIFREEZE, 0)
                        FROZEN.append((fd, m))
                    except OSError as e:
                        errs.append(f"freeze {m}: {e.strerror}")
                t1 = time.monotonic()
                hold(a.hold_ms / 1000)
            finally:
                t2 = time.monotonic()
                n_frozen = len(FROZEN)
                thaw_all(errs)                          # always runs: normal, signal or exception
                t3 = time.monotonic()
                try:
                    os.write(w, b"k")                   # tell watchdog we thawed
                except BrokenPipeError:
                    pass
                os.close(w)
                os.waitpid(pid, 0)

            # all output happens only after thaw
            rec = (f"{time.strftime('%F %T')} iter={i} frozen={n_frozen}/{len(fds)} "
                   f"freeze_ms={(t1-t0)*1000:.1f} held_ms={(t2-t1)*1000:.1f} "
                   f"thaw_ms={(t3-t2)*1000:.1f} errs={errs}")
            print(rec, flush=True); log.write(rec + "\n"); log.flush()
            hold(a.gap_ms / 1000)

    if STOP:
        print(f"Stopped by {STOP}; all filesystems frozen by this run were thawed.", flush=True)

if __name__ == "__main__":
    if os.geteuid() != 0:
        sys.exit("run as root")
    main()
