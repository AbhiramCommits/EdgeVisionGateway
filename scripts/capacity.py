#!/usr/bin/env python3
"""Find how many 1 fps cameras one gateway keeps within the latency target.

Usage: capacity.py motion|onnx FRAMES_DIR OUT.json   (Postgres and Redis must be up)
"""

import json
import os
import subprocess
import sys
import time
import urllib.request

DETECTOR, FRAMES, OUT = sys.argv[1:4]
P95_MS, MAX_LOST = 500, 0.01
WORKERS = os.cpu_count()
URL = "http://localhost:18080"
NAMES = {"motion": "motion-v1", "onnx": "onnx-yolov8"}


def get(path):
    with urllib.request.urlopen(URL + path, timeout=5) as r:
        return r.read()


def probe(cameras, seconds):
    env = dict(
        os.environ,
        EVG_DETECTOR=DETECTOR,
        EVG_AUTO_REGISTER="true",
        EVG_HTTP_ADDR=":18080",
        EVG_GRPC_ADDR=":19090",
        EVG_WORKER_COUNT=str(WORKERS),
        EVG_QUEUE_CAPACITY="2048",
    )
    with open("gateway.log", "w") as log:
        gateway = subprocess.Popen(["bin/gateway"], env=env, stdout=log, stderr=log)
    try:
        for _ in range(120):
            try:
                get("/readyz")
                break
            except OSError:
                time.sleep(0.5)
        with open("gateway.log") as log:
            text = log.read()
        # The gateway falls back to motion if the model does not load.
        if NAMES[DETECTOR] not in text or "falling back" in text:
            sys.exit(f"wrong detector is running:\n{text}")
        subprocess.run(
            ["bin/loadgen", "-devices", str(cameras), "-fps-per-device", "1",
             "-duration", f"{seconds}s", "-frames-dir", FRAMES, "-http-addr", URL,
             "-sample-every", "0", "-out", "loadgen.json"],
            check=True, stdout=subprocess.DEVNULL,
        )
        for _ in range(180):
            metrics = json.loads(get("/metrics"))
            if metrics["queue_depth"] == 0:
                break
            time.sleep(1)
        time.sleep(1)
        metrics = json.loads(get("/metrics"))
    finally:
        gateway.terminate()
        gateway.wait(60)
    with open("loadgen.json") as f:
        sent = json.load(f)
    lost = sent["shed"] + sent["errors"] + metrics["detect_errors"]
    row = {
        "cameras": cameras,
        "seconds": seconds,
        "sent": sent["requested"],
        "sent_fps": round(sent["requested"] / sent["elapsed_seconds"], 1),
        "processed": metrics["frames_processed"],
        "lost": lost,
        "p50_ms": round(metrics["latency"]["p50_ms"], 1),
        "p95_ms": round(metrics["latency"]["p95_ms"], 1),
        "p99_ms": round(metrics["latency"]["p99_ms"], 1),
    }
    on_schedule = row["sent_fps"] >= 0.9 * cameras
    row["ok"] = on_schedule and row["p95_ms"] <= P95_MS and lost <= MAX_LOST * row["sent"]
    print(row, flush=True)
    return row


probes, good, bad = [], 0, None
cameras = 8
while bad is None:
    probes.append(probe(cameras, 30))
    if probes[-1]["ok"]:
        good, cameras = cameras, cameras * 2
    else:
        bad = cameras
while bad - good > max(1, good * 0.05):
    middle = (good + bad) // 2
    probes.append(probe(middle, 30))
    good, bad = (middle, bad) if probes[-1]["ok"] else (good, middle)
# Hold the answer for a longer run, stepping down if it does not last.
final = None
while good > 0:
    final = probe(good, 90)
    probes.append(final)
    if final["ok"]:
        break
    good = min(good - 1, int(good * 0.95))

with open(OUT, "w") as f:
    json.dump(
        {
            "detector": NAMES[DETECTOR],
            "target": f"p95 <= {P95_MS} ms from accepted to stored, <= {MAX_LOST:.0%} lost",
            "fps_per_camera": 1,
            "workers": WORKERS,
            "frames_in_pool": len(os.listdir(FRAMES)),
            "cameras_sustained": good,
            "final_run": final,
            "probes": probes,
        },
        f,
        indent=2,
    )
    f.write("\n")
