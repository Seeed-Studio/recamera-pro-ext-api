"""Skeleton topology definitions and unified pose abstractions for rehabilitation analysis.

Supports both BlazePose-33 and COCO-17 keypoint formats with seamless automatic
topology detection and safe fallback for missing extension landmarks.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import numbers
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple, Union

Point2D = Tuple[float, float]


@dataclass
class Point3D:
    """3D Keypoint representation with confidence score.

    Supports indexing and tuple unpacking (e.g. x, y = pt) for backward compatibility
    with code expecting 2D tuples.
    """
    x: float
    y: float
    conf: float = 1.0
    z: float = 0.0

    def is_valid(self, min_conf: float = 0.4) -> bool:
        """Check if point has valid, finite coordinates and meets minimum confidence."""
        return (
            math.isfinite(self.x)
            and math.isfinite(self.y)
            and math.isfinite(self.conf)
            and self.conf >= min_conf
        )

    def to_2d(self) -> Point2D:
        """Return (x, y) coordinate tuple."""
        return (float(self.x), float(self.y))

    def __iter__(self) -> Iterator[float]:
        yield self.x
        yield self.y
        yield self.conf

    def __getitem__(self, idx: int) -> float:
        if idx == 0:
            return self.x
        elif idx == 1:
            return self.y
        elif idx == 2:
            return self.conf
        elif idx == 3:
            return self.z
        raise IndexError(f"Point3D index {idx} out of range [0..3]")

    def __len__(self) -> int:
        return 3


# Standard MediaPipe / BlazePose-33 landmark indices
BLAZEPOSE_33_INDICES: Dict[str, int] = {
    "nose": 0,
    "left_eye_inner": 1,
    "left_eye": 2,
    "left_eye_outer": 3,
    "right_eye_inner": 4,
    "right_eye": 5,
    "right_eye_outer": 6,
    "left_ear": 7,
    "right_ear": 8,
    "mouth_left": 9,
    "mouth_right": 10,
    "left_shoulder": 11,
    "right_shoulder": 12,
    "left_elbow": 13,
    "right_elbow": 14,
    "left_wrist": 15,
    "right_wrist": 16,
    "left_pinky": 17,
    "right_pinky": 18,
    "left_index": 19,
    "right_index": 20,
    "left_thumb": 21,
    "right_thumb": 22,
    "left_hip": 23,
    "right_hip": 24,
    "left_knee": 25,
    "right_knee": 26,
    "left_ankle": 27,
    "right_ankle": 28,
    "left_heel": 29,
    "right_heel": 30,
    "left_foot_index": 31,
    "right_foot_index": 32,
}

# Standard COCO-17 landmark indices
COCO_17_INDICES: Dict[str, int] = {
    "nose": 0,
    "left_eye": 1,
    "right_eye": 2,
    "left_ear": 3,
    "right_ear": 4,
    "left_shoulder": 5,
    "right_shoulder": 6,
    "left_elbow": 7,
    "right_elbow": 8,
    "left_wrist": 9,
    "right_wrist": 10,
    "left_hip": 11,
    "right_hip": 12,
    "left_knee": 13,
    "right_knee": 14,
    "left_ankle": 15,
    "right_ankle": 16,
}

# COCO to BlazePose index mapping for standard 17 joints
COCO_TO_BLAZEPOSE: Dict[int, int] = {
    0: 0,    # nose
    1: 2,    # l_eye
    2: 5,    # r_eye
    3: 7,    # l_ear
    4: 8,    # r_ear
    5: 11,   # l_shoulder
    6: 12,   # r_shoulder
    7: 13,   # l_elbow
    8: 14,   # r_elbow
    9: 15,   # l_wrist
    10: 16,  # r_wrist
    11: 23,  # l_hip
    12: 24,  # r_hip
    13: 25,  # l_knee
    14: 26,  # r_knee
    15: 27,  # l_ankle
    16: 28,  # r_ankle
}


def _parse_raw_point(raw: Any) -> Optional[Point3D]:
    """Parse raw point representation into Point3D, or return None if invalid."""
    if raw is None:
        return None
    if isinstance(raw, Point3D):
        return raw

    x, y, conf, z = None, None, 1.0, 0.0
    if isinstance(raw, Mapping):
        x = raw.get("x")
        y = raw.get("y")
        conf = raw.get("conf", raw.get("score", 1.0))
        z = raw.get("z", 0.0)
    elif hasattr(raw, "__getitem__"):
        try:
            r_len = len(raw) if hasattr(raw, "__len__") else 0
            if r_len < 2:
                return None
            x = raw[0]
            y = raw[1]
            if r_len >= 3 and raw[2] is not None:
                conf = raw[2]
            if r_len >= 4 and raw[3] is not None:
                z = raw[3]
        except (IndexError, TypeError):
            return None
    else:
        return None

    if isinstance(x, bool) or isinstance(y, bool) or isinstance(conf, bool) or isinstance(z, bool):
        return None

    if not (isinstance(x, numbers.Number) and isinstance(y, numbers.Number)):
        return None

    try:
        fx = float(x)
        fy = float(y)
        fc = float(conf) if conf is not None else 1.0
        fz = float(z) if z is not None else 0.0
    except (TypeError, ValueError):
        return None

    if not (math.isfinite(fx) and math.isfinite(fy) and math.isfinite(fc)):
        return None

    return Point3D(x=fx, y=fy, conf=fc, z=fz)


class PoseJoints:
    """Unified abstraction for body keypoints supporting BlazePose-33 and COCO-17."""

    def __init__(self,
                 points_by_name: Mapping[str, Optional[Point3D]],
                 topology: str = "unknown") -> None:
        self._points = dict(points_by_name)
        self.topology = topology

    @classmethod
    def from_pose(cls, pose_data: Any, min_conf: float = 0.0) -> PoseJoints:
        """Construct PoseJoints from various representations:

        - None -> empty PoseJoints
        - PoseJoints instance -> returned directly
        - Dict with 'keypoints' key -> parsed recursively
        - Dict with named joints -> parsed by name
        - Dict with integer / string indices -> parsed by topology length
        - List / tuple / ndarray of 17 or 33 points (or flat 51 or 99 values)
        """
        if pose_data is None:
            return cls({}, topology="unknown")
        if isinstance(pose_data, PoseJoints):
            return pose_data

        if isinstance(pose_data, Mapping):
            if "keypoints" in pose_data:
                return cls.from_pose(pose_data["keypoints"], min_conf=min_conf)

            # Check if dict keys are joint names
            has_named_keys = any(k in BLAZEPOSE_33_INDICES or k in COCO_17_INDICES for k in pose_data.keys())
            if has_named_keys:
                points: Dict[str, Optional[Point3D]] = {}
                is_blaze = any(k in ("left_heel", "right_heel", "left_foot_index", "right_foot_index") for k in pose_data.keys())
                for k, v in pose_data.items():
                    pt = _parse_raw_point(v)
                    if pt is not None and pt.conf >= min_conf:
                        points[k] = pt
                return cls(points, topology="blazepose33" if is_blaze else "coco17")

            # Check if dict keys are integer / str indices
            int_keys: set[int] = set()
            for k in pose_data.keys():
                try:
                    int_keys.add(int(k))
                except (ValueError, TypeError):
                    pass

            if not int_keys:
                return cls({}, topology="unknown")

            # Validate that keys overlap with recognizable indices (0..32)
            if not any(0 <= k <= 32 for k in int_keys):
                return cls({}, topology="unknown")

            # Distinguish pure BlazePose (where hips are 23/24) vs COCO-17 (where hips are 11/12)
            if 23 in int_keys or 24 in int_keys or 25 in int_keys:
                # Pure BlazePose-33 integer indexed
                points = {}
                for name, idx in BLAZEPOSE_33_INDICES.items():
                    raw = pose_data.get(idx, pose_data.get(str(idx)))
                    pt = _parse_raw_point(raw)
                    if pt is not None and pt.conf >= min_conf:
                        points[name] = pt
                return cls(points, topology="blazepose33")
            else:
                # COCO-17 indexed (with possible foot extensions 29..32 attached)
                points = {}
                for name, idx in COCO_17_INDICES.items():
                    raw = pose_data.get(idx, pose_data.get(str(idx)))
                    pt = _parse_raw_point(raw)
                    if pt is not None and pt.conf >= min_conf:
                        points[name] = pt
                # Check extension feet points
                ext_map = {
                    "left_heel": 29,
                    "right_heel": 30,
                    "left_foot_index": 31,
                    "right_foot_index": 32,
                }
                has_ext = False
                for name, idx in ext_map.items():
                    raw = pose_data.get(idx, pose_data.get(str(idx)))
                    pt = _parse_raw_point(raw)
                    if pt is not None and pt.conf >= min_conf:
                        points[name] = pt
                        has_ext = True
                return cls(points, topology="blazepose33" if has_ext else "coco17")

        # Sequence or numpy array
        if hasattr(pose_data, "__len__") and hasattr(pose_data, "__getitem__"):
            length = len(pose_data)
            if length == 0:
                return cls({}, topology="unknown")

            first_elem = pose_data[0]
            if isinstance(first_elem, (int, float, numbers.Number)):
                # Flattened coordinate array (e.g. 51 numbers for 17 3D points, 99 numbers for 33 3D points)
                if length == 99:
                    items = [pose_data[i * 3:(i + 1) * 3] for i in range(33)]
                    length = 33
                elif length == 51:
                    items = [pose_data[i * 3:(i + 1) * 3] for i in range(17)]
                    length = 17
                else:
                    return cls({}, topology="unknown")
            elif isinstance(first_elem, (list, tuple, dict, Point3D)) or hasattr(first_elem, "__getitem__"):
                # Nested point sequence
                if length not in (17, 33):
                    return cls({}, topology="unknown")
                items = pose_data
            else:
                return cls({}, topology="unknown")

            if length == 33:
                is_blaze = True
                index_map = BLAZEPOSE_33_INDICES
                topo_name = "blazepose33"
            elif length == 17:
                is_blaze = False
                index_map = COCO_17_INDICES
                topo_name = "coco17"
            else:
                # Non-standard length sequence: cannot resolve topology
                return cls({}, topology="unknown")

            points = {}
            for name, idx in index_map.items():
                if 0 <= idx < len(items):
                    pt = _parse_raw_point(items[idx])
                    if pt is not None and pt.conf >= min_conf:
                        points[name] = pt
                else:
                    points[name] = None
            return cls(points, topology=topo_name)

        return cls({}, topology="unknown")

    def get_point(self, name: str) -> Optional[Point3D]:
        """Retrieve Point3D by canonical joint name, or None."""
        return self._points.get(name)

    def get_2d(self, name: str, min_conf: float = 0.4) -> Optional[Point2D]:
        """Retrieve 2D (x, y) coordinates if point exists and meets min_conf."""
        pt = self.get_point(name)
        if pt is not None and pt.is_valid(min_conf=min_conf):
            return pt.to_2d()
        return None

    def has_required(self, *joint_names: str, min_conf: float = 0.4) -> bool:
        """Return True if all specified joints are present and valid above min_conf."""
        for name in joint_names:
            pt = self.get_point(name)
            if pt is None or not pt.is_valid(min_conf=min_conf):
                return False
        return True

    # Standard Landmarks (present in both COCO-17 and BlazePose-33)
    @property
    def nose(self) -> Optional[Point3D]:
        return self.get_point("nose")

    @property
    def left_eye(self) -> Optional[Point3D]:
        return self.get_point("left_eye")

    @property
    def right_eye(self) -> Optional[Point3D]:
        return self.get_point("right_eye")

    @property
    def left_ear(self) -> Optional[Point3D]:
        return self.get_point("left_ear")

    @property
    def right_ear(self) -> Optional[Point3D]:
        return self.get_point("right_ear")

    @property
    def left_shoulder(self) -> Optional[Point3D]:
        return self.get_point("left_shoulder")

    @property
    def right_shoulder(self) -> Optional[Point3D]:
        return self.get_point("right_shoulder")

    @property
    def left_elbow(self) -> Optional[Point3D]:
        return self.get_point("left_elbow")

    @property
    def right_elbow(self) -> Optional[Point3D]:
        return self.get_point("right_elbow")

    @property
    def left_wrist(self) -> Optional[Point3D]:
        return self.get_point("left_wrist")

    @property
    def right_wrist(self) -> Optional[Point3D]:
        return self.get_point("right_wrist")

    @property
    def left_hip(self) -> Optional[Point3D]:
        return self.get_point("left_hip")

    @property
    def right_hip(self) -> Optional[Point3D]:
        return self.get_point("right_hip")

    @property
    def left_knee(self) -> Optional[Point3D]:
        return self.get_point("left_knee")

    @property
    def right_knee(self) -> Optional[Point3D]:
        return self.get_point("right_knee")

    @property
    def left_ankle(self) -> Optional[Point3D]:
        return self.get_point("left_ankle")

    @property
    def right_ankle(self) -> Optional[Point3D]:
        return self.get_point("right_ankle")

    # Extension Landmarks (BlazePose-33; safely returns None for COCO-17)
    @property
    def left_heel(self) -> Optional[Point3D]:
        return self.get_point("left_heel")

    @property
    def right_heel(self) -> Optional[Point3D]:
        return self.get_point("right_heel")

    @property
    def left_foot_index(self) -> Optional[Point3D]:
        return self.get_point("left_foot_index")

    @property
    def right_foot_index(self) -> Optional[Point3D]:
        return self.get_point("right_foot_index")

    # Aliases
    @property
    def left_toe(self) -> Optional[Point3D]:
        return self.left_foot_index

    @property
    def right_toe(self) -> Optional[Point3D]:
        return self.right_foot_index

    def to_coco17_dict(self, min_conf: float = 0.4) -> Dict[int, Point2D]:
        """Convert detected landmarks into COCO-17 indexed 2D dictionary for rendering."""
        res: Dict[int, Point2D] = {}
        for name, coco_idx in COCO_17_INDICES.items():
            pt2d = self.get_2d(name, min_conf=min_conf)
            if pt2d is not None:
                res[coco_idx] = pt2d
        return res


__all__ = [
    "BLAZEPOSE_33_INDICES",
    "COCO_17_INDICES",
    "COCO_TO_BLAZEPOSE",
    "Point2D",
    "Point3D",
    "PoseJoints",
]
