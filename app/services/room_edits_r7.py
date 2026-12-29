"""Pure Studio 01 journal replay. No grants, I/O, actor storage or scene events."""
from copy import deepcopy
import re
from .room_motion_r7 import check_move, check_placement, pose_layout
from .private_store import Refused, _json


def require(ok):
    if not ok:
        raise Refused("invalid_room_edit")


def exact(obj, fields):
    require(type(obj) is dict and set(obj) == set(fields.split()))


def number(v):
    return type(v) is int and abs(v) < 2**53


def text(value, limit):
    return (type(value) is str and len(value) <= limit and
            all(c.isprintable() or c == " " for c in value))


def original(layout, notes):
    edit = layout["edit"]
    poses = {}
    if edit["shiftUm"] or edit["yawDeg"]:
        poses["desk"] = dict(x=edit["shiftUm"], z=0, yaw=edit["yawDeg"])
    return dict(poses=poses, marks={}, zones={}, notes=deepcopy(notes))


def field_value(doc, name, field):
    if field == "zone":
        return doc["zones"].get(name)
    if field == "pose":
        return doc["poses"].get(name, dict(x=0, z=0, yaw=0))
    if field == "note":
        return doc["notes"].get(name, "")
    return doc["marks"].get(name+"."+field, {}).get("value", "" if field == "label" else False)


def _validate_step(r0, step):
    """All proposals enter the stored journal, including those the owner declined."""
    exact(step, "id field value at source")
    name, field, value = step["id"], step["field"], step["value"]
    require(type(name) is str and type(field) is str and number(step["at"]) and step["at"] >= 0)
    require(step["source"] in ("owner", "suggestion", "import", "revert"))
    require(field in ("pose", "label", "lock", "support", "note", "zone"))
    if field == "zone":
        require(re.fullmatch(r"zone([1-9]|1[0-6])", name))
        if value is not None:
            exact(value, "label x z w d")
            require(text(value["label"], 48) and value["label"].strip())
            x, z, w, d = [value[k] for k in ("x", "z", "w", "d")]
            require(all(number(n) for n in (x, z, w, d)) and min(w, d) > 0
                    and 2*abs(x)+w <= 5880000 and 2*abs(z)+d <= 4380000)
    else:
        require(name in r0["objects"])
        if field == "pose":
            exact(value, "x z yaw")
            require(r0["objects"][name]["block"] is not None)
            require(all(number(n) and abs(n) <= 6000000 for n in value.values())
                    and value["yaw"] in (0, 90, 180, 270))
        elif field in ("lock", "support"):
            require(type(value) is bool)
            if field == "support":
                require(r0["objects"][name]["parentId"] == "desk")
        else:
            require(text(value, 1000 if field == "note" else 48))
    return name, field, value


def replay(r0, doc, journal, device, previous, parents):
    """Derive the published layout. Browser transforms and approval flags are never inputs."""
    exact(journal, "steps origin choices")
    steps, origin, choices = journal["steps"], journal["origin"], journal["choices"]
    require(type(steps) is list and 0 < len(steps) <= 64 and type(choices) is list)
    require(type(origin) is str and origin in parents)
    if origin != previous:
        require(len(choices) == len(steps) and all(c in ("mine", "latest") for c in choices)
                and "mine" in choices)
    else:
        require(not choices)
    current = deepcopy(doc)
    inverse = []
    decisions = {}
    for index, step in enumerate(steps):
        name, field, value = _validate_step(r0, step)
        if choices:
            # A choice applies to the complete field history, including steps
            # separated by edits to another field. Never select half a move.
            choice = choices[index]
            require(decisions.setdefault((name, field), choice) == choice)
            if choice == "latest":
                continue
        old = field_value(current, name, field)
        inverse.append(dict(id=name, field=field, value=deepcopy(old)))
        if field == "pose":
            for item, obj in r0["objects"].items():
                if item == name or obj["parentId"] == name:
                    require(not field_value(current, item, "lock"))
            target = dict(current["poses"])
            if any(value.values()):
                target[name] = value
            else:
                target.pop(name, None)
            if target != current["poses"]:
                check_move(r0, current["poses"], target)
            current["poses"] = target
            for child, obj in r0["objects"].items():
                if obj["parentId"] == name:
                    current["marks"][child+".pose"] = dict(value=value, at=step["at"], source="support",
                        authority="derived", device=device, uncertainty="digital-only")
        elif field == "zone":
            if value is None:
                current["zones"].pop(name, None)
            else:
                current["zones"][name] = value
        elif field == "note":
            if value:
                current["notes"][name] = value
            else:
                current["notes"].pop(name, None)
        current["marks"][name+"."+field] = dict(value=value, at=step["at"], source=step["source"],
            authority="owner", device=device, uncertainty="digital-only")
    layout = pose_layout(r0, current["poses"])
    check_placement(layout)
    require(len(_json(current)) <= 64*1024)
    return current, layout, inverse[::-1]
