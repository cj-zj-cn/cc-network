from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from mycellm.cluster.pool import Key, Metrics, Offer, Pool, TrialLedger, trial_shares


MODEL = Key("a" * 64, "Q4_K_M", 2048, 10)
HK, FAR = (22, 114), (40, -74)


def fixed(pool, group, n, region=None):
    for i in range(n):
        pool.offer(Offer(f"{group}-{i}", MODEL, 1, host=i == 0, region=region, start=i, stop=i + 1))


def evidence(path):
    return dict(enumerate(i for i, n in enumerate(path.counts) for _ in range(n)))


def activate(pool, candidate):
    path = pool.reserve(candidate)
    assert path
    pool.verify(path, evidence(path))
    return path


def test_hundred():
    pool = Pool()
    for i in range(10):
        fixed(pool, i, 10)
    paths = pool.plan(MODEL).paths
    assert len(paths) == 10
    assert len({d for p in paths for d in p.devices}) == 100
    assert not pool.plan(MODEL).ready
    for p in paths:
        activate(pool, p)
    assert len(pool.plan(MODEL).ready) == 10


def test_borrow():
    pool = Pool()
    fixed(pool, "A", 8, HK)
    fixed(pool, "B", 9, FAR)
    pool.offer(Offer("nine", MODEL, 1, start=8, stop=9))
    pool.offer(Offer("ten1", MODEL, 1, start=9))
    plan = pool.plan(MODEL)
    assert len(plan.paths) == 1 and plan.missing == (9,)
    pool.offer(Offer("ten2", MODEL, 1, start=9))
    paths = pool.plan(MODEL).paths
    assert len(paths) == 2
    assert {p.devices[-1] for p in paths} == {"ten1", "ten2"}
    assert {p.devices[-2] for p in paths} == {"nine", "B-8"}
    leased = [d for p in paths for d in p.devices]
    assert len(leased) == len(set(leased))


def test_wider_group_gets_a_turn_with_a_shared_final_layer():
    pool = Pool()
    pool.offer(Offer("a", MODEL, 8, host=True))
    pool.offer(Offer("b", MODEL, 9, host=True))
    pool.offer(Offer("nine", MODEL, 1, start=8, stop=9))
    pool.offer(Offer("ten", MODEL, 1, start=9))
    hosts = []
    for _ in range(4):
        (candidate,) = pool.plan(MODEL).paths
        lease = activate(pool, candidate)
        hosts.append(lease.host)
        assert pool.release(lease)
    assert hosts == ["b", "a"] * 2
    pool.offer(Offer("extra", MODEL, 1, start=9))
    assert len(pool.plan(MODEL).paths) == 2


def test_fairness_does_not_reduce_the_number_of_complete_groups():
    pool = Pool()
    for name in ("b", "c"):
        pool.offer(Offer(name, MODEL, 9, host=True))
        pool.offer(Offer(name + "-gpu", MODEL, 1))
    leases = [activate(pool, p) for p in pool.plan(MODEL).paths]
    for lease in leases:
        assert pool.release(lease)
    pool.offer(Offer("a", MODEL, 8, host=True))
    assert {p.host for p in pool.plan(MODEL).paths} == {"b", "c"}


def test_bottleneck():
    pool = Pool()
    for i in range(10):
        fixed(pool, i, 10 if i < 8 else 9)
    for i in range(2):
        pool.offer(Offer(f"extra{i}", MODEL, 1, start=1, stop=2))
    plan = pool.plan(MODEL)
    assert plan.availability[-1] == 8 and plan.missing == (9,)
    for p in plan.paths:
        activate(pool, p)
    ready = len(pool.plan(MODEL).ready)
    assert ready == 8
    for i in range(2):
        pool.offer(Offer(f"flex{i}", MODEL, 1, region=HK))
    paths = pool.plan(MODEL).paths
    assert len(paths) == 2
    for p in paths:
        assert p.devices[-1].startswith("flex")
        activate(pool, p)
    assert len(pool.plan(MODEL).ready) == 10


def test_race_withdraw_and_delayed_cleanup():
    pool = Pool()
    for d in ["a", "b"]:
        pool.offer(Offer(d, MODEL, 9, host=True))
    pool.offer(Offer("last", MODEL, 1))
    (path,) = pool.plan(MODEL).paths
    rival = replace(path, devices=("b" if path.host == "a" else "a", "last"))
    gate = Barrier(2)

    def run(p):
        gate.wait()
        return pool.reserve(p)

    with ThreadPoolExecutor(2) as threads:
        results = list(threads.map(run, [path, rival]))
    (lease,) = [x for x in results if x]
    assert pool.plan(MODEL).loading == (lease,)
    assert pool.select(MODEL) is None
    pool.release(lease)
    new = activate(pool, pool.plan(MODEL).paths[0])
    assert new.host != lease.host
    assert not pool.release(lease)
    with pytest.raises(ValueError):
        pool.verify(lease, evidence(lease))
    assert pool.select(MODEL) == new
    assert pool.withdraw("last") == new
    assert not pool.plan(MODEL).ready
    assert pool.plan(MODEL).missing == (9,)
    pool.offer(Offer("replacement", MODEL, 1))
    assert pool.plan(MODEL).paths[0].devices[-1] == "replacement"


def test_partition_and_evidence():
    pool = Pool()
    pool.offer(Offer("h", MODEL, 10, host=True))
    assert not pool.plan(MODEL).paths
    pool.offer(Offer("w", MODEL, 3, start=7))
    (path,) = pool.plan(MODEL).paths
    for counts in [(10,), (8, 1), (6, 4), (10, 0), (9, True)]:
        assert pool.reserve(replace(path, counts=counts)) is None
    assert pool.reserve(replace(path, devices=("h", "h"))) is None
    lease = pool.reserve(path)
    repeated = [*evidence(lease).items(), (0, 0)]
    for bad in [{}, repeated, {**evidence(lease), 9: 0}, {**evidence(lease), 0: False}]:
        with pytest.raises(ValueError):
            pool.verify(lease, bad)
        assert pool.select(MODEL) is None


@pytest.mark.parametrize(
    "key",
    [
        replace(MODEL, digest="b" * 64),
        replace(MODEL, context=4096),
        replace(MODEL, quantization="F16"),
    ],
)
def test_budget_config_and_exclusive_across_models(key):
    pool = Pool()
    pool.offer(Offer("h", MODEL, 4, host=True))
    pool.offer(Offer("worker", key, 6))
    assert pool.plan(MODEL).missing == tuple(range(4, 10))
    pool.offer(Offer("worker", MODEL, 6))
    pool.offer(Offer("other", key, 4, host=True))
    stale = pool.plan(key).paths[0]
    lease = activate(pool, pool.plan(MODEL).paths[0])
    assert not pool.plan(key).paths and not pool.reserve(stale)
    pool.release(lease)
    assert pool.reserve(stale)


def test_device_limit_and_flexible_worker():
    pool = Pool()
    key = replace(MODEL, layers=17)
    for i in range(17):
        pool.offer(Offer(str(i), key, 1, host=i == 0))
    assert not pool.plan(key).paths
    assert len(pool.plan(key).missing) == 1
    pool.offer(Offer("fast", key, 8))
    assert len(pool.plan(key).paths[0].devices) == 10


def test_route_and_metrics():
    pool = Pool()
    for name, region in [("near", HK), ("far", FAR)]:
        pool.offer(Offer(name, MODEL, 5, region=region, host=True))
        pool.offer(Offer(name + "G", MODEL, 5, region=region))
    for p in pool.plan(MODEL).paths:
        assert p.devices[1] == p.host + "G"
        activate(pool, p)
    first, reason, seconds = pool.select_with_reason(MODEL, region=HK)
    assert first.host == "near" and reason == "proximity"
    assert seconds == 12.8
    second, reason, _ = pool.select_with_reason(MODEL, region=HK)
    assert second.host == "far" and reason == "only"
    assert pool.select(MODEL) is None
    pool.finish(first)
    pool.finish(second)
    for metrics in (
        {"near": Metrics(queue_s=60)},
        {"far": Metrics(rate=100)},
        {"near": Metrics(rtt_ms=2000)},
        {"near": Metrics(ttft_s=10)},
    ):
        chosen, reason, _ = pool.select_with_reason(MODEL, region=HK, metrics=metrics)
        assert chosen.host == "far" and reason == "speed"
        pool.finish(chosen)
    hosts = []
    for _ in range(4):
        chosen, reason, _ = pool.select_with_reason(MODEL, region=None)
        assert reason == "rotation"
        hosts.append(chosen.host)
        pool.finish(chosen)
    assert hosts == ["near", "far"] * 2


def test_interrupted():
    trial = TrialLedger()
    for complete, usage in [(False, 5), (True, None), (True, 0)]:
        payouts = trial.record(
            "order",
            {"h": 2, "w": 3},
            17,
            completed=complete,
            prompt_tokens=16,
            completion_tokens=usage,
        )
        assert not payouts
    assert not trial.orders


def test_fair():
    fee = 10**21 + 1
    counts = {"A": 1, "B": 1, "C": 1}
    shares = trial_shares("id", counts, fee)
    assert sum(shares.values()) == fee
    assert max(shares.values()) - min(shares.values()) == 1
    assert trial_shares("id", dict(reversed(list(counts.items()))), fee) == shares
    assert trial_shares("id", {"A": 2, "B": 3}, 17) == {"A": 7, "B": 10}


def test_idempotent_separate_trial_budgets():
    trial = TrialLedger()
    for d in ("A", "A", "B", "C"):
        trial.challenge("window", d, passed=d != "C")
    assert trial.availability("window", 10) == {"A": 5, "B": 5}
    assert not trial.orders

    def record(_):
        return trial.record(
            "id", {"A": 2, "C": 3}, 17, completed=True, prompt_tokens=16, completion_tokens=8
        )

    with ThreadPoolExecutor(4) as threads:
        assert sum(bool(s) for s in threads.map(record, range(8))) == 1
    assert len(trial.orders) == 1
    receipt = trial.orders["id"]
    assert (receipt.prompt_tokens, receipt.completion_tokens) == (16, 8)
    assert dict(receipt.counts) == {"A": 2, "C": 3}
    assert trial.availability("window", 10) == {"A": 5, "B": 5}


def test_request_handles_and_reassign_idle_workers():
    pool = Pool()
    pool.offer(Offer("a", MODEL, 5, host=True))
    pool.offer(Offer("b", MODEL, 5, host=True))
    pool.offer(Offer("w", MODEL, 5))
    lease = activate(pool, pool.plan(MODEL).paths[0])
    first = pool.select(MODEL)
    assert not pool.release(lease) and pool.finish(first)
    second = pool.select(MODEL)
    assert not pool.finish(first)
    assert pool.plan(MODEL).busy == (lease,)
    assert pool.select(MODEL) is None
    assert pool.finish(second)
    assert pool.release(lease)
    next_lease = activate(pool, pool.plan(MODEL).paths[0])
    assert next_lease.devices == ("b", "w")
    assert not pool.release(lease)
    active = pool.select(MODEL)
    assert pool.withdraw("w") == next_lease
    assert not pool.finish(active)
    assert not pool.plan(MODEL).busy


@pytest.mark.parametrize("start", [9, 0])
@pytest.mark.parametrize("large,small", [("large", "small"), ("z", "c")])
def test_keep_large_flexible_gpu_for_second_host(start, large, small):
    pool = Pool()
    pool.offer(Offer("a", MODEL, 9, host=True))
    pool.offer(Offer("b", MODEL, 1, host=True))
    pool.offer(Offer(large, MODEL, 9))
    pool.offer(Offer(small, MODEL, 1, start=start))
    paths = pool.plan(MODEL).paths
    assert {p.devices for p in paths} == {("a", small), ("b", large)}
    for path in paths:
        activate(pool, path)
    assert len(pool.plan(MODEL).ready) == 2


def test_single_host_uses_faster_large_worker_for_last_layer():
    pool = Pool()
    pool.offer(Offer("a", MODEL, 9, host=True, region=HK))
    pool.offer(Offer("small", MODEL, 1, region=HK, metrics=Metrics(rtt_ms=10_000)))
    pool.offer(Offer("large", MODEL, 9, region=HK, metrics=Metrics(rtt_ms=2)))
    assert pool.plan(MODEL).paths[0].devices == ("a", "large")
    # A waiting host with insufficient total capacity cannot justify a slower split.
    pool.offer(Offer("b", MODEL, 1, host=True, stop=1))
    pool.offer(Offer("large", MODEL, 8, region=HK, metrics=Metrics(rtt_ms=2)))
    assert pool.plan(MODEL).paths[0].devices == ("a", "large")


@pytest.mark.parametrize("slow_region", [None, (22.01, 114)])
def test_measured_worker_preferred_over_closer_or_unlocated_slow_peer(slow_region):
    pool = Pool()
    pool.offer(Offer("h", MODEL, 4, host=True, region=HK))
    pool.offer(Offer("slow", MODEL, 6, region=slow_region, metrics=Metrics(rtt_ms=10_000)))
    pool.offer(Offer("fast", MODEL, 6, region=(22.02, 114), metrics=Metrics(rtt_ms=2)))
    assert pool.plan(MODEL).paths[0].devices == ("h", "fast")


def test_prefer_fewer_workers_and_rotate_equivalent_guests():
    pool = Pool()
    pool.offer(Offer("h", MODEL, 4, host=True))
    for name in ["slow", "fast1", "fast2"]:
        rate = 5 if name == "slow" else 30
        pool.offer(Offer(name, MODEL, 6, metrics=Metrics(rate=rate)))
    pool.offer(Offer("tiny", MODEL, 1, start=4, stop=5))
    first = activate(pool, pool.plan(MODEL).paths[0])
    assert first.devices == ("h", "fast1")
    pool.release(first)
    assert pool.plan(MODEL).paths[0].devices == ("h", "fast2")


def test_empty_and_noncontiguous_budgets():
    pool = Pool()
    with pytest.raises(ValueError):
        pool.offer(Offer("w", MODEL, 0))
    pool.offer(Offer("w", MODEL, 8, start=5))
    assert not pool.plan(MODEL).paths
    pool.offer(Offer("h", MODEL, 4, host=True))
    assert pool.plan(MODEL).missing == (4,)
    pool.offer(Offer("bridge", MODEL, 1))
    (path,) = pool.plan(MODEL).paths
    assert path.devices == ("h", "bridge", "w")
    assert path.counts == (4, 1, 5)
    pool.withdraw("bridge")
    assert not pool.reserve(path)
    assert not pool.plan(MODEL).loading
