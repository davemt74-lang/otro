"""The only fitter entry point. No QA code, scene reader or connector is mounted."""
import errno
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys

sys.path.insert(0, "/packages")
import cv2
import numpy as np

cv2.setNumThreads(1)
cv2.ocl.setUseOpenCL(False)
if cv2.__version__ != "4.10.0" or np.__version__ != "1.26.4":
    raise RuntimeError("unqualified local runtime")
if os.getuid() != 65534 or Path("/workspace").exists() or Path("/input/private").exists():
    raise RuntimeError("private paths must be absent")
try:
    socket.socket()
except PermissionError as error:
    assert error.errno == errno.EPERM
else:
    raise RuntimeError("network is available")

spec = importlib.util.spec_from_file_location("fit", "/solver.py")
solver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(solver)
source = Path("/input")
description = json.loads((source / "capture.json").read_bytes())
frames = [cv2.imread(str(source / item["image"]), cv2.IMREAD_COLOR) for item in description["frames"]]
answer = solver.fit_data(description, frames, sys.argv[1])
Path("/output/answer.json").write_text(json.dumps(answer, allow_nan=False, separators=(",", ":")))
