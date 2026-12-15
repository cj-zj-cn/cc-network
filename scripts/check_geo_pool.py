"""Deterministic scheduling and trial arithmetic simulation. No engine or hardware."""

from mycellm.cluster.pool import Key, Offer, Pool, TrialLedger

MODEL = Key("a" * 64, "synthetic", 2048, 10)


def cohort(pool, name, layers, region=None):
    for i in range(layers):
        pool.offer(
            Offer(f"{name}-{i + 1}", MODEL, 1, host=i == 0, region=region, start=i, stop=i + 1)
        )


def simulate(pool):
    for candidate in pool.plan(MODEL).paths:
        path = pool.reserve(candidate)
        assert path is not None
        simulated = dict(enumerate(i for i, n in enumerate(path.counts) for _ in range(n)))
        pool.verify(path, simulated)
    plan = pool.plan(MODEL)
    devices = [d for path in plan.ready for d in path.devices]
    assert len(devices) == len(set(devices))
    return len(plan.ready)


def main():
    print("SIMULATION ONLY | synthetic layer maps, no GPUs, network, or CC")
    balanced, scarce = Pool(), Pool()
    for i in range(10):
        cohort(balanced, i, 10)
        cohort(scarce, i, 10 if i < 8 else 9)
    for i in range(2):
        scarce.offer(Offer(f"spare{i}", MODEL, 1, start=1, stop=2))
    print("100 devices, 10 per layer | paths", simulate(balanced))
    print("100 devices, 8 for layer 10 | paths", simulate(scarce))
    for i in range(2):
        scarce.offer(Offer(f"mobile{i}", MODEL, 1))
    print("102 devices, including 2 flexible | paths", simulate(scarce))

    borrow = Pool()
    cohort(borrow, "A", 8, (22, 114))
    cohort(borrow, "B", 9, (40, -74))
    borrow.offer(Offer("nine", MODEL, 1, region=(23, 114), start=8, stop=9))
    for name in ["ten1", "ten2"]:
        borrow.offer(Offer(name, MODEL, 1, start=9))
        print("A lacks 9-10, B lacks 10 | added", name, "| paths", simulate(borrow))
    for path in borrow.plan(MODEL).ready:
        print(path.host, "uses", *path.devices[-2:])

    ledger = TrialLedger()
    handle = borrow.select(MODEL)
    assert handle is not None
    completed = borrow.finish(handle)
    shares = ledger.record(
        "sample",
        dict(zip(handle.devices, handle.counts)),
        101,
        completed=completed,
        prompt_tokens=24,
        completion_tokens=8,
    )
    for d in ["candidate1", "candidate2", "candidate1", "failed"]:
        ledger.challenge("sample-window", d, passed=d != "failed")
    print("Trial order | units", sum(shares.values()), "| devices", len(shares))
    print("Separate availability budget | units", ledger.availability("sample-window", 30))


if __name__ == "__main__":
    main()
