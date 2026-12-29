"""Private Studio 01 evidence renderer. Only each inputs/ subtree crosses to the solver.

Metric Y-up, +X east, -Z north. An independent matte reference square fixes scale
and the frame, not the room center. Use material tints for an illuminated synthetic
benchmark. No object-ID coloring, wireframe, rig, labels, camera metadata, shadows,
cutaway, or reserved view is sent as part of an image.
"""
import json
import math
from pathlib import Path
import random
import sys

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.room_layout_r7 import _read, studio_layout
from app.services.room_motion_r7 import check_move, pose_layout


W, H = 960, 720
K = np.array([[440., 0., (W-1)/2], [0., 440., (H-1)/2], [0., 0., 1.]])
SQUARE = dict(points=[[-.5, 0., -.5], [.5, 0., -.5], [.5, 0., .5], [-.5, 0., .5]],
              rgb=[[255, 0, 0], [0, 255, 0], [0, 0, 255], [255, 0, 255]])
TRACKED = ("desk", "monitorLeft", "monitorRight", "chair", "coffeeTable")
TINTS = dict(Wood="BE7A47", Steel="606B78", Trim="38495A", Floor="C4B89D",
             Wall="EDF0EB", Shell="EDF0EB", Screen="31A9CF", Device="21262E",
             Fabric="327B73", Light="F7DEA4", Frame="445366", Mat="947358",
             Leaf="608742", Door="8D614F", Glass="9BBAC3", Gold="ECBF64", Pot="B76F5F")


def _look(eye, target):
    forward = np.subtract(target, eye)
    forward /= np.linalg.norm(forward)
    right = np.cross(forward, [0., 1., 0.])
    right /= np.linalg.norm(right)
    R = np.stack([right, np.cross(forward, right), forward])
    pose = np.eye(4)
    pose[:3, :3] = R
    pose[:3, 3] = -R @ eye
    return pose


def _read_values(model, blob, key):
    accessor = model["accessors"][key]
    view = model["bufferViews"][accessor["bufferView"]]
    offset = view.get("byteOffset", 0) + accessor.get("byteOffset", 0)
    dtype = {5123: "<u2", 5126: "<f4"}[accessor["componentType"]]
    return np.frombuffer(blob, dtype, count=view["byteLength"]//np.dtype(dtype).itemsize,
                         offset=offset).reshape(-1, 3)


def _box(center, size):
    vertices = np.array([[1 if i & bit else -1 for bit in (1, 2, 4)] for i in range(8)])
    faces = []
    for a, b, c in ((1, 2, 4), (2, 4, 1), (4, 1, 2)):
        for k in (0, c):
            faces += [[k, k+a, k+a+b], [k, k+b, k+a+b]]
    return vertices[faces] * (np.asarray(size) * .5) + center


def _scene(base, origin, dx=0, yaw=0, rise=0., hidden=False):
    layout = studio_layout(base)
    model, _, nodes = _read(base)
    payload = memoryview(base)[28 + int.from_bytes(base[12:16], "little"):]
    poses = {}
    if dx:
        for key, x, z, angle in (("desk", dx, 0, 0), ("chair", 0, 155000, 0), ("chair", 0, 155000, yaw)):
            next_poses = poses | {key: dict(x=x, z=z, yaw=angle)}
            check_move(layout, poses, next_poses)
            poses = next_poses
        layout = pose_layout(layout, poses)
    records, parts = {}, []

    def item(key, center, size, angle=0):
        records[key] = dict(index=len(records)+1, center=list(center), size=list(size), yaw=angle)

    def append(key, mesh, tint):
        if isinstance(tint, str):
            tint = list(bytes.fromhex(TINTS[tint]))
        parts.append((len(mesh), records[key]["index"], mesh, tint))

    for key, node in nodes.items():
        obj = layout["objects"][key]
        center = np.array(obj["world"]["xyzUm"]) * 1e-6 - origin
        if key == "monitorLeft":
            center[1] += rise
        angle = obj["world"]["yawDeg"]
        c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
        spin = np.array([[c, 0, -s], [0, 1., 0], [s, 0, c]])
        item(key, center, np.array(obj["sizeUm"]) * 1e-6, angle)
        for p in model["meshes"][node["mesh"]]["primitives"]:
            if p.get("mode", 4) != 4:
                continue
            mat = model["materials"][p["material"]]["name"].split(" ")[0]
            vertices = _read_values(model, payload, p["attributes"]["POSITION"])
            faces = _read_values(model, payload, p["indices"])
            append(key, (vertices @ spin + center)[faces], mat)
    if hidden:
        center = np.array(records["monitorRight"]["center"])
        size = [.676, .582, .190]
        item("shroud", center, size)
        for offset, extents in (([0., .082, -.02], [.676, .420, .150]),
                                ([0., -.182, -.02], [.18, .156, .150]),
                                ([0., -.270, 0.], [.255, .041, .190])):
            append("shroud", _box(center + offset, extents), "Mat")
    if rise:
        center = np.array(records["monitorLeft"]["center"]) - [0., .289 + rise/2, 0.]
        size = [.30, rise, .216]
        item("riser", center, size)
        append("riser", _box(center, size), "Steel")
    # Thin, square nonreflective board with a single known side between disk centers.
    item("reference", [0, -.0005, 0], [1.112, .0005, 1.112])
    append("reference", _box([0., -.0005, 0.], [1.112, .0005, 1.112]), [230, 230, 224])
    t = np.linspace(0, 2*np.pi, 49)
    for center, color in zip(SQUARE["points"], SQUARE["rgb"]):
        ring = np.array(center) + .046*np.stack((np.sin(t), np.zeros_like(t), np.cos(t)), axis=1)
        append("reference", np.stack([np.tile(center, (48, 1)), ring[:-1], ring[1:]], axis=1), color)
    triangles = np.concatenate([p[2] for p in parts])
    counts = [p[0] for p in parts]
    owners = np.repeat([p[1] for p in parts], counts)
    colors = np.repeat([p[3] for p in parts], counts, axis=0)
    # Double-sided matte. Tint follows the surface normal and never the object ID.
    normal = np.cross(triangles[:, 1]-triangles[:, 0], triangles[:, 2]-triangles[:, 0])
    normal /= np.maximum(np.linalg.norm(normal, axis=1, keepdims=True), 1e-15)
    shade = .65 + .35*np.abs(normal[:, 1]) + .14*np.abs(normal[:, 0])
    colors = np.rint(colors * np.minimum(shade, 1.)[:, None]).astype('u1')
    return records, triangles, owners, colors


def _frame(scene, pose):
    records, triangles, owners, colors = scene
    # Perspective-correct z-buffer using unnormalized barycentric weights in
    # homogeneous screen space. A near-plane crossing is clipped only for bounds.
    p = (triangles @ pose[:3, :3].T + pose[:3, 3]) @ K.T
    near = .015
    p0, p1, p2 = p.transpose(1, 0, 2)
    terms = np.stack((np.cross(p1, p2), np.cross(p2, p0), np.cross(p0, p1)), axis=1)
    det = np.sum(terms[:, 0] * p0, axis=1)
    use = (np.abs(det) > 1e-7) & (p[:, :, 2].max(axis=1) > near)
    terms[use] /= det[use, None, None]
    bounds = p[:, :, :2] / np.maximum(p[:, :, 2:], near)
    for i in np.flatnonzero(use & (p[:, :, 2].min(axis=1) < near)):
        verts = p[i]
        keep = verts[:, 2] >= near
        projected = [bounds[i, keep]]
        for a in verts[~keep]:
            b = verts[keep]
            t = (near-a[2])/(b[:, 2]-a[2])
            projected.append((a[:2] + t[:, None]*(b[:, :2]-a[:2]))/near)
        clipped = np.concatenate(projected)
        bounds[i, 0] = clipped.min(axis=0)
        bounds[i, 1:] = clipped.max(axis=0)
    lo = np.maximum(np.ceil(bounds.min(axis=1)-1e-6), 0).astype(int)
    hi = np.minimum(np.floor(bounds.max(axis=1)+1e-6)+1, [W, H]).astype(int)
    use &= (hi > lo).all(axis=1)
    x, y = np.arange(W, dtype=float)[None, :], np.arange(H, dtype=float)[:, None]
    inv = np.zeros((H, W), dtype=np.float64)
    labels = np.zeros((H, W), dtype="u1")
    rgb = np.zeros((H, W, 3), dtype="u1")
    masks = {key: np.zeros((H, W), dtype="u1") for key in TRACKED}
    targets = {records[key]["index"]: mask for key, mask in masks.items()}
    for i in np.flatnonzero(use):
        a, b = lo[i]
        c, d = hi[i]
        xx, yy = x[:, a:c], y[b:d, :]
        u, v, w = (xx*r + yy*s + t for r, s, t in terms[i])
        inside = (u >= -1e-9) & (v >= -1e-9) & (w >= -1e-9)
        z = u + v + w
        inside &= z <= 1/near
        index = owners[i]
        if index in targets:
            targets[index][b:d, a:c] |= inside
        visible = inside & (z > inv[b:d, a:c])
        if visible.any():
            inv[b:d, a:c][visible] = z[visible]
            labels[b:d, a:c][visible] = index
            rgb[b:d, a:c][visible] = colors[i]
    depth = np.divide(1., inv, out=np.zeros_like(inv), where=inv > 0)
    return rgb, dict(depth=depth.astype("<f4"), labels=labels, **masks)


_PUBLIC = (
    ((-.55, 1.95, 2.05), (.10, .55, -.92)),
    ((1.49, 2.48, 1.94), (.27, .49, -.76)),
    ((.67, 2.52, 2.13), (.36, .64, -.72)),
    ((-.96, 1.35, 2.08), (.46, .74, -.78)),
    ((2.65, 1.28, 1.55), (-.37, .73, -.48)),
    ((2.78, 2.13, .14), (-.51, .77, .10)),
    ((2.6, 1.54, -1.19), (-.23, .81, .51)),
    ((1.45, 2.11, -1.1), (.22, .78, 1.31)),
    ((-1.76, 2.19, -.98), (.14, .97, .08)),
    ((-1.82, 1.5, 1.67), (.44, .76, .15)),
    ((.27, 1.12, 2.12), (.25, .52, -.56)),
    ((1.00, 2.64, 1.58), (.40, .42, -.34)),
    ((2.67, 2.56, .60), (.45, .51, -.30)),
    ((2.69, 1.37, 1.99), (-1.34, .58, .37)),
    ((2.23, 1.72, -1.68), (-1.29, .62, .32)),
)
_RESERVED = (
    ((2.15, 2.54, .88), (.05, .89, -1.40)),
    ((-1.45, 2.50, 1.34), (.05, .91, -1.68)),
    ((.20, 2.58, .14), (.20, .45, -1.60)),
    ((.5, 1.75, -.66), (1.12, .88, 1.05)),
    ((-1.8, 1.35, -.60), (1., .85, .58)),
)


def _views(rng, origin):
    # Independent viewpoints, not adjacent frames of a smooth camera path.
    # Keep the optical axis separation after jitter and all four disks in frame.
    views, directions = [], []
    for i, (eye, target) in enumerate(_PUBLIC + _RESERVED):
        held = i >= len(_PUBLIC)
        for _ in range(128):
            def vary(point, amplitude):
                return np.array([v+rng.uniform(-amplitude, amplitude) for v in point])
            camera = vary(eye, .065 if held else .033)
            aim = vary(target, .11 if held else .033)
            pose = _look(camera-origin, aim-origin)
            axis = pose[2, :3]
            if held:
                if any(axis @ direction > math.cos(math.radians(9)) for direction in directions):
                    continue
            else:
                centers = np.array(SQUARE["points"])
                points = np.concatenate([centers + [x, 0., z]
                                         for x in (-.046, .046) for z in (-.046, .046)])
                q = (points @ pose[:3, :3].T + pose[:3, 3]) @ K.T
                pixels = q[:, :2]/q[:, 2:]
                if q[:, 2].min() <= .05 or pixels.min() < 1 or (pixels >= [W-1, H-1]).any():
                    continue
            directions.append(axis)
            views.append((camera, aim))
            break
        else:
            raise ValueError("inadequate angular split or cropped reference")
    return views


def _write_case(case, scene, origin, views, hidden):
    inputs, private = case / "inputs", case / "private"
    inputs.mkdir(mode=0o700, parents=True)
    private.mkdir(mode=0o700)
    objects = scene[0]
    public = dict(K=K.tolist(), width=W, height=H, reference=SQUARE, frames=[])
    truth = dict(shell=[6., 2.8, 4.5], shellCenter=(np.array([0., 1.4, 0.])-origin).tolist(),
                 objects=objects, fixed="coffeeTable", raised="monitorLeft", rotated="chair",
                 hidden="monitorRight" if hidden else None, frames=[], reserved=[])
    for i, (eye, target) in enumerate(views):
        held = i >= len(_PUBLIC)
        name = f"h{i-len(_PUBLIC):02d}" if held else f"{i:03d}"
        camera = _look(eye-origin, target-origin)
        rgb, masks = _frame(scene, camera)
        frame = dict(image=name+".png", pose=camera.tolist())
        if not cv2.imwrite(str((private if held else inputs) / frame["image"]), rgb[:, :, ::-1]):
            raise OSError("image write failed")
        np.savez_compressed(private / (name+".npz"), **masks)
        truth["reserved" if held else "frames"].append(frame | {"masks": name+".npz"})
        if not held:
            public["frames"].append(frame)
    (inputs / "capture.json").write_text(json.dumps(public, allow_nan=False))
    (private / "truth.json").write_text(json.dumps(truth, allow_nan=False))


def generate(glb: Path, root: Path, *, seed: int):
    """Generate once in a fresh, private grader location. Never save the seed in a capture."""
    glb, root = Path(glb), Path(root)
    if root.is_symlink() or (root.exists() and any(root.iterdir())):
        raise ValueError("fresh private grader location required")
    if type(seed) is not int:
        raise ValueError("grader seed required")
    rng = random.Random(seed)
    origin = np.array([rng.uniform(.62, .66), .002, rng.uniform(.54, .56)])
    base = glb.read_bytes()
    dx = rng.choice([-1, 1])*rng.randint(220000, 261000)
    yaw = rng.choice([90, 270])
    rise = rng.uniform(.095, .167)
    views = _views(rng, origin)
    for name, args in (("base", {}), ("changed", dict(dx=dx, yaw=yaw, rise=rise)),
                       ("hidden", dict(hidden=True))):
        _write_case(root / name, _scene(base, origin, **args), origin, views, name == "hidden")
