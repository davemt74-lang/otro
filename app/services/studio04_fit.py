"""Image-only geometric fit for the Phase 4 matte-room rehearsal.

This is a calibrated synthetic capture profile. No source meshes, dimensions,
object IDs, masks, scene state, previous fits or physical material properties
enter the solver. Appearance is a cue shared by *all* instances of a material.
The fit assumes a rectilinear interior and a single surveyed floor square.
Only the camera calibration makes absolute lengths observable.
"""
import json
from pathlib import Path

import cv2
import numpy as np


# Matte reflectance swatches in sRGB, common to the entire capture profile.
# These are not per-object colors. In particular wood is shared by furniture,
# shelves and drawers; metal is shared by frames, legs, chairs and devices.
SWATCH = {"light": "f7dea4", "wood": "be7a47", "metal": "606b78", "fabric": "327b73",
          "floor": "c4b89d", "limewash": "edf0eb", "emissive": "31a9cf",
          "device": "21262e", "trim": "38495a", "frame": "445366"}
TARGETS = ("desk", "coffeeTable", "monitorLeft", "monitorRight", "chair")


def _points(mask):
    y, x = np.nonzero(mask)
    return np.column_stack((x, y)).astype(float)


def _camera(k, points, rgb, image):
    """Estimate a positive-depth pose using only the observed calibration board."""
    centers, samples = [], []
    for color in rgb:
        bgr = np.array(color[::-1], dtype=np.uint8)
        mask = cv2.inRange(image, bgr, bgr)
        n, _, stats, _ = cv2.connectedComponentsWithStats(mask)
        if n != 2 or stats[1, cv2.CC_STAT_AREA] < 32:
            return None
        pixels = _points(mask)
        if (np.any(pixels.min(0) < 1) or np.any(pixels.max(0) >= np.array(image.shape[1::-1]) - 1)):
            return None
        samples.append(pixels)
        centers.append(pixels.mean(axis=0))
    centers = np.array(centers)
    if cv2.contourArea(centers.astype("f")) < 600:
        return None
    try:
        ok, rv, tv = cv2.solvePnP(points, centers, k, None, flags=cv2.SOLVEPNP_ITERATIVE)
        if not ok:
            return None
        # Correct the projection bias of a flat disk's image centroid by
        # integrating samples in the plane with its inverse area Jacobian.
        for _ in range(2):
            r = cv2.Rodrigues(rv)[0]
            h = k @ np.column_stack((r[:, 0], r[:, 2], tv))
            inv = np.linalg.inv(h)
            for i, pixels in enumerate(samples):
                uv = pixels @ inv[:, :2].T + inv[:, 2]
                if np.any(uv[:, 2] <= 0):
                    return None
                xy = np.average(uv[:, :2]/uv[:, 2:], axis=0, weights=uv[:, 2]**-3)
                target = h @ [*xy, 1.]
                centers[i] = target[:2]/target[2]
            rv, tv = cv2.solvePnPRefineLM(points, centers, k, None, rv, tv)
        reprojected = cv2.projectPoints(points, rv, tv, k, None)[0][:, 0]
        if np.max(np.linalg.norm(reprojected - centers, axis=1)) > 1.5:
            return None
        pose = np.eye(4)
        pose[:3, :3] = cv2.Rodrigues(rv)[0]
        pose[:3, 3] = tv.ravel()
        # Normalize only estimated matrices; supplied extrinsics stay untouched.
        return np.round(pose, 9) if _valid_pose(pose) else None
    except (cv2.error, np.linalg.LinAlgError):
        return None


def _valid_pose(pose):
    if (pose.shape != (4, 4) or not np.isfinite(pose).all()
            or not np.allclose(pose[3], [0, 0, 0, 1], atol=1e-6)):
        return False
    r = pose[:3, :3]
    return (np.allclose(r.T @ r, np.eye(3), atol=1e-5)
            and np.linalg.det(r) > 0 and 0.1 < -(r.T @ pose[:3, 3])[1] < 10)


class View:
    def __init__(self, i, image, k, pose):
        self.i, self.image, self.k, self.pose = i, image, k, pose
        self.center = -pose[:3, :3].T @ pose[:3, 3]
        self.rays = pose[:3, :3].T @ np.linalg.inv(k)
        self.proj = k @ pose[:3]
        self.h, self.w = image.shape[:2]
        self.cache = {}

    def ray(self, uv):
        return np.asarray(uv) @ self.rays[:, :2].T + self.rays[:, 2]

    def project(self, points):
        p = np.asarray(points) @ self.proj[:, :3].T + self.proj[:, 3]
        return p[..., :2] / np.maximum(p[..., 2:], 1e-8)

    def mask(self, name, top=False):
        key = name, top
        if key not in self.cache:
            tint = np.array(list(bytes.fromhex(SWATCH[name]))[::-1])
            if top:
                m = cv2.inRange(self.image, (tint-2).astype('B'), (tint+2).astype('B'))
            elif name == "limewash":
                m = np.zeros(self.image.shape[:2], np.uint8)
                for strength in (1., .65, .79):
                    color = np.round(tint*strength)
                    m |= cv2.inRange(self.image, (color-2).astype('B'), (color+2).astype('B'))
            else:
                # Compare hue across the expected illumination range. A
                # chromaticity threshold keeps two dark swatches distinct.
                m = cv2.inRange(self.image, (tint*.6-2).astype('B'), (tint+2).astype('B'))
                y, x = np.nonzero(m)
                values = self.image[y, x].astype('f')
                residual = values - (values @ tint)[:, None] * (tint / float(tint @ tint))
                wrong = np.max(abs(residual), axis=1) > 2
                m[y[wrong], x[wrong]] = 0
            self.cache[key] = m
        return self.cache[key]


def _box(center, size, yaw=0.):
    return {"center": np.round(center, 6).tolist(), "size": np.round(size, 6).tolist(),
            "yaw": float(round(yaw, 5))}


def _item(key, parts, support, yaw=0.):
    a = np.radians(yaw)
    r = np.array([[np.cos(a), 0, np.sin(a)], [0, 1., 0], [-np.sin(a), 0, np.cos(a)]])
    centers = np.array([b["center"] for b in parts]) @ r
    half = np.array([b["size"] for b in parts])/2
    # The wheel struts can turn independently of the chair. Bound every
    # rotated section in the parent axes before computing its enclosing box.
    for i, box in enumerate(parts):
        if box["yaw"] != yaw:
            angle = np.radians(box["yaw"] - yaw)
            co, si = abs(np.cos(angle)), abs(np.sin(angle))
            half[i, [0, 2]] = np.array([[co, si], [si, co]]) @ half[i, [0, 2]]
    low, high = (centers-half).min(0), (centers+half).max(0)
    result = _box(r @ ((low+high)/2), high-low, yaw)
    result.update(id=key, views=sorted(set(support)), parts=parts)
    return result

def _mode(samples, tol=.03, minimum=18):
    """Dominant measured coordinate, rejecting uncorroborated planes."""
    if not samples:
        return None
    coords = np.concatenate(samples)
    coords = coords[np.isfinite(coords)]
    if len(coords) < minimum:
        return None
    ordered = np.sort(coords)
    ends = np.searchsorted(ordered, ordered + 2*tol)
    start = np.argmax(ends - np.arange(len(coords)))
    peak = ordered[start:ends[start]]
    if len(peak) < minimum:
        return None
    center = np.median(peak)
    if sum(np.sum(abs(group-center) < tol*1.5) >= 3 for group in samples) < 2:
        return None
    return float(np.median(ordered[abs(ordered-center) < tol*1.5]))


def _shell(views):
    seams = []
    for v in views:
        floor, wall = v.mask("floor", True), v.mask("limewash")
        # Trace the boundary of the visible floor. Long collinear edges in
        # more than one view must be supported by the wall directly above.
        uv = _points((floor[1:] != 0) & (floor[:-1] == 0))
        y = uv[:, 1].astype(int)
        x = uv[:, 0].astype(int)
        above = np.zeros(len(y), bool)
        for k in range(0, 32, 3):
            above |= (y >= k) & (wall[np.maximum(y-k, 0), x] > 0)
        rays = v.ray(uv[above]+[0., .5])
        rays = rays[rays[:, 1] < -.03]
        xyz = v.center - rays * (v.center[1]/rays[:, 1:2])
        seams.append(xyz)
    limits = []
    for axis in [0, 2]:
        for sign in [-1, 1]:
            groups = [s[(s[:, axis]*sign > .5) & (abs(s[:, axis]) < 30), axis] for s in seams]
            limits.append(_mode(groups))
    x0, x1, z0, z1 = limits
    width = x1-x0 if x0 is not None and x1 is not None else None
    depth = z1-z0 if z0 is not None and z1 is not None else None
    heights = []
    for v in views:
        wall = v.mask("limewash")
        seam = (wall[1:] != 0) & (wall[:-1] != 0)
        seam &= cv2.absdiff(v.image[1:, :, 1], v.image[:-1, :, 1]) > 3
        rays = v.ray(_points(seam)+[0., .5])
        rays = rays[rays[:, 1] > .025]
        distance = np.full(len(rays), 1e6)
        for i, bound in enumerate(limits):
            if bound is None:
                continue
            axis = (i//2)*2
            side = rays[:, axis] * (1 if i % 2 else -1) > .01
            distance[side] = np.minimum(distance[side], (bound-v.center[axis])/rays[side, axis])
        hs = v.center[1] + rays[:, 1]*distance
        heights.append(hs[(hs > 1.) & (hs < 12.)])
    height = _mode(heights, .045)
    center = None
    if None not in (width, height, depth):
        center = np.round([(x0+x1)/2, height/2, (z0+z1)/2], 6).tolist()
    return [round(x, 6) if x is not None else None for x in (width, height, depth)], center

def _load(capture, images):
    k = np.asarray(capture["K"], float)
    reference = capture["reference"]
    points = np.asarray(reference["points"], dtype=float)
    rgb = reference["rgb"]
    if (k.shape != (3, 3) or not np.isfinite(k).all() or min(k[0, 0], k[1, 1]) <= 0
            or not np.allclose(k[2], (0., 0., 1.)) or abs(np.linalg.det(k)) < .1
            or points.shape != (4, 3) or not np.isfinite(points).all()
            or not np.allclose(points[:, 1], 0, atol=.001) or len(rgb) != 4):
        raise ValueError("unusable calibration")
    frames = capture["frames"]
    poses = ["pose" in frame for frame in frames]
    if any(poses) != all(poses) or len(frames) != len(images):
        raise ValueError("mixed or incomplete evidence")
    views = []
    for i, (info, image) in enumerate(zip(frames, images)):
        if (image is None or image.dtype != np.uint8
                or image.shape != (capture["height"], capture["width"], 3)):
            raise ValueError("invalid RGB capture")
        pose = (np.asarray(info["pose"], float) if "pose" in info
                else _camera(k, points, rgb, image))
        if pose is not None and _valid_pose(pose):
            views.append(View(i, image, k, pose))
    return views


def fit(inputs: Path, method: str):
    """Local fixture reader. Production trials call fit_data from a read-restricted worker."""
    capture = json.loads((inputs / "capture.json").read_bytes())
    images = []
    for frame in capture["frames"]:
        name = frame["image"]
        if not (name.endswith(".png") and name[:-4].isascii() and name[:-4].isdigit()):
            raise ValueError("not a local frame name")
        images.append(cv2.imread(str(inputs / name), cv2.IMREAD_COLOR))
    return fit_data(capture, images, method)

def _contours(mask, min_area):
    for c in cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]:
        if cv2.contourArea(c) >= min_area:
            yield c


def _surfaces(views, material):
    """A visible horizontal patch has bounds linear in the unknown elevation."""
    observations = []
    for v in views:
        for c in _contours(v.mask(material, True), 90):
            x, y, w, h = cv2.boundingRect(c)
            if x == 0 or y == 0 or x+w == v.w or y+h == v.h:
                continue
            rays = v.ray(c[:, 0].astype(float))
            if rays[:, 1].max() >= -.04:
                continue
            xz = -rays[:, [0, 2]]/rays[:, 1:2]
            low, high = xz.min(0), xz.max(0)
            if min((high-low)*v.center[1]) < .045 or max((high-low)*v.center[1]) < .4:
                continue
            slope = np.r_[low, high]
            intercept = np.tile(v.center[[0, 2]], 2) + slope*v.center[1]
            fill = cv2.contourArea(cv2.convexHull(xz.astype('f'))) / np.prod(high-low)
            observations.append((v.i, intercept, slope, fill))
    return observations


def _surface_fit(obs, method):
    """Consensus between distinct views. Shape comes from observed contours."""
    if not 2 <= len(obs) <= 180:
        return []
    indices = np.array([o[0] for o in obs])
    a = np.array([o[1] for o in obs])
    b = np.array([o[2] for o in obs])
    fill = np.array([o[3] for o in obs])
    # Hypothesize plane heights from pairs with sufficient parallax.
    peaks = []
    for i, j in zip(*np.triu_indices(len(a), 1)):
        if indices[i] == indices[j]:
            continue
        delta = b[i]-b[j]
        if delta @ delta < .25:
            continue
        y = (a[i]-a[j]) @ delta / (delta @ delta)
        if not .12 < y < 1.8:
            continue
        bounds = a-b*y
        observed = (bounds[i]+bounds[j])/2
        span = observed[2:]-observed[:2]
        if min(span) < .04 or max(span) < .42 or max(span) > 4:
            continue
        # A cropped or fragmented patch cannot certify the edge.
        distance = np.max(abs(bounds-observed), axis=1)
        group = np.flatnonzero(distance < .075)
        if len(np.unique(indices[group])) < 2 or not {i, j} <= set(group):
            continue
        if method != "simple":
            # Refine in world space against every inlier; high parallax is
            # informative, but clipped edges should have bounded influence.
            for _ in range(3):
                middle = np.median(bounds[group], axis=0)
                error = np.abs(bounds[group]-middle)
                weight = np.minimum(1, .015 / np.maximum(1e-5, error))
                parallax = b[group]-np.average(b[group], axis=0, weights=weight)
                residual = a[group]-np.average(a[group], axis=0, weights=weight)
                denom = np.sum(weight * parallax**2)
                if denom < .02:
                    break
                y = np.sum(weight * parallax * residual)/denom
                bounds = a-b*y
                observed = np.median(bounds[group], axis=0)
        score = len(group)-np.mean(abs(bounds[group]-observed))*10
        peaks.append((score, observed, y, indices[group].tolist(), np.median(fill[group])))
    # Deduplicate physical patches, not names or appearances.
    matches = []
    for row in sorted(peaks, key=lambda a: -a[0]):
        _, bounds, y, _, _ = row
        if not any(abs(r[2]-y) < .08 and np.max(abs(r[1]-bounds)) < .16 for r in matches):
            matches.append(row)
    return matches

def _triangulate(rays, origins):
    v = np.asarray(rays)
    v = v / np.linalg.norm(v, axis=1, keepdims=True)
    a = np.eye(3) - v[:, :, None]*v[:, None, :]
    return np.linalg.lstsq(a.sum(0), (a @ np.asarray(origins)[:, :, None]).sum(0)[:, 0], rcond=None)[0]


def _screens(views, method):
    """Triangulate screen tracks without assigning identities in individual views."""
    polys, indices, hubs, dirn = [], [], [], []
    for v in views:
        for c in _contours(v.mask("emissive"), 100):
            x, y, w, h = cv2.boundingRect(c)
            if not (x and y and x+w < v.w and y+h < v.h):
                continue
            hull = cv2.convexHull(c)
            p = cv2.approxPolyDP(hull, .023*cv2.arcLength(hull, True), True)[:, 0].astype(float)
            l = p[np.argsort(p[:, 0])]
            tl, bl = sorted(l[:2], key=lambda u: u[1])
            tr, br = sorted(l[-2:], key=lambda u: u[1])
            if len(p) != 4 or min(bl[1]-tl[1], br[1]-tr[1]) < .65*h:
                continue
            # Sub-pixel backprojection at the silhouette (pixel centers lie inside).
            quad = np.array([tl, tr, br, bl])+[[-.5, -.5], [.5, -.5], [.5, .5], [-.5, .5]]
            a, b, d, e = quad
            m = np.column_stack((d-a, b-e))
            if abs(np.linalg.det(m)) < 64:
                continue
            mid = a + np.linalg.solve(m, b-a)[0]*(d-a)
            polys.append(v.ray(quad))
            indices.append(v.i)
            hubs.append(v.center)
            d = v.ray(mid)
            dirn.append(d/np.linalg.norm(d))
    if not 2 <= len(hubs) <= 64:
        return []
    indices, polys, hubs, dirn = map(np.array, (indices, polys, hubs, dirn))
    candidates = []
    for i, j in zip(*np.triu_indices(len(hubs), 1)):
        if indices[i] == indices[j] or abs(dirn[i] @ dirn[j]) > .992:
            continue
        center = _triangulate(dirn[[i, j]], hubs[[i, j]])
        lengths = np.sum((center-hubs)*dirn, 1)
        residual = np.linalg.norm(center-hubs-dirn*lengths[:, None], axis=1)
        match = np.flatnonzero((residual < .052) & (lengths > .25))
        if len(match) < 2 or len(match) != len(np.unique(indices[match])):
            continue
        part = [i, j] if method == "simple" else match
        corners = np.array([_triangulate(polys[part, q], hubs[part]) for q in range(4)])
        center = corners.mean(0)
        width_dir = ((corners[1]-corners[0]) + (corners[2]-corners[3])) / 2
        width_dir[1] = 0
        width = np.linalg.norm(width_dir)
        height = corners[:2, 1].mean()-corners[2:, 1].mean()
        if not (.12 < width < 2 and .075 < height < 1.5 and 1 < width/height < 3):
            continue
        yaw = np.rad2deg(np.arctan2(-width_dir[2], width_dir[0]))
        # Reject ghost tracks from crossing rays or incompatible views.
        if abs(yaw) > 90 or abs(corners[0, 1]-corners[1, 1]) > .06:
            continue
        score = len(match)-np.mean(residual[match])*10
        candidates.append((score, center, width, height, yaw, indices[match].tolist()))
    matches = []
    for row in sorted(candidates, key=lambda a: -a[0]):
        if not any(set(row[-1]) <= set(p[-1]) and np.linalg.norm(row[1]-p[1]) < p[2]
                   or np.linalg.norm(row[1]-p[1]) < .5*p[2] for p in matches):
            matches.append(row)
    return matches

def _votes(views, material, points, top=False):
    """Count independent positive silhouette observations, ignoring off-screen pixels."""
    pts = np.asarray(points, float).reshape(-1, 3)
    hits = np.zeros(len(pts), dtype=np.uint16)
    for v in views:
        p = pts @ v.proj[:, :3].T + v.proj[:, 3]
        uv = np.rint(p[:, :2]/np.maximum(.01, p[:, 2:])).astype(int)
        x, y = uv.T
        valid = (p[:, 2] > .05) & (x >= 0) & (x < v.w) & (y >= 0) & (y < v.h)
        hits[valid] += (v.mask(material, top)[y[valid], x[valid]] != 0)
    return hits.reshape(np.shape(points)[:-1])


def _thickness(views, bounds, elevation):
    """Depth from the color break down the visible perimeter."""
    a, b, c, d = bounds
    steps = np.linspace(.005, min(elevation/2, .16), 32)
    along = np.linspace(.06, .94, 33)
    profile = np.zeros_like(steps)
    for start, end, axis, sign in (([a, d], [c, d], 2, 1), ([a, b], [a, d], 0, -1),
                                   ([c, b], [c, d], 0, 1), ([a, b], [c, b], 2, -1)):
        pts = np.zeros((len(steps), len(along), 3))
        pts[:, :, [0, 2]] = np.asarray(start) + along[:, None]*(np.array(end)-start)
        pts[:, :, 1] = elevation-steps[:, None]
        front = [v for v in views if sign*(v.center[axis]-start[axis//2]) > .1]
        support = _votes(front, "wood", pts)
        profile += np.sum(support >= 2, axis=1)
    strong = np.flatnonzero(profile >= max(6, .6*profile.max()))
    if len(strong) == 0:
        return None
    return steps[strong[-1]]


def _supports(views, bounds, elevation, thickness):
    """Local vertical metal visual hulls beneath a measured tabletop."""
    x0, z0, x1, z1 = bounds
    parts = []
    h = elevation-thickness
    for x, xsign in ((x0, 1), (x1, -1)):
        side = []
        for z, zsign in ((z0, 1), (z1, -1)):
            xx, zz, yy = np.meshgrid(x+xsign*np.arange(.005, min(.3, (x1-x0)*.33), .009),
                                     z+zsign*np.arange(.005, min(.3, (z1-z0)*.45), .009),
                                     np.linspace(.17*h, .83*h, 7), indexing='ij')
            points = np.stack([xx, yy, zz], axis=-1)
            count = _votes(views, "metal", points)
            heat = count.mean(axis=2)
            if heat.max() < 1.75:
                continue
            pixels = np.uint8(heat >= .87*heat.max())
            _, labels, stats, _ = cv2.connectedComponentsWithStats(pixels)
            biggest = 1 + np.argmax(stats[1:, cv2.CC_STAT_AREA])
            active = points[:, :, 0][labels == biggest]
            low, high = active.min(0), active.max(0)
            dx, _, dz = high-low+.009
            if min(dx, dz) < .018 or max(dx, dz) > .23:
                continue
            cx, _, cz = (low+high)/2
            # Estimate the cross section from the narrowest supported axis.
            dx = dz = min(dx, dz)
            side.append((cx, cz, dx, dz))
            parts.append(_box([cx, h/2, cz], [dx, h, dz]))
        if len(side) == 2:
            cx, _, dx, _ = np.mean(side, axis=0)
            a, b = side[0][1], side[1][1]
            sample = [[cx, dx/2, z] for z in np.linspace(a, b, 16)]
            if np.median(_votes(views, 'metal', sample)) >= 2:
                parts.append(_box([cx, dx/2, (a+b)/2], [dx, dx, b-a]))
    # Uprights on opposite ends of a welded frame can obscure one another.
    # Share only evidence-supported spacing. A hidden corner stays absent.
    axis = (z0+z1)/2
    verticals = [p for p in parts if p["size"][1] > h * .9]
    if len(verticals) >= 3:
        offset = np.median([abs(p["center"][2]-axis) for p in verticals])
        width = np.median([p["size"][0] for p in verticals])
        for p in verticals:
            cx, _, cz = p["center"]
            dz = axis + np.sign(cz-axis)*offset
            points = [[cx, y, dz] for y in np.linspace(.15*h, .85*h, 8)]
            if np.median(_votes(views, "metal", points)) >= 2:
                p["center"][2] = float(round(dz, 6))
                p["size"][0] = p["size"][2] = float(round(width, 6))
    return parts


def _lattice(xz, radius, heights, step=.012):
    offset = np.arange(-radius, radius+step/2, step)
    xx, zz, yy = np.meshgrid(xz[0]+offset, xz[1]+offset, heights, indexing="ij")
    return np.stack([xx, yy, zz], axis=-1)


def _blobs(pts, weight, threshold):
    n, groups = cv2.connectedComponents(np.uint8(weight >= threshold))
    for i in range(1, n):
        keep = groups == i
        patch = pts[keep]
        if len(patch) >= 3:
            center = np.average(patch, axis=0, weights=weight[keep].astype(float)**3)
            yield center, patch, weight[keep].max()


def _coffee(views, surface, method):
    _, bounds, height, frames, _ = surface
    x, z = center = (bounds[2:]+bounds[:2])/2
    w, d = bounds[2:]-bounds[:2]
    if method == "simple":
        return _item("coffeeTable", [_box([x, height, z], [w, .001, d])], frames)
    # Sample just below the camera-facing edge. The first material break
    # establishes how far the side extends down from the inferred plane.
    thick = []
    for v in views:
        dx, dz = v.center[[0, 2]]-center
        angle = np.arctan2(dz, dx)+np.linspace(-.6, .6, 27)
        side = np.column_stack((x+w/2*np.cos(angle), angle*0+height, z+d/2*np.sin(angle)))
        steps = np.arange(.004, min(height*.5, .12), .004)
        pts = side - steps[:, None, None]*[0., 1., 0.]
        good = np.sum(_votes([v], "wood", pts), axis=1) >= len(side)*.7
        if good[0] and not good.all():
            thick.append(steps[np.argmin(good)-1])
    t = np.median(thick) if len(thick) >= 2 else .001
    # Piecewise rectangular sections follow the observed elliptical hull.
    parts = []
    for factor in np.linspace(-.9, .9, 10):
        parts.append(_box([x, height-t/2, z+factor*d/2], [w*np.sqrt(1-factor**2), t, d/10]))
    # Trace the peaks of metal support in successively higher cross sections.
    # Inward slope is fit from visible lower sections before top occlusion.
    h = height-t
    samples = _lattice(center, .5*max(w, d), np.linspace(.1*h, .52*h, 7))
    votes = _votes(views, "metal", samples)
    for foot, patch, peak in _blobs(samples[:, :, 0], votes[:, :, 0], 4):
        if peak < 5 or np.linalg.norm(foot[[0, 2]]-center) > max(w, d)/2 or len(parts) >= 34:
            continue
        track, radii = [foot], []
        for i in range(1, samples.shape[2]):
            pts = samples[:, :, i]
            local = np.linalg.norm(pts[..., [0, 2]]-track[-1][[0, 2]], axis=2) < .05
            weights = local*votes[:, :, i]
            if weights.max() < 3:
                break
            inside = weights >= max(3., .72*weights.max())
            track.append(np.average(pts[inside], axis=0, weights=weights[inside].astype(float)**3))
            radii.append(np.sqrt(inside.sum())*.012)
        if len(track) < 4:
            continue
        xyz = np.array(track)
        design = np.column_stack((xyz[:, 1], np.ones(len(xyz))))
        line = np.linalg.lstsq(design, xyz[:, [0, 2]], rcond=None)[0]
        if np.linalg.norm(line[0]) > .6:
            continue
        width = np.median(radii)
        for level in h*np.arange(.125, 1., .25):
            px, pz = [level, 1.] @ line
            parts.append(_box([px, level, pz], [width, h/4, width]))
    return _item("coffeeTable", parts, frames)


def _wheel_centers(views, candidates, center, seat):
    """Re-triangulate individual low dark components before fitting any spokes."""
    targets = np.array([[center[0]+d[0], r/2, center[1]+d[1]] for d, _, r in candidates])
    observations = [[] for _ in candidates]
    for v in views:
        uv = v.project(targets)
        _, _, stats, locations = cv2.connectedComponentsWithStats(v.mask("frame"))
        for meta, location in zip(stats[1:], locations[1:]):
            x, y, w, h, count = meta
            if count < 16 or min(w, h) < .45*max(w, h) or min(x, y) < 1:
                continue
            distance = np.linalg.norm(uv-location, axis=1)
            i = np.argmin(distance)
            if distance[i] > .72*max(w, h):
                continue
            depth = v.pose[2, :3] @ targets[i]+v.pose[2, 3]
            diameter = np.sqrt(count)*depth/v.k[0, 0]
            if seat*.05 < diameter < seat*.32:
                observations[i].append((v.ray(location), v.center, diameter))
    hubs = []
    for track in sorted(observations, key=len, reverse=True):
        if len(track) < 2:
            continue
        rays, origins, diameters = map(np.array, zip(*track))
        weights = diameters > .72*np.median(diameters)
        if weights.sum() < 2:
            continue
        hub = _triangulate(rays[weights], origins[weights])
        delta = hub[[0, 2]]-center
        if not .01 < hub[1] < .25*seat or any(np.linalg.norm(delta-d) < seat*.22 for d, *_ in hubs):
            continue
        hubs.append((delta, hub[1], np.median(diameters[weights])))
    if len(hubs) >= 3:
        return hubs[:6]
    return [(d, r/2, r) for d, _, r in candidates[:6]]


def _caster_boxes(views, wheels, center, seat, bottom, yaw):
    x, z = center
    if not wheels:
        return []
    hubs = _wheel_centers(views, wheels, center, seat)
    wheel_level = np.median([v[1] for v in hubs])
    diameter = np.median([v[2] for v in hubs])
    radius = diameter/2
    # Estimate slope by sampling metal along every radial support. Offset
    # the section center at each end to maintain caster-to-hub contact.
    ts = np.linspace(.18, .86, 7)
    levels = np.linspace(wheel_level, min(bottom, .5*seat), 42)
    rays = np.array([d for d, *_ in hubs])
    samples = np.empty((len(rays), len(ts), len(levels), 3))
    samples[..., [0, 2]] = center + rays[:, None, None, :]*ts[:, None, None]
    samples[..., 1] = levels
    votes = _votes(views, 'metal', samples).astype(float)
    profile = np.sum(votes**4, axis=0)
    y = (profile @ levels)/np.maximum(profile.sum(axis=1), 1.)
    slope, height = np.linalg.lstsq(np.column_stack((ts, ts*0+1)), y, rcond=None)[0]
    height = np.clip(height, wheel_level, .5*seat)
    edge = np.clip(height+slope, wheel_level, wheel_level+radius)
    parts = []
    for delta, _, _ in hubs:
        length = np.linalg.norm(delta)
        heading = np.rad2deg(np.arctan2(-delta[1], delta[0]))
        parts.append(_box([x+delta[0], wheel_level, z+delta[1]], [diameter]*3, yaw))
        for t in np.linspace(.1, .9, 5):
            point = [x+t*delta[0], height+(edge-height)*t, z+t*delta[1]]
            parts.append(_box(point, [length/5, radius, radius], heading))
    check = [[x, y, z] for y in np.linspace(height, bottom, 10)]
    if bottom > height and np.median(_votes(views, "light", check)) >= 2:
        parts.append(_box([x, (height+bottom)/2, z], [diameter, bottom-height, diameter], yaw))
    return parts


def _corners(parts):
    signs = np.indices((2, 2, 2)).reshape(3, 8).T-.5
    points = signs*np.array([p["size"] for p in parts])[:, None, :]
    angles = np.radians([p["yaw"] for p in parts])[:, None]
    x, z = points[..., 0].copy(), points[..., 2].copy()
    points[..., 0] = x*np.cos(angles)+z*np.sin(angles)
    points[..., 2] = -x*np.sin(angles)+z*np.cos(angles)
    return points+np.array([p["center"] for p in parts])[:, None, :]


def _paint(uv, shape):
    mask = np.zeros(shape, np.uint8)
    for polygon in np.rint(uv*16).astype("i"):
        cv2.fillConvexPoly(mask, cv2.convexHull(polygon), 255, shift=4)
    return mask


def _cloth_crops(views, cloth):
    """Isolate local fabric regions with visible seams, not reference masks."""
    crops = []
    for v in views:
        pixels = v.project(_corners(cloth))
        if np.any(pixels.min(axis=(0, 1)) < 0) or np.any(pixels.max(axis=(0, 1)) >= (v.w, v.h)):
            continue
        low = np.maximum(np.floor(pixels.min(axis=(0, 1))).astype(int)-18, 0)
        high = np.minimum(np.ceil(pixels.max(axis=(0, 1))).astype(int)+19, [v.w, v.h])
        x, y = low
        w, h = high-low
        region = np.s_[y:y+h, x:x+w]
        base = _paint(pixels-low, (h, w))
        fabric = v.mask("fabric")[region]
        if cv2.countNonZero(fabric & base) < .45*cv2.countNonZero(base):
            continue
        # Only include local contiguous upholstery, avoiding an adjacent
        # sofa even where its color matches the seat upholstery.
        n, labels, stats, _ = cv2.connectedComponentsWithStats(fabric)
        keep = np.bincount(labels[base > 0], minlength=n) > stats[:, 4]*.25
        keep[0] = False
        expected = np.uint8(keep[labels])*255
        if not cv2.countNonZero(expected):
            continue
        ignore = v.mask("metal")[region] | v.mask("wood")[region]
        mask = cv2.dilate(base, np.ones((13, 13), np.uint8))
        ignore &= mask
        crops.append((v, low, expected, ignore, cv2.countNonZero(expected)))
    return crops


def _refine_cloth(views, parts, yaw):
    """Refit upholstery using robust reprojection in input views alone."""
    crops = _cloth_crops(views, parts[:2])
    if len(crops) < 3:
        return parts[:2]
    seat, back = parts[:2]
    width, thick, depth = seat["size"]
    x, y, z = seat["center"]
    bx, by, bz = back["center"]
    span, rise, depth_back = back["size"]
    top = by+rise/2
    axis = np.array([np.sin(np.radians(yaw)), np.cos(np.radians(yaw))])

    def profile(args):
        lean, thickness, height, gap, pad, seat_depth, across, back_width, offset = args
        parts = [_box([x, y+(thick-pad)/2, z], [across, pad, seat_depth], yaw)]
        lower = by-rise/2+gap
        vertical = height-lower
        for t in np.linspace(.1, .9, 5):
            px, pz = np.array([bx, bz])+axis*(offset-(1.-t)*lean)
            parts.append(_box([px, lower+vertical*t, pz], [back_width, vertical/5, thickness], yaw))
        return parts

    def loss(args):
        xyz = _corners(profile(args))
        distances = []
        for v, lo, expected, ignore, pixels in crops:
            rendered = _paint(v.project(xyz)-lo, expected.shape)
            diff = cv2.countNonZero((rendered ^ expected) & ~ignore)
            distances.append(diff/pixels)
        # Downweight partially obscured views but preserve distinct directions.
        return np.mean(np.minimum(distances, .35))

    values = [0., depth_back, top, 0., thick, depth, width, span, 0.]
    best = loss(values)
    step = np.array([depth*.11, depth_back*.18, .012, rise*.05, thick*.2,
                     depth*.035, width*.025, span*.025, depth*.023])
    for factor in [1., .5]:
        for i, amount in enumerate(step*factor):
            initial = values[i]
            for shift in (-1, 1, -2, 2):
                proposed = values.copy()
                proposed[i] = initial+shift*amount
                error = loss(proposed)
                if error+1e-6 < best:
                    best, values = error, proposed
    return profile(values)


def _back_brace(views, seat, top, yaw, remaining):
    """Measure a central metal bracket only where it spans seat and back."""
    x, y, z = seat["center"]
    width, pad, depth = seat["size"]
    front = np.array([np.sin(np.radians(yaw)), 0., np.cos(np.radians(yaw))])
    side = np.array([front[2], 0., -front[0]])
    levels = np.linspace(y-pad, top, 64)
    offsets = np.linspace(depth*.35, depth, 48)
    points = np.array([x, 0., z])+offsets[:, None]*front+levels[:, None, None]*[0., 1., 0.]
    hits = _votes(views, "metal", points)
    strong = hits >= max(4., .68*hits.max())
    good = strong.sum(axis=1) >= 2
    if good.sum() < 8 or min(levels[good]) > y or max(levels[good]) < y+pad:
        return []
    mid = [np.median(offsets[row]) for row in strong[good]]
    slope, start = np.linalg.lstsq(np.column_stack((levels[good], np.ones(len(mid)))), mid, rcond=None)[0]
    if abs(slope) > .65:
        return []
    centers = np.array([x, 0., z])+(levels[good, None]*slope+start)*front+levels[good, None]*[0., 1., 0.]
    span = np.linspace(-width*.15, width*.15, 25)
    votes = _votes(views, "metal", centers[:, None]+span[:, None]*side)
    across = np.median((votes >= max(4., .68*hits.max())).sum(axis=1))*(span[1]-span[0])
    thick = np.median(strong[good].sum(axis=1))*(offsets[1]-offsets[0])
    if min(across, thick) < .012 or max(across, thick) > .25*width:
        return []
    count = min(4, remaining)
    step = (centers[-1]-centers[0])/count
    return [_box(centers[0]+step*(i+.5), [across, step[1], thick], yaw) for i in range(count)]


def _seat_supports(views, center, level, thickness, width, yaw):
    x, z = center
    axis = np.array([np.cos(np.radians(yaw)), -np.sin(np.radians(yaw))])
    parts = []
    # Low dark components seed candidate wheel locations. Each radial arm
    # must also show metal evidence along a substantial fraction of the span.
    pts = _lattice(center, .88*width, [.07*level, .12*level], step=.01)
    weights = _votes(views, "frame", pts)
    wheels = []
    for foot, patch, peak in _blobs(pts[:, :, 0], weights[:, :, 0], max(4, .48*weights.max())):
        delta = foot[[0, 2]]-center
        if not .25*width < np.linalg.norm(delta) < width:
            continue
        arm = center+delta*np.linspace(.18, .92, 12)[:, None]
        heights = np.arange(.12*level, .42*level, .012)
        sample = np.zeros((len(heights), len(arm), 3))
        sample[..., [0, 2]] = arm
        sample[..., 1] = heights[:, None]
        support = _votes(views, "metal", sample)
        count = np.sum(support >= 2, axis=1)
        if count.max() < 7:
            continue
        elevation = heights[count >= .8*count.max()].mean()
        wheels.append((delta, elevation, np.sqrt(len(patch))*.01))
    parts.extend(_caster_boxes(views, wheels, center, level, level-thickness, yaw))
    # Armrests are paired wooden ledges only where corroborated in the views.
    for sign in (-1, 1):
        lateral = center + axis*width*sign/2
        heights = level + np.linspace(.07, .35, 15)
        patch = _lattice(lateral, width*.3, heights)
        votes = _votes(views, "wood", patch)
        index = int(np.argmax((votes.astype(float)**2).sum(axis=(0, 1))))
        weight = votes[:, :, index]
        strong = weight >= max(3., .6*weight.max())
        if strong.sum() < 10:
            continue
        surface = patch[:, :, index][strong]
        a, b = np.percentile(surface, [2, 98], axis=0)
        delta = b-a
        pos = (a+b)/2
        across, along = delta[[0, 2]] if not yaw % 180 else delta[[2, 0]]
        if not .025 < across < .17 or across > along or np.linalg.norm(pos[[0, 2]]-lateral) > .11:
            continue
        parts.append(_box(pos, [across, across/2, along], yaw))
        support = [[pos[0], y, pos[2]] for y in np.linspace(level, pos[1], 12)]
        if np.median(_votes(views, "metal", support)) >= 2:
            support_size = [across/2, pos[1]-level, across/2]
            parts.append(_box([pos[0], (pos[1]+level)/2, pos[2]], support_size, yaw))
    return parts


def _chair(views, method, desk_zone):
    surfaces = _surface_fit(_surfaces(views, "fabric"), method)
    pairs = []
    for _, seat, y, support, _ in surfaces:
        span = seat[2:]-seat[:2]
        xz = (seat[:2]+seat[2:])/2
        if len(support) < 3 or not (.22 < y < .8 and .25 < min(span) and max(span) < .78):
            continue
        for _, back, level, frames, _ in surfaces:
            size = back[2:]-back[:2]
            center = (back[2:]+back[:2])/2
            offset = center-xz
            if (len(frames) < 3 or not (.2 < level-y < 1.2 and .1 < np.linalg.norm(offset) < .55)
                    or min(size) > .22 or abs(max(size)-max(span)) > .15):
                continue
            if method == "hints" and desk_zone is not None and np.linalg.norm(desk_zone-xz) > 2:
                continue
            yaw = int(round(np.arctan2(*offset)*2/np.pi))*90
            if abs(yaw) == 180:
                yaw = 180
            width, depth = span if yaw % 180 == 0 else span[::-1]
            # The baseline contains a seat and back only.
            parts = [_box([xz[0], y-min(size)/2, xz[1]], [width, min(size), depth], yaw),
                     _box([center[0], (level+y)/2, center[1]], [max(size), level-y, min(size)], yaw)]
            pairs.append((support+frames, parts, xz, y, min(size), width, yaw))
    if not pairs:
        return None
    frames, parts, xz, y, thickness, width, yaw = max(pairs, key=lambda p: len(p[0]))
    if method != "simple":
        top = parts[1]["center"][1]+parts[1]["size"][1]/2
        parts = _refine_cloth(views, parts, yaw)
        thickness = parts[0]["size"][1]
        parts.extend(_seat_supports(views, xz, y, thickness, width, yaw))
        if len(parts) < 48:
            parts.extend(_back_brace(views, parts[0], top, yaw, 48-len(parts)))
    return _item("chair", parts, frames, yaw)

def _display(views, key, track, top, method):
    _, center, w, h, yaw, indices = track
    angle = np.radians(yaw)
    across = np.array([np.cos(angle), 0., -np.sin(angle)])
    normal = np.array([np.sin(angle), 0., np.cos(angle)])
    up = np.array([0., 1., 0.])
    if method == "simple":
        # Single plane baseline. The minimum display thickness is visual only.
        return _item(key, [_box(center, [w, h, .001], yaw)], indices, yaw)
    # Estimate the dark bezel around the light-emitting surface.
    edges = []
    for axis, length, tangent, span in ((across, w, up, h), (up, h, across, w)):
        for sign in (-1., 1.):
            p = center+sign*axis*(length/2+np.arange(.003, .06, .003)[:, None, None])
            q = p + tangent*np.linspace(-.4*span, .4*span, 15)[:, None]
            hits = _votes(views, "device", q)
            profile = np.median(hits, axis=1)
            run = np.flatnonzero(profile >= max(2, .7*profile.max()))
            if len(run):
                # A neighboring display can contribute a second dark border.
                first = np.split(run, np.flatnonzero(np.diff(run) > 1)+1)[0]
                edges.append(.003*(1+first[-1]))
    rim = np.median(edges) if edges else .0
    skin = max(.001, 2*rim)
    panel = _box(center-normal*skin/2, [w+2*rim, h+2*rim, skin], yaw)
    parts = [panel]
    # Recover the horizontal metal foot independently of the desktop.
    # A lifted screen can have a lifted base and a gap beneath.
    offsets = np.linspace(-.28*w, .28*w, 36)
    depths = np.linspace(-.3*w, .25*w, 36)
    if not top-.03 < center[1]-h/2 < top+.95:
        return _item(key, parts, indices, yaw)
    heights = np.arange(top-.03, center[1]-h/2, .01)
    grid = (center+offsets[:, None, None]*across+depths[:, None]*normal)
    samples = grid + (heights-center[1])[:, None, None, None]*up
    support = _votes(views, "metal", samples, top=True)
    level = np.argmax((support.astype(float)**2).sum(axis=(1, 2)))
    count = support[level]
    strong = count >= max(2., count.max()*.5)
    if np.count_nonzero(strong) > 20:
        u, v = np.nonzero(strong)
        x0, x1 = np.percentile(offsets[u], [1, 99])
        z0, z1 = np.percentile(depths[v], [1, 99])
        if x1-x0 > .08 and z1-z0 > .05:
            foot = center + (heights[level]-center[1])*up + (x1+x0)/2*across + (z1+z0)/2*normal
            thick = max(.001, min(heights[level], skin))
            parts.append(_box(foot-thick/2*up, [x1-x0, thick, z1-z0], yaw))
            post = center[1]-h/2-rim-heights[level]
            if post > .01 and np.max(_votes(views, "metal", grid+up*(heights[level]+post/2-center[1]))) >= 2:
                parts.append(_box(foot+post/2*up, [skin, post, skin], yaw))
    return _item(key, parts, indices, yaw)


def _furniture(views, method):
    objects = []
    surfaces = _surface_fit(_surfaces(views, "wood"), method)
    # In the hints pass, prior-free landmark tracks define candidate work
    # zones. A repeated emitting rectangle above the plane adds evidence
    # for a particular surface. No image labels or stored tracks are read.
    screens = _screens(views, method)
    desk = table = None
    if method == "hints":
        anchors = [track[1] for track in screens if len(track[-1]) >= 3]

        def votes(row):
            score, bounds, y, _, _ = row
            return score + sum(y < p[1] and np.all(bounds[:2] < p[[0, 2]])
                               and np.all(bounds[2:] > p[[0, 2]]) for p in anchors)

        surfaces.sort(key=votes, reverse=True)
    for row in surfaces:
        score, bounds, y, support, fill = row
        sx, sz = bounds[2:]-bounds[:2]
        if (desk is None and score > 1.6 and .52 < y < 1.3
                and sx > .85 and .35 < sz < 1.6 and fill > .8):
            desk = row
        if (table is None and score > 1.6 and .2 < y < .68
                and min(sx, sz) > .45 and max(sx, sz)/min(sx, sz) < 1.45 and .6 < fill < .9):
            table = row
    zone = None
    if desk is not None:
        _, bounds, y, support, _ = desk
        zone = (bounds[2:]+bounds[:2])/2
        w, d = bounds[2:]-bounds[:2]
        thick = _thickness(views, bounds, y)
        if thick is not None:
            parts = [_box([zone[0], y-thick/2, zone[1]], [w, thick, d])]
            if method != "simple":
                parts.extend(_supports(views, bounds, y, thick))
            objects.append(_item("desk", parts, support))
        # Screen names refer to their observed side of the workspace only.
        # Never fill an empty side by copying or mirroring the other one.
        used = set()
        for track in screens:
            _, center, sw, sh, _, seen = track
            sx, sz = center[[0, 2]]-zone
            if abs(sz) > d*.52 or abs(sx) > w*.52 or center[1] < y+sh*.42:
                continue
            if method == "hints" and (len(seen) < 3 or abs(sz) > d/2 or abs(sx) > w/2):
                continue
            name = "monitorLeft" if sx < 0 else "monitorRight"
            if name not in used:
                objects.append(_display(views, name, track, y, method))
                used.add(name)
    if table is not None:
        objects.append(_coffee(views, table, method))
    chair = _chair(views, method, zone)
    if chair:
        objects.append(chair)
    return objects


def fit_data(capture, images, method):
    """Return a review candidate; nothing in this output authorizes a write."""
    if method not in {"simple", "refine", "hints"}:
        raise ValueError("unsupported fitting profile")
    cv2.setNumThreads(1)
    views = _load(capture, images)
    result = dict(poses=[None]*len(images), shell=[None]*3, objects=[])
    for view in views:
        result["poses"][view.i] = view.pose.tolist()
    if len(views) >= 2:
        result["shell"], center = _shell(views)
        if center is not None:
            result["shellCenter"] = center
        result["objects"] = _furniture(views, method)
    known = {obj["id"] for obj in result["objects"]}
    result["unknown"] = [k for k in TARGETS if k not in known]
    return result
