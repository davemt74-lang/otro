"""Studio 01 synthetic reference measurements only. No live capture or user data.

The surveyed coordinates are in DDD meters (+Y up, north -Z). The camera is
virtual, outside the south wall. This models a visible floor plane, not room
occlusion, actual contact detection, device latency or physical clearance.
"""
from itertools import product
from math import dist, isfinite

import cv2
import numpy as np


_WIDTH, _HEIGHT = 960, 720
_K = np.array([[572., 0., 481.5], [0., 569., 353.5], [0., 0., 1.]])
_DISTORTION = np.array([-.046, .009, .0005, -.0008, -.0015])
_EYE = np.array([.21, 2.33, 5.4])


def _extrinsics():
    # OpenCV camera axes are right, down, forward.
    forward = np.array([-.09, 0., .28]) - _EYE
    forward /= np.linalg.norm(forward)
    right = np.cross(forward, [0., 1., 0.])
    right /= np.linalg.norm(right)
    rotation = np.stack([right, np.cross(forward, right), forward])
    return cv2.Rodrigues(rotation)[0], -rotation @ _EYE


_ROTATION, _TRANSLATION = _extrinsics()


def pixel(x, z, mirrored=False):
    """Forward projection independent of the app's inverse floor transform."""
    point = np.array([[x, 0., z]], dtype=np.float64)
    pixels, _ = cv2.projectPoints(point, _ROTATION, _TRANSLATION, _K, _DISTORTION)
    u, v = pixels[0, 0].tolist()
    return [_WIDTH - 1 - u if mirrored else u, v]


def floor(mirrored=False):
    """Use four marks 4 cm inside Studio 01's 5.88 x 4.38 m placement limits."""
    def measure(name, x, z):
        # Quarter-pixel reading precision for surveyed marks. Motion samples
        # instead use pixel() directly so the two errors stay distinguishable.
        uv = [round(p * 4) / 4 for p in pixel(x, z, mirrored)]
        return {"id": name, "pixel": uv, "xz": [x, z]}

    corners = [("nearLeft", -2.9, 2.15), ("nearRight", 2.9, 2.15),
               ("farRight", 2.9, -2.15), ("farLeft", -2.9, -2.15)]
    # Independently chosen locations clear of the reference furniture.
    checks = [(-2.5, 1.94), (-1.76, .63), (-.34, 1.55), (.84, .57),
              (2.57, 1.76), (2.28, -.82), (1.75, -1.84), (.19, -.31),
              (-1.38, -1.45), (-2.56, -.93)]
    return {
        "version": 1, "width": _WIDTH, "height": _HEIGHT, "K": _K.tolist(),
        "distortion": _DISTORTION.tolist(), "mirrored": mirrored, "rotation": 0,
        "crop": [0, 0, _WIDTH, _HEIGHT], "flat": True,
        "corners": [measure(*mark) for mark in corners],
        "checks": [measure(f"check{i}", *point) for i, point in enumerate(checks, 1)],
    }


def ddd_box(box):
    """Reference geometry for a reviewed synthetic Z-up box in meters.

    The editor's Y-up output is already converted and must not be passed
    through this step. Enumerate local corners to handle off-center bounds.
    """
    if (box["version"] != 1 or box["axes"] != "USD-Z-up" or box["units"] != "m"
            or not box["reviewed"] or box.get("converted")):
        raise ValueError("Expected a reviewed Z-up reference box")
    # Map (east, north, height) to (right, up, -north). Rotation acts on both
    # the local and world bases, while points change basis only once.
    basis = np.array([[1., 0., 0.], [0., 0., 1.], [0., -1., 0.]])
    corners = np.array(list(product(*zip(*box["bounds"])))) @ basis.T
    return {
        **box, "axes": "DDD-Y-up", "converted": True,
        "position": (basis @ box["position"]).tolist(),
        "bounds": [corners.min(axis=0).tolist(), corners.max(axis=0).tolist()],
        "rotation": (basis @ box["rotation"] @ basis.T).tolist(),
    }


def _number(value):
    return type(value) in (float, int) and isfinite(value)


def _point(value):
    return isinstance(value, (list, tuple)) and len(value) == 2 and all(map(_number, value))


def evaluate(floor_errors, records):
    """Score a synthetic trace. The display clock includes frozen frames.

    Floor errors are distances from independent marks, in meters. Every
    displayed root (including holds) is compared with the expected displayed
    position at that sample. Lag and stop delay use the simulated clock, not
    wall time. A missed stop has no finite delay. Frozen time ends at the last
    observation, without extrapolating one more frame.
    """
    if not floor_errors or any(not _number(e) or e < 0 for e in floor_errors):
        raise ValueError("Expected finite nonnegative floor errors in meters")
    if len(records) < 2:
        raise ValueError("At least two displayed frames required")
    errors, lags, stops = [], [], []
    unsafe = frozen_ms = 0
    missed = False
    pending = previous = None
    for frame in records:
        captured, displayed = frame["capturedMs"], frame["displayedMs"]
        expected, actual = frame["expected"], frame["actual"]
        frozen, required = frame["frozen"], frame["shouldFreeze"]
        if not (_number(captured) and _number(displayed) and 0 <= captured <= displayed
                and _point(expected) and _point(actual)
                and type(frozen) is bool and type(required) is bool):
            raise ValueError("Invalid synthetic sample")
        if previous is not None:
            elapsed = displayed - previous["displayedMs"]
            if elapsed <= 0 or captured <= previous["capturedMs"]:
                raise ValueError("Synthetic samples must be in strict time order")
            if previous["frozen"]:
                frozen_ms += elapsed
        if required and (previous is None or not previous["shouldFreeze"]):
            pending = captured
        moved = previous is not None and dist(previous["actual"], actual) > 0
        if (required and not frozen) or (frozen and moved):
            unsafe += 1
        if pending is not None:
            if not required:
                missed = True
                pending = None
            elif frozen and not moved:
                stops.append(displayed - pending)
                pending = None
        errors.append(dist(expected, actual))
        lags.append(displayed - captured)
        previous = frame

    n = len(records)
    duration = records[-1]["displayedMs"] - records[0]["displayedMs"]
    return {
        "maxFloorErrorM": max(floor_errors), "maxRootErrorM": max(errors),
        "meanRootErrorM": sum(errors) / n, "updateHz": 1000 * (n - 1) / duration,
        "meanLagMs": sum(lags) / n, "maxLagMs": max(lags),
        "maxStopDelayMs": None if missed or pending is not None else max(stops, default=None),
        "frozenMs": frozen_ms, "unsafeFrames": unsafe, "frames": n,
    }
