# Native Linux Jev UI Implementation Plan

**Goal** Give a user who installs AdaptiveOS from PyPI a local browser UI and terminal commands that use live Jev responses to prioritize existing Linux workloads.

**Architecture** Add Jev to the unprivileged native systemd controller. The CLI and a loopback browser UI share one controller and one native session lock. Reuse the isolated Jev helper and the existing cgroup write and recovery path.

**Stack** Python 3.11+, systemd user units with delegated cgroup v2 CPU control and PSI, the existing Jev HTTPS adapter, and a standard-library HTTP server with bundled HTML, CSS, and JavaScript.

## Design

The first release covers CPU prioritization for one foreground unit and one to seven eligible background units in the logged-in user's systemd session. Users can choose active applications and user services already organized as units. For a shell command running in a scope that contains unrelated work, the UI shows how to start the command in its own scope. Starting, moving, or killing arbitrary processes is outside this release.

Use a loopback browser UI because it works on a Linux desktop and over an SSH tunnel from EC2. An existing Qt view could also host this backend later. The Guest Linux backend expects its own service and managed workloads. The Docker desktop backend runs synthetic workloads. Neither is the control path for this feature.

The current EC2 key check produced a live `jev-1.13.0` reply in 158 ms for one synthetic sample. Native evaluation needs its own evidence from real CPU pressure inputs. Existing desktop or guest readiness evidence does not qualify the native configuration.

### Proposed public interface

```bash
pipx install adaptive-os
adaptive-os native check
adaptive-os native check --provider jev
adaptive-os native ui --port 8765
adaptive-os native run --provider jev --shadow \
  --protect foreground.service --background background.service:Low
```

Keep the Rule default. `native check --provider jev` runs the host check and one synthetic provider check. Native Jev commands read `JEV_API_KEY` when set, otherwise they prompt securely in an interactive terminal. The browser has a masked field and a connection-test button. A credential submitted in the browser lives for that UI process. The first release has no automatic credential persistence. For EC2, use VS Code Ports or an SSH local forward to port 8765. The server runs as the same regular user that owns the workloads.

In the UI, users check Linux readiness, test their key, select the protected and background units, and start Jev Shadow. The run view shows protected CPU stall, background CPU use, Jev model/action/latency, the locally accepted or rejected action, confirmed CPU weight, effective policy, and any fallback reason. Show an explicit live control after native qualification, plus Stop and restoration status.

## Implementation

### 1. Expose the native Linux session to both entry points

- [ ] In `src/adaptive_os/native_linux.py`, extract the existing unit listing and eligibility checks into reusable read-only functions for the UI. Use exact active unit names and current invocation IDs for UI selections. Keep the CLI's existing glob support.
- [ ] Share a typed run configuration and structured event sink between the terminal and UI. Keep the same native lock, lower/read-back logic, stop signal, and recovery path for both entry points. A Jev Shadow start with a pending journal must display an explicit recovery step instead of automatically writing CPU weights. Stopping Shadow must also leave weights untouched.
- [ ] Bind new recovery journal entries to the unit invocation and cgroup as well as the weight. Recovery must skip a replacement invocation even if the name and current weight match. Define and test a conservative path for legacy entries and retain unresolved entries for explicit recovery. A start with unresolved restoration errors must surface the issue before taking new weights as originals.
- [ ] Extend `tests/test_native_linux.py` for an existing custom weight, non-competing units, unit restart, an old journal, an external weight change, and two controllers competing for the lock. Verify with `python -m unittest tests.test_native_linux -v`.

### 2. Connect Jev to real native CPU measurements

- [ ] In `src/adaptive_os/cli.py` and the native backend, add provider selection, a masked interactive credential prompt, and a one-request connection check. Include `certifi` in the base package dependencies so the published wheel supports Jev without PySide6.
- [ ] Reuse `model_runtime.HelperProcess`, `model_helper.py`, and `model_providers.JevProvider`. Pass the key through the private helper pipe. Keep it out of arguments, inherited helper environment, subprocess logs, browser URLs, and recordings.
- [ ] Add a native-specific context and prompt with protected CPU stall and background CPU usage over five-second windows. Use anonymous task IDs, importance, and available actions. Keep actual unit names, paths, commands, and invocation identifiers local.
- [ ] Integrate the request lifecycle from `decision_controller.py` with the native sampler. Keep one outstanding request and a one-second delivery deadline. Before applying a result, revalidate request identity, current unit invocations, available actions, and cooldown. Only the local controller chooses the eligible target and writes CPUWeight. For live runs, use Rule for a failed window and latch to Rule after two consecutive failures or one authentication rejection. Shadow must collect real proposals while making zero writes, including during fallback.
- [ ] Add native-provider tests for synthetic input, actual PSI field semantics, secret exclusion, real-shaped replies, stale and malformed responses, timeout, authentication failure, unit restart during inference, zero writes in Shadow, and verified recovery after a live write. Use an injected helper so tests run offline.

### 3. Ship the localhost UI as a thin client

- [ ] Add a native UI module and package its HTML, CSS, and JavaScript. Serve only on IPv4 loopback. Use a random per-launch session token, validate the loopback Host and same-origin requests, and require the token on all API requests. Transport the token in the launch-link fragment and request header. Bound request sizes and keep credential fields out of server logs and browser storage.
- [ ] Expose only status, eligible-unit discovery, Jev check, run start, and run stop. Start one native worker, use a bounded decision history, and use the same native session lock as the terminal. Workflow actions pass typed unit names and settings to the controller without arbitrary command execution.
- [ ] Keep a clear distinction in each decision row between the raw Jev response, the effective policy, and a read-back-confirmed action. Closing the browser does not stop a running controller. Show explicit Stop in the UI, and have process exit cancel inference and restore changes.
- [ ] Add UI/API tests for origin and token checks, loopback binding, key redaction, stale unit selection, concurrent start, status polling, and stop with restoration. Verify the bundled UI loads from a wheel installation outside the source checkout.

### 4. Qualify native live control and release the package

- [ ] Record native readiness for the exact model, prompt, CPU context, guards, and supported Linux configuration. Reuse the project's qualification bar of at least 100 audited contexts, at least 95% valid replies within one second, and zero unauthorized actions. Require at least 10 valid windows where lower is locally available so idle traffic alone cannot qualify. A connection check alone enables provider testing and Shadow. Live stays gated until the native configuration qualifies and the user explicitly enables it.
- [ ] Verify on an Ubuntu 24.04 desktop and on the existing Ubuntu EC2 instance over VS Code port forwarding. Use real user units, such as an interactive task and a background build. In Shadow, show a successful live Jev response and confirm unchanged kernel weights. In live mode, verify one allowed Jev-driven lower with kernel read-back, then verify restoration on Stop. Exercise provider failure, a restarted workload, CLI/UI lock contention, and process-exit recovery. Report responsiveness separately from mechanism and latency checks.
- [ ] Build the wheel and sdist, check that the UI assets are present, and smoke-test a clean wheel install without the source checkout, Docker, PySide6, or root. Update the README with Linux requirements, key setup, real task selection, Shadow and live behavior, and EC2 forwarding. Prepare the versioned PyPI release after acceptance.

## Review focus

- Shadow may make real network calls and must cause zero CPU weight writes.
- A replaced unit with a reused name must never inherit an action or recovery entry from its predecessor.
- Late, invalid, or unavailable Jev responses must leave the controller responsive and expose the effective policy.
- A failed write or restore must be reported from verified kernel state.
- The installed wheel must launch the complete native UI and keep the credential private through every API and logging path.
