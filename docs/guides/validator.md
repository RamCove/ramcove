# Validator guide

RamCove separates two jobs.

- **Evaluation, operator-run.** The operator's evaluation workers run every submission on the profile's
  hardware (one whole H100 per worker; Profile 1 names the H100 PCIe), check correctness, quality and performance, and decide the king
  queue. Every tempo the operator's controller signs the outcome as a **signed weight result**, which it
  serves only to validators.
- **Setting weights, any validator.** Every validator, the operator's included, submits weights from that
  signed result with `ramcove-validator`, a CPU-only program. Validators other than the operator run no H100
  tests: they rely on the operator's scores rather than checking performance themselves.

## Setting weights with `ramcove-validator`

You need a hotkey registered on the subnet with a validator permit (the chain gives permits to the
validators with the most stake), a machine with a few CPU cores, and network access to the operator's API and
to a Bittensor RPC endpoint. No GPU, no evaluation data and no database.

Each cycle, every 30 seconds by default, the program:

1. Fetches the operator's signed weight result from `GET /v1/weights/latest`, signing the request with its
   hotkey. The operator serves the result only to a hotkey with a validator permit, and a signed request is
   accepted for two minutes either side of the operator's clock, so keep the machine's clock synchronized.
2. Checks the signature against the operator key **pinned in the program** for this network. It never trusts a
   signer named by the server it fetched from.
3. Checks that the result is for this chain (genesis hash) and this subnet, and still valid at the finalized
   head. A result is valid for two tempos and the operator renews it every tempo.
4. Checks that the unpaid share burns to the subnet operator's hotkey.
5. Maps the hotkeys in the result to UIDs from its own chain read. A hotkey that is not registered has its
   share moved to the burn hotkey.
6. Submits the weights, and resubmits an unchanged result once a tempo so the validator stays active.

If the operator cannot be reached, or any check fails, nothing is submitted and the next cycle tries again. The
program never invents weights of its own.

```bash
# simulation mode: the dev chain runs inside the operator's service, so a development key is enough
uv run ramcove-validator --api http://127.0.0.1:8787 --key-uri //YourDevKey

# network mode: reads the chain directly
uv run ramcove-validator --api https://<operator host>:8788 --chain-endpoint wss://<rpc> --hotkey <your hotkey>
```

In network mode the program loads your validator hotkey, which both signs the reads of the weight result
and submits the weights through commit-reveal, and the operator's service reads validator permits from the
chain. The operator's signing key for each network is pinned in `ramcove_validator/core.py`; this release
pins the development chain's key and runs in simulation mode.

### Who can read the weight result

Only validators. Each read carries the validator's hotkey, a timestamp and an sr25519 signature over
`ramcove/v1|weight_fetch|<network>|…` (the hotkey, method, path and timestamp). The operator checks the
signature and the clock window, then the validator permit: on a network, Bittensor's permit for that hotkey
on the subnet; in simulation, a hotkey the operator lists as a validator that is registered on the dev chain.
Without a signature the answer is `401 validator_signature_required`; a hotkey without a permit gets
`403 not_a_validator`. The signer endpoint, `GET /v1/weights/signer`, holds no scores and stays open. The
weights a validator sets are visible on the chain itself, as on every subnet.

### Without running anything: child hotkeys

Bittensor's `set_children` lets a validator delegate part of its stake weight on one subnet to another
hotkey. A validator that sets the operator's validator hotkey as its child on RamCove's subnet runs nothing at
all: the operator's weights then carry its stake.

## What you are trusting

The signature proves that the result came from the operator and was not altered. It does not prove that the
operator's measurements are right. The operator keeps signed reports and a hash-chained audit log, and publishes
the question banks once their week ends, but a validator that sets weights
from the operator's result does not independently verify performance. The king queue and its shares (20% to
each king below King #1, the rest to King #1) are in the result exactly as the operator's evaluation decided them.

## The operator's evaluation workers

This part applies only to the operator. A worker is one physical host with one whole GPU of the profile's model (Profile 1: H100 PCIe 80 GB): no MIG, no
time-slicing, no other workload during a measurement. The candidate runs in a hardware-virtualized VM with
the GPU passed through, 16 dedicated cores, 64 GiB, no swap and no network. Builds happen in separate,
disposable, network-less VMs. The measurement agent and the queue state live on a trusted controller that
never runs candidate code.

```bash
RAMCOVE_WORKER_ID=w-op-1 \
RAMCOVE_WORKER_KEY_URI="//YourWorkerDevKey" \
RAMCOVE_WORKER_PROVIDER=simulated \
uv run ramcove-worker
```

`RAMCOVE_WORKER_PROVIDER=vfio-vm` selects the real boundary and needs `RAMCOVE_GPU_BDF`,
`RAMCOVE_VM_IMAGE_SHA256` and `RAMCOVE_MEASUREMENT_AGENT_SOCKET`. It refuses to run until every readiness probe
passes, and a refusal is recorded as an infrastructure failure, never charged to a miner. The worker signs
every request with its own key and holds no database credentials, no chain key and no repository token.

**Online is not ready.** *Online* means a heartbeat arrived. *Safe and ready* means the isolation probes
passed. Only a safe-and-ready worker is given work, and a worker without untrusted-code isolation can only
evaluate trusted repository fixtures.

**The champion's fixed score.** When a champion is crowned, each worker measures it once: full-budget
capacity (a search confirmed by three fresh runs), tighter-budget capacity and the short-request baseline.
That fixed score is what every challenger on the worker is compared with, until the next champion or a new
profile version. It is recorded per worker because physical GPUs differ slightly; workers run by one party
are parallel, not independent.

**Questions.** Each job carries the current week's question-bank seed from the operator platform, never the
operator's secret. Every job in the week uses the same screening and quality questions, and each reading's
traffic also mixes in its own beacon seed.

**Readings.** A reading takes a seed from a beacon round fixed in advance and steps the challenger up a 3%
grid from the fixed score until a rate fails. One reading decides; a first reading between the 5% margin and
9% gets one more, and the average of the two decides. A winner then runs the memory, short-request,
multi-turn and soak checks once.

## Costs

Setting weights costs a validator only its machine. Submitting is free for miners, and the operator bears
the cost of evaluation.
