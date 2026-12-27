#!/usr/bin/env python3
"""Download 500 COCO val2017 images and write their boxes for cmd/evalcoco.

Takes the first images by id, whether or not they contain one of the classes.
Images with a crowd region of these classes are skipped, because a crowd has
no box per object. The images are not redistributed with this repository.
"""

import json
import os
import shutil
import sys
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor

BASE = "https://s3.amazonaws.com/images.cocodataset.org"
CLASSES = ["person", "bicycle", "car"]
COUNT = 500

out = sys.argv[1] if len(sys.argv) > 1 else "data/coco"
os.makedirs(f"{out}/images", exist_ok=True)
os.makedirs(f"{out}/load", exist_ok=True)

archive = f"{out}/annotations.zip"
if not os.path.exists(archive):
    urllib.request.urlretrieve(f"{BASE}/annotations/annotations_trainval2017.zip", archive)
with zipfile.ZipFile(archive) as z:
    coco = json.loads(z.read("annotations/instances_val2017.json"))

names = {c["id"]: c["name"] for c in coco["categories"] if c["name"] in CLASSES}
crowded, truth = set(), {}
for a in coco["annotations"]:
    if a["category_id"] not in names:
        continue
    if a["iscrowd"]:
        crowded.add(a["image_id"])
        continue
    x, y, w, h = a["bbox"]
    left, top = round(x), round(y)
    box = {"x": left, "y": top, "w": round(x + w) - left, "h": round(y + h) - top}
    truth.setdefault(a["image_id"], []).append(
        {"label": names[a["category_id"]], "confidence": 1, "box": box}
    )

by_id = sorted(coco["images"], key=lambda im: im["id"])
chosen = [im for im in by_id if im["id"] not in crowded][:COUNT]


def fetch(im):
    path = f"{out}/images/{im['file_name']}"
    if not os.path.exists(path):
        urllib.request.urlretrieve(f"{BASE}/val2017/{im['file_name']}", path)
    # The load test sends one frame size, like a camera does.
    if (im["width"], im["height"]) == (640, 480):
        shutil.copy(path, f"{out}/load/{im['file_name']}")


with ThreadPoolExecutor(8) as pool:
    list(pool.map(fetch, chosen))

images = [{"file": im["file_name"], "truth": truth.get(im["id"], [])} for im in chosen]
with open(f"{out}/truth.json", "w") as f:
    json.dump({"classes": CLASSES, "images": images}, f)
boxes = sum(len(i["truth"]) for i in images)
print(f"{len(images)} images, {boxes} boxes, {len(os.listdir(out + '/load'))} at 640x480")
