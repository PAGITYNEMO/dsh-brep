#!/usr/bin/env python3
"""dsh-brep backend: direct OpenCASCADE B-rep operations on persistent handles.

One JSON request in, one sentinel-prefixed JSON response out.  OCP/OpenCASCADE
can print transfer statistics to stdout (STEP/IGES), so the Node runner reads
only the last line after SENTINEL instead of assuming stdout is pure JSON.

0.2.0 changes: infinite-plane sections, validity/emptiness gates, monotonic
handles with a tombstone ledger, `topology_hash` + `expected_hash`, relative
numeric rounding, STEP units metadata, and `inspect detail:"geometry"`.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any

SENTINEL = "@@DSH_BREP@@"
MAX_DETAIL_ITEMS = 100
MAX_HANDLE_COUNT = 200
STATE_FILE = "state.json"
STATE_VERSION = 1
# 0.2.2: all numeric output (volume/area/edge_length/radius/length/angles too,
# not only coordinates) keeps 15 significant digits, so a volume such as
# 47026.571722 is not rounded to "47026.572" (8 significant digits).
NUM_SIGNIFICANT_DIGITS = 15
COORD_SIGNIFICANT_DIGITS = 15
HASH_SIGNIFICANT_DIGITS = 7
HASH_ZERO_RELATIVE = 1e-9

try:
    from OCP.BRep import BRep_Builder, BRep_Tool
    from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common, BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse, BRepAlgoAPI_Section
    from OCP.BRepBndLib import BRepBndLib
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_Transform
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.BRepFilletAPI import BRepFilletAPI_MakeChamfer, BRepFilletAPI_MakeFillet
    from OCP.BRepGProp import BRepGProp
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.BRepPrimAPI import (
        BRepPrimAPI_MakeBox,
        BRepPrimAPI_MakeCone,
        BRepPrimAPI_MakeCylinder,
        BRepPrimAPI_MakeSphere,
        BRepPrimAPI_MakeTorus,
    )
    from OCP.BRepTools import BRepTools
    from OCP.Bnd import Bnd_Box
    from OCP.GProp import GProp_GProps
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.IGESControl import IGESControl_Reader, IGESControl_Writer
    from OCP.Interface import Interface_Static
    from OCP.STEPControl import STEPControl_Reader, STEPControl_StepModelType, STEPControl_Writer
    from OCP.ShapeUpgrade import ShapeUpgrade_UnifySameDomain
    from OCP.StlAPI import StlAPI_Writer
    from OCP.TopAbs import (
        TopAbs_EDGE,
        TopAbs_FACE,
        TopAbs_REVERSED,
        TopAbs_SHELL,
        TopAbs_SOLID,
        TopAbs_VERTEX,
        TopAbs_WIRE,
    )
    from OCP.TopExp import TopExp
    from OCP.TopoDS import TopoDS, TopoDS_Compound, TopoDS_Shape
    from OCP.collections import (
        IndexedDataMap_TopoDS_Shape_List_TopoDS_Shape_TopTools_ShapeMapHasher as AncestorsMap,
        IndexedMap_TopoDS_Shape_TopTools_ShapeMapHasher as ShapeMap,
        Sequence_TCollection_AsciiString,
    )
    from OCP.gp import gp_Ax1, gp_Dir, gp_Pln, gp_Pnt, gp_Trsf, gp_Vec
except Exception as exc:  # pragma: no cover
    OCP_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"
else:
    OCP_IMPORT_ERROR = None


class BrepFailure(Exception):
    def __init__(self, code: str, message: str, fix: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.fix = fix


def _fail(code: str, message: str, fix: str | None = None) -> None:
    raise BrepFailure(code, message, fix)


def _error(code: str, message: str, fix: str | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if fix:
        error["fix"] = fix
    return {"ok": False, "error": error}


def _short(value: Any, limit: int = 400) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _num(value: float, digits: int = NUM_SIGNIFICANT_DIGITS) -> float:
    """Round to *significant* digits, never to a fixed absolute decimal cutoff.

    The 0.1.0 implementation returned 0 for anything below 0.5e-6, so a valid
    1e-4-scale solid reported volume 0, area 0, bbox [0,..,0] and centroid null.
    0.2.2 raises the precision from 8 to 15 significant digits: measured values
    keep at least 6 decimal places for normal engineering magnitudes (e.g.
    47026.571722 stays 47026.571722 instead of 47026.572) while exact values
    such as 6000 / 2200 stay exact.
    """
    number = float(value)
    if not math.isfinite(number):
        return number
    if number == 0.0:
        return 0.0
    return float(f"{number:.{digits}g}")


def _coord(value: float, digits: int = COORD_SIGNIFICANT_DIGITS) -> float:
    """Round a coordinate / point component, keeping ~double precision.

    Coordinates cannot use fewer digits: at x=1e10 a double still resolves
    ~2e-6, so 15 significant digits keep the
    +10 width of a 10-wide box translated to 1e10 (8 digits collapsed that bbox
    to a zero-width point and rounded centroid/bbox-centre off by 5).
    """
    number = float(value)
    if not math.isfinite(number):
        return number
    if number == 0.0:
        return 0.0
    return float(f"{number:.{digits}g}")


def _shape_type(shape: Any) -> str:
    try:
        return str(shape.ShapeType()).split("_")[-1].lower()
    except Exception:
        return "shape"


def _map(shape: Any, kind: Any) -> Any:
    result = ShapeMap()
    TopExp.MapShapes_s(shape, kind, result)
    return result


def _vector(value: Any, length: int, name: str) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != length:
        _fail("INVALID_ARGUMENT", f"{name} must be an array of {length} numbers", f"Example: {name}:{[1] * length}.")
    result = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(float(item)):
            _fail("INVALID_ARGUMENT", f"{name} must contain only finite numbers")
        result.append(float(item))
    return result


def _check_args(args: Any, allowed: set[str]) -> dict[str, Any]:
    if args is None:
        args = {}
    if not isinstance(args, dict):
        _fail("INVALID_ARGUMENT", "args must be an object")
    unknown = sorted(set(args) - allowed)
    if unknown:
        _fail("INVALID_ARGUMENT", f"unknown argument{'' if len(unknown) == 1 else 's'}: {', '.join(unknown)}", f"Allowed args: {', '.join(sorted(allowed)) or '(none)'}.")
    return args


def _bbox(shape: Any) -> list[float] | None:
    try:
        box = Bnd_Box()
        BRepBndLib.AddOptimal_s(shape, box, True, False)
        if box.IsVoid():
            return None
        cmin, cmax = box.CornerMin(), box.CornerMax()
        return [_coord(cmin.X()), _coord(cmin.Y()), _coord(cmin.Z()), _coord(cmax.X()), _coord(cmax.Y()), _coord(cmax.Z())]
    except Exception:
        return None


def _diagonal(bbox: list[float] | None) -> float:
    if bbox is None:
        return 0.0
    return math.sqrt(sum((bbox[i + 3] - bbox[i]) ** 2 for i in range(3)))


def _clean_point(values: list[float] | None, bbox: list[float] | None) -> list[float] | None:
    """Drop floating-point noise near zero relative to the shape's own scale."""
    if values is None:
        return None
    tolerance = _diagonal(bbox) * 1e-9
    return [0.0 if abs(value) <= tolerance else value for value in values]


def _rescaled_centroid(shape: Any, bbox: list[float]) -> list[float] | None:
    """Recover the centroid of a very small solid.

    GProp_GProps.CentreOfMass() returns the origin once the mass drops below its
    internal tolerance (e.g. a 1e-8-scaled box has volume 6e-21).  Recompute it
    on a copy scaled about the bbox centre until the diagonal is 1, then map it
    back.  Only called when the direct result is suspiciously exactly zero.
    """
    try:
        diagonal = _diagonal(bbox)
        if diagonal <= 0:
            return None
        center = [(bbox[0] + bbox[3]) / 2.0, (bbox[1] + bbox[4]) / 2.0, (bbox[2] + bbox[5]) / 2.0]
        factor = 1.0 / diagonal
        trsf = gp_Trsf()
        trsf.SetScale(gp_Pnt(center[0], center[1], center[2]), factor)
        scaled = BRepBuilderAPI_Transform(shape, trsf, True).Shape()
        props = GProp_GProps()
        BRepGProp.VolumeProperties_s(scaled, props)
        if abs(float(props.Mass())) <= 0.0:
            return None
        c = props.CentreOfMass()
        return [
            _coord(center[0] + (c.X() - center[0]) / factor),
            _coord(center[1] + (c.Y() - center[1]) / factor),
            _coord(center[2] + (c.Z() - center[2]) / factor),
        ]
    except Exception:
        return None


def _pnt_vec(point: Any, bbox: list[float] | None = None) -> list[float]:
    values = [_coord(point.X()), _coord(point.Y()), _coord(point.Z())]
    return _clean_point(values, bbox) if bbox is not None else values


def _dir_vec(direction: Any) -> list[float]:
    return [_coord(direction.X()), _coord(direction.Y()), _coord(direction.Z())]


def _neg_vec(values: list[float]) -> list[float]:
    return [0.0 if value == 0 else -value for value in values]


def _counts(shape: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    for key, kind in (("solids", TopAbs_SOLID), ("shells", TopAbs_SHELL), ("faces", TopAbs_FACE), ("edges", TopAbs_EDGE), ("vertices", TopAbs_VERTEX)):
        try:
            counts[key] = _map(shape, kind).Size()
        except Exception:
            counts[key] = 0
    return counts


def _is_empty(shape: Any) -> bool:
    """True when a shape has no faces, edges or vertices (an empty compound)."""
    if shape is None or shape.IsNull():
        return True
    for kind in (TopAbs_FACE, TopAbs_EDGE, TopAbs_VERTEX):
        try:
            if _map(shape, kind).Size() > 0:
                return False
        except Exception:
            continue
    return True


def _require_valid(shape: Any, code: str, what: str) -> None:
    """Reject a shape that BRepCheck_Analyzer considers invalid.

    `IsDone()` is not a validity guarantee: e.g. a 10x20x30 box filleted on all
    12 edges with r=5.1 finishes "done" but is self-intersecting.  Such results
    must never be stored behind an ok:true handle.
    """
    try:
        valid = bool(BRepCheck_Analyzer(shape).IsValid())
    except Exception as exc:
        _fail(code, f"{what} could not be checked for validity: {_short(exc)}", "Try a simpler shape or different parameters.")
    if not valid:
        _fail(
            code,
            f"{what} produced invalid geometry (BRepCheck_Analyzer reports invalid); the result was discarded and no handle was created",
            "Try a smaller radius/distance, fewer edges, a different plane, or simplify the shape first. Do not rely on an invalid result.",
        )


# ---------------------------------------------------------------------------
# State: monotonic handles + tombstone ledger
# ---------------------------------------------------------------------------


def _state_handles(state_dir: str) -> list[str]:
    try:
        names = os.listdir(state_dir)
    except FileNotFoundError:
        return []
    numbered: list[tuple[int, str]] = []
    for name in names:
        match = re.fullmatch(r"s([1-9]\d*)\.brep", name)
        if match:
            numbered.append((int(match.group(1)), f"s{match.group(1)}"))
    return [name for _, name in sorted(numbered)]


def _state_file(state_dir: str) -> str:
    return os.path.join(state_dir, STATE_FILE)


def _read_state_meta(state_dir: str, *, strict: bool = False) -> dict[str, Any] | None:
    """Read the handle counter/tombstone ledger.  None when the ledger is absent.

    0.1.0 state directories have no ledger; they are migrated by deriving the
    next handle from the highest existing file.  A present-but-unreadable ledger
    fails closed on allocation instead of silently reusing a deleted number.
    """
    path = _state_file(state_dir)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as stream:
            data = json.load(stream)
        if not isinstance(data, dict):
            raise ValueError("state metadata is not a JSON object")
        nxt = data.get("next", 0)
        deleted = data.get("deleted", [])
        if isinstance(nxt, bool) or not isinstance(nxt, int) or nxt < 0:
            raise ValueError("state metadata has an invalid 'next' counter")
        if not isinstance(deleted, list) or any(not isinstance(item, str) or not re.fullmatch(r"s[1-9]\d*", item) for item in deleted):
            raise ValueError("state metadata has an invalid 'deleted' list")
        return {"version": STATE_VERSION, "next": nxt, "deleted": list(dict.fromkeys(deleted))}
    except Exception as exc:
        if strict:
            _fail(
                "STATE_CORRUPT",
                f"handle state metadata {path} is unreadable: {_short(exc)}",
                "Repair state.json without lowering next (next must stay past every number ever issued); removing it also drops deleted-handle tombstones, so previously deleted numbers could be reused.",
            )
        return None


def _write_state_meta(state_dir: str, meta: dict[str, Any]) -> None:
    os.makedirs(state_dir, exist_ok=True)
    path = _state_file(state_dir)
    temp = os.path.join(state_dir, f".state.{os.getpid()}.tmp.json")
    payload = {
        "version": STATE_VERSION,
        "next": int(meta.get("next", 0)),
        "deleted": list(meta.get("deleted", [])),
    }
    try:
        with open(temp, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False)
        os.replace(temp, path)
    except Exception as exc:
        _fail("STATE_FAILED", f"could not update handle state metadata: {_short(exc)}")
    finally:
        try:
            if os.path.exists(temp):
                os.remove(temp)
        except Exception:
            pass


def _next_handle(state_dir: str) -> tuple[str, dict[str, Any]]:
    """Pick a never-before-used handle number and return (handle, updated meta)."""
    handles = _state_handles(state_dir)
    if len(handles) >= MAX_HANDLE_COUNT:
        _fail("TOO_MANY_SHAPES", f"state already has {len(handles)} shapes (limit {MAX_HANDLE_COUNT})", "Delete unused handles with op:'delete' or start a new session.")
    meta = _read_state_meta(state_dir, strict=True)
    if meta is None:
        meta = {"version": STATE_VERSION, "next": 0, "deleted": []}
    used = [int(h[1:]) for h in handles]
    used += [int(h[1:]) for h in meta["deleted"]]
    used.append(int(meta["next"]) - 1)
    highest = max([0] + used)
    meta["next"] = highest + 1
    return f"s{highest + 1}", meta


def _handle_path(state_dir: str, handle: Any) -> tuple[str, str]:
    if not isinstance(handle, str) or not re.fullmatch(r"s[1-9]\d*", handle):
        _fail("INVALID_ARGUMENT", "shape must be a handle like \"s1\"", "Run op:'list' to see available handles.")
    path = os.path.join(state_dir, f"{handle}.brep")
    if not os.path.isfile(path):
        available = ", ".join(_state_handles(state_dir)) or "(none)"
        meta = _read_state_meta(state_dir)
        if meta is not None and handle in meta["deleted"]:
            _fail(
                "UNKNOWN_SHAPE",
                f"{handle} was deleted; handle numbers are never reused",
                f"Available handles: {available}. Create a new shape with op:'primitive' or op:'import'.",
            )
        _fail("UNKNOWN_SHAPE", f"no shape named {handle}", f"Available handles: {available}. Create one with op:'primitive' or op:'import'.")
    return handle, path


def _load_shape(state_dir: str, handle: Any) -> tuple[str, Any]:
    handle, path = _handle_path(state_dir, handle)
    builder = BRep_Builder()
    shape = TopoDS_Shape()
    try:
        ok = BRepTools.Read_s(shape, path, builder)
    except Exception as exc:
        _fail("LOAD_FAILED", f"could not read {handle}: {_short(exc)}", "The handle file may be corrupt; delete it and rebuild.")
    if not ok or shape.IsNull():
        _fail("LOAD_FAILED", f"could not read {handle}", "The handle file may be corrupt; delete it and rebuild.")
    return handle, shape


def _save_shape(state_dir: str, handle: str, shape: Any) -> None:
    os.makedirs(state_dir, exist_ok=True)
    final = os.path.join(state_dir, f"{handle}.brep")
    temp = os.path.join(state_dir, f".{handle}.{os.getpid()}.tmp.brep")
    try:
        ok = BRepTools.Write_s(shape, temp)
        if not ok:
            _fail("SAVE_FAILED", f"OpenCASCADE could not write handle {handle}", "Try a simpler shape or start a new session.")
        os.replace(temp, final)
    except BrepFailure:
        raise
    except Exception as exc:
        _fail("SAVE_FAILED", f"could not store handle {handle}: {_short(exc)}")
    finally:
        try:
            if os.path.exists(temp):
                os.remove(temp)
        except Exception:
            pass


def _new_handle(state_dir: str, shape: Any) -> str:
    handle, meta = _next_handle(state_dir)
    _save_shape(state_dir, handle, shape)
    meta["next"] = max(int(meta.get("next", 0)), int(handle[1:]) + 1)
    _write_state_meta(state_dir, meta)
    return handle


# ---------------------------------------------------------------------------
# topology_hash: stable digest of coordinates + topology in inspect id order
# ---------------------------------------------------------------------------


def _topology_hash(shape: Any, counts: dict[str, int] | None = None) -> str | None:
    """Digest covering vertex order/coords, edge geometry and face geometry.

    Edge ids are positional (TopExp.MapShapes order).  The digest is therefore
    tied to that numbering: if the topology or geometry differs, ids taken from
    an older inspect no longer describe the same edges.  `fillet`/`chamfer`
    accept `expected_hash` and refuse to run on a mismatch.  Small numeric noise
    from BREP write/read round-trips is normalised away (7 significant digits,
    zero tolerance relative to the bounding-box diagonal).
    """
    try:
        box = Bnd_Box()
        BRepBndLib.AddOptimal_s(shape, box, True, False)
        if box.IsVoid():
            scale = 1.0
        else:
            cmin, cmax = box.CornerMin(), box.CornerMax()
            scale = math.sqrt((cmax.X() - cmin.X()) ** 2 + (cmax.Y() - cmin.Y()) ** 2 + (cmax.Z() - cmin.Z()) ** 2)
            if not math.isfinite(scale) or scale <= 0:
                scale = 1.0
        eps = scale * HASH_ZERO_RELATIVE
        digest = hashlib.sha256()

        def feed(text: str) -> None:
            digest.update(text.encode("utf-8"))
            digest.update(b"\n")

        def num(value: float) -> str:
            number = float(value)
            if not math.isfinite(number):
                return "nan"
            if abs(number) <= eps:
                return "0"
            return f"{number:.{HASH_SIGNIFICANT_DIGITS}g}"

        def pt(point: Any) -> str:
            return f"{num(point.X())},{num(point.Y())},{num(point.Z())}"

        if counts is None:
            counts = _counts(shape)
        feed("v2")
        feed(f"shape:{_shape_type(shape)}")
        feed("counts:" + ",".join(f"{key}={counts.get(key, 0)}" for key in ("solids", "shells", "faces", "edges", "vertices")))
        try:
            feed(f"wires:{_map(shape, TopAbs_WIRE).Size()}")
        except Exception:
            pass
        vertex_map = _map(shape, TopAbs_VERTEX)
        for index in range(1, vertex_map.Size() + 1):
            vertex = TopoDS.Vertex(vertex_map.FindKey(index))
            feed(f"V{index}:{pt(BRep_Tool.Pnt_s(vertex))}")
        edge_map = _map(shape, TopAbs_EDGE)
        for index in range(1, edge_map.Size() + 1):
            edge = TopoDS.Edge(edge_map.FindKey(index))
            try:
                curve = BRepAdaptor_Curve(edge)
                curve_type = str(curve.GetType()).split("_")[-1]
                start = pt(curve.Value(curve.FirstParameter()))
                end = pt(curve.Value(curve.LastParameter()))
            except Exception:
                curve_type = "unknown"
                start = end = "?"
            props = GProp_GProps()
            length = 0.0
            center = "?"
            try:
                BRepGProp.LinearProperties_s(edge, props)
                length = float(props.Mass())
                center = pt(props.CentreOfMass())
            except Exception:
                pass
            try:
                closed = int(bool(BRep_Tool.IsClosed_s(edge)))
            except Exception:
                closed = 0
            feed(f"E{index}:{curve_type}:{start}:{end}:{num(length)}:{center}:{closed}:{str(edge.Orientation())}")
        face_map = _map(shape, TopAbs_FACE)
        for index in range(1, face_map.Size() + 1):
            face = TopoDS.Face(face_map.FindKey(index))
            try:
                surface_type = str(BRepAdaptor_Surface(face).GetType()).split("_")[-1]
            except Exception:
                surface_type = "unknown"
            props = GProp_GProps()
            area = 0.0
            center = "?"
            try:
                BRepGProp.SurfaceProperties_s(face, props)
                area = float(props.Mass())
                center = pt(props.CentreOfMass())
            except Exception:
                pass
            try:
                wires = _map(face, TopAbs_WIRE).Size()
            except Exception:
                wires = 0
            feed(f"F{index}:{surface_type}:{num(area)}:{center}:{wires}:{str(face.Orientation())}")
        return "sha256:" + digest.hexdigest()
    except Exception:
        return None


def _normalise_hash(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", text):
        text = "sha256:" + text
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", text):
        return None
    return text


def _check_expected_hash(shape: Any, expected: Any, source: str) -> None:
    if expected is None:
        return
    wanted = _normalise_hash(expected)
    if wanted is None:
        _fail("INVALID_ARGUMENT", "expected_hash must be the topology_hash string returned by inspect (sha256:<64 hex>)", "Call inspect on the shape, then pass its topology_hash unchanged.")
    current = _topology_hash(shape)
    if current is None:
        _fail("HASH_UNAVAILABLE", f"could not compute a topology_hash for {source}; refusing to run with expected_hash", "Omit expected_hash and re-inspect the shape's edges.")
    if wanted != current:
        _fail(
            "HASH_MISMATCH",
            f"topology_hash mismatch for {source}: expected {wanted}, current {current}; edge ids may refer to a different shape or a re-numbered topology. No operation was performed.",
            "Run inspect detail:'edges' to get the current ids and topology_hash, then repeat the fillet/chamfer with those.",
        )


def _describe(shape: Any, handle: str) -> dict[str, Any]:
    counts = _counts(shape)
    bbox = _bbox(shape)
    empty = counts.get("faces", 0) == 0 and counts.get("edges", 0) == 0 and counts.get("vertices", 0) == 0
    valid = False
    if not empty:
        try:
            valid = bool(BRepCheck_Analyzer(shape).IsValid())
        except Exception:
            pass
    volume = 0.0
    area = 0.0
    centroid: list[float] | None = None
    edge_length = 0.0
    try:
        props = GProp_GProps()
        BRepGProp.VolumeProperties_s(shape, props)
        volume = abs(float(props.Mass()))
        if volume > 0.0:
            c = props.CentreOfMass()
            centroid = [_coord(c.X()), _coord(c.Y()), _coord(c.Z())]
            if bbox is not None and centroid == [0.0, 0.0, 0.0]:
                recovered = _rescaled_centroid(shape, bbox)
                if recovered is not None:
                    centroid = recovered
            centroid = _clean_point(centroid, bbox)
    except Exception:
        pass
    try:
        props = GProp_GProps()
        BRepGProp.SurfaceProperties_s(shape, props)
        area = abs(float(props.Mass()))
        if centroid is None and area > 0.0:
            c = props.CentreOfMass()
            centroid = [_coord(c.X()), _coord(c.Y()), _coord(c.Z())]
            centroid = _clean_point(centroid, bbox)
    except Exception:
        pass
    try:
        em = _map(shape, TopAbs_EDGE)
        for i in range(1, em.Size() + 1):
            p = GProp_GProps()
            BRepGProp.LinearProperties_s(TopoDS.Edge(em.FindKey(i)), p)
            edge_length += float(p.Mass())
    except Exception:
        pass
    result: dict[str, Any] = {
        "shape": handle,
        "shape_type": _shape_type(shape),
        "valid": valid,
        "counts": counts,
        "bbox": bbox,
        "volume": _num(volume),
        "area": _num(area),
        "centroid": centroid,
        "edge_length": _num(edge_length),
        "topology_hash": _topology_hash(shape, counts),
    }
    if empty:
        # BRepCheck_Analyzer reports an empty compound as valid; an empty shape
        # is not a usable result (inspect/export refuse it), so say so here too.
        result["valid"] = False
        result["empty"] = True
    return result


# ---------------------------------------------------------------------------
# inspect detail helpers
# ---------------------------------------------------------------------------


def _face_details(shape: Any, limit: int) -> tuple[list[dict[str, Any]], int | None]:
    fm = _map(shape, TopAbs_FACE)
    total = fm.Size()
    out = []
    for i in range(1, min(total, limit) + 1):
        face = TopoDS.Face(fm.FindKey(i))
        props = GProp_GProps()
        try:
            BRepGProp.SurfaceProperties_s(face, props)
            area = abs(float(props.Mass()))
            c = props.CentreOfMass()
            center = [_coord(c.X()), _coord(c.Y()), _coord(c.Z())]
        except Exception:
            area = 0.0
            center = None
        try:
            surface_type = str(BRepAdaptor_Surface(face).GetType()).split("_")[-1]
        except Exception:
            surface_type = "unknown"
        out.append({"id": i, "type": surface_type, "area": _num(area), "center": center})
    return out, (total if total > limit else None)


def _edge_details(shape: Any, limit: int) -> tuple[list[dict[str, Any]], int | None]:
    em = _map(shape, TopAbs_EDGE)
    total = em.Size()
    out = []
    for i in range(1, min(total, limit) + 1):
        edge = TopoDS.Edge(em.FindKey(i))
        props = GProp_GProps()
        try:
            BRepGProp.LinearProperties_s(edge, props)
            length = float(props.Mass())
            c = props.CentreOfMass()
            center = [_coord(c.X()), _coord(c.Y()), _coord(c.Z())]
        except Exception:
            length = 0.0
            center = None
        try:
            curve_type = str(BRepAdaptor_Curve(edge).GetType()).split("_")[-1]
        except Exception:
            curve_type = "unknown"
        out.append({"id": i, "type": curve_type, "length": _num(length), "center": center})
    return out, (total if total > limit else None)


def _curve_parameters(adaptor: Any, curve_type: str, bbox: list[float] | None = None) -> dict[str, Any] | None:
    try:
        if curve_type == "Circle":
            circle = adaptor.Circle()
            return {
                "center": _pnt_vec(circle.Location(), bbox),
                "radius": _num(circle.Radius()),
                "normal": _dir_vec(circle.Axis().Direction()),
            }
        if curve_type == "Line":
            line = adaptor.Line()
            return {"origin": _pnt_vec(line.Location(), bbox), "direction": _dir_vec(line.Direction())}
        if curve_type == "Ellipse":
            ellipse = adaptor.Ellipse()
            return {
                "center": _pnt_vec(ellipse.Location(), bbox),
                "major_radius": _num(ellipse.MajorRadius()),
                "minor_radius": _num(ellipse.MinorRadius()),
                "normal": _dir_vec(ellipse.Axis().Direction()),
            }
    except Exception:
        return None
    return None


def _edge_geometry(edge_map: Any, edge_id: int, ancestors: Any, face_map: Any, bbox: list[float] | None = None) -> dict[str, Any]:
    edge = TopoDS.Edge(edge_map.FindKey(edge_id))
    props = GProp_GProps()
    length = 0.0
    center: list[float] | None = None
    try:
        BRepGProp.LinearProperties_s(edge, props)
        length = abs(float(props.Mass()))
        center = _pnt_vec(props.CentreOfMass(), bbox)
    except Exception:
        pass
    curve_type = "unknown"
    start: list[float] | None = None
    end: list[float] | None = None
    adaptor = None
    try:
        adaptor = BRepAdaptor_Curve(edge)
        curve_type = str(adaptor.GetType()).split("_")[-1]
        start = _pnt_vec(adaptor.Value(adaptor.FirstParameter()), bbox)
        end = _pnt_vec(adaptor.Value(adaptor.LastParameter()), bbox)
    except Exception:
        pass
    item: dict[str, Any] = {
        "id": edge_id,
        "type": curve_type,
        "length": _num(length),
        "center": center,
        "start": start,
        "end": end,
        "closed": bool(BRep_Tool.IsClosed_s(edge)),
        "degenerate": bool(BRep_Tool.Degenerated_s(edge)),
        "adjacent_faces": [],
    }
    try:
        related = ancestors.FindFromKey(edge)
        ids: list[int] = []
        for ancestor in related:
            index = int(face_map.FindIndex(ancestor))
            if index > 0:
                ids.append(index)
        item["adjacent_faces"] = sorted(set(ids))
    except Exception:
        item["adjacent_faces"] = []
    if adaptor is not None:
        extra = _curve_parameters(adaptor, curve_type, bbox)
        if extra is not None:
            item[curve_type.lower()] = extra
    return item


def _face_geometry(face_map: Any, face_id: int, edge_map: Any, bbox: list[float] | None = None) -> dict[str, Any]:
    face = TopoDS.Face(face_map.FindKey(face_id))
    props = GProp_GProps()
    area = 0.0
    center: list[float] | None = None
    try:
        BRepGProp.SurfaceProperties_s(face, props)
        area = abs(float(props.Mass()))
        center = _pnt_vec(props.CentreOfMass(), bbox)
    except Exception:
        pass
    surface = None
    surface_type = "unknown"
    try:
        surface = BRepAdaptor_Surface(face)
        surface_type = str(surface.GetType()).split("_")[-1]
    except Exception:
        pass
    orientation = "reversed" if face.Orientation() == TopAbs_REVERSED else "forward"
    try:
        wire_count = _map(face, TopAbs_WIRE).Size()
    except Exception:
        wire_count = 0
    edge_ids: list[int] = []
    try:
        local = _map(face, TopAbs_EDGE)
        for j in range(1, local.Size() + 1):
            index = int(edge_map.FindIndex(local.FindKey(j)))
            if index > 0:
                edge_ids.append(index)
    except Exception:
        pass
    item: dict[str, Any] = {
        "id": face_id,
        "type": surface_type,
        "area": _num(area),
        "center": center,
        "orientation": orientation,
        "wire_count": wire_count,
        "edges": sorted(set(edge_ids)),
    }
    if surface is None:
        return item
    try:
        if surface_type == "Plane":
            plane = surface.Plane()
            normal = _dir_vec(plane.Axis().Direction())
            if orientation == "reversed":
                normal = _neg_vec(normal)
            item["normal"] = normal  # outward normal, corrected for face orientation
            item["origin"] = _pnt_vec(plane.Location(), bbox)
        elif surface_type == "Cylinder":
            cylinder = surface.Cylinder()
            axis = cylinder.Axis()
            item["radius"] = _num(cylinder.Radius())
            item["axis_dir"] = _dir_vec(axis.Direction())
            item["axis_point"] = _pnt_vec(axis.Location(), bbox)
        elif surface_type == "Cone":
            cone = surface.Cone()
            axis = cone.Axis()
            item["ref_radius"] = _num(cone.RefRadius())
            item["semi_angle_deg"] = _num(math.degrees(cone.SemiAngle()))
            item["axis_dir"] = _dir_vec(axis.Direction())
            item["axis_point"] = _pnt_vec(axis.Location(), bbox)
        elif surface_type == "Sphere":
            sphere = surface.Sphere()
            item["radius"] = _num(sphere.Radius())
            item["sphere_center"] = _pnt_vec(sphere.Location(), bbox)
        elif surface_type == "Torus":
            torus = surface.Torus()
            axis = torus.Axis()
            item["major_radius"] = _num(torus.MajorRadius())
            item["minor_radius"] = _num(torus.MinorRadius())
            item["axis_dir"] = _dir_vec(axis.Direction())
            item["axis_point"] = _pnt_vec(axis.Location(), bbox)
        elif surface_type in ("BSplineSurface", "BezierSurface"):
            summary = {
                "degree_u": int(surface.UDegree()),
                "degree_v": int(surface.VDegree()),
                "poles_u": int(surface.NbUPoles()),
                "poles_v": int(surface.NbVPoles()),
                "knots_u": int(surface.NbUKnots()),
                "knots_v": int(surface.NbVKnots()),
                "rational_u": bool(surface.IsURational()),
                "rational_v": bool(surface.IsVRational()),
            }
            item["bspline" if surface_type == "BSplineSurface" else "bezier"] = summary
    except Exception:
        pass
    return item


def _geometry_details(shape: Any, limit: int) -> dict[str, Any]:
    bbox = _bbox(shape)
    vertex_map = _map(shape, TopAbs_VERTEX)
    edge_map = _map(shape, TopAbs_EDGE)
    face_map = _map(shape, TopAbs_FACE)
    vtotal, etotal, ftotal = vertex_map.Size(), edge_map.Size(), face_map.Size()
    try:
        wtotal = _map(shape, TopAbs_WIRE).Size()
    except Exception:
        wtotal = 0

    vertices: list[dict[str, Any]] = []
    for i in range(1, min(vtotal, limit) + 1):
        point = BRep_Tool.Pnt_s(TopoDS.Vertex(vertex_map.FindKey(i)))
        vertices.append({"id": i, "point": _pnt_vec(point, bbox)})

    ancestors = AncestorsMap()
    try:
        TopExp.MapShapesAndAncestors_s(shape, TopAbs_EDGE, TopAbs_FACE, ancestors)
    except Exception:
        pass
    edges = [_edge_geometry(edge_map, i, ancestors, face_map, bbox) for i in range(1, min(etotal, limit) + 1)]
    faces = [_face_geometry(face_map, i, edge_map, bbox) for i in range(1, min(ftotal, limit) + 1)]

    result: dict[str, Any] = {
        "vertices": vertices,
        "edges": edges,
        "faces": faces,
        "wire_count": wtotal,
        "totals": {"vertices": vtotal, "edges": etotal, "faces": ftotal, "wires": wtotal},
        "truncated": bool(vtotal > limit or etotal > limit or ftotal > limit),
    }
    if vtotal > limit:
        result["vertices_truncated"] = vtotal
    if etotal > limit:
        result["edges_truncated"] = etotal
    if ftotal > limit:
        result["faces_truncated"] = ftotal
    return result


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------


def op_primitive(state_dir: str, args: Any) -> dict[str, Any]:
    args = _check_args(args, {"kind", "size"})
    kind = args.get("kind")
    if kind not in ("box", "cylinder", "sphere", "cone", "torus"):
        _fail("INVALID_ARGUMENT", "primitive kind must be box, cylinder, sphere, cone or torus", "Example: {op:'primitive',args:{kind:'box',size:[10,20,30]}}.")
    size = args.get("size")
    try:
        if kind == "box":
            dims = _vector(size, 3, "size")
            if any(v <= 0 for v in dims): _fail("INVALID_ARGUMENT", "box size entries must be > 0")
            shape = BRepPrimAPI_MakeBox(dims[0], dims[1], dims[2]).Shape()
        elif kind == "cylinder":
            dims = _vector(size, 2, "size")
            if any(v <= 0 for v in dims): _fail("INVALID_ARGUMENT", "cylinder size must be [radius, height] with positive entries")
            shape = BRepPrimAPI_MakeCylinder(dims[0], dims[1]).Shape()
        elif kind == "sphere":
            dims = [float(size)] if isinstance(size, (int, float)) and not isinstance(size, bool) else _vector(size, 1, "size")
            if dims[0] <= 0: _fail("INVALID_ARGUMENT", "sphere radius must be > 0")
            shape = BRepPrimAPI_MakeSphere(dims[0]).Shape()
        elif kind == "cone":
            dims = _vector(size, 3, "size")
            if dims[2] <= 0 or dims[0] < 0 or dims[1] < 0: _fail("INVALID_ARGUMENT", "cone size must be [radius1, radius2, height] (height > 0)")
            if dims[0] == 0 and dims[1] == 0: _fail("INVALID_ARGUMENT", "cone needs at least one of radius1/radius2 > 0")
            if dims[0] == dims[1]:
                # Equal radii used to fail with "two identic radii"; a cone with r1 == r2 is a cylinder.
                shape = BRepPrimAPI_MakeCylinder(dims[0], dims[2]).Shape()
            else:
                shape = BRepPrimAPI_MakeCone(dims[0], dims[1], dims[2]).Shape()
        else:
            dims = _vector(size, 2, "size")
            if any(v <= 0 for v in dims): _fail("INVALID_ARGUMENT", "torus size must be [major_radius, minor_radius] with positive entries")
            if dims[1] >= dims[0]:
                _fail("INVALID_ARGUMENT", "torus needs minor_radius < major_radius (a self-intersecting torus is not a valid solid)")
            shape = BRepPrimAPI_MakeTorus(dims[0], dims[1]).Shape()
    except BrepFailure:
        raise
    except Exception as exc:
        _fail("PRIMITIVE_FAILED", f"could not create {kind}: {_short(exc)}")
    if shape.IsNull():
        _fail("PRIMITIVE_FAILED", f"could not create {kind}")
    _require_valid(shape, "PRIMITIVE_FAILED", f"primitive {kind}")
    handle = _new_handle(state_dir, shape)
    result = {"ok": True, "op": "primitive", "kind": kind, **_describe(shape, handle)}
    return result


def _step_units(reader: Any) -> dict[str, Any]:
    file_units: list[str] = []
    angle_units: list[str] = []
    solid_angle_units: list[str] = []
    try:
        length_names = Sequence_TCollection_AsciiString()
        angle_names = Sequence_TCollection_AsciiString()
        solid_angle_names = Sequence_TCollection_AsciiString()
        reader.FileUnits(length_names, angle_names, solid_angle_names)
        file_units = [length_names.Value(i + 1).ToCString() for i in range(length_names.Size())]
        angle_units = [angle_names.Value(i + 1).ToCString() for i in range(angle_names.Size())]
        solid_angle_units = [solid_angle_names.Value(i + 1).ToCString() for i in range(solid_angle_names.Size())]
    except Exception:
        pass
    try:
        system_length_unit = float(reader.SystemLengthUnit())
    except Exception:
        system_length_unit = 1.0
    return {
        "file_units": file_units,
        "file_angle_units": angle_units,
        "file_solid_angle_units": solid_angle_units,
        "system": "mm",
        "system_length_unit": _num(system_length_unit),
    }


def op_import(state_dir: str, args: Any) -> dict[str, Any]:
    args = _check_args(args, {"path"})
    source = args.get("path")
    if not isinstance(source, str) or not source.strip():
        _fail("INVALID_ARGUMENT", "import needs args.path", "Example: {op:'import',args:{path:'part.step'}}.")
    path = os.path.abspath(source)
    if not os.path.isfile(path):
        _fail("FILE_NOT_FOUND", f"no file at {path}", "Use an absolute path or a path relative to the session cwd.")
    suffix = Path(path).suffix.lower()
    units: dict[str, Any] | None = None
    try:
        if suffix in (".step", ".stp"):
            fmt = "step"
            if os.path.getsize(path) == 0:
                _fail("IMPORT_FAILED", f"STEP file is empty (0 bytes): {path}", "Export the shape again from a CAD tool; an empty file has no STEP header or entities.")
            reader = STEPControl_Reader()
            status = reader.ReadFile(path)
            if status != IFSelect_RetDone:
                _fail(
                    "IMPORT_FAILED",
                    f"STEP reader rejected {path} (read status {str(status).split('.')[-1]}) — the file is truncated, empty or not a valid STEP AP203/AP214/AP242 file",
                    "Check that the file is a complete STEP export; try re-exporting it.",
                )
            reader.TransferRoots()
            shape = reader.OneShape()
            units = _step_units(reader)
        elif suffix in (".brep", ".brp"):
            fmt = "brep"
            builder = BRep_Builder()
            shape = TopoDS_Shape()
            if not BRepTools.Read_s(shape, path, builder):
                _fail("IMPORT_FAILED", f"BREP reader rejected {path} — the file is truncated or not a valid OCCT BREP file")
        elif suffix in (".iges", ".igs"):
            fmt = "iges"
            reader = IGESControl_Reader()
            status = reader.ReadFile(path)
            if status != IFSelect_RetDone:
                _fail("IMPORT_FAILED", f"IGES reader rejected {path} (read status {str(status).split('.')[-1]}) — the file is truncated or not a valid IGES file")
            reader.TransferRoots()
            shape = reader.OneShape()
        else:
            _fail("UNSUPPORTED_FORMAT", f"unsupported import extension {suffix or '(none)'}", "Supported: .step/.stp, .brep/.brp, .iges/.igs.")
    except BrepFailure:
        raise
    except Exception as exc:
        _fail("IMPORT_FAILED", f"could not import {path}: {_short(exc)}")
    if shape.IsNull():
        _fail("IMPORT_FAILED", f"importer produced an empty shape from {path}", "Try re-exporting the file or repairing it in CAD.")
    if _is_empty(shape):
        _fail("IMPORT_FAILED", f"importer produced a shape with no faces, edges or vertices from {path}", "The file may contain only empty/unused entities; re-export it from a CAD tool.")
    handle = _new_handle(state_dir, shape)
    result: dict[str, Any] = {"ok": True, "op": "import", "format": fmt, "source_path": path, **_describe(shape, handle)}
    if units is not None:
        result["units"] = units
    return result


def op_inspect(state_dir: str, args: Any) -> dict[str, Any]:
    args = _check_args(args, {"shape", "detail", "limit"})
    handle, shape = _load_shape(state_dir, args.get("shape"))
    detail = args.get("detail", "summary")
    if detail not in ("summary", "faces", "edges", "geometry", "all"):
        _fail("INVALID_ARGUMENT", "inspect detail must be summary, faces, edges, geometry or all")
    limit = args.get("limit", MAX_DETAIL_ITEMS)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        _fail("INVALID_ARGUMENT", "inspect limit must be an integer from 1 to 1000")
    if _is_empty(shape):
        _fail("EMPTY_SHAPE", f"{handle} has no faces, edges or vertices to inspect", "Delete this handle and rebuild; 0.2.0 operations never store empty results.")
    result: dict[str, Any] = {"ok": True, "op": "inspect", "detail": detail, "limit": limit, **_describe(shape, handle)}
    if detail == "faces":
        faces, truncated = _face_details(shape, limit)
        result["faces"] = faces
        if truncated is not None: result["faces_truncated"] = truncated
    elif detail == "edges":
        edges, truncated = _edge_details(shape, limit)
        result["edges"] = edges
        if truncated is not None: result["edges_truncated"] = truncated
    elif detail in ("geometry", "all"):
        result.update(_geometry_details(shape, limit))
    return result


def op_boolean(state_dir: str, args: Any) -> dict[str, Any]:
    args = _check_args(args, {"a", "b", "kind"})
    kind = args.get("kind")
    if kind not in ("fuse", "cut", "intersect", "common"):
        _fail("INVALID_ARGUMENT", "boolean kind must be fuse, cut or intersect", "Example: {op:'boolean',args:{a:'s1',b:'s2',kind:'cut'}}.")
    a_handle, a_shape = _load_shape(state_dir, args.get("a"))
    b_handle, b_shape = _load_shape(state_dir, args.get("b"))
    label = "intersect" if kind == "common" else kind
    try:
        cls = BRepAlgoAPI_Fuse if kind == "fuse" else BRepAlgoAPI_Cut if kind == "cut" else BRepAlgoAPI_Common
        operation = cls(a_shape, b_shape)
        operation.Build()
        if not operation.IsDone():
            _fail("BOOLEAN_FAILED", f"{kind}({a_handle}, {b_handle}) did not complete", "Try transform/scale to make the shapes overlap cleanly, or check for invalid geometry.")
        shape = operation.Shape()
    except BrepFailure:
        raise
    except Exception as exc:
        _fail("BOOLEAN_FAILED", f"{kind}({a_handle}, {b_handle}) failed: {_short(exc)}")
    if shape.IsNull():
        _fail("BOOLEAN_FAILED", f"{kind}({a_handle}, {b_handle}) returned a null shape")
    if _is_empty(shape):
        if label == "intersect":
            message = f"intersect({a_handle}, {b_handle}) produced an EMPTY RESULT: no shared volume (the shapes are disjoint or only touch along faces/edges/vertices; touching contact has zero volume)"
            fix = "Nothing was stored. Move/scale the shapes so they overlap with positive volume, or skip the intersection; inspect each shape's bbox to check."
        elif label == "cut":
            message = f"cut({a_handle}, {b_handle}) produced an EMPTY RESULT: {b_handle} removes all of {a_handle}"
            fix = "Nothing was stored. Check operand order and whether b fully contains a."
        elif label == "fuse":
            message = f"fuse({a_handle}, {b_handle}) produced an EMPTY RESULT: neither operand has any faces, edges or vertices"
            fix = "Nothing was stored. Inspect the operands and rebuild them."
        else:
            message = f"{label}({a_handle}, {b_handle}) produced an EMPTY RESULT"
            fix = "Nothing was stored. Check the operands and their overlap."
        _fail("EMPTY_RESULT", message, fix)
    _require_valid(shape, "BOOLEAN_INVALID", f"{kind}({a_handle}, {b_handle})")
    handle = _new_handle(state_dir, shape)
    return {"ok": True, "op": "boolean", "boolean": label, "inputs": [a_handle, b_handle], **_describe(shape, handle)}


def op_transform(state_dir: str, args: Any) -> dict[str, Any]:
    args = _check_args(args, {"shape", "translate", "rotate", "scale"})
    source, shape = _load_shape(state_dir, args.get("shape"))
    applied: list[str] = []
    try:
        if args.get("scale") is not None:
            value = args["scale"]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or value <= 0:
                _fail("INVALID_ARGUMENT", "scale must be a positive finite number")
            trsf = gp_Trsf()
            trsf.SetScale(gp_Pnt(0, 0, 0), float(value))
            shape = BRepBuilderAPI_Transform(shape, trsf, True).Shape()
            applied.append(f"scale({_num(value)})")
        if args.get("rotate") is not None:
            rot = args["rotate"]
            if isinstance(rot, dict):
                axis = _vector(rot.get("axis"), 3, "rotate.axis")
                angle = rot.get("angle_deg", rot.get("angle", rot.get("deg")))
            else:
                vals = _vector(rot, 4, "rotate")
                axis, angle = vals[:3], vals[3]
            if isinstance(angle, bool) or not isinstance(angle, (int, float)) or not math.isfinite(float(angle)):
                _fail("INVALID_ARGUMENT", "rotate needs an angle in degrees")
            if axis[0] ** 2 + axis[1] ** 2 + axis[2] ** 2 < 1e-20:
                _fail("INVALID_ARGUMENT", "rotate axis must be nonzero")
            trsf = gp_Trsf()
            trsf.SetRotation(gp_Ax1(gp_Pnt(0, 0, 0), gp_Dir(axis[0], axis[1], axis[2])), math.radians(float(angle)))
            shape = BRepBuilderAPI_Transform(shape, trsf, True).Shape()
            applied.append(f"rotate({_num(angle)}deg)")
        if args.get("translate") is not None:
            vec = _vector(args["translate"], 3, "translate")
            trsf = gp_Trsf()
            trsf.SetTranslation(gp_Vec(vec[0], vec[1], vec[2]))
            shape = BRepBuilderAPI_Transform(shape, trsf, True).Shape()
            applied.append(f"translate({vec[0]},{vec[1]},{vec[2]})")
    except BrepFailure:
        raise
    except Exception as exc:
        _fail("TRANSFORM_FAILED", f"could not transform {source}: {_short(exc)}")
    if not applied:
        _fail("INVALID_ARGUMENT", "transform needs at least one of translate, rotate, scale", "Example: {op:'transform',args:{shape:'s1',translate:[10,0,0]}}.")
    if shape.IsNull():
        _fail("TRANSFORM_FAILED", "transformation produced an empty shape")
    if _is_empty(shape):
        _fail("TRANSFORM_FAILED", "transformation produced an empty result (no faces, edges or vertices)")
    _require_valid(shape, "TRANSFORM_INVALID", f"transform {source} ({', '.join(applied)})")
    handle = _new_handle(state_dir, shape)
    return {"ok": True, "op": "transform", "source": source, "applied": applied, **_describe(shape, handle)}


def _edge_map_and_ids(state_dir: str, args: Any, allowed_key: str) -> tuple[str, Any, Any, list[int]]:
    _check_args(args, {"shape", allowed_key, "edges", "expected_hash"})
    source, shape = _load_shape(state_dir, args.get("shape"))
    _check_expected_hash(shape, args.get("expected_hash"), source)
    em = _map(shape, TopAbs_EDGE)
    total = em.Size()
    ids = args.get("edges")
    if ids is None:
        ids = list(range(1, total + 1))
    if not isinstance(ids, list) or not ids or any(isinstance(v, bool) or not isinstance(v, int) for v in ids):
        _fail("INVALID_ARGUMENT", "edges must be a non-empty array of edge ids (1-based)", "Run op:'inspect' with detail:'edges' to see ids; omit edges to affect all edges.")
    if any(v < 1 or v > total for v in ids):
        _fail("INVALID_ARGUMENT", f"edge id out of range 1..{total}")
    return source, shape, em, sorted(set(ids))


def op_fillet(state_dir: str, args: Any) -> dict[str, Any]:
    args = _check_args(args, {"shape", "radius", "edges", "expected_hash"})
    radius = args.get("radius")
    if isinstance(radius, bool) or not isinstance(radius, (int, float)) or not math.isfinite(float(radius)) or radius <= 0:
        _fail("INVALID_ARGUMENT", "fillet needs a positive radius")
    source, shape, em, ids = _edge_map_and_ids(state_dir, args, "radius")
    try:
        operation = BRepFilletAPI_MakeFillet(shape)
        for edge_id in ids:
            operation.Add(float(radius), TopoDS.Edge(em.FindKey(edge_id)))
        operation.Build()
        if not operation.IsDone():
            _fail("FILLET_FAILED", f"fillet radius {radius} did not complete for edges {ids}", "Try a smaller radius or fewer edges.")
        new_shape = operation.Shape()
    except BrepFailure:
        raise
    except Exception as exc:
        _fail("FILLET_FAILED", f"fillet failed: {_short(exc)}", "Try a smaller radius or fewer edges.")
    if new_shape.IsNull():
        _fail("FILLET_FAILED", f"fillet radius {radius} returned a null shape for edges {ids}", "Try a smaller radius or fewer edges.")
    _require_valid(new_shape, "FILLET_INVALID", f"fillet(radius={_num(radius)}, edges={ids}) on {source}")
    handle = _new_handle(state_dir, new_shape)
    return {"ok": True, "op": "fillet", "source": source, "radius": _num(radius), "edges": ids, **_describe(new_shape, handle)}


def op_chamfer(state_dir: str, args: Any) -> dict[str, Any]:
    args = _check_args(args, {"shape", "distance", "edges", "expected_hash"})
    distance = args.get("distance")
    if isinstance(distance, bool) or not isinstance(distance, (int, float)) or not math.isfinite(float(distance)) or distance <= 0:
        _fail("INVALID_ARGUMENT", "chamfer needs a positive distance")
    source, shape, em, ids = _edge_map_and_ids(state_dir, args, "distance")
    try:
        operation = BRepFilletAPI_MakeChamfer(shape)
        for edge_id in ids:
            operation.Add(float(distance), TopoDS.Edge(em.FindKey(edge_id)))
        operation.Build()
        if not operation.IsDone():
            _fail("CHAMFER_FAILED", f"chamfer distance {distance} did not complete for edges {ids}", "Try a smaller distance or fewer edges.")
        new_shape = operation.Shape()
    except BrepFailure:
        raise
    except Exception as exc:
        _fail("CHAMFER_FAILED", f"chamfer failed: {_short(exc)}", "Try a smaller distance or fewer edges.")
    if new_shape.IsNull():
        _fail("CHAMFER_FAILED", f"chamfer distance {distance} returned a null shape for edges {ids}", "Try a smaller distance or fewer edges.")
    _require_valid(new_shape, "CHAMFER_INVALID", f"chamfer(distance={_num(distance)}, edges={ids}) on {source}")
    handle = _new_handle(state_dir, new_shape)
    return {"ok": True, "op": "chamfer", "source": source, "distance": _num(distance), "edges": ids, **_describe(new_shape, handle)}


def _union_solids(shape: Any) -> Any:
    """Fuse the solids of a multi-solid compound so a section is the UNION section.

    0.1.0 intersected every solid's faces separately: two overlapping 10-cubes
    returned 10 edges / length 70 instead of the 15x10 union rectangle (length 50).
    """
    solids = _map(shape, TopAbs_SOLID)
    if solids.Size() <= 1:
        return shape
    merged = TopoDS.Solid(solids.FindKey(1))
    for i in range(2, solids.Size() + 1):
        solid = TopoDS.Solid(solids.FindKey(i))
        try:
            operation = BRepAlgoAPI_Fuse(merged, solid)
            operation.Build()
        except Exception as exc:
            _fail("SECTION_FAILED", f"could not fuse the {solids.Size()} solids for a union section: {_short(exc)}", "Section each solid separately, or fuse the compound into one valid solid first.")
        if not operation.IsDone() or operation.Shape().IsNull():
            _fail("SECTION_FAILED", f"could not fuse the {solids.Size()} solids for a union section", "Section each solid separately, or fuse the compound into one valid solid first.")
        merged = operation.Shape()
    try:
        if not BRepCheck_Analyzer(merged).IsValid():
            _fail("SECTION_FAILED", f"the union of the {solids.Size()} solids is not valid; cannot compute a union section", "Section each solid separately or clean the compound before sectioning.")
    except BrepFailure:
        raise
    except Exception:
        pass
    return merged


def _surface_area(shape: Any) -> float:
    try:
        props = GProp_GProps()
        BRepGProp.SurfaceProperties_s(shape, props)
        return abs(float(props.Mass()))
    except Exception:
        return 0.0


def _unified_region(region: Any) -> Any | None:
    """Merge the coplanar faces of a 2D section region and cancel shared edges.

    At a shoulder plane (flange z=6, stacked boxes z=10) Common returns two
    coplanar faces that share the interface loop (flange z=6: 2 faces / 10 wires
    / 9 edges / length 354.37 instead of 1 face / 8 wires / 8 edges / 285.26).
    ShapeUpgrade_UnifySameDomain merges them into one face whose edges are the
    boundary of the union region.  The area must be preserved; otherwise the
    unified shape is rejected and the caller falls back to the raw region.
    """
    try:
        if region is None or region.IsNull() or _is_empty(region):
            return None
        # UnifyEdges=False: merge the coplanar faces / drop the shared interface
        # loop, but keep the existing boundary edge segmentation (e.g. the
        # overlap union keeps its 8 boundary edges; 0.2.0's counts stay valid).
        tool = ShapeUpgrade_UnifySameDomain(region, False, True, True)
        tool.Build()
        candidate = tool.Shape()
        if candidate is None or candidate.IsNull() or _is_empty(candidate):
            return None
        try:
            if not bool(BRepCheck_Analyzer(candidate).IsValid()):
                return None
        except Exception:
            return None
        before = _surface_area(region)
        after = _surface_area(candidate)
        if abs(after - before) > max(before * 1e-7, 1e-12):
            return None
        return candidate
    except Exception:
        return None


def _boundary_edge_shape(region: Any) -> Any | None:
    """A compound of the edges of a (unified) 2D region: the union boundary."""
    try:
        em = _map(region, TopAbs_EDGE)
        if em.Size() == 0:
            return None
        builder = BRep_Builder()
        compound = TopoDS_Compound()
        builder.MakeCompound(compound)
        for i in range(1, em.Size() + 1):
            builder.Add(compound, TopoDS.Edge(em.FindKey(i)))
        if compound.IsNull():
            return None
        return compound
    except Exception:
        return None


def _has_coplanar_face(shape: Any, origin: list[float], unit_normal: list[float], tolerance: float) -> bool:
    """True when a planar face of `shape` lies in the section plane."""
    try:
        fm = _map(shape, TopAbs_FACE)
        for i in range(1, fm.Size() + 1):
            try:
                face = TopoDS.Face(fm.FindKey(i))
                surface = BRepAdaptor_Surface(face)
                if str(surface.GetType()).split("_")[-1] != "Plane":
                    continue
                plane = surface.Plane()
                direction = plane.Axis().Direction()
                dot = direction.X() * unit_normal[0] + direction.Y() * unit_normal[1] + direction.Z() * unit_normal[2]
                if abs(abs(dot) - 1.0) > 1e-7:
                    continue
                location = plane.Location()
                distance = (location.X() - origin[0]) * unit_normal[0] + (location.Y() - origin[1]) * unit_normal[1] + (location.Z() - origin[2]) * unit_normal[2]
                if abs(distance) <= tolerance:
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def op_section(state_dir: str, args: Any) -> dict[str, Any]:
    args = _check_args(args, {"shape", "origin", "normal", "filled"})
    source, shape = _load_shape(state_dir, args.get("shape"))
    bbox = _bbox(shape)
    if bbox is None:
        _fail("SECTION_FAILED", f"{source} has no finite bounding box")
    if args.get("origin") is not None:
        origin = _vector(args["origin"], 3, "origin")
    else:
        # 0.1.0 mixed axes here: [(xmin+ymin+zmin)/2, (xmax+ymax+zmax)/2, zmid].
        origin = [(bbox[0] + bbox[3]) / 2.0, (bbox[1] + bbox[4]) / 2.0, (bbox[2] + bbox[5]) / 2.0]
    normal = _vector(args["normal"], 3, "normal") if args.get("normal") is not None else [0.0, 0.0, 1.0]
    norm = math.sqrt(normal[0] ** 2 + normal[1] ** 2 + normal[2] ** 2)
    if norm < 1e-20:
        _fail("INVALID_ARGUMENT", "normal must be nonzero")
    unit_normal = [normal[0] / norm, normal[1] / norm, normal[2] / norm]
    filled = args.get("filled", False)
    if not isinstance(filled, bool):
        _fail("INVALID_ARGUMENT", "filled must be a boolean", "Use filled:true to also compute the cross-section area, loop count and centroid.")
    diagonal = _diagonal(bbox)
    size = max(diagonal * 1.5, 1.0)

    try:
        working = _union_solids(shape)
        # Infinite plane overload: the result depends only on the plane, never on
        # how far the in-plane origin point is from the shape.
        plane = gp_Pln(gp_Pnt(origin[0], origin[1], origin[2]), gp_Dir(normal[0], normal[1], normal[2]))
        operation = BRepAlgoAPI_Section(working, plane)
        operation.Build()
        if not operation.IsDone():
            _fail("SECTION_FAILED", f"section of {source} did not complete", "Try a different plane or a simpler shape.")
        new_shape = operation.Shape()
    except BrepFailure:
        raise
    except Exception as exc:
        _fail("SECTION_FAILED", f"section failed: {_short(exc)}")
    if new_shape.IsNull():
        _fail("NO_SECTION", f"the plane does not intersect {source}", "Move origin or change normal; use inspect to see the bounding box.")
    em = _map(new_shape, TopAbs_EDGE)
    if em.Size() == 0:
        _fail("NO_SECTION", f"the plane does not intersect {source}", "Move origin or change normal; use inspect to see the bounding box.")
    _require_valid(new_shape, "SECTION_INVALID", f"section of {source} at origin={[_coord(v) for v in origin]} normal={[_coord(v) for v in normal]}")

    result: dict[str, Any] = {
        "ok": True,
        "op": "section",
        "source": source,
        "origin": [_coord(v) for v in origin],
        "normal": [_coord(v) for v in normal],
        "filled": filled,
    }

    try:
        solid_count = _map(working, TopAbs_SOLID).Size()
    except Exception:
        solid_count = 0
    coplanar = False
    if not filled:
        try:
            coplanar = solid_count > 0 and _has_coplanar_face(working, origin, unit_normal, max(diagonal, 1e-12) * 1e-7)
        except Exception:
            coplanar = False
    want_region = filled or coplanar

    region: Any = None
    if want_region:
        try:
            # A finite face in the same plane, centred on the projection of the
            # bbox centre (not on origin, which may be arbitrarily far in-plane).
            center = [
                (bbox[0] + bbox[3]) / 2.0,
                (bbox[1] + bbox[4]) / 2.0,
                (bbox[2] + bbox[5]) / 2.0,
            ]
            t = ((center[0] - origin[0]) * unit_normal[0] + (center[1] - origin[1]) * unit_normal[1] + (center[2] - origin[2]) * unit_normal[2])
            center = [center[i] - t * unit_normal[i] for i in range(3)]
            fill_plane = gp_Pln(gp_Pnt(center[0], center[1], center[2]), gp_Dir(normal[0], normal[1], normal[2]))
            fill_face = BRepBuilderAPI_MakeFace(fill_plane, -size, size, -size, size).Face()
            common = BRepAlgoAPI_Common(working, fill_face)
            common.Build()
            if not common.IsDone():
                if filled:
                    _fail("SECTION_FAILED", f"could not compute the filled area of section {source}", "Try filled:false, or a different plane.")
                region = None
            else:
                region = common.Shape()
        except BrepFailure:
            raise
        except Exception as exc:
            if filled:
                _fail("SECTION_FAILED", f"could not compute the filled area of section {source}: {_short(exc)}", "Try filled:false, or a different plane.")
            region = None

    area = 0.0
    centroid: list[float] | None = None
    region_loops = 0
    region_faces = 0
    used_region = False
    boundary_merged = False
    boundary_ambiguous = False
    warning: str | None = None

    if region is not None and not region.IsNull() and not _is_empty(region):
        if filled:
            _require_valid(region, "SECTION_INVALID", f"filled section of {source} at origin={[_coord(v) for v in origin]} normal={[_coord(v) for v in normal]}")
        used_region = True
        try:
            raw_faces = _map(region, TopAbs_FACE).Size()
        except Exception:
            raw_faces = 0
        unified = _unified_region(region)
        used = unified if unified is not None else region
        boundary_merged = unified is not None and raw_faces > 1
        area = _surface_area(used)
        if area > 0.0:
            try:
                props = GProp_GProps()
                BRepGProp.SurfaceProperties_s(used, props)
                c = props.CentreOfMass()
                centroid = _clean_point(_pnt_vec(c), bbox)
            except Exception:
                centroid = None
        try:
            region_loops = _map(used, TopAbs_WIRE).Size()
            region_faces = _map(used, TopAbs_FACE).Size()
        except Exception:
            pass
        boundary_ambiguous = region_faces > 1
        if boundary_ambiguous:
            warning = (
                "section plane coincides with a shoulder/interface but the coplanar region faces could not be merged: "
                "edge_length/loop_count may include internal interface loops; area/centroid are still the total region"
            )
        if area > 0.0:
            boundary_shape = _boundary_edge_shape(used)
            if boundary_shape is not None:
                _require_valid(boundary_shape, "SECTION_INVALID", f"section boundary of {source} at origin={[_coord(v) for v in origin]} normal={[_coord(v) for v in normal]}")
                new_shape = boundary_shape

    if used_region or filled:
        result["boundary_ambiguous"] = boundary_ambiguous
        if boundary_merged:
            result["boundary_merged"] = True
        if warning:
            result["warning"] = warning
    if filled:
        result.update({
            "area": _num(area),
            "loop_count": region_loops,
            "centroid": centroid,
            "region_faces": region_faces,
            "degenerate": area <= 0.0,
        })
    handle = _new_handle(state_dir, new_shape)
    described = _describe(new_shape, handle)
    described.update(result)
    return described


def op_export(state_dir: str, args: Any) -> dict[str, Any]:
    args = _check_args(args, {"shape", "path", "format", "deflection", "unit"})
    handle, shape = _load_shape(state_dir, args.get("shape"))
    if _is_empty(shape):
        _fail("EMPTY_SHAPE", f"cannot export {handle}: the shape has no faces, edges or vertices", "Empty shapes are not exportable. Create or boolean again; nothing was written.")
    raw_path = args.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        _fail("INVALID_ARGUMENT", "export needs args.path", "Example: {op:'export',args:{shape:'s1',path:'out.step'}}.")
    path = os.path.abspath(raw_path)
    if os.path.isdir(path):
        _fail("INVALID_ARGUMENT", f"export path is an existing directory: {path}", "Pass a file path like 'out.step', not a folder.")
    suffix = Path(path).suffix.lower()
    aliases = {"step": "step", "stp": "step", "brep": "brep", "brp": "brep", "iges": "iges", "igs": "iges", "stl": "stl"}
    extensions = {".step": "step", ".stp": "step", ".brep": "brep", ".brp": "brep", ".iges": "iges", ".igs": "iges", ".stl": "stl"}
    inferred = extensions.get(suffix)
    fmt_arg = args.get("format")
    if fmt_arg is not None:
        if not isinstance(fmt_arg, str) or not fmt_arg.strip():
            _fail("INVALID_ARGUMENT", "export format must be a non-empty string", "Use step, brep, iges or stl (aliases: stp, brp, igs).")
        fmt = aliases.get(fmt_arg.strip().lower().lstrip("."))
        if fmt is None:
            _fail("UNSUPPORTED_FORMAT", f"unsupported export format {fmt_arg!r}", "Use step/stp, brep/brp, iges/igs or stl (format is case-insensitive).")
        if inferred is not None and inferred != fmt:
            _fail("INVALID_ARGUMENT", f"export format {fmt_arg!r} does not match the path extension {suffix!r}", f"Use a .{fmt} path, omit format, or choose format {inferred!r}.")
    else:
        fmt = inferred
        if fmt is None:
            _fail("UNSUPPORTED_FORMAT", f"cannot infer export format from {suffix or '(no extension)'}", "Use .step/.stp, .brep/.brp, .iges/.igs or .stl, or pass format.")

    step_units = {
        "mm": "MM", "millimeter": "MM", "millimetre": "MM", "millimeters": "MM", "millimetres": "MM",
        "cm": "CM", "centimeter": "CM", "centimetre": "CM",
        "m": "M", "meter": "M", "metre": "M",
        "in": "INCH", "inch": "INCH", "inches": "INCH",
        "ft": "FT", "foot": "FT", "feet": "FT",
    }
    unit_arg = args.get("unit")
    unit: str | None = None
    if unit_arg is not None:
        if fmt != "step":
            _fail("INVALID_ARGUMENT", "export unit is only supported for STEP export; BREP/IGES/STL reuse the shape's raw (mm) coordinates", "Drop unit, or export as .step.")
        if not isinstance(unit_arg, str) or unit_arg.strip().lower() not in step_units:
            _fail("INVALID_ARGUMENT", f"unsupported STEP export unit {unit_arg!r}", "Use one of: MM, CM, M, INCH, FT (aliases: mm/cm/m/in/inch/ft).")
        unit = step_units[unit_arg.strip().lower()]
    elif fmt == "step":
        unit = "MM"

    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        if fmt == "step":
            writer = STEPControl_Writer()
            if unit != "MM":
                try:
                    accepted = bool(Interface_Static.SetCVal_s("write.step.unit", unit))
                except Exception:
                    accepted = False
                if not accepted:
                    _fail("EXPORT_FAILED", f"this OpenCASCADE build did not accept STEP export unit {unit}", "Use MM (default) or another unit such as INCH/CM/M/FT.")
            writer.Transfer(shape, STEPControl_StepModelType.STEPControl_AsIs)
            status = writer.Write(path)
            if status != IFSelect_RetDone:
                _fail("EXPORT_FAILED", f"STEP writer rejected {path} (status {str(status).split('.')[-1]})")
        elif fmt == "brep":
            if not BRepTools.Write_s(shape, path):
                _fail("EXPORT_FAILED", f"BREP writer rejected {path}")
        elif fmt == "iges":
            writer = IGESControl_Writer()
            if not writer.AddShape(shape):
                _fail("EXPORT_FAILED", "IGES writer rejected the shape")
            writer.ComputeModel()
            if not writer.Write(path):
                _fail("EXPORT_FAILED", f"IGES writer rejected {path}")
        else:
            diag = _bbox(shape)
            if diag is None:
                deflection = 0.1
            else:
                deflection = max(_diagonal(diag) * 0.005, 1e-4)
            if args.get("deflection") is not None:
                value = args["deflection"]
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or value <= 0:
                    _fail("INVALID_ARGUMENT", "deflection must be a positive number")
                deflection = float(value)
            BRepMesh_IncrementalMesh(shape, deflection)
            buffer = io.BytesIO()
            writer = StlAPI_Writer()
            writer.ASCIIMode = True
            if not writer.Write(shape, buffer):
                _fail("EXPORT_FAILED", "STL writer rejected the shape")
            with open(path, "wb") as stream:
                stream.write(buffer.getvalue())
        bytes_written = os.path.getsize(path)
    except BrepFailure:
        raise
    except Exception as exc:
        _fail("EXPORT_FAILED", f"could not export {handle} to {path}: {_short(exc)}")
    result: dict[str, Any] = {"ok": True, "op": "export", "shape": handle, "path": path, "format": fmt, "bytes": bytes_written}
    if unit is not None:
        result["unit"] = unit
    return result


def op_list(state_dir: str, args: Any) -> dict[str, Any]:
    _check_args(args, set())
    shapes = []
    corrupt = []
    for handle in _state_handles(state_dir):
        try:
            _, shape = _load_shape(state_dir, handle)
            shapes.append(_describe(shape, handle))
        except BrepFailure as exc:
            corrupt.append({"shape": handle, "error": {"code": exc.code, "message": exc.message}})
        except Exception as exc:
            corrupt.append({"shape": handle, "error": {"code": "LOAD_FAILED", "message": _short(exc)}})
    warnings = [f"{item['shape']}: {item['error']['code']} — {item['error']['message']}" for item in corrupt]
    for item in shapes:
        if item.get("empty"):
            warnings.append(f"{item['shape']}: EMPTY_SHAPE — no faces, edges or vertices; inspect/export refuse it")
    return {"ok": True, "op": "list", "shapes": shapes, "corrupt": corrupt, "warnings": warnings}


def op_delete(state_dir: str, args: Any) -> dict[str, Any]:
    args = _check_args(args, {"shape"})
    handle, path = _handle_path(state_dir, args.get("shape"))
    meta = _read_state_meta(state_dir, strict=True)
    if meta is None:
        meta = {"version": STATE_VERSION, "next": 0, "deleted": []}
    try:
        os.remove(path)
    except Exception as exc:
        _fail("DELETE_FAILED", f"could not delete {handle}: {_short(exc)}")
    if handle not in meta["deleted"]:
        meta["deleted"].append(handle)
    meta["next"] = max(int(meta.get("next", 0)), int(handle[1:]) + 1)
    _write_state_meta(state_dir, meta)
    return {"ok": True, "op": "delete", "shape": handle}


def op_clean(state_dir: str, args: Any) -> dict[str, Any]:
    args = _check_args(args, {"shape"})
    source, shape = _load_shape(state_dir, args.get("shape"))
    if _is_empty(shape):
        _fail("EMPTY_SHAPE", f"cannot clean {source}: the shape has no faces, edges or vertices")
    try:
        faces_before = _map(shape, TopAbs_FACE).Size()
        edges_before = _map(shape, TopAbs_EDGE).Size()
    except Exception:
        faces_before = edges_before = 0
    try:
        tool = ShapeUpgrade_UnifySameDomain(shape, True, True, True)
        tool.Build()
        new_shape = tool.Shape()
    except Exception as exc:
        _fail("CLEAN_FAILED", f"could not unify same-domain faces/edges of {source}: {_short(exc)}")
    if new_shape is None or new_shape.IsNull():
        _fail("CLEAN_FAILED", f"clean {source} returned a null shape")
    if _is_empty(new_shape):
        _fail("CLEAN_FAILED", f"clean {source} returned an empty shape")
    _require_valid(new_shape, "CLEAN_INVALID", f"clean {source}")
    handle = _new_handle(state_dir, new_shape)
    return {
        "ok": True,
        "op": "clean",
        "source": source,
        "faces_before": faces_before,
        "faces_after": _map(new_shape, TopAbs_FACE).Size(),
        "edges_before": edges_before,
        "edges_after": _map(new_shape, TopAbs_EDGE).Size(),
        **_describe(new_shape, handle),
    }


def op_distance(state_dir: str, args: Any) -> dict[str, Any]:
    args = _check_args(args, {"a", "b", "tolerance"})
    a_handle, a_shape = _load_shape(state_dir, args.get("a"))
    b_handle, b_shape = _load_shape(state_dir, args.get("b"))
    if _is_empty(a_shape) or _is_empty(b_shape):
        _fail("EMPTY_SHAPE", "distance needs two non-empty shapes")
    tolerance_arg = args.get("tolerance")
    tolerance: float | None = None
    if tolerance_arg is not None:
        if isinstance(tolerance_arg, bool) or not isinstance(tolerance_arg, (int, float)) or not math.isfinite(float(tolerance_arg)) or float(tolerance_arg) < 0:
            _fail("INVALID_ARGUMENT", "distance tolerance must be a non-negative finite number", "Omit it for the default (1e-12 of the larger bbox diagonal, at least 1e-12), or pass e.g. tolerance:1e-6.")
        tolerance = float(tolerance_arg)
    try:
        operation = BRepExtrema_DistShapeShape(a_shape, b_shape)
        operation.Perform()
        if not operation.IsDone():
            _fail("DISTANCE_FAILED", f"distance({a_handle}, {b_handle}) did not complete", "Try simpler shapes or check that both are valid geometry.")
        value = float(operation.Value())
        solutions = int(operation.NbSolution())
        point_a = _pnt_vec(operation.PointOnShape1(1)) if solutions > 0 else None
        point_b = _pnt_vec(operation.PointOnShape2(1)) if solutions > 0 else None
    except BrepFailure:
        raise
    except Exception as exc:
        _fail("DISTANCE_FAILED", f"distance({a_handle}, {b_handle}) failed: {_short(exc)}")
    try:
        scale = max(_diagonal(_bbox(a_shape)), _diagonal(_bbox(b_shape)))
    except Exception:
        scale = 0.0
    if tolerance is None:
        # Relative to the larger shape diagonal (not an absolute 1e-9 of it):
        # at a 1e10 scale this is ~0.017, so a real gap of 1 is NOT "touching"
        # (0.2.0 used 1e-9 * scale -> 17 and reported touching:true for gap 1).
        tolerance = max(scale * 1e-12, 1e-12)
    return {
        "ok": True,
        "op": "distance",
        "a": a_handle,
        "b": b_handle,
        "distance": _num(value),
        "point_a": point_a,
        "point_b": point_b,
        "solutions": solutions,
        "touching": bool(value <= tolerance),
        "tolerance": _num(tolerance),
    }


HELP = """brep op examples:
primitive: {op:"primitive", args:{kind:"box", size:[10,20,30]}}  kinds: box [dx,dy,dz], cylinder [r,h], sphere r, cone [r1,r2,h], torus [R,r]. All sit at origin, axis +Z; transform afterward. cone r1==r2 is a cylinder; torus needs minor < major.
import: {op:"import", args:{path:"part.step"}}  (.step/.stp/.brep/.brp/.iges/.igs). STEP units are converted to mm; response.unit reports the file units.
inspect: {op:"inspect", args:{shape:"s1"}}  optional detail:"faces"|"edges"|"geometry"|"all", limit:100
  detail:"geometry" = vertex coords, edge endpoints/closed/adjacent_faces (+circle/line), face type + Plane normal/origin, Cylinder radius/axis, Cone/Sphere/Torus params, BSpline summary.
  Every inspect returns topology_hash; pass it as expected_hash to fillet/chamfer to guard against stale edge ids.
boolean: {op:"boolean", args:{a:"s1", b:"s2", kind:"fuse"|"cut"|"intersect"}}  empty results -> EMPTY_RESULT; invalid results -> BOOLEAN_INVALID
transform: {op:"transform", args:{shape:"s1", translate:[x,y,z], rotate:[ax,ay,az,deg], scale:number}}  order: scale → rotate about origin → translate
fillet: {op:"fillet", args:{shape:"s1", radius:2, edges:[1,2], expected_hash?:"sha256:..."}}  omit edges to affect all edges
chamfer: {op:"chamfer", args:{shape:"s1", distance:2, edges:[1], expected_hash?:"sha256:..."}}  omit edges to affect all edges
section: {op:"section", args:{shape:"s1", origin:[x,y,z], normal:[nx,ny,nz], filled?:true}}  defaults: origin=bbox center, normal=[0,0,1]; infinite plane; shoulder/step planes merge coplanar regions (boundary_merged) so edge_length/loop_count are the union boundary; filled:true adds area, loop_count, centroid
export: {op:"export", args:{shape:"s1", path:"out.step", unit?:"MM"|"CM"|"M"|"INCH"|"FT"}}  formats: step/stp, brep/brp, iges/igs, stl; unit is STEP-only (default MM)
list: {op:"list"}  lists shapes plus corrupt:[{shape,error}] entries; delete: {op:"delete", args:{shape:"s1"}}
clean: {op:"clean", args:{shape:"s1"}}  unify same-domain faces/edges into a new handle
distance: {op:"distance", args:{a:"s1", b:"s2", tolerance?:number}}  minimum gap; points on both shapes; touching = gap <= tolerance (default max(1e-12 * larger bbox diagonal, 1e-12))
Handles persist per session: s1, s2, ...; numbers are never reused after delete; every create/import/boolean/transform/fillet/chamfer/section/clean returns a new handle."""


OPS = {
    "primitive": op_primitive,
    "import": op_import,
    "inspect": op_inspect,
    "boolean": op_boolean,
    "transform": op_transform,
    "fillet": op_fillet,
    "chamfer": op_chamfer,
    "section": op_section,
    "export": op_export,
    "list": op_list,
    "delete": op_delete,
    "clean": op_clean,
    "distance": op_distance,
}


def process(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return _error("INVALID_ARGUMENT", "request must be an object")
    op = payload.get("op")
    if not isinstance(op, str) or not op:
        return _error("INVALID_ARGUMENT", "op is required", "Try op:'help' or op:'list'.")
    state_dir = payload.get("state_dir")
    cwd = payload.get("cwd")
    if not isinstance(state_dir, str) or not state_dir.strip():
        return _error("INVALID_ARGUMENT", "state_dir is required")
    if isinstance(cwd, str) and cwd.strip():
        try:
            os.chdir(cwd)
        except Exception:
            pass
    os.makedirs(state_dir, exist_ok=True)
    if op == "help":
        return {"ok": True, "op": "help", "text": HELP}
    handler = OPS.get(op)
    if handler is None:
        return _error("UNKNOWN_OP", f"unknown op {op!r}", "Known ops: " + ", ".join(sorted(OPS)) + ", help.")
    try:
        return handler(state_dir, payload.get("args"))
    except BrepFailure as exc:
        return _error(exc.code, exc.message, exc.fix)
    except Exception as exc:
        return _error("INTERNAL_ERROR", f"{type(exc).__name__}: {_short(exc)}", "Run op:'help' to check the argument shape; report persistent failures as a plugin bug.")


def main() -> int:
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except Exception as exc:
        response = _error("INVALID_JSON", f"could not read request: {_short(exc)}")
    else:
        if OCP_IMPORT_ERROR is not None:
            response = _error("BACKEND_UNAVAILABLE", f"OpenCASCADE/OCP is not importable: {OCP_IMPORT_ERROR}", "Check that the Python used by DSH has OCP installed.")
        else:
            response = process(payload)
    sys.stdout.flush()
    sys.stdout.buffer.write((SENTINEL + json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
