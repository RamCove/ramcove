import {
  Card,
  Mono,
  Notice,
  PageHeader,
  Table,
  Td,
  Term,
} from "@/components/ui";
import { WHITEPAPER_PDF } from "@/lib/site";
import type { Metadata } from "next";
import Link from "next/link";
import { DocsTabs } from "@/components/docs-tabs";
import { chainLabel, evaluatesOnH100, type RunMeta } from "@/lib/run-mode";
import { apiGetOrNull } from "@/lib/server-api";

export const metadata: Metadata = { title: "Docs" };

/** The eight steps, their GPU cost and what each one is for. The dashboard shows the same list, built
 *  from the rules the evaluator runs; this page repeats it with the reason for each step. */
const WORKFLOW: { name: string; cost: string; what: string; why: string }[] = [
  {
    name: "Free checks",
    cost: "no GPU",
    what: "Signature, manifest, declared paths, licences, size and duplicates.",
    why: "No code runs and no GPU time is used, so a formatting mistake costs nothing.",
  },
  {
    name: "Queue place",
    cost: "books 2.41 GPU-h",
    what: "Free. A registered hotkey joins the queue when capacity is free; the admission block and index fix the order.",
    why: "The admission fixes a place in line, so finishing early never overtakes an earlier admission.",
  },
  {
    name: "Screening",
    cost: "0.17 GPU-h",
    what: "Isolated build, engine start, 200 bank questions and the memory ceiling. Speed is not judged.",
    why: "Ten minutes rejects what cannot build, start or answer, before any capacity is measured.",
  },
  {
    name: "Capacity reading",
    cost: "≤0.5 GPU-h",
    what: "The champion's own traffic, 6.09% faster: the period's three secret schedules, which the champion ran at its fixed score. The challenger must keep at least the champion's share of requests within the limits on each, and stops at the first it does not hold.",
    why: "The same requests on both sides, so the luck of the schedule does not decide; the champion's score is final, so only the challenger runs now.",
  },
  {
    name: "The rule",
    cost: "no GPU",
    what: "Holding all three schedules clears the champion's score: a win counts as +6.09%, above the 5% margin. A loss shows as below +6.1%.",
    why: "A margin wide enough to clear measurement noise, and a near-tie keeps the incumbent.",
  },
  {
    name: "Memory check",
    cost: "~0.6 GPU-h, reserve",
    what: "First the context bands, from the reading's own runs. Then the same paired schedules at a 25% smaller cache budget, and the accounting of resident conversations.",
    why: "A gain that disappears when memory is scarce was not a memory gain. The checks run cheapest first and stop at the first failure.",
  },
  {
    name: "Question quality",
    cost: "0.4 GPU-h",
    what: "The week's 1,000 bank questions (4,000 before Profile 1.4.0), against the champion's answers to the same questions and a frozen reference.",
    why: "Serving more requests by answering them worse is not an improvement, so nothing wins without it; a challenger that cannot beat the champion's speed skips it.",
  },
  {
    name: "Final checks",
    cost: "~0.65 GPU-h, reserve",
    what: "Short requests (5 min), real conversations (10 min) and a 20-minute soak at 90% of the measured capacity, stopping at the first failure.",
    why: "Each answers something an eight-minute reading cannot: short requests no worse, real multi-turn answers, no leak or drift.",
  },
  {
    name: "Promotion",
    cost: "no GPU",
    what: "In admission order. The champion's code is published. It keeps the score it won with: nothing is measured again.",
    why: "The next challenger is judged at once, against a published number.",
  },
];

/** Keyed by the outcome code the API actually writes, so a submission page can link straight here. */
const FAILURES: [string, string, string][] = [
  [
    "rejected_preflight",
    "A free check failed: format, signature, path, licence or a duplicate patch.",
    "Fix the reported item and run the checks again.",
  ],
  [
    "screen_build_failure",
    "The patch did not build on two clean isolated builds.",
    "Build against the pinned engine commit locally first.",
  ],
  [
    "screen_no_start",
    "The engine did not start within five minutes.",
    "Check your change against the pinned engine arguments.",
  ],
  [
    "screen_memory_ceiling",
    "Peak GPU memory passed the profile ceiling at low load.",
    "Bring peak memory under the ceiling before resubmitting.",
  ],
  [
    "screen_gross_accuracy",
    "Smoke answers were far below the champion's on the same questions.",
    "Check that your change does not break correctness before resubmitting.",
  ],
  [
    "quality_failed",
    "Answers fell below the champion, the frozen reference or an absolute floor.",
    "Fix the accuracy loss first. Speed never makes up for wrong answers.",
  ],
  [
    "margin_not_cleared",
    "The gain over the champion's fixed score did not exceed the margin. For a close first reading, neither did the average of the two.",
    "A near-tie keeps the incumbent. Improve the method rather than resubmitting the same code.",
  ],
  [
    "winner_check_failed",
    "The gain was there, but a context band, the memory evidence, the short-request control, the multi-turn check or the soak failed.",
    "The submission page names the check and what it measured. RamCove rewards memory-driven capacity; a pure speedup is out of scope.",
  ],
  [
    "champion_changed",
    "Another submission was crowned first, and over the new champion your measured gain is below the margin. Nothing was measured again.",
    "Build on the new champion and submit again.",
  ],
  [
    "not_reproduced",
    "Reproduction was on, and a worker of a second evaluation group repeated the reading without clearing the margin.",
    "Both readings are published on the submission page.",
  ],
  [
    "review_rejected",
    "A person reviewed your winner and a published criterion failed.",
    "The decision cites the criterion. You may appeal within 7 days.",
  ],
  [
    "rolled_back",
    "Your submission was crowned, then the champion was rolled back to the previous stack. It holds no king slot.",
    "The rolled-back version's score no longer counts. Build on the current champion and submit again.",
  ],
  [
    "registration_expired",
    "The winning hotkey was not registered on the subnet within the grace period.",
    "The submission page shows the deadline while it runs. Register the hotkey before it passes.",
  ],
  [
    "operator_failure",
    "Infrastructure, quorum or deadline failure on our side.",
    "Submit the same artifact again: submitting is free.",
  ],
  [
    "not_registered",
    "The hotkey is not registered on the subnet, so the submission could not join the queue.",
    "Register the hotkey on the subnet, then run submit again. The free checks need no registration.",
  ],
];

export default async function DocsPage() {
  const meta = await apiGetOrNull<RunMeta>("/v1/meta");
  const h100 = evaluatesOnH100(meta);
  const chain = chainLabel(meta?.network);
  return (
    <div className="min-w-0 space-y-8">
      <DocsTabs active="guide" />
      <PageHeader
        eyebrow="Documentation"
        title="How RamCove works"
        lede="How miners submit and how validators set weights, both from the command line, and what each failure means. The full protocol specification and the runbooks live in the repository."
      />

      {!chain.dev ? (
        <Notice
          tone="info"
          title={h100 ? "Evaluated on H100" : "Running live"}
        >
          {h100
            ? "This site runs on the Bittensor test network. Every submission is evaluated on the operator's real H100 PCIe 80 GB worker, and the scores on this site come from that GPU. "
            : ""}
          Miners register a hotkey on the subnet and sign with their own
          wallet hotkeys. Each evaluation&apos;s test seeds still come from the
          operator&apos;s development randomness beacon rather than the public
          drand beacon, labelled where they appear.
        </Notice>
      ) : h100 ? (
        <Notice tone="info" title="Evaluated on H100, on the RamCove dev chain">
          Every submission is evaluated on the operator&apos;s H100 PCIe
          worker, and the scores on this site come from that GPU. The chain
          and the randomness beacon run as the RamCove dev chain, where miners
          and validators sign with development keys. Network mode runs the
          same services on the Bittensor chain.
        </Notice>
      ) : (
        <Notice tone="sim" title="Running in simulation mode">
          The chain, the randomness beacon and the GPU workers run in
          simulation mode, and every number they produce is labelled. Network
          mode runs the same services on the chain and on H100 workers.
        </Notice>
      )}

      <Card
        id="workflow"
        eyebrow="The whole path"
        title="How a submission is judged"
        subtitle="Eight steps, in this order. What each one is for, and what it costs in GPU time."
        className="scroll-mt-24"
      >
        <ol className="grid gap-px overflow-hidden rounded-[var(--radius-card)] border border-line bg-line md:grid-cols-2">
          {WORKFLOW.map((w, i) => (
            <li key={w.name} className="bg-surface p-4">
              <div className="flex items-baseline gap-2">
                <span className="num font-mono text-[12px] text-faint">
                  {i + 1}
                </span>
                <span className="font-medium text-text">{w.name}</span>
                <span className="num ml-auto font-mono text-[11.5px] text-muted">
                  {w.cost}
                </span>
              </div>
              <p className="mt-1.5 text-[13px] leading-snug text-muted">
                {w.what}
              </p>
              <p className="mt-1.5 text-[12.5px] leading-snug text-faint">
                {w.why}
              </p>
            </li>
          ))}
        </ol>
        <p className="mt-4 text-[13px] leading-relaxed text-muted">
          Submitting is free. Each admission books screening plus one
          evaluation: 2.41 GPU-hours. A winner&apos;s extra checks (about
          1.25) and, once per bank period on each worker, the champion&apos;s
          paired runs come from the published reserve, not from the booking.
          The{" "}
          <Link
            href="/dashboard#workflow"
            className="text-accent hover:underline"
          >
            dashboard
          </Link>{" "}
          shows where each submission is in this path right now; the{" "}
          <a
            href={WHITEPAPER_PDF}
            target="_blank"
            rel="noreferrer"
            className="text-accent hover:underline"
          >
            whitepaper
          </a>{" "}
          explains why each step is there.
        </p>
      </Card>

      <div className="grid items-start gap-5 lg:grid-cols-2">
        <Card
          id="miners"
          eyebrow="For miners"
          title="Submit from the command line"
          subtitle="There is nothing to sign in to on this site. Your hotkey signs each step inside the ramcove-miner tool."
          className="scroll-mt-24 lg:col-span-2"
        >
          <div className="grid gap-6 lg:grid-cols-[1fr_1.2fr]">
            <ol className="list-decimal space-y-2 pl-5 text-[13px] leading-relaxed text-muted">
              <li>
                Start a folder with <Mono>new</Mono>: it holds the current
                champion&apos;s version of each engine file you name, laid out
                by its path (<Mono>vllm/v1/core/…</Mono>). Change files only
                inside the allowed paths shown in the{" "}
                <Link
                  href="/docs/rules"
                  className="text-accent hover:underline"
                >
                  rules
                </Link>
                , and describe the change in <Mono>ramcove.json</Mono>. While
                version 0 holds the crown the champion is the unmodified engine.
              </li>
              <li>
                <Mono>submit</Mono> with the folder does the rest: it diffs your
                files against the engine at the pinned commit, writes the
                manifest, packs and signs the artifact, and runs the free
                checks, which never cost anything and never execute your code.{" "}
                <Mono>--dry-run</Mono> stops before anything is sent.
              </li>
              <li>
                Then it joins the queue, free of charge. Joining needs a hotkey registered on the subnet. If
                the queue is full you join the free waiting list and are invited
                when capacity frees. There is no daily limit, but each hotkey
                submits once: register a fresh hotkey for every submission (a
                submission refused by the free checks leaves the hotkey unused).
                Sending code that was already submitted, unchanged or with only
                whitespace changes, is refused and locks that hotkey for 24 hours.
                One lineage name has one active submission at a time.
              </li>
              <li>
                Your place in line is the finalized block at admission and your
                index within it.
              </li>
              <li>
                Screening (10 minutes), then one evaluation against the
                champion&apos;s fixed score. The questions come from the
                operator&apos;s question bank for the week, the same for every
                submission that week. Follow it with{" "}
                <Mono>status</Mono> or on the{" "}
                <Link href="/dashboard" className="text-accent hover:underline">
                  dashboard
                </Link>
                .
              </li>
            </ol>
            <pre className="overflow-x-auto rounded-[var(--radius-sm)] border border-line bg-surface-2 p-4 font-mono text-[12px] leading-relaxed text-muted">
              {`# a folder with the champion's version of the files you will change
uv run ramcove-miner new my-change --file vllm/v1/core/block_pool.py

# edit my-change/vllm/..., describe it in my-change/ramcove.json, then
# diff, pack, sign, free checks and join the queue (free; needs a registered hotkey)
uv run ramcove-miner submit my-change \\
  --wallet my_wallet --hotkey my_hotkey

# the same, but stop before anything is sent
uv run ramcove-miner submit my-change --dry-run \\
  --wallet my_wallet --hotkey my_hotkey

# your submissions and where each one is
uv run ramcove-miner status --wallet my_wallet --hotkey my_hotkey

# withdraw one, free, to send a changed folder instead
uv run ramcove-miner withdraw --submission sub_... \\
  --wallet my_wallet --hotkey my_hotkey`}
            </pre>
          </div>
          <p className="mt-4 text-[12.5px] leading-relaxed text-faint">
            The tool signs with your Bittensor wallet&apos;s hotkey (
            <Mono>--wallet</Mono>, <Mono>--hotkey</Mono>, read from{" "}
            <Mono>~/.bittensor/wallets</Mono>); it never reads the coldkey. On
            the dev chain <Mono>--key-uri</Mono> also takes a development key.
            It talks to the operator&apos;s API: set <Mono>RAMCOVE_API</Mono>{" "}
            once (or pass <Mono>--api</Mono>) to the address the operator
            publishes for miners. Submissions go through the command line,
            never the website.
          </p>
        </Card>

        <Card
          id="validators"
          eyebrow="For validators"
          title="Set weights with ramcove-validator"
          subtitle="Validators do not sign in here either. The operator-run validator evaluates every submission; every validator submits weights from the operator's signed results."
          className="scroll-mt-24 lg:col-span-2"
        >
          <div className="grid gap-6 lg:grid-cols-[1fr_1.2fr]">
            <ul className="list-disc space-y-2 pl-5 text-[13px] leading-relaxed text-muted">
              <li>
                <Mono>ramcove-validator</Mono> runs on a CPU: no GPU, no
                evaluation data, no database. It needs a registered hotkey with
                a validator permit.
              </li>
              <li>
                Every 30 seconds it fetches the operator&apos;s signed weight
                result with a request signed by its hotkey (the operator serves it
                only to validators), checks the signature against the operator key
                pinned in the program, and checks that the result is for this
                chain and subnet and still valid.
              </li>
              <li>
                It maps hotkeys to UIDs from its own chain read and submits the
                weights: 20% to each king below King #1 and the rest to King
                #1, or everything burned to the subnet operator while no king
                exists. If anything is missing or wrong, it submits nothing.
              </li>
              <li>
                Validators other than the operator run no H100 tests: they rely on
                the operator&apos;s scores rather than checking performance
                themselves.
              </li>
              <li>
                To run nothing at all, delegate stake weight to the operator&apos;s
                validator hotkey on this subnet with Bittensor&apos;s child
                hotkeys.
              </li>
            </ul>
            <pre className="overflow-x-auto rounded-[var(--radius-sm)] border border-line bg-surface-2 p-4 font-mono text-[12px] leading-relaxed text-muted">
              {`# dev chain: a development key
uv run ramcove-validator --api http://127.0.0.1:8787 \\
  --key-uri //YourDevKey

# network mode: reads the chain directly
uv run ramcove-validator --api https://<operator host>:8788 \\
  --chain-endpoint wss://<rpc> --hotkey <your hotkey>

# the operator's signing key; the result itself is served
# only to requests signed by a validator hotkey
curl https://<operator host>:8788/v1/weights/signer`}
            </pre>
          </div>
          <p className="mt-4 text-[12.5px] leading-relaxed text-faint">
            The operator&apos;s evaluation workers run <Mono>ramcove-worker</Mono>{" "}
            on whole H100 GPUs (Profile 1: H100 PCIe).{" "}
            {h100
              ? "Today each candidate runs in its own hardened container on the H100 (an internal network with no route out, a read-only file system, no added privileges); running each candidate in a hardware-virtualized VM with no network is planned before mainnet."
              : "Each candidate runs in a hardware-virtualized VM with no network."}{" "}
            A worker that cannot prove its isolation is never given untrusted
            code (see the{" "}
            <Link href="/status" className="text-accent hover:underline">
              status page
            </Link>
            ).{" "}
            {!chain.dev
              ? "Validators set the weights on the Bittensor test network from the operator's signed weight result, with commit-reveal; the operator's server itself never writes to the chain."
              : h100
                ? "Validators set weights on the dev chain here."
                : "In simulation mode the workers use the simulated provider, and validators set weights on the dev chain."}
          </p>
        </Card>

        <Card
          title="Terms you will meet"
          subtitle="Plain meanings, in the order you meet them."
        >
          <Table head={["Term", "What it means"]}>
            <tr>
              <Td>
                <Term
                  term="Qualified serving capacity"
                  plain="The comparison quantity RamCove measures"
                >
                  Qualified serving capacity
                </Term>
              </Td>
              <Td>
                The highest steady request rate where every answer still meets
                quality, time and resource limits.
              </Td>
            </tr>
            <tr>
              <Td>TTFT</Td>
              <Td>Time until the first answer token reaches the user.</Td>
            </tr>
            <tr>
              <Td>TPOT</Td>
              <Td>
                Mean time between output tokens once the answer has started.
              </Td>
            </tr>
            <tr>
              <Td>KV cache</Td>
              <Td>
                The per-conversation working memory a model keeps on the GPU. It
                is what RamCove is about.
              </Td>
            </tr>
            <tr>
              <Td>Question bank</Td>
              <Td>
                The operator&apos;s secret questions for one week: screening,
                quality and the traffic scripts. Its fingerprint is published
                before the week starts and the bank itself after it ends.
              </Td>
            </tr>
            <tr>
              <Td>Fixed score</Td>
              <Td>
                The champion&apos;s capacity, recorded once per worker when it
                was crowned. Challengers are compared with it; it is never
                measured again.
              </Td>
            </tr>
            <tr>
              <Td>Reading</Td>
              <Td>
                One capacity search: the highest rate on a fixed grid at which
                the challenger still meets every limit. A close first reading
                gets a second.
              </Td>
            </tr>
            <tr>
              <Td>Flagged</Td>
              <Td>
                An automatic check, such as native code or third-party
                components, that sends a winner to a person before promotion.
              </Td>
            </tr>
            <tr>
              <Td>Re-compare</Td>
              <Td>
                If another submission is crowned while yours waits, your
                measured gain is set against the new champion by arithmetic.
                Your place is kept.
              </Td>
            </tr>
            <tr>
              <Td>Admission key</Td>
              <Td>
                The finalized block at admission and your index within it. It
                fixes promotion order.
              </Td>
            </tr>
          </Table>
        </Card>

        <Card
          title="Why did my submission fail?"
          subtitle="Each outcome on a submission page links to its row here."
        >
          <Table head={["Outcome", "What it means", "What to do"]}>
            {FAILURES.map(([code, meaning, action]) => (
              <tr
                key={code}
                id={`outcome-${code}`}
                className="scroll-mt-24 target:bg-accent-quiet"
              >
                <Td className="font-mono text-[12.5px] font-medium">{code}</Td>
                <Td className="text-muted">{meaning}</Td>
                <Td className="text-muted">{action}</Td>
              </tr>
            ))}
          </Table>
        </Card>

        <Card
          title="Local development"
          subtitle="Run the whole stack on one machine."
        >
          <pre className="overflow-x-auto rounded-[var(--radius-sm)] border border-line bg-surface-2 p-3 font-mono text-[12px] leading-relaxed text-muted">
            {`make setup      # install Python and web dependencies
make db         # start PostgreSQL and apply migrations
make seed       # labelled sample dataset
make dev        # API, controller, two workers and the web app
make test-all   # unit and database-backed tests
make reset      # wipe and reseed the sample data`}
          </pre>
          <p className="mt-3 text-[13px] leading-relaxed text-muted">
            The repository holds the protocol specification,
            architecture decisions and the runbooks for deployment, backup,
            recovery, rollback and incidents.
          </p>
        </Card>
      </div>
    </div>
  );
}
