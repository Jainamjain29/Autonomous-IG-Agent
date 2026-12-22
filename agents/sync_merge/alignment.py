"""Scene timing calculation strictly from measured per-scene audio durations."""
from __future__ import annotations

from typing import Any, Dict, List


def calculate_cumulative_scene_timings(
    scene_ids: List[Any],
    measured_durations_s: List[float],
    silence_duration_s: float = 0.20,
) -> List[Dict[str, Any]]:
    """Calculate scene timings strictly from measured per-scene audio durations + silence.
    
    Rules:
    - scene_timings come ONLY from measured per-scene audio durations, cumulative.
    - Zero fallbacks or guessing.
    - Each scene window = measured audio duration + silence_duration_s.
    """
    if len(scene_ids) != len(measured_durations_s):
        raise ValueError(
            f"Scene count ({len(scene_ids)}) does not match audio count ({len(measured_durations_s)})"
        )

    timings: List[Dict[str, Any]] = []
    curr_time = 0.0

    for sid, dur in zip(scene_ids, measured_durations_s):
        if dur <= 0:
            raise ValueError(f"Invalid measured duration for scene {sid}: {dur}")
        scene_total = dur + silence_duration_s
        start_t = curr_time
        end_t = curr_time + scene_total
        timings.append({
            "scene_id": sid,
            "start_s": round(start_t, 3),
            "end_s": round(end_t, 3),
        })
        curr_time = end_t

    return timings
