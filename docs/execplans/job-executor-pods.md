# Execplan: run project commands in per-job executor pods

Status: proposed. It depends on REFINER-G04 (hardened platform git) and
REFINER-G05 (command-line policy), which are already in place.

## Why

Project commands are the tests, builds, installs and dev servers that the
solver and the delivery pipeline run. Today they run as the same OS user, in
the same container, as the web server and the job runner. The environment
allowlist, the non-dumpable flag, the G04 git hardening and the G05 policy
narrow what those commands can do. But code that a command runs, such as a
`conftest.py` or an npm script, can still:

- read what the server's user can read on the shared job volume (see
  [What this does not do](../job-isolation.md#what-this-does-not-do));
- reach any cluster address that network policy allows.

The pod no longer mounts a service-account token, so there is none to read.

The goal is that untrusted project code runs where neither exists.
Bubblewrap was considered and rejected. Hosts that restrict unprivileged user
namespaces, and the container runtime's default profile, which denies
`mount`, would have to be relaxed on every node that may host Refiner. Even
then the command would keep the server's uid and network namespace.

## Starting point

- Nearly every job runs project commands, and a few jobs run at the same time.
- Job records are small: a handful of files and well under a few megabytes
  for almost every job.
- Worktrees are **not** on the shared volume. `REFINER_WORKSPACE_DIR` points
  to container-local `/tmp`, so the shared volume never carries clone, install
  or build I/O.
- Jobs last from minutes to hours.
- Per-job CPU, memory and disk are not measured yet. The server exports only
  its own `process_*` metrics. Phase 0 adds these measurements.

Every size below comes from the operator's own measurements, never from a
number in this document.

## Design

### Components

1. **Executor**: a new `executor` entrypoint in the Refiner image. It is a
   small HTTP server with these endpoints:
   - `run`: argv, cwd, env and timeout. It streams stdout and stderr and
     returns the exit code and rusage.
   - `start` and `stop`: for dev servers.
   - `probe`: a localhost port inside the sandbox.
   - `sync-in` and `sync-out`: described below.

   Every request carries the per-job token. The executor reuses
   `sandbox.build_command_env`, the rlimit launcher and the G05 policy, so
   one policy applies wherever a command runs.
2. **Launcher**: a separate small deployment, `refiner-job-launcher`. It runs
   in the Refiner namespace with its own service account. It accepts exactly
   one call: `POST /jobs/<job id>` to create, and `DELETE` to remove.
   - The pod spec comes from a fixed, server-side template. Callers pass a job
     id and nothing that shapes the spec: no image, command, volumes, uid,
     resources or node.
   - The launcher derives the image from its own pod's image digest, and
     resources and the deadline from the current quota evaluation (see
     below).
3. **Refiner backend switch.** `run_bounded` and `popen_bounded` gain a
   backend chosen by `REFINER_JOB_EXECUTOR=local|pod`. With `pod`, the job
   runner asks the launcher for the job's executor, waits until it is ready,
   and sends commands to it. The runner keeps its LLM credentials and never
   passes them on.

### The executor pod (fixed template)

- Namespace `refiner-jobs`, labelled
  `pod-security.kubernetes.io/enforce=restricted` (plus `audit` and `warn`).
  Pod Security Admission then refuses privileged, hostPath, hostNetwork,
  hostPID, root or capability-adding pods even if the launcher is
  compromised.
- `runAsNonRoot`, with a uid range distinct from the server's. The sandbox
  shares no group with the server, because the workspace never crosses a
  shared filesystem (see Storage).
- `automountServiceAccountToken: false`, read-only root filesystem, all
  capabilities dropped, `RuntimeDefault` seccomp, no privilege escalation.
- `emptyDir` volumes for the workspace, `HOME` and `TMPDIR`, each with a
  `sizeLimit` from the evaluation below.
- The lowest `PriorityClass` in the cluster (preemptible, never preempting).
  A burst of jobs then gives way to Gail, AARNN and the rest of the estate
  instead of starving them.
- `activeDeadlineSeconds` comes from the measured job-duration distribution.
  The launcher also deletes the pod when the job ends.
- No node pinning; the scheduler places pods wherever capacity exists.
  Images are pre-pulled on the nodes that commonly host executors.
- The per-job token comes from a Secret mounted only in that pod. It is
  created and deleted with the pod.

### Aggregate caps

`refiner-jobs` gets a `ResourceQuota` covering pod count, requests and limits
for CPU, memory and ephemeral storage. It also gets a `LimitRange` with
per-pod defaults and maxima. These values are not constants:

- **Bootstrap.** Pod count starts at the measured peak concurrency. CPU, memory
  and storage start at a provisional value labelled
  `refiner.neuralmimicry.ai/quota-source=bootstrap`. The value comes from what
  the estate can spare: free CPU and memory on the nodes after Gail's and
  AARNN's measured peaks.
- **Re-evaluation.** Phase 0 instrumentation exports per-command and per-job
  CPU seconds, peak RSS, workspace bytes and files to Prometheus. A periodic
  evaluator recomputes the quota and LimitRange from those series and from
  current estate headroom. It sets the pod cap from the observed concurrency
  distribution, and per-pod limits from the p99 of measured legitimate use.
  It then relabels them `quota-source=measured` with the evaluation time. The
  evaluator runs with the estate's other capacity logic and never raises the
  caps above available headroom.

### Contract with the deploy tooling

The deploy repository's `continuum_tenant_refiner_jobs` role creates the
namespace, PriorityClass, quota, LimitRange, launcher service account and
Role. It sizes them with an evaluator that reads these phase 0 metrics, so
their names are fixed here:

| Metric | Type | Meaning |
|---|---|---|
| `refiner_jobs_running` | gauge | Jobs running now. |
| `refiner_job_peak_cpu_cores` | histogram | Per job: the highest CPU cores its commands used over a sampling interval. |
| `refiner_job_peak_memory_bytes` | histogram | Per job: the peak resident memory of its command process trees. |
| `refiner_job_workspace_peak_bytes` | histogram | Per job: the largest the workspace, `HOME` and `TMPDIR` grew. |
| `refiner_job_oldest_running_seconds` | gauge | Age of the oldest running job. |
| `refiner_executor_cpu_cores`, `refiner_executor_memory_bytes` | gauge, label `node` | Executors' own use per node, so the evaluator does not count it against the estate. |

The launcher reads its sizes and its deadline from the ConfigMap
`refiner-jobs-evaluation` in `refiner-jobs`. It sets these keys on every pod:
- `pod_cpu_request`, `pod_cpu_limit`
- `pod_memory_request`, `pod_memory_limit`
- `pod_ephemeral_request`, `pod_ephemeral_limit`
- `active_deadline_seconds`
- `priority_class_name`

The launcher's template adds a required node affinity that excludes
control-plane nodes. It also picks the image variant that matches the
node's kernel page size, because nodes with different page sizes run
different image variants. Refiner authenticates to the launcher with the
token of the Customers service account `refiner-job-runner`, whose only
grant is `refiner-job-launcher:use`.

### Storage and workspace handoff

The worktree stays where it is today, on the job runner's local disk. The
executor gets a copy:

- **sync-in.** Before a command, the runner sends a tar of the worktree files
  that changed since the last sync. On the first sync it sends a `git bundle`
  of the clone and lets the executor clone from it. `.git` metadata is
  recreated inside the sandbox and never copied back.
- **sync-out.** After a command, the executor returns the files the command
  changed. This is a list of regular files with contents, size-capped from
  the measured distribution, plus deletions.
  - The runner applies them with these checks:
    - every path is normalised and must stay under the worktree root;
    - symlinks, device files and `.git/` paths are refused;
    - every write is opened `O_NOFOLLOW` under a directory file descriptor of
      the worktree, so a symlink planted earlier cannot redirect it.
  - Outputs that Refiner reads later, such as `project_solution.json` and
    reports, go through the same resolve-under-root and `O_NOFOLLOW` checks.

Executors do not mount the shared volume. Many nodes holding NFS mounts with
install-heavy, small-file I/O would put a heavy metadata load on the file
server. With the design above the
shared volume keeps only job records, as today.

Phase 0 measures, per command, the bytes and files that sync-in and sync-out
would move. A sync cost that is too high on real jobs would show up there,
before anything is switched over.

### Network

The `refiner-jobs` policy is owned by the network-policy work stream:

- Ingress is allowed only from the job runner's pods to the executor port.
- Egress is allowed to DNS, and to public addresses on 80 and 443, which
  covers package registries and GitHub.
- No cluster, node, RFC 1918, link-local or CGNAT destinations are allowed.

Inside the sandbox, `localhost` belongs only to the job, so the G05 loopback
ownership check becomes a formality.

### Credentials

- **Launcher.** The launcher's Kubernetes role can only create, get and
  delete pods and secrets, and read pod logs, in `refiner-jobs`. Refiner
  calls the launcher with a service token issued by Customers, under its own
  `service_access` entry (`refiner-job-launcher:use`). The token lives in the
  operator secret store and is never logged.
- **Refiner pod.** The Refiner pod keeps
  `automountServiceAccountToken: false`.
- **Executor.** Executors receive no platform credential. A job that needs
  its user's own secrets for a command receives only the
  `REFINER_USER_SECRET__*` values its delivery config names, as today.

### Abuse and cost

REFINER-G04 turned project execution off for self-registered users.
Restoring it without limits would offer free compute: local and Gail models
are charged at 0 tokens, so a free account could mine or scan from the
cluster. Project execution for unprivileged users therefore returns only
together with a **per-user compute quota**:

- Metering is executor CPU-seconds, memory-seconds and egress bytes, which
  the executor records and Refiner reports to Billing as usage events.
- The free allowance and the per-plan allowances come from measured
  legitimate use: the distribution of per-job compute for successful jobs in
  phase 0 and phase 1. They are re-evaluated periodically, not set as
  constants.
- When an allowance is exhausted, new commands are refused with a clear
  message. Running commands finish.
- Whether execution is sold, and at what price, is the owner's decision. This
  plan supplies the metering and the measured baselines.

## Phases

0. **Instrument.** Run with no behaviour change. Measure per-command rusage,
   workspace bytes and files, and simulated sync sizes, and export them to
   Prometheus. Add the evaluator in report-only mode.
1. **Executor and launcher for privileged jobs**, behind
   `REFINER_JOB_EXECUTOR=pod`.
   - Validation: a corpus of recent jobs replayed with both backends gives
     the same verdicts.
   - Validation: an in-sandbox probe shows no service-account token, no
     shared volume and no cluster reachability.
2. **Privileged jobs default to `pod`.** `local` stays for development only.
3. **Unprivileged jobs regain `project_run`**, in `pod` mode only, with the
   compute quota and Billing metering live.
4. **Remove same-container execution from production.** Make `/app`
   read-only in the image: chown only the writable paths, and start the
   runner with `python -P` so its working directory is not on `sys.path`.
   The in-image test suite must pass before this merges.

Rollback at any phase means setting `REFINER_JOB_EXECUTOR=local` for
privileged jobs. Unprivileged jobs simply lose execution again.

## Open decisions for the owner

- Pricing or allowance policy for user compute (phase 3).
- Whether the egress allowlist for executors is "public internet" or a
  narrower registry and GitHub list, which would break some projects.
