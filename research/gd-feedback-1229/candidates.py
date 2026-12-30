"""Candidate generation. The caller supplies a single dated frame with only pre-delivery inputs."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from data import digest
from features import Features
from frames import freeze_for
from levels import LevelPanel, priorities
from predict_total import MAX_LEVEL
from transitions import persistent

TAGS = ("risk", "mad", "volume")
MEASURES = (
    "base",
    "ensemble",
    "shape",
    "joint",
    "simple",
    "change",
    "increase",
    "decrease",
    "double",
    "profile",
    "coarse",
    "both",
    "change_joint",
    "risk",
    "mad",
    "volume",
    "risk_last",
)


@dataclass
class Model:
    profile: object
    classifier: object

    def estimate(self, fr, active, prev):
        assert self.profile.stop == freeze_for(fr.day) <= fr.end and not np.any(
            fr.lock & active
        )
        info = Features(fr)
        assert np.array_equal(info.active, active)
        raw = fr.base[active].sum(0)
        energy = raw.sum()
        old = prev["ensemble"]
        assert np.ptp(old) < 1e-11
        common = old.mean()
        daily = fr.base.sum(1)
        level = common * daily
        changes = persistent(info, active, level)
        moves = changes["change"]
        panel = LevelPanel(fr, info)
        selection = priorities(panel, self.classifier)
        idx = selection["idx"]
        means = selection["means"]
        expected = (selection["probability"] * means).sum(-1)
        stale = np.take_along_axis(means, selection["last"][..., None], -1)[..., 0]
        fine, coarse = self.profile.infer(fr, active)
        cap = []

        def update(tag, delta):
            factor = common + float(delta) / energy
            if abs(factor - 1.0) > MAX_LEVEL:
                cap.append(tag)
            return np.full(24, np.clip(factor, 1.0 - MAX_LEVEL, 1.0 + MAX_LEVEL))

        q = dict(prev)
        q["simple"] = update("simple", 0.5 * changes["raw"].sum())
        q["change"] = update("change", 0.5 * moves.sum())
        q["increase"] = update("increase", 0.5 * moves.clip(0).sum())
        q["decrease"] = update("decrease", 0.5 * moves.clip(max=0).sum())
        q["double"] = update("double", (common - 1.0) * energy)
        q["profile"] = fine * common
        q["coarse"] = coarse * common
        q["both"] = q["change"] * fine
        q["change_joint"] = q["change"] * prev["joint"] / common
        for i, tag in enumerate(TAGS):
            q[tag] = update(tag, (expected[i] - level[idx[i]]).sum())
        q["risk_last"] = update("risk_last", (stale[0] - level[idx[0]]).sum())
        assert set(q) == set(MEASURES)
        w = np.stack([q[t] for t in MEASURES])
        assert (w > 0).all() and np.isfinite(w).all()
        totals = w @ raw
        for tag in ("profile", "coarse", "joint"):
            assert abs(energy * common - totals[MEASURES.index(tag)]) < 1e-8
        for tag in ("both", "change_joint"):
            assert (
                abs(totals[MEASURES.index("change")] - totals[MEASURES.index(tag)])
                < 1e-8
            )
        assert np.max(abs(totals / energy - 1.0)) <= MAX_LEVEL + 1e-10
        for tag in set(MEASURES) - {
            "shape",
            "joint",
            "profile",
            "coarse",
            "both",
            "change_joint",
        }:
            assert np.ptp(q[tag]) < 1e-10
        array = dict(**selection, **changes, mask=active, ratios=w)
        card = {
            "day": str(fr.day),
            "cutoff": fr.t.isoformat(),
            "through": str(fr.end),
            "stop": str(self.profile.stop),
            "inputs": fr.signature(),
            "n": len(fr.ids),
            "active": int(active.sum()),
            "cap": cap,
            "up": int((moves > 0).sum()),
            "down": int((moves < 0).sum()),
            "card": digest(**array),
        }
        return array, card
