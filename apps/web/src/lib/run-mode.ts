/** What this deployment runs, as /v1/meta reports it. Every run-mode sentence on the site is built from this,
 *  so switching the API between the dev chain, the test network and mainnet changes the wording by itself. */
export type RunMeta = {
  env: string;
  network: string;
  simulated_chain: boolean;
  netuid?: number | null;
  gpu_workers?: { real: number; simulated: number };
};

/** True when H100 workers, not the simulated provider, evaluate submissions. */
export function evaluatesOnH100(meta: RunMeta | null): boolean {
  return (meta?.gpu_workers?.real ?? 0) > 0;
}

export type ChainLabel = {
  /** "dev chain", "testnet", "mainnet": for tight spots, next to a block number. */
  short: string;
  /** "the RamCove dev chain", "the Bittensor test network". */
  long: string;
  dev: boolean;
};

const NETWORKS: Record<string, { short: string; name: string }> = {
  test: { short: "testnet", name: "the Bittensor test network" },
  finney: { short: "mainnet", name: "Bittensor mainnet" },
};

/** The chain the API reads, by its network name. Unknown or missing means the dev chain. */
export function chainLabel(
  network: string | null | undefined,
  netuid?: number | null,
): ChainLabel {
  const n = network ? NETWORKS[network] : undefined;
  if (!n)
    return { short: "dev chain", long: "the RamCove dev chain", dev: true };
  return {
    short: n.short,
    long: netuid ? `subnet ${netuid} of ${n.name}` : n.name,
    dev: false,
  };
}
