# AdaptiveOS

## Validation

- Run the Python suite with `python -m unittest discover -q` from the repository root.
  Use an unprivileged Linux test environment for native Linux tests and install the
  documented desktop dependencies when running Qt and Docker integration tests.
- Use the [EC2 benchmark report](docs/native-memory-ec2-benchmark.md) when checking Memory
  performance claims. Preserve the workload, baseline, trial count, and units in comparisons.

## Code Review Rules

- Flag changes that let a controller affect workloads outside its owned or selected scope,
  apply changes to a replaced unit, or lose the ability to restore captured settings after a
  partial write, stop, or crash. Check the journal and kernel read-back on mutation paths.
- Flag regressions in Shadow's write-free behavior, Live qualification, provider deadlines,
  and deterministic policy limits. Jev proposals must pass local guards before they can
  affect workloads. Check fallback when a proposal is missing, stale, or invalid.
- Check changes through the installed CLI and relevant UI. Preserve existing CPU defaults,
  previously saved recordings, and required assets in the wheel. Flag missing regression
  coverage when it leaves one of these consequential paths unverified.

Follow [SECURITY.md](SECURITY.md) for trust boundaries and security reporting.
