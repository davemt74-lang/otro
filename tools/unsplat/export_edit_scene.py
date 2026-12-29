"""Unsplat scene (.blend) -> what the physics editor (app/) loads: a light mesh of the scene and its physics shapes.
Usage: blender -b <scene.blend> --python tools/export_edit_scene.py -- <out_dir> <materials.json>
The .blend is never saved. Frame of both files: the viewer's (Blender X, Z, -Y), metres.
  <out_dir>/edit.glb      every rendered mesh, modifiers applied, no materials or pictures (drawn plain grey in the page)
  <out_dir>/shapes.json   presets = the entries of materials.json that carry physics values;
                          shapes = the boxes of the Physics collection: name (as in the USD), material, fixed, size, volume, corners, faces"""
import json, os, re, sys
import bpy

argv = sys.argv[sys.argv.index("--") + 1:]
OUT, MATS = os.path.abspath(argv[0]), argv[1]
os.makedirs(OUT, exist_ok=True)
safe = lambda name: re.sub(r"[^A-Za-z0-9_]", "_", name)

REN = set()


def walk(lc, off):
    off = off or lc.exclude or lc.collection.hide_render
    if not off:
        REN.update(o.name for o in lc.collection.objects if not o.hide_render)
    for ch in lc.children:
        walk(ch, off)


walk(bpy.context.view_layer.layer_collection, False)
phys = bpy.data.collections.get("6_Physics") or bpy.data.collections.get("Physics")
pnames = {o.name for o in phys.all_objects} if phys else set()
for o in bpy.context.view_layer.objects:
    o.select_set(False)
n = 0
for name in sorted(REN - pnames):
    o = bpy.data.objects[name]
    if o.type not in ("MESH", "CURVE", "SURFACE", "FONT", "META"):
        continue
    try:
        o.select_set(True)
        n += 1
    except RuntimeError:                                         # rendered but hidden in the viewport: left out of the grey mesh
        pass
bpy.ops.export_scene.gltf(filepath=os.path.join(OUT, "edit.glb"), export_format="GLB", use_selection=True, export_apply=True, export_yup=True,
                          export_materials="NONE", export_texcoords=False, export_animations=False, export_cameras=False, export_lights=False)

table = json.load(open(MATS, encoding="utf-8"))
presets = {k: dict(color=v.get("color", "#9aa1ad"), density=v["density"], static_friction=v["friction"][0], dynamic_friction=v["friction"][1],
                   restitution=v.get("restitution", 0.1),
                   **{x: v[x] for x in ("friction_combine", "contact_stiffness", "contact_damping") if x in v}) for k, v in table.items() if isinstance(v, dict) and "density" in v and "friction" in v}
shapes = []
for o in (phys.all_objects if phys else []):
    if o.type != "MESH":
        continue
    M = o.matrix_world
    pts = [M @ v.co for v in o.data.vertices]
    d = o.dimensions
    shapes.append(dict(name=safe(o.name), material=str(o.get("material", "")), fixed=bool(o.get("fixed", True)),
                       size=[round(float(v), 3) for v in d], volume=round(float(d.x * d.y * d.z), 5),
                       points=[[round(p.x, 4), round(p.z, 4), round(-p.y, 4)] for p in pts],
                       faces=[list(p.vertices) for p in o.data.polygons]))
json.dump(dict(scene=os.path.splitext(os.path.basename(bpy.data.filepath))[0], presets=presets, shapes=shapes), open(os.path.join(OUT, "shapes.json"), "w"), separators=(",", ":"))
print("EDITEXP meshes", n, "shapes", len(shapes), "presets", len(presets), "missing presets", sorted({s["material"] for s in shapes} - set(presets)),
      "glb MB %.1f" % (os.path.getsize(os.path.join(OUT, "edit.glb")) / 1e6), "DONE", flush=True)
