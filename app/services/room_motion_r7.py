"""Host-side Studio 01 floor checks. Build only from a verified, unedited R0.

A pose is an offset from its authored pivot. All saved coordinates are exact
integer micrometres. Only intermediate collision calculations use floats.
"""
from copy import deepcopy
from math import cos, hypot, isfinite, radians, sin

_GROUPS = ("desk", "chair", "sofa", "coffeeTable", "floorPlant", "bookcase")
_CHILDREN = ("drawers", "keyboard", "monitorLeft", "monitorRight", "lamp", "deskPlant")
_STILL = dict(x=0, z=0, yaw=0)
_BODY = ((0, 0, 245000), (355000, -9000, 150000), (-355000, -9000, 150000),
         (0, 122000, 154000))


def _check(value):
    if not value:
        raise ValueError("invalid_studio_motion")


def _coord(n):
    return type(n) is int and -6000000 <= n <= 6000000


def _normalize(poses):
    _check(type(poses) is dict and len(poses) <= len(_GROUPS))
    result = {}
    for key, value in poses.items():
        _check(type(key) is str and key in _GROUPS and type(value) is dict
               and set(value) == {"x", "z", "yaw"})
        x, z, yaw = value["x"], value["z"], value["yaw"]
        _check(_coord(x) and _coord(z) and type(yaw) is int and yaw in (0, 90, 180, 270))
        if x or z or yaw:
            result[key] = dict(x=x, yaw=yaw, z=z)
    return result


def _rotate(x, z, yaw):
    if yaw % 90 == 0:
        return ((x, z), (z, -x), (-x, -z), (-z, x))[int(yaw // 90) % 4]
    c, s = cos(radians(yaw)), sin(radians(yaw))
    return x*c + z*s, z*c - x*s


def _at(item, pose, point):
    a, _, b = item["world"]["xyzUm"]
    x, z = _rotate(point[0] - a, point[1] - b, pose["yaw"])
    return [a + pose["x"] + x, b + pose["z"] + z]


def pose_layout(r0, poses):
    """Rebuild every attachment and collision corner from the original file."""
    poses = _normalize(poses)
    _check(r0["schema"] == "vp3.studio01.layout.v1" and r0["edit"] == {"shiftUm": 0, "yawDeg": 0}
           and len(r0["objects"]) == 21 and all(k in r0["objects"] for k in _GROUPS + _CHILDREN))
    out = deepcopy(r0)
    desk = poses.get("desk", _STILL)
    if (set(poses) <= {"desk"} and not desk["z"] and abs(desk["x"]) <= 250000
            and desk["yaw"] % 180 == 0):
        out["edit"] = {"shiftUm": desk["x"], "yawDeg": desk["yaw"]}
    else:
        out["edit"] = {"poses": poses}
    for key, item in out["objects"].items():
        child = key in _CHILDREN
        parent = "desk" if child else key
        _check(item["id"] == key and item["parentId"] == ("desk" if child else None)
               and (key in _GROUPS) == bool(item["block"]) and item["world"]["yawDeg"] == 0)
        if parent not in poses:
            continue
        pose = poses[parent]
        x, y, z = item["world"]["xyzUm"]
        u, v = _at(r0["objects"][parent], pose, [x, z])
        item["world"] = {"xyzUm": [u, y, v], "yawDeg": pose["yaw"]}
        item["evidence"]["world"] = "derived" if child else "edit"
        if not child:
            item["local"] = deepcopy(item["world"])
            item["evidence"]["local"] = "edit"
            item["block"]["cornersUm"] = [_at(r0["objects"][key], pose, p)
                                          for p in item["block"]["cornersUm"]]
            item["evidence"]["block"] = "derived"
    return out


def _cross(a, b, c):
    return (b[0]-a[0])*(c[1]-a[1]) - (b[1]-a[1])*(c[0]-a[0])


def _hull(points):
    def chain(ordered):
        stack = []
        for p in ordered:
            while len(stack) > 1 and _cross(stack[-2], stack[-1], p) <= 0:
                stack.pop()
            stack.append(p)
        return stack[:-1]

    values = sorted(points)
    return chain(values) + chain(reversed(values))


def _bounds(poly):
    xs, zs = zip(*poly)
    return min(xs), min(zs), max(xs), max(zs)


def _gap(point, box):
    x, z = point
    l, t, r, b = box
    return hypot(max(l-x, x-r, 0), max(t-z, z-b, 0))


def _edge_gap(point, a, b):
    x, z = point
    u, v = b[0]-a[0], b[1]-a[1]
    f = max(0, min(1, ((x-a[0])*u + (z-a[1])*v) / (u*u + v*v or 1)))
    return hypot(x-a[0]-u*f, z-a[1]-v*f)


def _separated(poly, box, gap):
    """Separating axes and edge distances against rectangles, lines and discs."""
    l, t, r, b = box
    x, z, right, bottom = _bounds(poly)
    if x > r+gap or right < l-gap or z > b+gap or bottom < t-gap:
        return True
    if any(_gap(p, box) <= gap for p in poly):
        return False
    corners = ((l, t), (r, t), (r, b), (l, b))
    apart = x > r or right < l or z > b or bottom < t
    for a, end in zip(poly, poly[1:]+poly[:1]):
        if all(_cross(a, end, p) < 0 for p in corners):
            apart = True
        if any(_edge_gap(p, a, end) <= gap for p in corners):
            return False
    return apart


def _user(actor):
    if actor is None:
        return 520000, 1390000, 7
    _check(type(actor) in (list, tuple) and len(actor) in (2, 3))
    x, z = actor[:2]
    yaw = actor[2] if len(actor) == 3 else 7
    _check(_coord(x) and _coord(z) and type(yaw) in (int, float)
           and abs(yaw) <= 360 and isfinite(yaw))
    return x, z, yaw


def _discs(actor):
    x, z, yaw = actor
    for u, v, radius in _BODY:
        a, b = _rotate(u, v, yaw)
        yield x+a, z+b, radius


def _inside(layout, bounds, pad, west=0):
    x, z = [i/2 for i in layout["placementUm"]]
    l, t, r, b = bounds
    return l-pad >= -x-west and r+pad <= x and t-pad >= -z and b+pad <= z


def _corners(layout, key):
    return layout["objects"][key]["block"]["cornersUm"]


def _clearance(layout, key, actor):
    fixed = [(_bounds(_corners(layout, k)), 0) for k in _GROUPS if k != key]
    for route in layout["routes"]:
        path = route["pathUm"]
        fixed.extend((_bounds((p, q)), route["clearanceUm"]) for p, q in zip(path, path[1:]))
    fixed.extend(((x, z, x, z), radius) for x, z, radius in _discs(actor))

    def clear(poly, pad):
        # The authored sofa already extends 15 mm over the west placement line.
        return (_inside(layout, _bounds(poly), pad, 15000 if key == "sofa" else 0)
                and all(_separated(poly, box, radius+pad) for box, radius in fixed))
    return clear


def _clear_path(a, b, box, radius):
    l, t, r, d = box
    x, z, right, bottom = _bounds((a, b))
    if x == right or z == bottom:
        return hypot(max(l-right, x-r, 0), max(t-bottom, z-d, 0)) > radius
    u = [(s-a[0])/(b[0]-a[0]) for s in (l, r)]
    v = [(s-a[1])/(b[1]-a[1]) for s in (t, d)]
    return (max(0, min(u), min(v)) > min(1, max(u), max(v))
            and _gap(a, box) > radius and _gap(b, box) > radius
            and all(_edge_gap(p, a, b) > radius for p in ((l, t), (r, t), (r, d), (l, d))))


def _exit(layout, actor):
    """Prove reachability with swept edges, never with endpoint samples alone."""
    boxes = [_bounds(_corners(layout, k)) for k in _GROUPS]
    x, z, yaw = actor
    offsets = list(_discs((0, 0, yaw)))

    def clear(u, v, m, n):
        for dx, dz, r in offsets:
            p, q = (u+dx, v+dz), (m+dx, n+dz)
            if not _inside(layout, _bounds((p, q)), r) or any(
                    not _clear_path(p, q, box, r) for box in boxes):
                return False
        return True

    queue, seen = [(x, z)], set()
    for u, v in queue:
        if clear(u, v, 520000, 1350000):
            return True
        for m, n in ((u+150000, v), (u-150000, v), (u, v+150000), (u, v-150000)):
            if (m, n) not in seen and clear(u, v, m, n):
                seen.add((m, n))
                queue.append((m, n))
    return False


def check_placement(layout, actor=None):
    """For a rebuilt layout only. Never trust a submitted mesh or its bounds."""
    user = _user(actor)
    for key in _GROUPS:
        _check(_clearance(layout, key, user)(_corners(layout, key), 0))
    _check(_exit(layout, user))
    return True


def check_move(r0, from_poses, to_poses, actor=None):
    """Check one support group over a continuous translation and shortest turn."""
    before, after = _normalize(from_poses), _normalize(to_poses)
    start, end = pose_layout(r0, before), pose_layout(r0, after)
    user = _user(actor)
    check_placement(start, user)
    check_placement(end, user)
    keys = [k for k in _GROUPS if before.get(k) != after.get(k)]
    _check(len(keys) <= 1)
    if not keys:
        return True
    key = keys[0]
    item = r0["objects"][key]
    points = _corners(r0, key)
    x, _, z = item["world"]["xyzUm"]
    radius = max(hypot(p[0]-x, p[1]-z) for p in points)
    a, b = before.get(key, _STILL), after.get(key, _STILL)
    delta = b["yaw"] - a["yaw"]
    if abs(delta) > 180:
        delta += -360 if delta > 0 else 360
    clear = _clearance(start, key, user)

    def mid(t):
        pose = dict(x=a["x"] + (b["x"]-a["x"])*t, z=a["z"] + (b["z"]-a["z"])*t,
                    yaw=a["yaw"] + delta*t)
        return [_at(item, pose, p) for p in points]

    def prove(lo, hi, first, last):
        # Chord interpolation error for any point on a rigid body has the
        # bound R * theta² / 8. Reject ambiguous grazing at one micrometre.
        pad = radius*radians(delta*(hi-lo))**2/8
        if clear(_hull(first+last), pad):
            return
        _check(pad > 1)
        t = (lo+hi)/2
        middle = mid(t)
        _check(clear(middle, 0))
        prove(lo, t, first, middle)
        prove(t, hi, middle, last)

    prove(0, 1, _corners(start, key), _corners(end, key))
    return True
