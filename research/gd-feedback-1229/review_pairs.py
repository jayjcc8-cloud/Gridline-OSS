"""Open the separately sealed forecast ledger, then match arrivals. Never impute absent labels."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from unittest.mock import patch

import frames
import numpy as np
from candidates import MEASURES
from data import ASOF, FIRST, digest, fingerprint, hashfile
from evaluation import december_labels
from issue_round import LEDGER, OBS, inputs
from source_round import PREV, REFERENCE, WORK, batches, inputs_local, read
from verify import from_file


def validate():
    receipt = read(OBS)
    assert hashfile(LEDGER) == receipt["ledger"]
    ledger = read(LEDGER)
    assert (
        ledger["prior"] == REFERENCE
        and ledger["code"] == inputs()
        and ledger["method"] == list(MEASURES)
    )
    assert (
        ASOF < datetime.fromisoformat(receipt["generated"])
        and len(receipt["records"]) == 2
    )
    assert (
        sum(len(v) for v in ledger["records"].values()) == 393
        and len(ledger["special"]) == 15
    )
    return ledger


def load_card(key, fr, meta):
    assert fr.signature() == meta["inputs"] and str(fr.day) == meta["day"]
    assert str(fr.end) == meta["through"] and str(frames.freeze_for(fr.day)) == meta[
        "stop"
    ] <= str(fr.end)
    z = frames.load_npz(WORK / "issued" / key / f"{fr.day}.npz")
    assert digest(**z) == meta["card"] and z["mask"].sum() == meta["active"]
    assert not (z["mask"] & fr.lock).any() and z["mask"][z["idx"]].all()
    assert (z["ratios"] > 0).all() and z["ratios"].shape == (len(MEASURES), 24)
    return z


def special(ledger, allow_forward=False):
    for meta in ledger["special"]:
        key = meta["key"]
        if (key == "observe") != allow_forward:
            continue
        with patch.object(frames, "CACHE", WORK / "other" / key):
            fr = frames.local_input(dict(**meta, end=meta["through"]))
        yield key, fr, load_card(key, fr, meta)


@dataclass
class Pair:
    fr: object
    z: dict
    y: np.ndarray
    valid: np.ndarray

    @property
    def actual(self):
        return self.y[self.valid].sum(0)

    @property
    def exposure(self):
        return self.fr.base[self.z["mask"]].sum()

    @property
    def common_ratio(self):
        return self.z["ratios"][MEASURES.index("ensemble")].mean()

    @property
    def movable(self):
        return self.fr.base[self.valid & self.z["mask"]].sum(0)

    @property
    def fixed(self):
        return self.fr.base[self.valid & ~self.z["mask"]].sum(0)

    @property
    def full_level(self):
        return self.fr.base.sum(1) * np.where(self.z["mask"], self.common_ratio, 1.0)

    def book(self):
        return self.fixed + self.z["ratios"] * self.movable

    def restrict(self, fixed):
        m = np.isin(self.fr.ids, list(fixed))
        assert m.sum() == 448 and (m <= self.valid).all()
        return replace(self, valid=m)

    def check(self):
        assert (self.valid <= np.isfinite(self.y).all(1)).all() and self.valid.any()
        assert self.actual.min() > 0
        q = self.book()
        assert np.isfinite(q).all() and q.min() > 0
        # Materialize user-level values independently, and verify mass and protection.
        initial = self.fr.base
        x = initial[None, :, :] * np.where(
            self.z["mask"][None, :, None], self.z["ratios"][:, None, :], 1.0
        )
        protected = ~self.z["mask"]
        assert np.array_equal(
            x[:, protected], np.broadcast_to(initial[protected], x[:, protected].shape)
        )
        np.testing.assert_allclose(x[:, self.valid].sum(1), q, atol=1e-8, rtol=0)
        totals = x.sum((1, 2))
        for a, b in [
            ("shape", "base"),
            ("profile", "ensemble"),
            ("coarse", "ensemble"),
            ("joint", "ensemble"),
            ("both", "change"),
            ("change_joint", "change"),
        ]:
            assert abs(totals[MEASURES.index(a)] - totals[MEASURES.index(b)]) < 1e-8


def read_december():
    raw = from_file()
    database, stable = december_labels()
    for d, (_, labels) in database.items():
        assert set(raw[d]) == set(labels)
        names = sorted(labels)
        np.testing.assert_allclose(
            [raw[d][u] for u in names],
            np.asarray([labels[u] for u in names], float),
            rtol=0,
            atol=1e-10,
        )
    return dict(raw), stable


def december(fr, z, raw):
    group = raw[str(fr.day)]
    assert set(group) <= set(fr.ids)
    labels = np.array([group.get(u, [np.nan] * 24) for u in fr.ids], float)
    use = np.isfinite(labels).all(1)
    assert use.sum() == len(group)
    return Pair(fr, z, labels, use)


def matched(ledger, key, bank, raw):
    pos = {u: i for i, u in enumerate(bank["ids"])}
    original = read(inputs_local.OLD / f"measured-{key}.json")
    daily = {r["day"]: r for r in read(PREV / "daily.json")}
    for i, ((fr, common, mask, prior), meta, old) in enumerate(
        zip(batches(key, bank), ledger["records"][key], original, strict=True)
    ):
        z = load_card(key, fr, meta)
        assert np.array_equal(mask, z["mask"])
        for k, v in prior.items():
            np.testing.assert_array_equal(v, z["ratios"][MEASURES.index(k)])
        if key == "dec":
            pair = december(fr, z, raw)
            previous = daily[str(fr.day)]
            np.testing.assert_allclose(
                pair.actual, previous["actual"], rtol=0, atol=1e-8
            )
            for k in prior:
                np.testing.assert_allclose(
                    pair.book()[MEASURES.index(k)],
                    previous[k]["forecast"],
                    rtol=0,
                    atol=1e-8,
                )
        else:
            y = bank["loads"][(fr.day - FIRST).days, [pos[u] for u in fr.ids]]
            mask = common & np.isfinite(y).all(1)
            assert digest(ids=fr.ids[mask], actual=y[mask]) == old["label_digest"]
            pair = Pair(fr, z, y, mask)
        assert fingerprint(fr.ids[pair.valid].tolist()) == old["users_sha"]
        assert pair.valid.sum() == old["n"]
        assert (
            abs(
                abs(pair.book()[0] - pair.actual).sum()
                - old["scores"]["base"]["absolute"]
            )
            < 1e-7
        )
        if key == "dec" or i % 20 == 0:
            pair.check()
        yield pair
