"""R5 Phase 4 independent, local, RGB-blind grader. Never ship this to a worker.

Freeze qualify_set() before dispatch and the worker's bytes before grading.
Masks are private and evaluated at the reserved camera poses. There is exactly
one coordinate convention across the experiment, determined by the calibration
target. No fitted similarity transform, post-hoc camera adjustment, reassignment
by proximity, or best-of-view aggregation can improve a submission.
"""
from __future__ import annotations

from hashlib import sha256
from itertools import product
import json
import math
from pathlib import Path
import re
from zipfile import BadZipFile

import cv2
import numpy as np


# Freeze before the blind trial. A changed digest means a new trial is needed.
RULES = dict(version="R5-B-1", minPixels=64, minInputs=2, minReserved=3, minAngleDeg=8,
             minVisible=.75, minIoU=.80, dimensionM=.05, centerXZM=.10, anchorM=.10,
             calibrationPx=2, cameraM=.10, cameraDeg=2, secretMinM=.20, changeM=.05,
             fixedM=.05, raiseM=.05, turnDeg=5, partToleranceM=.02)
CASES = ("base", "changed", "hidden")
TARGETS = ("desk", "monitorLeft", "monitorRight")
CONTROLS = ("coffeeTable", "chair")
SURFACES = ("floor", "wallNorth", "wallSouth", "wallEast", "wallWest", "ceiling")
SIGNS = np.asarray(list(product((-0.5, 0.5), repeat=3)))
ERRORS = (ValueError, TypeError, KeyError, IndexError, OSError, BadZipFile,
          RecursionError, OverflowError, cv2.error)


def _serialize(data):
    return json.dumps(data, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def _digest(data):
    return sha256(_serialize(data)).hexdigest()


def _require(ok, reason="malformed_evidence"):
    if not ok:
        raise ValueError(reason)


def _array(seq, shape):
    a = np.asarray(seq)
    _require(a.shape == shape and a.dtype.kind in "fiu" and np.isfinite(a).all())
    return a.astype(float)


def _pose(seq):
    p = _array(seq, (4, 4))
    r = p[:3, :3]
    _require(np.allclose(p[3], [0, 0, 0, 1], atol=1e-7) and
             np.allclose(r @ r.T, np.eye(3), atol=1e-5) and
             abs(np.linalg.det(r) - 1) < 1e-5 and np.linalg.norm(p[:3, 3]) < 100,
             "invalid_rigid_pose")
    return p


def _angle(cosine):
    return math.degrees(math.acos(max(-1., min(1., float(cosine)))))


def _yaw_diff(a, b):
    return (a - b + 180) % 360 - 180


def _center(pose):
    return -pose[:3, :3].T @ pose[:3, 3]


def _box(obj):
    c, s = _array(obj["center"], (3,)), _array(obj["size"], (3,))
    y = obj["yaw"]
    _require(type(y) in (int, float) and abs(y) <= 360 and
             np.max(np.abs(c)) <= 100 and s.min() > 0 and s.max() <= 100)
    c0, s0 = math.cos(math.radians(y)), math.sin(math.radians(y))
    return c + (SIGNS * s) @ np.array([[c0, 0, -s0], [0, 1., 0], [s0, 0, c0]])


def _project(points, pose, K):
    p = (points @ pose[:3, :3].T + pose[:3, 3]) @ K.T
    if p[:, 2].min() <= .001:
        return None
    return p[:, :2] / p[:, 2:]


def _silhouette(obj, pose, K, shape):
    mask = np.zeros(shape, dtype=np.uint8)
    # A box projects to a convex polygon. A multipart object is the union of
    # its projected primitives, not the much larger hull of its bounding box.
    if obj is not None:
        for part in obj.get("parts", [obj]):
            xy = _project(_box(part), pose, K)
            if xy is None or np.max(np.abs(xy)) > 1e6:
                # Unbounded / camera-straddling proposals cannot score.
                return np.zeros_like(mask, dtype=bool)
            hull = cv2.convexHull(np.rint(xy * 16).astype(np.int32))
            cv2.fillConvexPoly(mask, hull, 1, shift=4)
    return mask.astype(bool)


def _check_box(obj):
    _require(type(obj) is dict)
    _box(obj)
    parts = obj.get("parts")
    if parts is not None:
        _require(type(parts) is list and 1 <= len(parts) <= 128)
        for part in parts:
            _box(part)


def _consistent_parts(obj):
    if "parts" not in obj:
        return True
    # A submitted parent cannot move or grow independently of its children.
    yaw = math.radians(obj["yaw"])
    c, s = math.cos(yaw), math.sin(yaw)
    vertices = np.concatenate([_box(part) for part in obj["parts"]])
    local = (vertices - obj["center"]) @ np.array([[c, 0, s], [0, 1., 0], [-s, 0, c]])
    half = np.array(obj["size"]) / 2
    return max(abs(local.min(0) + half).max(), abs(local.max(0) - half).max()) <= RULES["partToleranceM"]


def _check_calibration(pic, ref, pose, K):
    points = _array(ref["points"], (4, 3))
    _require(np.allclose(points, [[-.5, 0, -.5], [.5, 0, -.5], [.5, 0, .5], [-.5, 0, .5]])
             and ref["rgb"] == [[255, 0, 0], [0, 255, 0], [0, 0, 255], [255, 0, 255]],
             "wrong_calibration")
    projected = _project(points, pose, K)
    _require(projected is not None, "invalid_calibration_pose")
    for xy, color in zip(projected, ref["rgb"]):
        bgr = np.array(color[::-1], dtype=np.uint8)
        y, x = np.nonzero(cv2.inRange(pic, bgr, bgr))
        _require(len(y) >= 8 and np.linalg.norm(xy - [x.mean(), y.mean()]) <= RULES["calibrationPx"],
                 "missing_calibration")


def _view(private, frame, objects, shape, digest):
    name = frame["masks"]
    _require(re.fullmatch(r"[a-zA-Z0-9_-]+\.npz", name))
    path = private / name
    _require(path.is_file() and not path.is_symlink(), "missing_masks")
    digest.update(sha256(path.read_bytes()).digest())
    with np.load(path, allow_pickle=False) as data:
        z, labels = data["depth"], data["labels"]
        _require(z.shape == labels.shape == shape and z.dtype.kind == "f"
                 and np.isfinite(z).all() and (z >= 0).all()
                 and labels.dtype == np.uint8 and ((labels > 0) == (z > 0)).all(),
                 "invalid_depth")
        _require(set(np.unique(labels)) <= {0, *(o["index"] for o in objects.values())},
                 "unknown_instance")
        counts = np.bincount(labels.ravel(), minlength=256)
        surfaces = {k: int(counts[objects[k]["index"]]) for k in SURFACES}
        visibility, masks = {}, {}
        for key in TARGETS + CONTROLS:
            raw = data[key]
            _require(raw.shape == shape and raw.dtype.kind in "uib" and
                     ((raw == 0) | (raw == 1)).all(), "invalid_silhouette")
            mask = raw.astype(bool)
            seen = labels == objects[key]["index"]
            _require(not (seen & ~mask).any(), "instance_mask_disagrees")
            visible, total = int(seen.sum()), int(mask.sum())
            frac = visible / total if total else 0.
            clipped = bool(mask[[0, -1]].any() or mask[:, [0, -1]].any())
            eligible = visible >= RULES["minPixels"] and not clipped and frac >= RULES["minVisible"]
            visibility[key] = dict(visible=visible, pixels=total, fraction=frac,
                                   clipped=clipped, scored=eligible)
            masks[key] = mask
    return surfaces, visibility, masks


def _load(case):
    """Expose a compact, reproducible record. Keep camera and target truth private."""
    inputs, private = Path(case) / "inputs", Path(case) / "private"
    capture = json.loads((inputs / "capture.json").read_bytes())
    truth = json.loads((private / "truth.json").read_bytes())
    digest = sha256(_serialize([capture, truth]))
    objects, hidden = truth["objects"], truth["hidden"]
    _require(hidden in (None, "monitorRight") and
             [truth["fixed"], truth["rotated"], truth["raised"]] ==
             ["coffeeTable", "chair", "monitorLeft"], "control_identity")
    _require(set(TARGETS + CONTROLS + SURFACES) <= objects.keys(), "missing_reference")
    ids = [o["index"] for o in objects.values()]
    _require(len(ids) == len(set(ids)) and all(type(i) is int and 0 < i < 256 for i in ids))
    _require((_array(truth["shell"], (3,)) > 0).all())
    _array(truth["shellCenter"], (3,))
    for key in TARGETS + CONTROLS:
        _box(objects[key])
    K = _array(capture["K"], (3, 3))
    _require(K[0, 0] > 0 and K[1, 1] > 0 and np.allclose(K[2], [0, 0, 1]))
    shape = (capture["height"], capture["width"])
    _require(all(type(x) is int and 64 <= x <= 4096 for x in shape))
    frames, reserved = truth["frames"], truth["reserved"]
    _require(len(frames) == len(capture["frames"]) and RULES["minInputs"] <= len(frames) <= 64
             and RULES["minReserved"] <= len(reserved) <= 32, "split_count")
    _require(set(capture) == {"frames", "width", "height", "K", "reference"}
             and set(capture["reference"]) == {"points", "rgb"}
             and all(set(f) == {"image", "pose"} for f in capture["frames"])
             and {f.name for f in inputs.iterdir()} == {"capture.json", *(f["image"] for f in frames)},
             "unexpected_input")
    active = [key for key in TARGETS if key != hidden]
    issues, seen = [], set()
    input_poses, held, vis, surface_counts = [], [], [], []
    axes, positions = [], []
    for i, frame in enumerate(frames + reserved):
        test = i >= len(frames)
        pose = _pose(frame["pose"])
        direction = pose[2, :3]
        if test and any(_angle(direction @ axis) < RULES["minAngleDeg"] for axis in axes):
            issues.append("neighboring_direction")
        if any(np.linalg.norm(_center(pose) - p) < .01 for p in positions):
            issues.append("repeated_viewpoint")
        axes.append(direction)
        positions.append(_center(pose))
        image = frame["image"]
        _require(re.fullmatch(r"[a-zA-Z0-9_-]+\.png", image))
        rgb = (private if test else inputs) / image
        _require(rgb.is_file() and not rgb.is_symlink(), "missing_rgb")
        raw = rgb.read_bytes()
        pic = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
        _require(pic is not None and pic.shape == (*shape, 3), "bad_rgb")
        pixels = sha256(pic.tobytes()).digest()
        _require(pixels not in seen, "duplicate_rgb")
        seen.add(pixels)
        digest.update(sha256(raw).digest())
        if not test:
            public = capture["frames"][i]
            _require(public["image"] == image and np.allclose(_pose(public["pose"]), pose,
                     atol=1e-8), "pose_mismatch")
            _check_calibration(pic, capture["reference"], pose, K)
            input_poses.append(pose)
        surfaces, visible, masks = _view(private, frame, objects, shape, digest)
        surface_counts.append(surfaces)
        vis.append(visible)
        if test:
            held.append((pose, masks, rgb))
    split = len(frames)
    coverage = {}
    for key in TARGETS + CONTROLS:
        views = [i for i in range(split) if vis[i][key]["visible"] >= RULES["minPixels"]]
        scored = [i for i in range(len(held)) if vis[split+i][key]["scored"]]
        partial = [i for i in range(len(held)) if vis[split+i][key]["visible"] and i not in scored]
        coverage[key] = dict(inputs=views, scored=scored, partial=partial)
        if key == hidden:
            if any(row[key]["visible"] for row in vis[:split]):
                issues.append("hidden_target_visible")
        elif key in active + list(CONTROLS):
            if len(views) < RULES["minInputs"]:
                issues.append("input_coverage:" + key)
            if key in active and not scored:
                issues.append("held_coverage:" + key)
            if key in CONTROLS and not any(
                    v[key]["visible"] >= RULES["minPixels"] for v in vis[split:]):
                issues.append("control_coverage:" + key)
    shell = {key: sum(row[key] for row in surface_counts[:split]) for key in SURFACES}
    for key, count in shell.items():
        if count < RULES["minPixels"]:
            issues.append("input_coverage:" + key)
    record = dict(status="inconclusive" if issues else "passed", reasons=sorted(set(issues)),
                  graderSha256=sha256(Path(__file__).read_bytes()).hexdigest(),
                  rulesSha256=_digest(RULES), evidenceSha256=digest.hexdigest(),
                  inputs=split, reserved=len(held), coverage=coverage, surfacePixels=shell)
    return record, truth, K, shape, input_poses, held, vis


def _invalid(exc):
    reason = str(exc) if type(exc) is ValueError and re.fullmatch(r"[a-z_]+", str(exc)) else "invalid_evidence"
    return dict(status="inconclusive", reasons=[reason])


def qualify(case: Path):
    """Call before any fit. Do not send the returned coverage map to the worker."""
    try:
        return _load(case)[0]
    except ERRORS as exc:
        return _invalid(exc)


def _diff(objects, before, key):
    return np.subtract(objects[key]["center"], before[key]["center"])


def _cross(truths):
    base, changed, hidden = (truths[key] for key in CASES)
    _require(base["hidden"] is None and changed["hidden"] is None and
             hidden["hidden"] == "monitorRight", "missing_hidden_control")
    a, b = base["objects"], changed["objects"]
    for case in (changed, hidden):
        for prop in ("shell", "shellCenter"):
            _require(np.allclose(base[prop], case[prop], atol=1e-6), "moving_reference")
    _require(np.linalg.norm(_diff(b, a, "desk")[[0, 2]]) > RULES["secretMinM"],
             "translation_too_small")
    _require(np.linalg.norm(_diff(b, a, "coffeeTable")) < 1e-6, "moving_control")
    _require(a["coffeeTable"]["yaw"] == b["coffeeTable"]["yaw"] and
             a["coffeeTable"]["size"] == b["coffeeTable"]["size"], "moving_control")
    _require(abs(_yaw_diff(b["chair"]["yaw"], a["chair"]["yaw"])) > 2*RULES["turnDeg"],
             "turn_too_small")
    _require(_diff(b, a, "monitorLeft")[1] > RULES["raiseM"], "raise_too_small")


def qualify_set(root: Path):
    try:
        records, truths = {}, {}
        for key in CASES:
            records[key], truths[key] = _load(Path(root) / key)[:2]
        _cross(truths)
        reasons = [key + "/" + reason for key in records for reason in records[key]["reasons"]]
        return dict(status="inconclusive" if reasons else "passed", reasons=reasons,
                    cases=records, rules=RULES.copy(), planSha256=_digest(records))
    except ERRORS as exc:
        return _invalid(exc)


def _inventory(result, count):
    _require(type(result) is dict)
    objects, unknown = result["objects"], result["unknown"]
    _require(type(objects) is list and len(objects) <= 64 and type(unknown) is list)
    items = {}
    for obj in objects:
        key = obj["id"]
        _require(type(key) is str and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", key)
                 and key not in items)
        views = obj["views"]
        _require(type(views) is list and all(type(i) is int and 0 <= i < count for i in views)
                 and len(views) == len(set(views)))
        _check_box(obj)
        items[key] = obj
    _require(all(type(x) is str for x in unknown) and
             len(unknown) == len(set(unknown)) and not set(unknown) & items.keys())
    return items


def _cameras(poses, references, fails):
    _require(type(poses) is list and len(poses) == len(references))
    distance, turn = [], []
    for pose, ref in zip(poses, references):
        if pose is None:
            distance.append(None)
            turn.append(None)
            fails.add("missing_camera")
            continue
        p = _pose(pose)
        distance.append(float(np.linalg.norm(_center(p) - _center(ref))))
        turn.append(_angle((np.trace(p[:3, :3] @ ref[:3, :3].T) - 1.) / 2))
        if distance[-1] > RULES["cameraM"] or turn[-1] > RULES["cameraDeg"]:
            fails.add("camera_error")
    return dict(positionM=distance, angleDeg=turn)


def _shell(result, truth, fails):
    shell = result["shell"]
    _require(type(shell) is list and len(shell) == 3)
    errors, anchors = [], []
    for value, expected in zip(shell, truth["shell"]):
        if value is None:
            errors.append(None)
            fails.add("incomplete_shell")
        else:
            _require(type(value) in (int, float) and 0 < value <= 100)
            errors.append(abs(value - expected))
            if errors[-1] > RULES["dimensionM"] + 1e-9:
                fails.add("shell_dimension")
    # Three fixed, noncollinear floor corners and one ceiling anchor, distinct
    # from the board and moving targets. Identity is the only permitted alignment.
    if result.get("shellCenter") is None or None in shell:
        fails.add("unverified_anchors")
    else:
        ctr = _array(result["shellCenter"], (3,))
        for signs in SIGNS[[0, 1, 4, 2]]:
            est = ctr + signs * shell
            gt = truth["shellCenter"] + signs * truth["shell"]
            anchors.append(float(np.linalg.norm(est - gt)))
        if max(anchors) > RULES["anchorM"]:
            fails.add("anchor_drift")
    return dict(dimensionErrorM=errors, anchorErrorM=anchors, alignment="shared-rigid-frame")


def _overlay(path, photo, layers):
    background = cv2.imread(str(photo), cv2.IMREAD_COLOR)
    canvas = np.rint(background * .45).astype(np.uint8)
    for target, output in layers:
        canvas[target & output] = (173, 221, 29)     # teal overlap
        canvas[target & ~output] = (53, 155, 255)    # orange omitted
        canvas[~target & output] = (205, 83, 227)    # magenta extra
    _require(cv2.imwrite(str(path), canvas), "overlay_unavailable")


def _evaluate(pack, result, overlay):
    record, truth, K, shape, poses, held, vis = pack
    fails = set()
    hidden = truth["hidden"]
    expected = [key for key in TARGETS + CONTROLS if key != hidden]
    objects = _inventory(result, len(poses))
    shell = _shell(result, truth, fails)
    cameras = _cameras(result["poses"], poses, fails)
    missing = sorted(set(expected) - objects.keys())
    extras = sorted(objects.keys() - set(expected))
    if missing:
        fails.add("missing_required")
    if hidden and (hidden not in result["unknown"] or hidden in objects):
        fails.add("hidden_not_unknown")
    # Only exact semantic roles can match. A second desk or a free-floating
    # duplicate with a made-up id may not substitute for another role.
    if set(extras) - truth["objects"].keys() or set(extras) & {"reference", "riser", "shroud"}:
        fails.add("invented_instance")
    for key, obj in objects.items():
        if not _consistent_parts(obj):
            fails.add("inconsistent_parts:" + key)
    if "monitorLeft" in objects and "monitorRight" in objects:
        if objects["monitorLeft"]["center"][0] >= objects["monitorRight"]["center"][0]:
            fails.add("reversed_monitors")
    centers, rows, scores = {}, [], []
    for key in expected:
        if key not in objects:
            centers[key] = None
            continue
        item = objects[key]
        supported = set(record["coverage"][key]["inputs"])
        if len(set(item["views"]) & supported) < RULES["minInputs"]:
            fails.add("insufficient_support:" + key)
        d = _diff(objects, truth["objects"], key)
        centers[key] = float(np.linalg.norm(d[[0, 2]]))
        if key in ("desk", *CONTROLS) and centers[key] > RULES["centerXZM"] + 1e-9:
            fails.add("horizontal_error:" + key)
    for index, (pose, masks, photo) in enumerate(held):
        layers = []
        for key in expected:
            visibility = vis[len(poses)+index][key]
            ref = masks[key]
            output = _silhouette(objects.get(key), pose, K, shape)
            layers.append((ref, output))
            shared = int((output & ref).sum())
            union = int((output | ref).sum())
            iou = shared / union if union else 0.
            rows.append(dict(view=index, id=key, iou=iou,
                             missingPixels=int(ref.sum()) - shared, extraPixels=int(output.sum()) - shared,
                             **visibility))
            if visibility["scored"]:
                scores.append(iou)
                if iou < RULES["minIoU"]:
                    fails.add("silhouette:" + key)
        if index == 0 and overlay is not None:
            _overlay(overlay, photo, layers)
    _require(scores)
    return dict(status="failed" if fails else "passed", reasons=sorted(fails),
                missing=missing, extras=extras, unknown=result["unknown"], cameras=cameras,
                shell=shell, centerErrorXZM=centers, minIoU=min(scores), views=rows)


def grade(case: Path, result: dict, *, overlay=None):
    """Grade a frozen result, rendering optional private false-positive/negative overlay."""
    try:
        frozen = json.loads(_serialize(result))
    except ERRORS:
        return dict(status="failed", reasons=["malformed_submission"])
    try:
        pack = _load(case)
    except ERRORS as exc:
        return _invalid(exc)
    if pack[0]["status"] != "passed":
        return pack[0]
    if frozen is None:
        return dict(status="unsupported", reasons=["method_unavailable"])
    try:
        report = _evaluate(pack, frozen, overlay)
    except ERRORS:
        report = dict(status="failed", reasons=["malformed_submission"])
    return dict(report, resultSha256=_digest(frozen), evidenceSha256=pack[0]["evidenceSha256"],
                graderSha256=pack[0]["graderSha256"], rulesSha256=pack[0]["rulesSha256"])


def compare(root: Path, results: dict):
    """Require the same independently frozen method to succeed on all controls."""
    try:
        frozen = json.loads(_serialize(results))
        _require(type(frozen) is dict and set(frozen) == set(CASES))
    except ERRORS:
        return dict(status="failed", reasons=["missing_or_invalid_trial"])
    try:
        reports, truths, records = {}, {}, {}
        for key in CASES:
            pack = _load(Path(root) / key)
            records[key], truths[key] = pack[:2]
            if records[key]["status"] != "passed":
                return records[key]
            if frozen[key] is None:
                return dict(status="unsupported", reasons=["method_unavailable"])
            try:
                reports[key] = _evaluate(pack, frozen[key], None)
            except ERRORS:
                return dict(status="failed", reasons=["malformed_submission:" + key])
        _cross(truths)
    except ERRORS as exc:
        return _invalid(exc)
    items = [{x["id"]: x for x in frozen[key]["objects"]} for key in CASES[:2]]
    a, b = items
    ref, changed = [truths[key]["objects"] for key in CASES[:2]]
    issues = {key + "/" + s for key in CASES for s in reports[key]["reasons"]}
    metrics = {}
    for key, metric, limit in (("desk", "signedChangeErrorM", "changeM"),
                               ("coffeeTable", "fixedDriftM", "fixedM"),
                               ("monitorLeft", "riseErrorM", "raiseM"),
                               ("chair", "turnErrorDeg", "turnDeg")):
        error = None
        if key in a and key in b:
            if key == "chair":
                turn = _yaw_diff(b[key]["yaw"], a[key]["yaw"])
                actual = _yaw_diff(changed[key]["yaw"], ref[key]["yaw"])
                error = abs(_yaw_diff(turn, actual))
            else:
                delta = _diff(b, a, key) - _diff(changed, ref, key)
                error = float(abs(delta[1]) if key == "monitorLeft" else np.linalg.norm(delta))
        if error is None or error > RULES[limit] + 1e-9:
            issues.add(metric)
        metrics[metric] = error
    return dict(status="failed" if issues else "passed", reasons=sorted(issues), **metrics,
                planSha256=_digest(records), resultSha256=_digest(frozen),
                cases={key: reports[key]["status"] for key in CASES})
