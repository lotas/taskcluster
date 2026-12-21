"""Sample host counters without touching PostgreSQL. Linux, one disk at a time."""
import argparse
import datetime as dt
import time
from pathlib import Path


def counters(device):
    disk = (Path("/sys/block") / device / "stat").read_text().split()
    cpu = Path("/proc/stat").read_text().splitlines()[0].split()[1:9]
    return time.monotonic(), list(map(int, disk)), list(map(int, cpu))


def sample(device, interval, count):
    prev, disk, cpu = counters(device)
    print("UTC read_MiB/s write_MiB/s busy_pct cpu_iowait_pct io_some10_pct io_full10_pct", flush=True)
    for _ in range(count):
        time.sleep(interval)
        now, d, c = counters(device)
        elapsed = now - prev
        pressure = [line.split()[1].split("=")[1] for line in Path("/proc/pressure/io").read_text().splitlines()]
        print(dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
              round((d[2] - disk[2]) / 2048 / elapsed, 1), round((d[6] - disk[6]) / 2048 / elapsed, 1),
              round((d[9] - disk[9]) / 10 / elapsed, 1),
              round(100 * (c[4] - cpu[4]) / max(1, sum(c) - sum(cpu)), 1), *pressure, flush=True)
        prev, disk, cpu = now, d, c


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", default="nvme0n1")
    parser.add_argument("--interval", type=int, default=30)
    parser.add_argument("--count", type=int, default=120)
    args = parser.parse_args()
    sample(args.device, args.interval, args.count)
