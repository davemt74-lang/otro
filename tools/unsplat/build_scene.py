"""Build only the reviewed numeric boxes. No source scene, backgrounds or plugins."""
import bpy
import json
import math
import os
import runpy
import sys

if bpy.app.version != (4, 3, 2) or os.getuid() != 65534:
    raise RuntimeError("unqualified local runtime")
bpy.ops.wm.read_factory_settings(use_empty=True)
data = json.load(open("/boxes.json", encoding="utf-8"))
objects = {}
for part in data:
    key = part["id"]
    points, faces = objects.setdefault(key, ([], []))
    center, size, angle = part["center"], part["size"], math.radians(part["yaw"])
    c, s = math.cos(angle), math.sin(angle)
    start = len(points)
    for i in range(8):
        x, y, z = [size[j] * (.5 if (i >> j) & 1 else -.5) for j in range(3)]
        # Map the Y-up fit into Blender Z-up, preserving handedness.
        points.append((center[0]+x*c+z*s, -(center[2]+z*c-x*s), center[1]+y))
    for loop in [(0,2,3,1), (4,5,7,6), (0,1,5,4), (2,6,7,3), (0,4,6,2), (1,3,7,5)]:
        faces.append([i+start for i in loop])

for key, (points, faces) in objects.items():
    mesh = bpy.data.meshes.new(key)
    mesh.from_pydata(points, [], faces)
    mesh.update()
    obj = bpy.data.objects.new(key, mesh)
    bpy.context.scene.collection.objects.link(obj)

# Explicitly empty. No physical properties follow from material appearance.
with open("/tmp/materials.json", "w", encoding="utf-8") as output:
    json.dump({}, output)
sys.argv = ["blender", "--", "/output", "/tmp/materials.json"]
runpy.run_path("/export_edit_scene.py", run_name="__main__")
