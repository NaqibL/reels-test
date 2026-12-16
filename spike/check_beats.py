"""Milestone 0: check that cut times land within 40 ms of a beat.

Usage: python spike/check_beats.py --cuts 0.5,2.0,3.5 --beats 0,0.5,1.0,...
       (either list may also be a path to a JSON file holding a list of seconds)
With --expect-bpm, also checks the detected beats against a known fixture tempo.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

TOLERANCE_S = 0.040


def load(value: str) -> list[float]:
    p = Path(value)
    if p.is_file():
        return [float(x) for x in json.loads(p.read_text())]
    return [float(x) for x in value.split(",") if x]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cuts", required=True)
    ap.add_argument("--beats", required=True)
    ap.add_argument("--expect-bpm", type=float)
    args = ap.parse_args()
    cuts, beats = load(args.cuts), load(args.beats)
    ok = True
    for c in cuts:
        err = min(abs(c - b) for b in beats)
        good = err <= TOLERANCE_S
        ok &= good
        print(f'{"PASS" if good else "FAIL"}  cut {c:.3f}s is {err * 1000:.1f} ms from nearest beat')
    if args.expect_bpm:
        period = 60 / args.expect_bpm
        worst = max(abs(b - round(b / period) * period) for b in beats)
        good = worst <= TOLERANCE_S
        ok &= good
        print(f'{"PASS" if good else "FAIL"}  detected beats vs {args.expect_bpm:g} BPM grid: worst error {worst * 1000:.1f} ms')
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
