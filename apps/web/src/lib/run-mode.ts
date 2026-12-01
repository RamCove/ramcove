/** What this deployment runs, as /v1/meta reports it. */
export type RunMeta = {
  env: string;
  network: string;
  simulated_chain: boolean;
  gpu_workers?: { real: number; simulated: number };
};

/** True when H100 workers, not the simulated provider, evaluate submissions. */
export function evaluatesOnH100(meta: RunMeta | null): boolean {
  return (meta?.gpu_workers?.real ?? 0) > 0;
}
