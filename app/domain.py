"""Pure domain rules: geometry and feasibility of cutting a roll into 3--6 frame strips.

Coordinates follow the terminology used by the darkroom:

* frames are numbered ``1..frame_count``;
* a *gap* (格缝) ``g`` is the boundary between frame ``g`` and frame ``g + 1``,
  so valid gaps are ``1..frame_count - 1``;
* a *piece* is the run of frames between two consecutive cuts, or between a
  cut and the end of the roll.  Every final piece must contain 3--6 frames.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable
from dataclasses import dataclass

MIN_STRIP_FRAMES = 3
MAX_STRIP_FRAMES = 6
MAX_ROLL_FRAMES = 36


class DomainError(Exception):
    """A business-rule rejection.  ``status`` maps to the HTTP status."""

    def __init__(self, status: int, detail: str, code: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.code = code


def validate_roll_gaps(frame_count: int, allowed_gaps: Iterable[int]) -> list[int]:
    """Validate the cut-gap whitelist and return it sorted, without duplicates."""
    if not (1 <= frame_count <= MAX_ROLL_FRAMES):
        raise DomainError(400, f"画格数必须在 1–{MAX_ROLL_FRAMES} 之间", "invalid_frame_count")
    gaps = list(allowed_gaps)
    for gap in gaps:
        if not isinstance(gap, int) or isinstance(gap, bool):
            raise DomainError(400, "允许下剪的格缝必须是整数", "invalid_allowed_gap")
    if len(gaps) != len(set(gaps)):
        raise DomainError(400, "允许下剪的格缝不能重复", "duplicate_allowed_gap")
    for gap in gaps:
        if not (1 <= gap < frame_count):
            raise DomainError(
                400,
                f"格缝 {gap} 超出范围；画格数为 {frame_count} 时合法格缝是 1–{frame_count - 1}",
                "allowed_gap_out_of_range",
            )
    return sorted(gaps)


@dataclass(frozen=True)
class CompletionPlan:
    """A concrete final cut set and the pieces it produces."""

    cuts: tuple[int, ...]
    pieces: tuple[tuple[int, int], ...]

    def as_dict(self) -> dict:
        return {
            "cuts": list(self.cuts),
            "pieces": [{"start_frame": a + 1, "end_frame": b, "frames": b - a} for a, b in self.pieces],
        }


def _find_block_completion(
    start: int,
    end: int,
    allowed_gaps: tuple[int, ...],
    memo: dict[tuple[int, int], tuple[int, ...] | None],
) -> tuple[int, ...] | None:
    """Find cuts inside ``(start, end)`` so each piece is 3--6 frames.

    ``start`` and ``end`` are fixed boundaries (already-cut gaps or roll ends).
    Only whitelisted gaps may be used.  Returns the additional cut gaps, or
    ``None`` when this block can never be chopped into compliant strips.
    """
    key = (start, end)
    if key in memo:
        return memo[key]

    length = end - start
    if MIN_STRIP_FRAMES <= length <= MAX_STRIP_FRAMES:
        memo[key] = ()
        return memo[key]
    if length < MIN_STRIP_FRAMES:
        # Cutting can only make a piece smaller, never rescue a short piece.
        memo[key] = None
        return memo[key]

    for gap in allowed_gaps:
        if gap <= start or gap >= end:
            continue
        first_piece = gap - start
        if not (MIN_STRIP_FRAMES <= first_piece <= MAX_STRIP_FRAMES):
            continue
        rest = _find_block_completion(gap, end, allowed_gaps, memo)
        if rest is not None:
            memo[key] = (gap, *rest)
            return memo[key]

    memo[key] = None
    return memo[key]


def completion_plan(
    frame_count: int,
    allowed_gaps: Iterable[int],
    mandatory_cuts: Iterable[int],
) -> CompletionPlan | None:
    """Return one legal final cut plan containing every mandatory cut.

    ``mandatory_cuts`` are gaps that are already cut, have a pending cut order,
    or are being released right now.  Optional future cuts may only use
    ``allowed_gaps``.  The caller's forward-looking invariant is exactly that
    this function returns a plan.
    """
    allowed = tuple(sorted(set(allowed_gaps)))
    mandatory = tuple(sorted(set(mandatory_cuts)))

    for gap in mandatory:
        if gap not in allowed:
            return None
        if not (1 <= gap < frame_count):
            return None
    if len(mandatory) != len(set(mandatory)):
        return None

    memo: dict[tuple[int, int], tuple[int, ...] | None] = {}
    extra: list[int] = []
    boundaries: tuple[int, ...] = (0, *mandatory, frame_count)
    for left, right in itertools.pairwise(boundaries):
        piece = _find_block_completion(left, right, allowed, memo)
        if piece is None:
            return None
        extra.extend(piece)

    cuts = tuple(sorted(set(mandatory) | set(extra)))
    pieces: list[tuple[int, int]] = []
    cuts_boundaries: tuple[int, ...] = (0, *cuts, frame_count)
    for left, right in itertools.pairwise(cuts_boundaries):
        pieces.append((left, right))
    return CompletionPlan(cuts=cuts, pieces=tuple(pieces))


def cut_plan_possible(
    frame_count: int,
    allowed_gaps: Iterable[int],
    mandatory_cuts: Iterable[int],
) -> bool:
    return completion_plan(frame_count, allowed_gaps, mandatory_cuts) is not None


def crossed_gaps(start_frame: int, end_frame: int, cut_gaps: Iterable[int]) -> list[int]:
    """Gaps strictly inside a scan range ``[start_frame, end_frame]``.

    Gap ``g`` separates frames ``g`` and ``g + 1``.  A gap ``start_frame <= g <
    end_frame`` splits the contiguous run ``start_frame..end_frame`` and would
    make the scan impossible; gap ``start_frame - 1`` and ``end_frame`` sit just
    outside the run and are harmless.
    """
    return [gap for gap in sorted(set(cut_gaps)) if start_frame <= gap < end_frame]
