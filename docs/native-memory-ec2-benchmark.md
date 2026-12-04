# AdaptiveOS native Memory benchmark on EC2

On December 2, 2026, Jev Live reduced foreground HTTP p95 latency by **21.8%** versus a
fixed 96/96 MiB protection split and **5.5%** versus the built-in Rule. The two adaptive
modes both improved foreground latency on this workload. Jev's largest additional gain
over Rule was **44.6% fewer foreground file refaults**.

## Setup

- An Ubuntu EC2 instance ran Linux `7.0.0-1018-aws` with cgroup v2. The verifier ran
  against the installed `adaptive-os==0.3.0rc1` wheel in a Python 3.12 virtual
  environment. The Jev model was `jev-1.13.0`.
  [TestPyPI release](https://test.pypi.org/project/adaptive-os/0.3.0rc1/)
- A dedicated systemd user slice had 192 MiB of `MemoryLow` protection, a 256 MiB
  `MemoryHigh` reclaim threshold, and a 384 MiB `MemoryMax` limit.
- The foreground loopback HTTP service warmed a 144 MiB file. Each request read 96
  seeded, randomly selected 64 KiB regions. A serial client targeted 24 requests per
  second. The background reader streamed a 256 MiB file through a 64 MiB in-memory buffer.
- Each trial started at 96 MiB of `memory.low` per workload. In the static mode the split
  stayed fixed. The two adaptive modes could move protection within the 192 MiB pool.
  Each trial had 15 seconds of warm-up followed by 60 seconds of measurement.
- The three rounds rotated the mode order. Round 1 ran Static, Rule, then Jev Live.
  Round 2 ran Rule, Jev Live, then Static. Round 3 ran Jev Live, Static, then Rule.

The tested wheel's SHA-256 was
`bc1b5c7a083dc062efd69c4c2c768a78096a6d1cd777bc98f4deb7aea2023ef5`.

## Results

Each number in the table is the median of three per-trial measurements. HTTP p50 and
p95 are percentiles of successful foreground requests within each trial. Foreground
memory PSI is the percentage of the interval during which at least one foreground task
stalled on memory. File refaults are the increase in the foreground cgroup's
`workingset_refault_file` counter during the interval.

| Mode | HTTP p50 | HTTP p95 | Foreground file refaults | Foreground memory PSI | Background read rate |
| --- | ---: | ---: | ---: | ---: | ---: |
| Static 96/96 MiB | 49.637 ms | 68.938 ms | 348,787 | 0.0980% | 102.400 MiB/s |
| Built-in Rule | 2.228 ms | 57.074 ms | 116,864 | 4.4960% | 117.599 MiB/s |
| Jev Live | 2.056 ms | 53.907 ms | 64,793 | 0.0209% | 120.800 MiB/s |

| Round | Static HTTP p95 | Rule HTTP p95 | Jev Live HTTP p95 |
| --- | ---: | ---: | ---: |
| 1 | 68.938 ms | 57.074 ms | 54.457 ms |
| 2 | 68.856 ms | 56.458 ms | 53.907 ms |
| 3 | 71.308 ms | 60.235 ms | 53.234 ms |

There were **11,734 foreground requests, zero HTTP failures, and zero slice OOM events**
across the nine trials. Rule favored the foreground and then restored the starting split
in each trial. Jev applied one `favor` action in each trial and kept the resulting split
through the measured interval.

In an earlier, lighter workload, Jev chose `hold` in all 21 Live observation windows,
including 20 windows where AdaptiveOS allowed `favor`. The measured gains above describe
the heavier file-cache workload on this EC2 instance.

## Qualification and recovery

The Shadow qualification accepted 100 of 100 replies within one second. An intervention
was eligible in 99 windows, provider reply p95 was 141.6 ms, and Shadow made zero writes.
The heavier workload reused that passing receipt for the same slice profile.

In separate Live recovery checks, Jev chose `favor` and Linux confirmed a shift from
**96/96 MiB to 160/32 MiB** of `memory.low`. A normal stop and a forced controller exit
followed by `adaptive-os native restore --resource memory` both returned protection to the
original **0/0 MiB** while the foreground and background workloads remained active.
The verification exited successfully, and the temporary test workloads and SSH access
were cleaned up.

## Reproduction and evidence

Use the [preview verification instructions](resource-modes.md#preview-verification-on-linux-and-ec2)
to install the exact wheel and obtain a passing Memory qualification. Run the
[EC2 verifier](../scripts/verify_native_memory_ec2.py) from that virtual environment
with a fresh `--artifacts` path and `--reuse-qualification`. Check that
`reader_buffer_mib` is `64` in the resulting trials for this workload.

The recorded run is retained in the development workspace under
`dist/native-memory-publish/ec2-verification/`. It includes `trials.json`, the individual
trial records, `qualification.json`, `recovery.json`, and the per-window decision logs.
