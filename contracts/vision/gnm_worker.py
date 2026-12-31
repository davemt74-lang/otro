"""One offline GNM v4 CPU operation. Invoke with python -I -B -S in an empty cwd.

The launcher authenticates the installation and is the sole source of 'root'.
Only the payload is user data. The audit hook limits accidental Python I/O in
the reviewed code. It does not sandbox untrusted native libraries.
"""
import base64
import io
import json
import os
from pathlib import Path
import sys


def require(condition):
    if not condition:
        raise ValueError("Unsupported input or model")


def offline(event, args):
    if event.startswith(("socket.", "subprocess.", "_winapi.CreateProcess", "os.exec",
                         "os.spawn", "os.fork", "os.posix_spawn", "os.startfile", "urllib.",
                         "http.client.", "webbrowser.")) or event in {
            "os.system", "os.rename", "os.remove", "os.mkdir", "os.rmdir", "os.link",
            "os.symlink", "os.truncate", "os.chmod", "os.chown", "os.chroot", "os.chdir",
            "os.kill", "os.killpg", "os.walk"}:
        raise PermissionError
    if event == "open":
        path, _, flags = args
        if flags & (os.O_CREAT | os.O_WRONLY | os.O_RDWR | os.O_TRUNC | os.O_APPEND):
            raise PermissionError
        if not isinstance(path, int):
            normalized = os.fsdecode(path).replace("\\", "/").casefold()
            if normalized.startswith(("//", "/dev/video", "/dev/input", "/dev/audio",
                                      "/dev/snd", "/dev/media", "/dev/v4l", "/proc/self/fd")):
                raise PermissionError


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def local(root, name):
    path = root / name
    require(path.resolve(strict=True) == path)
    return path


def shape(root, name):
    from gnm.shape import gnm_numpy
    path = local(root, "models/gnm-v4/v4_0/gnm_" + name + ".npz")
    model = gnm_numpy.GNM.from_custom_file(str(path))
    expected = {
        "body": (37105, 64, 352, 383, "bone_aligned"),
        "head": (17821, 4, 253, 383, "world_aligned"),
        "openxr_head": (17821, 4, 126, 68, "world_aligned"),
    }
    require(str(model.version) == "4.0" and (
        model.num_vertices, model.num_joints, model.identity_dim, model.expression_dim,
        str(model.rotation_frame)) == expected[name])
    return model


def wireframe(model, vertices, pose):
    """Cluster exterior vertices in bind space. Posing leaves topology intact."""
    import numpy as np
    require(vertices.shape == (model.num_vertices, 3) and np.isfinite(vertices).all()
            and np.abs(vertices).max() < 4)
    body = model.num_joints == 64
    exterior = model.vertex_group_mask("skin" if body else "skin_exterior")
    skin = np.flatnonzero(exterior)
    lookup = np.full(len(vertices), -1, dtype=np.int32)
    quads = model.quads
    edges = np.stack([quads.ravel(), np.roll(quads, -1, axis=1).ravel()], axis=1)
    edges = edges[exterior[edges].all(axis=1)]
    size = .018 if body else .0045
    for _ in range(6):
        # The bind template is the same for every subject and every expression.
        cells = np.floor(model.template_vertex_positions[skin] / size).astype(np.int32)
        _, inv, counts = np.unique(cells, axis=0, return_inverse=True, return_counts=True)
        if len(counts) <= 7000:
            lookup[skin] = inv.ravel()
            pairs = np.sort(lookup[edges], axis=1)
            pairs = np.unique(pairs[pairs[:, 0] < pairs[:, 1]], axis=0)
            if 500 <= len(pairs) <= 18500:
                points = np.zeros((len(counts), 3), dtype=np.float64)
                np.add.at(points, inv.ravel(), vertices[skin])
                points /= counts[:, None]
                return {"points": points.round(5).tolist(), "edges": pairs.tolist(),
                        "units": "m", "pose": pose}
        size *= 1.15
    raise ValueError("Unsupported mesh")


def refit_body(body, head, identity):
    """Fit displacement at corresponding surface vertices, never pad coefficients."""
    import numpy as np
    left, right = [model.vertex_group_indices("hockey_mask") for model in (body, head)]
    require(len(left) == len(right) == 4592 and identity.shape == (253,))
    a = body.template_vertex_positions[left].astype(np.float64)
    b = head.template_vertex_positions[right].astype(np.float64)
    a -= a.mean(0)
    b -= b.mean(0)
    # The two v4 neutral surfaces differ by translation and vertex ordering.
    # In batches, find a bijection and reject any topological mismatch.
    indices = []
    squared = (a * a).sum(1)
    for block in np.array_split(b, 72):
        distance = squared[None, :] + (block * block).sum(1)[:, None] - 2 * block @ a.T
        indices.extend(distance.argmin(1))
    require(len(set(indices)) == len(left) and np.max(np.abs(a[indices] - b)) < 1e-6)
    basis = body.vertex_identity_basis[:, left[indices], :].astype(np.float64)
    basis -= basis.mean(1, keepdims=True)
    basis = basis.reshape(352, -1)
    displacement = head(identity=identity)[right] - head.template_vertex_positions[right]
    displacement -= displacement.mean(0)
    target = displacement.ravel()
    weights = np.linalg.solve(basis @ basis.T + 1e-4 * np.eye(352), basis @ target)
    require(np.isfinite(weights).all() and np.abs(weights).max() <= 6)
    residual = np.linalg.norm(weights @ basis - target)
    require(residual < .20 * np.linalg.norm(target) + 1e-5)
    return weights.astype(np.float32)


def avatar(root, verify, pose):
    import numpy as np
    body = shape(root, "body")
    require(body.deformation_rig.num_deformation_joints == 88 and body.deformation_rig.has_helper_joints)
    samples = {
        "neutral": {},
        "wave": {"left_arm": (0, -.4, .95), "left_elbow": (0, .15, 1.07), "head": (0, -.12, .05)},
        "bend": {"right_leg": (-.62, 0, 0), "right_knee": (1.2, 0, 0),
                 "right_elbow": (-.64, .4, -.45)},
    }
    joints = body.joint_names
    for name in samples if verify else [pose]:
        world = np.zeros((64, 3), dtype=np.float32)
        for joint, vector in samples[name].items():
            world[joints.index(joint)] = vector
        rotations = body.world_aligned_to_bone_aligned_rotations(world)
        require(np.allclose(body.bone_aligned_to_world_aligned_rotations(rotations), world, atol=1e-5))
        vertices = body(rotations=rotations)
        preview = wireframe(body, vertices, name)
        if not verify:
            return preview
        # Exercise deformation helpers as well as the 64 joint controls.
        transforms = body.get_posed_joint_transforms(
            np.zeros(352, np.float32), rotations, np.zeros(3, np.float32))
        posed = transforms[:, :3, 3]
        if name == "neutral":
            rest = vertices
            at_rest = posed
            require(np.allclose(rest, body.template_vertex_positions, atol=1e-5))
        elif name == "wave":
            require(posed[joints.index("left_hand"), 1] > 1.55)
            right = joints.index("right_hand")
            require(np.allclose(posed[right], at_rest[right], atol=1e-5))
            require(np.max(np.abs(vertices - rest)) > .25)
        else:
            foot = joints.index("right_foot")
            require(posed[foot, 1] - at_rest[foot, 1] > .1)
            require(np.max(np.abs(vertices - rest)) > .1)
    head, xr = shape(root, "head"), shape(root, "openxr_head")
    seed = np.zeros(253, np.float32)
    seed[0], seed[91] = .75, -.4
    fitted = refit_body(body, head, seed)
    require(np.max(np.abs(body(identity=fitted) - rest)) > .001)
    blink = np.zeros(68, np.float32)
    blink[xr.expression_names.index("eyes_closed_l")] = .9
    require(np.max(np.abs(xr(expression=blink) - xr())) > .002)
    return {"cpu": True, "controls": 64, "helpers": 24, "samples": list(samples),
            "refit": [253, 352], "openxr": 68}


def expression(root, verify, pose, controls):
    import numpy as np
    from ai_edge_litert.interpreter import Interpreter
    from gnm.shape.conversion.openxr.openxr_to_pca.openxr_to_pca_converter import OpenXRToPCAConverter
    head, xr = shape(root, "head"), shape(root, "openxr_head")
    converter = OpenXRToPCAConverter(head, xr)
    folder = local(root, "models/gnm-expression-mapper-v4/v4_0/tflite/gnm_head_pca_to_openxr")
    meta = json.loads(local(folder, "metadata.json").read_bytes(), object_pairs_hook=unique)
    require(meta["gnm_shape_version"] == "V4_0" and meta["gnm_shape_variant"] == "HEAD"
            and meta["input_dimension"] == 383 and meta["output_dimension"] == 68
            and meta["input_expression_names"] == list(head.expression_names)
            and meta["output_expression_names"] == list(xr.expression_names))
    # Use the same learned graph as the upstream wrapper, without importing
    # TensorFlow or invoking any remote/cache-based GNM factory.
    mapper = Interpreter(model_path=str(local(folder, "model.tflite")), num_threads=1)
    mapper.allocate_tensors()
    [source], [target] = mapper.get_input_details(), mapper.get_output_details()
    require(tuple(source["shape"]) == (1, 383) and tuple(target["shape"]) == (1, 68)
            and source["dtype"] == target["dtype"] == np.float32)
    demos = {"neutral": None, "wave": "eyes_closed_l", "right": "eyes_closed_r", "bend": "jaw_drop"}
    for name in demos if verify else [pose]:
        values = np.zeros(68, dtype=np.float32)
        if name == "custom":
            values[:] = controls
        elif demos[name]:
            index = xr.expression_names.index(demos[name])
            values[index] = .9
        pca = converter(values)
        require(pca.shape == (383,) and np.isfinite(pca).all())
        mapper.set_tensor(source["index"], pca[None])
        mapper.invoke()
        returned = mapper.get_tensor(target["index"])[0]
        require(np.isfinite(returned).all() and returned.min() >= 0 and returned.max() <= 1.001)
        vertices = head(expression=pca)
        preview = wireframe(head, vertices, name)
        if not verify:
            return preview
        if name == "neutral":
            require(np.max(np.abs(pca)) < 1e-6 and returned.max() < .15)
            rest = vertices
        else:
            require(returned.argmax() == index and returned[index] > .4)
            require(np.max(np.abs(vertices - rest)) > .002)
    return {"cpu": True, "openxr": 68, "pca": 383, "samples": ["neutral", "left", "right", "jaw"]}


def portrait(encoded):
    import numpy as np
    from PIL import Image, ImageOps
    raw = base64.b64decode(encoded, validate=True)
    require(0 < len(raw) <= 4 * 1024 * 1024)
    with Image.open(io.BytesIO(raw), formats=["JPEG", "PNG"]) as image:
        w, h = image.size
        require(192 <= min(w, h) and max(w, h) <= 4096 and w * h <= 9_000_000
                and getattr(image, "n_frames", 1) == 1)
        require(image.mode in {"L", "RGB", "RGBA"} and "transparency" not in image.info)
        if image.mode == "RGBA":
            require(image.getchannel("A").getextrema() == (255, 255))
        image = ImageOps.exif_transpose(image).convert("RGB")
        image.thumbnail((1024, 1024))
        return np.asarray(image, dtype=np.uint8)


def synthetic_portrait(head):
    """Software-rasterized neutral v4 Head, without a camera or a photo."""
    from PIL import Image, ImageDraw
    import numpy as np
    image = Image.new("RGB", (640, 640), "#c1c7cc")
    draw = ImageDraw.Draw(image)
    verts, triangles = head(), head.triangles
    xy = np.rint((verts[:, :2] - [0, .28]) * [2070, -2070] + 320).astype(int)
    tri = verts[triangles]
    normal = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    normal /= np.maximum(1e-12, np.linalg.norm(normal, axis=1, keepdims=True))
    light = .43 + .57 * np.abs(normal @ np.array([-.25, .4, .88]))
    tones = np.tile([219, 168, 138], (len(triangles), 1))
    for group, color in [("upper_lip", [166, 77, 69]), ("lower_lip", [181, 93, 84]),
                         ("scleras", [220, 215, 210]), ("irises", [67, 56, 45]),
                         ("pupils", [28, 29, 28])]:
        tones[head.vertex_group_mask(group)[triangles].all(axis=1)] = color
    colors = (tones * light[:, None]).astype(int).tolist()
    for i in np.argsort(tri[:, :, 2].mean(axis=1)):
        draw.polygon(xy[triangles[i]].ravel().tolist(), fill=tuple(colors[i]))
    for x in (256, 384):
        draw.arc((x - 43, 237, x + 43, 267), 190, 350, fill="#634739", width=6)
    # Leave space for the regressor's complete detection box. Its chin
    # extent can fall outside the original raster even with a centered head.
    framed = Image.new("RGB", (832, 832), "#c1c7cc")
    framed.paste(image, (96, 96))
    return np.asarray(framed, dtype=np.uint8)


def single_subject(model, image, checkpoint):
    from gnm.prediction.predictors.detectors.iterative_detector import IterativeDetector
    import numpy as np
    h, w = image.shape[:2]
    detector = IterativeDetector(model=model)
    [box] = detector.predict_from_image(image)
    # This detector returns at most one candidate. Independently examine both
    # halves of the frame for a second confident, spatially distinct face.
    require(box.confidence >= .965 and box.width >= .28 * min(h, w)
            and 0 <= box.left < box.right <= w and 0 <= box.top < box.bottom <= h)
    checkpoint("face")
    for name, x, y, ww, hh in [("left", 0, 0, w*3//5, h), ("right", w*2//5, 0, w*3//5, h),
                               ("top", 0, 0, w, h*3//5), ("bottom", 0, h*2//5, w, h*3//5)]:
        crop = np.ascontiguousarray(image[y:y+hh, x:x+ww])
        for other in detector.predict_from_image(crop):
            if other.confidence >= .965:
                require(np.linalg.norm(other.center + [x, y] - box.center) < .35 * box.width)
        checkpoint(name)
    result = model.predict_from_image(image, roi=model.roi_from_box(box))
    points, sigma = result.image_coordinates, result.normalized_sigmas
    require(points.shape == (1, 729, 2) and np.isfinite(points).all() and sigma is not None
            and np.isfinite(sigma).all() and sigma.min() >= 0 and sigma.mean() <= .035)
    return box


def bounded_identity(values):
    """Use the v4 GMRProcessor identity RMS cap, preserving the fitted direction."""
    import numpy as np
    require(values.shape == (253,) and np.isfinite(values).all())
    # Individual components need not fit a per-axis interval. Accumulate
    # in double precision to avoid overflow even with large float32 inputs.
    coeffs = values.astype(np.float64, copy=True)
    rms = np.sqrt(np.mean(np.square(coeffs)))
    require(np.isfinite(rms))
    if rms > 1.5:
        coeffs *= 1.5 / rms
    return coeffs.astype(np.float32)


def likeness(root, verify, encoded):
    def checkpoint(name):
        # Only the installer's synthetic test has a progress channel. A real
        # fit emits one final response and no subject or detection information.
        if verify and sys.argv[1:] == ["--install-progress"]:
            print("@" + name, flush=True)

    import numpy as np
    head = shape(root, "head")
    image = synthetic_portrait(head) if verify else portrait(encoded)
    checkpoint("fixture")
    h, w = image.shape[:2]
    from gnm.prediction.predictors.backends.tflite import TFLiteOptions
    from gnm.prediction.predictors.core.camera import PinholeIntrinsics
    from gnm.prediction.predictors.landmarks import LandmarkModel
    from gnm.prediction.predictors.gmr import GMRModel
    import cv2
    cv2.setNumThreads(1)
    options = TFLiteOptions(accelerator="cpu", num_threads=1)
    glr = local(root, "models/glr-v4/v4_0/tflite/glr_head_large")
    gmr = local(root, "models/gmr-v4/v4_0/tflite/gmr_head")
    for folder in [glr, gmr]:
        for name in ["model.tflite", "metadata.json"]:
            require(local(folder, name).is_file())
    detector = LandmarkModel.from_custom_dir(str(glr), backend_options=options)
    try:
        checkpoint("detector")
        box = single_subject(detector, image, checkpoint)
    finally:
        detector.backend.close()
    del detector
    checkpoint("landmarks")
    regressor = GMRModel.from_custom_dir(str(gmr), backend_options=options,
                                         signature="inference_with_camera_to_image")
    try:
        checkpoint("regressor")
        roi = regressor.roi_from_box(box)
        camera = PinholeIntrinsics.from_image_sizes([(w, h)])
        prediction = regressor.predict_from_rois([image], [roi], camera_to_image=camera.crop([roi]))
        require(prediction.identity.shape == (1, 253) and prediction.expression.shape == (1, 383)
                and str(prediction.gnm_shape_version) == "4.0")
        coeffs = bounded_identity(prediction.identity[0])
    finally:
        regressor.backend.close()
    checkpoint("identity")
    # Leave expression, head motion, original image and identity vectors behind.
    preview = wireframe(head, head(identity=coeffs), "neutral")
    if verify:
        return {"cpu": True, "landmarks": 729, "identity": 253, "synthetic": True}
    return preview


def run():
    require(sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode)
    os.environ.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1",
                      CUDA_VISIBLE_DEVICES="", OPENCV_OPENCL_RUNTIME="disabled", JAX_PLATFORMS="cpu")
    sys.addaudithook(offline)
    raw = sys.stdin.buffer.read(6_000_001)
    require(0 < len(raw) <= 6_000_000)
    message = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    require(isinstance(message, dict) and set(message) == {"root", "pack", "task", "payload"})
    pack, task, payload = message["pack"], message["task"], message["payload"]
    require(isinstance(payload, dict))
    require((pack in ("avatar", "expression") and task in ("verify", "preview"))
            or (pack == "likeness" and task in ("verify", "fit")))
    pose, controls = "wave", None
    if task == "verify":
        require(not payload)
    elif task == "preview":
        if pack == "expression" and set(payload) == {"openxr"}:
            controls = payload["openxr"]
            require(isinstance(controls, list) and len(controls) == 68
                    and all(type(v) in (int, float) and 0 <= v <= 1 for v in controls))
            pose = "custom"
        else:
            pose = payload.get("pose", "wave")
            require(set(payload) <= {"pose"} and pose in ("wave", "bend", "neutral"))
    else:
        require(set(payload) == {"image"} and isinstance(payload["image"], str)
                and 0 < len(payload["image"]) <= 5_592_408)

    root = Path(message["root"])
    require(root.is_absolute() and not str(root).replace("\\", "/").startswith("//"))
    root = root.resolve(strict=True)
    source, lib = local(root, "source"), local(root, "lib")
    require(source.is_dir() and lib.is_dir())
    sys.path[:0] = [str(source), str(lib)]
    if os.name == "nt":
        # Keep handles alive for delayed native imports in the selected wheels.
        dll_dirs = [os.add_dll_directory(str(local(lib, d)))
                    for d in ("numpy.libs", "scipy.libs", "ai_edge_litert", "cv2")
                    if (lib / d).is_dir()]
    if pack == "avatar":
        result = avatar(root, task == "verify", pose)
    elif pack == "expression":
        result = expression(root, task == "verify", pose, controls)
    else:
        result = likeness(root, task == "verify", payload.get("image"))
    reply = json.dumps({"ok": True, "pack": pack, "task": task, "result": result},
                       allow_nan=False, separators=(",", ":"))
    require(len(reply) < 1_048_576)
    return reply


if __name__ == "__main__":
    try:
        print(run())
    except Exception as exc:
        # Report only a worker step and exception category. Never forward file
        # paths, image data, coefficients or native exception text.
        step = 0
        trace = exc.__traceback__
        while trace:
            if trace.tb_frame.f_code.co_filename == __file__:
                if trace.tb_frame.f_code.co_name != "require":
                    step = trace.tb_lineno
            trace = trace.tb_next
        print(json.dumps({"ok":False, "step":step, "category":type(exc).__name__}))
        raise SystemExit(1) from None
