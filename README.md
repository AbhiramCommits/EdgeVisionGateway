# EdgeVisionGateway

EdgeVisionGateway is a Go service that takes in frames from a fleet of cameras, detects objects in them and stores the results.
It keeps recent detections in Redis and all of them in PostgreSQL, and answers queries over REST and gRPC.
When too many frames arrive, it refuses some with `429` instead of falling behind.

I ran the real-image tests on a GitHub Actions machine (4 vCPUs, AMD EPYC 7763) and everything else on my M3 MacBook Air (8 cores, 16 GB).

## Accuracy on real photos

I scored both detectors on the same 500 COCO val2017 photos, using three classes: person, bicycle and car.

| Detector | Precision | Recall | mAP@0.5 | Objects found |
|---|---:|---:|---:|---:|
| YOLOv8n through ONNX Runtime | 82% | 66% | 0.62 | 676 of 1,026 |
| Pure-Go motion detector | 4% | 0.1% | 0.00 | 1 of 1,026 |

YOLOv8n by class:

| Class | Objects | Precision | Recall | AP@0.5 |
|---|---:|---:|---:|---:|
| Person | 851 | 83% | 69% | 0.77 |
| Car | 142 | 76% | 55% | 0.62 |
| Bicycle | 33 | 77% | 30% | 0.49 |

Precision and recall count boxes scoring at least 0.25. AP counts boxes down to 0.01.

The motion detector looks for changes against a learned background, and unrelated photos have none. It also
starts over whenever the photo size changes. Ignoring labels doesn't help: it still finds only 2 objects.
It needs a fixed camera, which these photos don't test.

## Cameras per gateway

Each camera sends one real 640x480 JPEG a second. I looked for the most cameras one gateway can serve
with 95% of frames stored within 500 ms and at most 1% lost, then held that load for 90 seconds.

| Detector | Cameras | p50 | p95 | p99 | Lost |
|---|---:|---:|---:|---:|---:|
| YOLOv8n through ONNX Runtime | **16** | 217 ms | 480 ms | 664 ms | 0 of 1,418 |
| Pure-Go motion detector | **108** | 73 ms | 316 ms | 435 ms | 0 of 9,513 |

YOLOv8n takes 121 ms a frame on one thread, so it supports about a seventh of the cameras. One more camera
already missed the target. The gateway, load generator, PostgreSQL and Redis share the 4 vCPUs.

Files: [`docs/results/real-images`](docs/results/real-images).

## Overload test with generated frames

This tests the queue and storage, not detection. It uses drawn rectangles and the motion detector on my MacBook:

| Load | Offered | Processed | Refused | p95 |
|---|---:|---:|---:|---:|
| 500 cameras at 2 fps | 969 fps | 938 fps | 3.3% | 2.2 s |
| 2,000 cameras at 1 fps | 1,918 fps | 924 fps | 51.8% | 2.8 s |
| The same with a 5x burst | 3,503 fps | 747 fps | 78.7% | 5.1 s |

The queue never grew past its limit of 2,048 frames. Eight workers was the best setting, at 1,008 fps.
The motion detector finds every rectangle, which only shows that the pipeline works.
Details: [benchmark](docs/results/benchmark.md) and [noise sweep](docs/results/vision_eval_sweep.md).

## How it works

```text
                    simulated fleet (cmd/loadgen)
                      │  REST :8080              │  gRPC :9090
                      ▼                          ▼
              ┌────────────────────────────────────────┐
              │ per-device auth: HMAC token, registry  │
              │ lookup, negative-result LRU            │
              └───────────────────┬────────────────────┘
                                  │
                                  ▼
              ┌────────────────────────────────────────┐
              │ bounded queue (capacity 2048)          │
              │ shed threshold 85%; low-priority first │──► 429 / ResourceExhausted
              └───────────────────┬────────────────────┘    + Retry-After
                                  │
                                  ▼
              ┌────────────────────────────────────────┐
              │ worker pool, one detector per worker   │
              │ JPEG/PNG → gray → background → diff →  │
              │ morphology → connected components →NMS │
              └───────┬───────────────────────┬────────┘
                      │ batched COPY          │ latest frame
                      ▼                       ▼
        ┌──────────────────────────┐   ┌──────────────────────┐
        │ PostgreSQL 16            │   │ Redis 7 hot cache    │
        │ detections partitioned   │   │ det:{device}:latest  │
        │ by UTC day, per-partition│   │ + device registry    │
        │ (device,time)/(label,time)│  │ + liveness sorted set│
        └────────────┬─────────────┘   └──────────┬───────────┘
                     └────────────┬────────────────┘
                                  ▼
                    query API: GET /v1/devices/{id}/detections
                               GET /v1/detections
                    response includes source: "cache" | "db"
                                  │
                    /metrics (JSON) + /metrics/prometheus
                                  │
                     HPA on evg_queue_depth (CPU fallback)
```

- **Bounded queue.** At 85% full, the gateway first refuses frames from cameras that just produced a detection. When full, it refuses everyone.
- **Daily partitions.** Detections are split by UTC day, so queries read only the days they need and old days can be dropped quickly.
- **Redis** holds the newest detections per camera and the device list, so most frames don't need a database lookup to authenticate.
- **Scaling on queue depth.** The Kubernetes autoscaler watches the queue, which grows before latency gets bad.

## How to run

You need Go 1.23+, Docker and `make`.

```sh
docker compose up -d
make build
EVG_AUTO_REGISTER=true ./bin/gateway   # auto-register is for local use only
```

Send two frames and read the detections back:

```sh
TOKEN=$(go run ./cmd/tokengen -device cam-1)
NOW=$(date -u +%Y-%m-%dT%H:%M:%SZ)

curl -s -X POST http://localhost:8080/v1/frames \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: image/jpeg" \
  -H "X-Device-ID: cam-1" -H "X-Frame-ID: demo-frame-0" \
  -H "X-Captured-At: $NOW" --data-binary @testdata/demo-empty.jpg
# {"frame_id":"demo-frame-0","queue_depth":0,"status":"queued"}

curl -s -X POST http://localhost:8080/v1/frames \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: image/jpeg" \
  -H "X-Device-ID: cam-1" -H "X-Frame-ID: demo-frame-1" \
  -H "X-Captured-At: $NOW" --data-binary @testdata/demo-objects.jpg
# {"frame_id":"demo-frame-1","queue_depth":0,"status":"queued"}

FROM=$(date -u -v-2M +%Y-%m-%dT%H:%M:%SZ)   # GNU date: date -u -d '2 minutes ago' +%Y-%m-%dT%H:%M:%SZ
TO=$(date -u -v+1M +%Y-%m-%dT%H:%M:%SZ)
sleep 0.5   # let the worker persist + populate the cache
curl -s "http://localhost:8080/v1/devices/cam-1/detections?from=$FROM&to=$TO" \
  -H "Authorization: Bearer $TOKEN"
```

Tests and measurements:

```sh
make test               # no services needed
make test-integration   # needs PostgreSQL and Redis
make eval               # generated frames
make bench              # overload test, about 10 minutes
```

To use YOLOv8n, build with `-tags onnx` and follow [`docs/VISION.md`](docs/VISION.md). The
[`real-images`](.github/workflows/real-images.yml) workflow repeats the real-image results. The photos and model are
not in this repository, and YOLOv8n has its own AGPL-3.0 licence.

## Validated and not validated

Validated: both detectors on real photos, capacity with real JPEGs, refusal under overload, and storage against real PostgreSQL and Redis.

Not validated:

- Video from real cameras. COCO photos are not camera footage.
- The motion detector on a real fixed camera.
- Running on a Kubernetes cluster. The manifests and Terraform only pass their own checks.

## Limitations

- Each worker keeps one motion background, but any worker can get any camera's frames. With many different scenes, the motion detector mixes them up.
- If the ONNX model can't load, the gateway logs a warning and uses the motion detector.
- 33 bicycles is a small sample, so that row is uncertain.
- Repeated frame ids are stored twice, and old partitions are not dropped automatically.
- PostgreSQL runs with `synchronous_commit=off`, so a crash can lose the last moments of detections.
- There is no TLS, and device tokens don't expire.

## What I learned

- TODO
- TODO
- TODO

More: [API](docs/API.md), [deployment](docs/DEPLOY.md), [vision pipeline](docs/VISION.md), [environment](docs/ENVIRONMENT.md).
