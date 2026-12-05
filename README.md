# RamCove — More AI. Same GPU.

RamCove is a Bittensor subnet that pays for verified software improvements which
let one fixed GPU serve more useful AI requests, by using its memory better. Miners submit reviewable
code. The operator-run validator builds it in controlled environments and measures *qualified serving
capacity* against the current champion's fixed score, once per submission, and every validator sets its
weights from the operator's signed result. Each profile runs king of the hill: a challenger that
proves a real improvement becomes King #1, and the five most recent kings share that profile's miner
allocation: each king below King #1 earns 20%, and King #1 earns the rest, including the share of every
empty slot (100% alone, 80/20 with two kings, 20% each with five). Submitting is free; joining the queue
needs a hotkey registered on the subnet.

**[How a submission is evaluated](docs/evaluation.md)** walks the whole path — free checks, screening,
question quality, the capacity reading, the rule and the winner checks — with the number that decides each
step and why each step exists.

This repository is the RamCove subnet: the miner tool, the operator's evaluation worker, the validator's
weight-setting program, and the operator's intake, queue, controller, API and website. It runs in two modes,
chosen by configuration:

- **Network mode** (`RAMCOVE_ENV=testnet`, then mainnet), which https://ramcove.com runs today on the Bittensor
  test network: submissions are evaluated on a real H100 PCIe 80 GB worker, and validators set weights on the
  chain from the operator's signed weight result (the operator's own server never writes to the chain). Today each
  candidate runs in a hardened container on the GPU (an internal network with no route out, a read-only file
  system, no added privileges); the worker's VFIO provider, which runs each candidate in a hardware VM with no
  network, is the target before mainnet.
- **Simulation mode** (`RAMCOVE_ENV=demo`), for local development: a deterministic dev chain, a simulated beacon
  and simulated GPU workers, so the whole competition can be run end to end on one machine. Every number that
  comes from the simulation is labelled as such.

| Part | What it is |
|---|---|
| `packages/protocol` | Pure rules: lifecycle, replacement rule, promotion order, capacity reservations, weights, preflight |
| `packages/evaluator` | Task generation, grading, open-loop load, gates, the champion's fixed score, capacity readings, memory evidence |
| `packages/chain` | Deterministic dev chain (simulation), read-only Bittensor adapter, drand scheduling |
| `services/api` | FastAPI surface, authoritative PostgreSQL store, transactional services |
| `services/controller` | Loop: chain observation, lease expiries, waiting-list invitations, settlement, weight results |
| `services/worker` | Isolation providers and stage execution; never runs candidate code outside a provider |
| `miner_cli` | `ramcove-miner`: reproducible packing, free checks, free admission to the queue, status |
| `validator_cli` | `ramcove-validator`: CPU-only; checks the operator's signed weight result and submits it as the validator's weights |
| `apps/web` | Next.js site, read-only: overview, dashboard, submission pages, docs and rules, status |

## The hosted site

The hosted site, https://ramcove.com, is the web app on Vercel reading a live backend on the
operator's host: the same competition as the local stack, updated live. The site is read-only and has no
sign-in. Miners submit with `ramcove-miner`, validators set weights with `ramcove-validator`, and the operator's
evaluation workers run `ramcove-worker`. How it is wired, secured and operated is in
[`docs/runbooks/public-site.md`](docs/runbooks/public-site.md).

If the hosted site has no backend configured it falls back to a labelled, read-only snapshot
(`apps/web/src/preview/snapshot.json`, refreshed with `cd apps/web && npm run snapshot`).

The code lives at https://github.com/RamCove/ramcove, and the whitepaper is served with the site at
`/whitepaper/RamCove_Whitepaper_v0.2.pdf`.

## Run it locally

Requirements: Docker (for PostgreSQL), Python 3.12 with [uv](https://docs.astral.sh/uv/), Node 20.

```bash
make setup     # install Python and web dependencies
make db        # start PostgreSQL 17 and apply migrations
make seed      # labelled sample dataset (simulation mode)
make dev       # API :8787, controller, two simulated workers, web app :3787
```

Open http://localhost:3787 to follow the competition. To take part, use the command line with the
published development keys (simulation mode):

```bash
uv run ramcove-miner submit --artifact artifact.tar.gz --key-uri //RamCoveDemoMinerAda
uv run ramcove-validator --key-uri //RamCoveDemoValidatorWeights --once
```

On the test network a validator uses its registered Bittensor hotkey (network mode):

```bash
ramcove-validator --api https://<operator host>:8788 --wallet <wallet> --hotkey <hotkey>
```

```bash
uv run ramcove-ctl scenario --list   # seeded scenarios
uv run ramcove-ctl scenario busy     # drives the real services; takes a few minutes
make reset                          # wipe and reseed
make stop                           # stop background processes
```

### Tests

```bash
make test        # unit tests, no database needed
make test-all    # unit plus PostgreSQL-backed integration tests
make e2e         # browser journeys against a running stack
uv run pytest -m chain_readonly     # read-only queries against the public Bittensor RPC
```

`make lint` runs ruff, eslint and the TypeScript checker.

## Documentation

- `docs/evaluation.md` — the whole evaluation workflow, step by step, and why each step is there
- `docs/spec/protocol.md` — the protocol, rule by rule
- `docs/adr/` — architecture decisions and why they were made
- `docs/guides/` — miner and validator guides
- `docs/runbooks/` — deployment, backup and recovery, rollback, incidents
