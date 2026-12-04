# AdaptiveOS security guidelines

## Threat model

AdaptiveOS protects users' credentials, host and guest resource settings, and the integrity
of recorded results. Review the browser API, systemd and cgroup operations, the privileged
guest service, Docker isolation, provider responses, and release artifacts as trust
boundaries. Treat browser requests, external model replies, and imported recordings as
untrusted at those boundaries.

## Security invariants

- The native dashboard listens on loopback. Preserve its Host, Origin, and session-token
  checks, and authorize all state changes. On remote Linux hosts, access the dashboard
  through an SSH tunnel.
- Native Linux runs as the logged-in user and changes only the authorized workloads in that
  user's systemd session. The privileged guest service authenticates Unix socket peers and
  accepts bounded operations for managed workloads. Keep caller-controlled paths, shell
  commands, and arbitrary resource values outside that privileged interface.
- Keep the desktop Docker sandbox unprivileged and isolated. Review changes to mounts,
  network access, capabilities, and resource limits for their effect on the host.
- Send credentials only to the intended service. Keep keys and session tokens out of logs,
  helper command lines, unrelated subprocess environments, recordings, and published
  artifacts. Minimize the workload data sent to external providers.
- Validate provider responses before use and enforce ownership, resource limits, and
  read-back locally. When ownership is uncertain during recovery, preserve evidence and
  avoid writes to the affected workload.

## Review and reporting

Prioritize reachable issues that expose credentials, cross a user, guest, or host boundary,
permit unauthorized writes, or cause sustained resource disruption outside the managed
scope. Assess severity by actual impact and attacker prerequisites. Include the affected
entry point, the boundary crossed, and the code evidence that supports the finding.

Report suspected vulnerabilities privately to a maintainer. Use **Report a vulnerability**
in the repository's GitHub Security tab when available, and redact keys and other private
data from the report.
