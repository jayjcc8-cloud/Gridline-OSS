"""Issue the follow-up forecasts on identical inputs and seal them before running the new diagnostics."""

from __future__ import annotations

from datetime import date, datetime

from data import ASOF, LOCAL, digest, hashfile, pack
from frames import freeze_for, load_npz
from issue_round import LEDGER, OBS, seal
from review_pairs import load_card, special, validate
from separate import NAMES, predict_follow
from source_round import (
    HOME,
    OUT,
    PREV,
    SECTIONS,
    WORK,
    batches,
    forecast,
    freeze,
    read,
    workspace,
)

FOLLOW = OUT / "follow.json"
FUTURE = OUT / "future.json"
PROTOCOL = "withheld-digest-03"


def inputs():
    files = (
        "followup.md",
        "boundary.py",
        "separate.py",
        "issue_follow.py",
        "review_pairs.py",
    )
    versions = {k: hashfile(HOME / k) for k in files}
    assert versions["followup.md"] == PROTOCOL
    return versions


def store(key, fr, z, models, bank):
    before = fr.signature()
    model = models[freeze_for(fr.day)]
    assert model.stop <= fr.end
    values, caps = predict_follow(fr, z, model, bank)
    assert fr.signature() == before
    pack(WORK / "follow" / key / f"{fr.day}.npz", **values)
    return values, {
        "day": str(fr.day),
        "inputs": before,
        "prior": digest(**z),
        "output": digest(**values),
        "cap": caps,
    }


def load(key, fr, z, meta):
    assert (
        fr.signature() == meta["inputs"]
        and str(fr.day) == meta["day"]
        and digest(**z) == meta["prior"]
    )
    v = load_npz(WORK / "follow" / key / f"{fr.day}.npz")
    assert digest(**v) == meta["output"]
    return v


def verify_follow():
    doc = read(FOLLOW)
    rec = read(FUTURE)
    assert hashfile(FOLLOW) == rec["ledger"] and rec["prior"] == hashfile(OBS)
    assert (
        doc["code"] == inputs()
        and doc["models"] == list(NAMES)
        and doc["prior"] == hashfile(LEDGER)
    )
    assert len(doc["special"]) == 15 and sum(map(len, doc["batches"].values())) == 393
    return doc


def run(original=None):
    with workspace():
        ledger = validate()
        versions = inputs()
        prior = read(OBS)
        bank = freeze.bank_data()
        models = freeze.train(bank)
        assert [r.record for r in models.values()] == read(PREV / "frozen.json")["fit"]
        doc = {
            "code": versions,
            "models": list(NAMES),
            "prior": hashfile(LEDGER),
            "batches": {},
            "special": [],
        }
        for key in SECTIONS:
            lines = doc["batches"][key] = []
            for (fr, _, _, _), old in zip(
                batches(key, bank), ledger["records"][key], strict=True
            ):
                z = load_card(key, fr, old)
                _, meta = store(key, fr, z, models, bank)
                lines.append(meta)
            print("follow", key, len(lines), flush=True)
        future = []
        for forward in (False, True):
            for key, fr, z in special(ledger, forward):
                a, b = store(key, fr, z, models, bank)
                doc["special"].append(dict(key=key, **b))
                if not forward:
                    continue
                prev = prior["records"][len(future)]
                assert str(fr.day) == prev["day"] and prev["mask"] == digest(
                    m=z["mask"]
                )
                row = {
                    k: prev[k]
                    for k in (
                        "day",
                        "cutoff",
                        "through",
                        "lead",
                        "mask",
                        "inputs",
                        "revision",
                    )
                }
                row["signature"] = b["output"]
                prod = row["models"] = {}
                for k, ratio in zip(NAMES, a["weights"], strict=True):
                    p = forecast(fr, z["mask"], ratio)
                    prod[k] = {
                        "adjustment": ratio.tolist(),
                        "signature": digest(ids=fr.ids, loads=p),
                        "total": float(p.sum()),
                        "hours": p.sum(0).tolist(),
                    }
                    if k in prev["models"]:
                        assert prod[k] == prev["models"][k]
                future.append(row)
        assert versions == inputs()
        assert len(future) == 2 and len(doc["special"]) == 15
        seal(FOLLOW, doc)
        now = datetime.now(LOCAL)
        stamp = (
            datetime.fromisoformat(original["generated"])
            if original is not None
            else datetime.fromisoformat(read(FUTURE)["generated"])
            if FUTURE.is_file()
            else now
        )
        assert (
            datetime.fromisoformat(prior["generated"]) <= stamp <= now
            and stamp.date() == ASOF.date()
            and all(date.fromisoformat(q["day"]) > stamp.date() for q in future)
        )
        rec = {
            "generated": stamp.isoformat(),
            "prior": hashfile(OBS),
            "ledger": hashfile(FOLLOW),
            "records": future,
        }
        if original is not None:
            assert original == rec
        seal(FUTURE, rec)
        assert verify_follow() == doc
        print("follow sealed", hashfile(FOLLOW), hashfile(FUTURE), stamp.isoformat())


if __name__ == "__main__":
    run()
