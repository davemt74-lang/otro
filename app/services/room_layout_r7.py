"""Geometry contract for one prepared Studio 01 layout.

The private writer authenticates and versions the enclosing manifest. This
validator only accepts pinned sample geometry and the Phase 2 desk operation.
It does not parse general GLBs, infer physical objects or grant permissions.
"""
from __future__ import annotations

import hashlib
import json


STUDIO01_SHA256 = "26b343a0e908e335884b8e28eec8f0bc798daf6942aabd84f8c9e295c1f722e7"
_BASE_BYTES = 1_795_420
_IDS = {
    "Floor": "floor", "Ceiling": "ceiling", "Woven rug": "rug",
    "North wall": "wallNorth", "West wall": "wallWest", "South wall": "wallSouth",
    "East wall": "wallEast", "Entrance": "entrance", "Picture window": "window",
    "Sofa": "sofa", "Coffee table": "coffeeTable", "Floor plant": "floorPlant",
    "Bookcase": "bookcase", "Work desk": "desk", "Desk chair": "chair",
    "Desk drawers": "drawers", "Left monitor": "monitorLeft", "Right monitor": "monitorRight",
    "Keyboard and mouse": "keyboard", "Task light": "lamp", "Desktop plant": "deskPlant",
}
_ATTACHMENTS = frozenset(("drawers", "monitorLeft", "monitorRight", "keyboard", "lamp", "deskPlant"))


def _require(test):
    if not test:
        raise ValueError("invalid_room_layout")


def _um(point):
    return [round(value * 1_000_000) for value in point]


def _size(model, mesh):
    bounds = [model["accessors"][item["attributes"]["POSITION"]]
              for item in model["meshes"][mesh]["primitives"]]
    return _um(max(item["max"][i] for item in bounds) - min(item["min"][i] for item in bounds)
               for i in range(3))


def _read(base):
    # Reject changed bytes before JSON decoding, including a newer installed asset.
    _require(type(base) is bytes and len(base) == _BASE_BYTES
             and hashlib.sha256(base).hexdigest() == STUDIO01_SHA256)
    length = int.from_bytes(base[12:16], "little")
    model = json.loads(base[20:20 + length])
    scene = model["scenes"][model["scene"]]
    names = {}
    for index in scene["nodes"]:
        node = model["nodes"][index]
        if "skin" in node or index in model["skins"][0]["joints"]:
            continue
        key = _IDS[node["name"]]
        _require(key not in names)
        names[key] = node
    _require(len(names) == len(_IDS))
    return model, scene["extras"], names


def studio_layout(base: bytes, *, shift_um: int = 0, yaw_deg: int = 0) -> dict:
    """Build an exact, replayable layout from the archived bytes, never an earlier edit."""
    _require(type(shift_um) is int and abs(shift_um) <= 250_000)
    _require(type(yaw_deg) is int and yaw_deg in (0, 180))
    model, scene, nodes = _read(base)
    pivot = _um(nodes["desk"]["translation"])
    cx, cy, cz = pivot
    sign = -1 if yaw_deg else 1
    edited = bool(shift_um or yaw_deg)

    def world_from_offset(x, y, z):
        return [cx + shift_um + sign * x, cy + y, cz + sign * z]

    def block_for(key, footprint):
        if not footprint:
            return None
        x, z, width, depth = _um(footprint)
        corners = []
        for u, v in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
            px, pz = x + u * (width // 2), z + v * (depth // 2)
            if key == "desk":
                px, _, pz = world_from_offset(px - cx, 0, pz - cz)
            corners.append([px, pz])
        return {"cornersUm": corners}

    objects = {}
    for key in sorted(nodes):
        node = nodes[key]
        child = key in _ATTACHMENTS
        moving = key == "desk" or child
        position = _um(node["translation"])
        offset = [n - p for n, p in zip(position, pivot)]
        world = world_from_offset(*offset) if moving else position
        block = block_for(key, node["extras"].get("block"))
        objects[key] = {
            "id": key, "kind": node["extras"]["kind"], "parentId": "desk" if child else None,
            "surfaceId": "studio01/" + key, "sizeUm": _size(model, node["mesh"]),
            "local": {"xyzUm": offset if child else world.copy(), "yawDeg": yaw_deg if key == "desk" else 0},
            "world": {"xyzUm": world, "yawDeg": yaw_deg if moving else 0},
            "block": block,
            "evidence": {
                "geometry": "sample", "parentId": "fixture" if child else "sample",
                "local": "edit" if key == "desk" and edited else "sample",
                "world": ("derived" if child else "edit") if moving and edited else "sample",
                "block": ("derived" if key == "desk" and edited else "sample") if block else None,
            },
        }

    width, _, depth = objects["floor"]["sizeUm"]
    return {
        "schema": "vp3.studio01.layout.v1", "baseSha256": STUDIO01_SHA256, "source": "sample-draft",
        "frame": {"units": "um", "origin": "floor center", "up": scene["up"], "north": "-Z",
                  "handedness": "right", "yaw": "degrees around +Y, positive from +Z toward +X"},
        "designUm": _um([*scene["floor"], scene["height"]]),
        "floorMeshUm": [width, depth], "placementUm": [5_880_000, 4_380_000],
        "edit": {"shiftUm": shift_um, "yawDeg": yaw_deg},
        "evidence": {
            "sample": {"source": "pinned-glb", "authority": "reference", "uncertainty": "digital-only"},
            "fixture": {"source": "studio01-supports", "authority": "reference", "uncertainty": "digital-only"},
            "edit": {"source": "prepared-edit", "authority": "draft", "uncertainty": "digital-only"},
            "derived": {"source": "parent-transform", "authority": "computed", "uncertainty": "digital-only"},
        },
        "objects": objects,
        "routes": [{"id": "frontAisle", "surfaceId": "studio01/floor", "clearanceUm": 520_000,
                    "pathUm": [[0, 1_350_000], [1_800_000, 1_350_000], [1_800_000, 200_000]]}],
    }


def _matches(value, expected):
    # Only walk the bounded reference shape. Ordinary dict equality would accept
    # true for 1, false for 0, and integral floats for integer coordinates.
    if type(value) is not type(expected):
        return False
    if type(expected) is dict:
        return (len(value) == len(expected) and all(type(k) is str for k in value)
                and all(k in value and _matches(value[k], v) for k, v in expected.items()))
    if type(expected) is list:
        return len(value) == len(expected) and all(_matches(v, e) for v, e in zip(value, expected))
    return value == expected


def validate_layout(layout: dict, base: bytes) -> None:
    """Reject extra fields, identity substitutions, stale parents and transform drift."""
    _require(type(layout) is dict and type(layout.get("edit")) is dict)
    edit = layout["edit"]
    expected = studio_layout(base, shift_um=edit.get("shiftUm"), yaw_deg=edit.get("yawDeg"))
    _require(_matches(layout, expected))
