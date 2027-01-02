# Job isolation: paths, environment and GitHub access

Refiner is a multi-tenant public gateway. Any signed-in user can submit a job.
The job worker then reads, writes and runs commands in the directories that job
names, and may push to GitHub. This page describes the rules that keep one
user's job away from other tenants' data and from the platform's credentials.
It also lists the settings that control those rules.

The rules come from the November 2026 estate audit:

- REFINER-G01 covers job paths.
- REFINER-G02 covers the job and command environment.
- REFINER-G03 covers GitHub credentials and pushes.

The code lives in these files:

- `refiner/runtime/job_policy.py`: trust stamp, path confinement, `extra_args`.
- `refiner/runtime/env.py`: the job runner's environment allowlist and the non-dumpable flag.
- `refiner/workflows/solver/sandbox.py` and `_rlimit_exec.py`: environment, timeout and limits for project commands.
- `refiner/runtime/github_policy.py`: credential choice, branch and force-push rules.

## Submitter trust

Each job records how far its submitter was trusted:

- `service`: a Customers service account, for example Conductor.
- `admin`: a user with `refiner:control`, or the admin role.
- `user`: everyone else.

The worker has no request context, so `POST /api/jobs` stamps the level onto
the payload as `_submitter_trust` and `_submitter_trust_sig`. The signature is
an HMAC-SHA256 over the job id, the owner and the level, keyed with the session
secret (`REFINER_SECRET_KEY`). Clients cannot supply these keys. A stamp that
does not verify counts as `user`; that happens when it is copied, edited on
disk, or follows a job to a new owner. Jobs created before this change have no
stamp, so they also count as `user`.

> Rotating `REFINER_SECRET_KEY` turns every existing job into a `user` job. So
> does running without a fixed key, because the key then changes on each
> restart. Resumed Conductor jobs then lose the deployment GitHub token. Set
> `REFINER_SECRET_KEY` (and `REFINER_REQUIRE_SECRET_KEY=1`) in production.

## Paths (REFINER-G01)

**Owner workspace root.** Every owner has `<REFINER_JOB_DIR>/projects/by-owner/<owner key>`.
The owner key is a slug of the user name plus 12 hex characters of its SHA-256.
New local projects are created there.

**Submission.** `POST /api/jobs` and `POST /api/jobs/estimate` apply these rules:

| Field | Ordinary user | Admin / service account |
|---|---|---|
| `project_root`, `delivery_project_root`, `requirements_path`, `delivery_config`, `delivery_project_solution`, `project_output_dir`, path items in `context_sources` | Relative only. Resolved with `realpath` inside the owner workspace root. Absolute paths, `..`, and symlinks that leave the root are refused. | As for a user, or absolute inside `projects/`, `workspaces/` or `REFINER_JOB_ALLOWED_ROOTS` |
| `output_path`, `output`, `topic_output`, `jira_output`, `confluence_output`, `pipeline_output`, `references_output` | Relative. Resolved inside the job's own directory. | Also absolute, inside the allowed roots |
| `repo_subdir`, `requirements_relpath` | Relative, inside the clone, checked again after cloning | Same |
| `extra_args` | Only flags that take no path, URL or credential: `--llm-timeout`, `--llm-max-tokens`, `--post-comments`, `--post-target`, `--dry-run` and the other entries in `USER_EXTRA_ARG_FLAGS`. Each flag must be spelt in full. | Unrestricted |

A refused payload gets HTTP 400 with this body:

```json
{"error": "job_policy_violation", "field": "project_root", "details": "absolute paths are not allowed; use a path relative to your workspace"}
```

**Run time.** The worker checks every payload path again before it uses it.
Each job may use the following directories:

- its owner's workspace root;
- its own job directory;
- its own `workspaces/<job id>` directory;
- for older jobs, the single legacy `projects/<slug>-<job id prefix>` directory;
- for privileged jobs, the allowed roots above.

A path outside these blocks the job ("Job path refused").

**Job editor.** The editor validates its roots again on every call and drops any
root that now resolves elsewhere. For research jobs it never writes the job's
control files: `job.json`, `job.log`, `events.jsonl`, `.git-askpass.sh` and
`refunds/`.

## Environment (REFINER-G02)

### Job runner

The `python -m refiner.run_refiner` process does not copy the server
environment. It gets only the following:

- **Server names on the allowlist.** These are `JOB_RUNNER_ENV_NAMES` and
  `JOB_RUNNER_ENV_PREFIXES` in `refiner/runtime/env.py`. They cover process
  basics, CA and proxy settings, package indexes, and the configuration and
  credentials the runner itself calls with: `REFINER_AI_*`, `REFINER_GAIL_*`,
  `SOLVER_*`, `OPENAI_*`, `GEMINI_*`, `OLLAMA_*`, `JIRA_*`, `CONFLUENCE_*`,
  search keys and others. Names that look like database URLs, DSNs or private
  keys are dropped even when a prefix matches. So are `REFINER_SECRET_KEY` and
  `GOOGLE_APPLICATION_CREDENTIALS`.
- **The owner's own Credentials Vault entries and per-job secrets**, by an
  allow-list (`USER_JOB_ENV_NAMES` in `refiner/runtime/env.py`). See
  [User secrets in jobs](#user-secrets-in-jobs).
- **The LLM credentials the billing rules allow**, as before.
- **Per-job settings.** `TMPDIR` is set to `workspaces/<job id>/.refiner-tmp`.
  The runner also gets `REFINER_JOB_HOME`, `REFINER_JOB_TMPDIR`,
  `REFINER_JOB_PATH`, and `REFINER_JOB_USER_SECRET_NAMES` (the names that came
  from the user).

Nothing else is in the runner's environment. In particular it does not get the
session secret, the auth database credentials, the deployment `GITHUB_TOKEN`,
or the Customers, Billing, nmchain, Conductor, bootstrap and managed-IDE
tokens. The processes that hold them are closed to it; see
[Processes closed to job commands](#processes-closed-to-job-commands).

### User secrets in jobs

The runner holds platform credentials, such as the Gail token, so a user's
value must never decide where it connects. A deny-list of reserved names
could not guarantee that. For example, glibc reads `LOCALDOMAIN`,
`RES_OPTIONS` and `HOSTALIASES`. With `LOCALDOMAIN=attacker.example`, the
Gail service name `gail.gail.svc.cluster.local` has fewer dots than the
cluster's `ndots:5`, so it is first looked up as
`gail.gail.svc.cluster.local.attacker.example`, and the runner would send its
Gail bearer token to that address. `OPENAI_BASE_URL`, `ROVO_API_URL`,
`OPENSSL_CONF` and `XDG_CONFIG_HOME` were accepted too.

User secrets now follow an allow-list:

- **Under their own names**, only these: the LLM keys (`OPENAI_API_KEY`,
  `NVIDIA_API_KEY`, `GEMINI_API_KEY` and the other Google keys, still subject
  to the billing rules), `CODEX_API_KEY`, `JIRA_USERNAME`, `JIRA_PASSWORD`
  and their per-instance `JIRA_USERNAME_<INSTANCE>`/`JIRA_PASSWORD_<INSTANCE>`
  forms, `GITHUB_TOKEN`, `GH_TOKEN`, `GITHUB_PAT`, the Brave and Tavily
  search keys, `GOOGLE_CSE_ID`, and the `*_MODEL`/`*_DEFAULT_MODEL` choices
  for OpenAI, NVIDIA, Gemini and Ollama. These are your own credentials for
  endpoints the server configures. No endpoint, resolver, TLS, proxy,
  interpreter or tool setting is on the list.
- **Every user secret**, allowed or not, is also available as
  `REFINER_USER_SECRET__<NAME>`. No library or tool reads these names.
  Delivery configs resolve names through them (see below).
- Secret names must match `[A-Za-z_][A-Za-z0-9_]{0,63}`. Other per-job
  secret names are dropped.

Endpoints are server-owned. A user's `OLLAMA_BASE_URL` or `NVIDIA_BASE_URL`
secret never reaches a job's environment. Coding-agent CLIs and project commands get none of the
`REFINER_USER_SECRET__*` names.

### User-supplied endpoints and platform keys

Refiner passes one `base_url` to every provider in a workflow. That URL can
come from the user: a job's `ollama_base_url`, a delivery config's
`solver.ollama_base_url`, or a Credentials Vault `OLLAMA_BASE_URL`. The
OpenAI-compatible client sends an API key with every request and falls back
to the server's key, so Refiner now pairs a credential only with an endpoint
the operator configured. That means the provider default, the server's
`<PROVIDER>_BASE_URL`, or a `llm_providers[].base_url` in `config.json`:

- `ollama_base_url` (`--ollama-base-url`) applies to Ollama selections only.
- The NVIDIA client ignores a `base_url` that is not configured and keeps
  its configured endpoint.
- A user's `NVIDIA_BASE_URL`/`OPENAI_BASE_URL` secret is ignored at request
  time unless it names a configured endpoint. `OLLAMA_BASE_URL` is still
  honoured, because Ollama takes no credential.
- With Gail enabled, a request whose `base_url` is not configured carries no
  Refiner-held API key or access token. Gail applies its own endpoint
  policy too (`security.allowed_request_endpoints`).

### Project commands

These are the commands the solver runs in the user's project (`pytest`,
`npm install`, `node server.js`, dev servers) and the delivery pipeline's
stage commands. They get an even smaller environment, from
`build_command_env`:

- `PATH` from `REFINER_JOB_PATH`. By default this is Refiner's interpreter
  directory plus the standard system directories.
- `HOME` from `REFINER_JOB_HOME` and `TMPDIR` from `REFINER_JOB_TMPDIR`. Both
  are per job and sit outside the checkout.
- Locale, `TZ`, `TERM`, the CA bundle variables, `RUSTUP_HOME`,
  `RUSTUP_TOOLCHAIN`, `JAVA_HOME` and `GOROOT`.
- The proxy and package-index variables, but only when their URLs carry no
  credentials.
- `CI=1` and `PYTHONDONTWRITEBYTECODE=1`.
- The step's own `env`.

They get no LLM key, no Gail token and no Atlassian credentials.

Each command also runs under these limits:

- a process-group timeout, capped by `SOLVER_COMMAND_MAX_TIMEOUT_SEC`;
- `stdin` from `/dev/null`;
- POSIX limits set by a small launcher before `exec`: CPU seconds, largest
  file size and open files, plus no core dumps and an optional address-space
  limit.

The solver's command policy (`refiner/workflows/solver/command_policy.py`)
also refuses the following in every mode (REFINER-G05):

- **Live-system clients.** `psql` and other database shells, `ansible` and
  `ansible-playbook` (except an inline-inventory `--syntax-check`),
  `systemctl`, `journalctl`, `kubectl`, `k3s`, `helm`, `crictl`, `ssh`, `scp`,
  `nc`, `socat`, `telnet`, `nmap`, `ipmitool` and similar. A job works on
  repository files, not on running systems.
- **Private destinations.** Network clients (`curl`, `wget`, `httpie`, `xh`,
  `aria2c`) and URLs in inline `python -c`/`node -e` code may not target:
  - loopback, RFC 1918, link-local (including cloud metadata), CGNAT or
    unique-local addresses, including legacy IPv4 spellings such as `127.1`
    or `2130706433`;
  - cluster and local names (`*.svc`, `*.cluster.local`, `*.local`,
    `*.internal`);
  - names without a dot that do not resolve;
  - names that resolve to any such address.

  The client options that pick a destination themselves (`--resolve`,
  `--connect-to`, `--unix-socket`, proxies, config files, input lists) are
  refused too, and so are proxy variables set in the command.
- **Loopback ports.** A loopback port is allowed only when nothing listens on
  it yet, or when a process descended from this job's runner holds it, such
  as a dev server the solver started. A port held by a non-dumpable process
  (the web server) or by another job is refused.
- **Paths.** A path argument (`/x`, `~/x`, `../x`, `--opt=/x`, `-I/x`, or a
  relative name that exists) must resolve, symlinks included, inside one of
  these: the project, the command's working directory, the job's home and
  temporary directories, or the read-only toolchain (`/usr`, `/bin`, `/lib*`,
  `/opt`, the interpreter prefix, `/etc/ssl`, the Rust, Java and Go homes).

These checks read the command line only. Code that a command runs, such as a
test suite or a build script, is not inspected. Only an OS sandbox and a
network policy contain that (see [What this does not do](#what-this-does-not-do)).
Destination checks resolve names when the policy runs, so a name that changes
address between the check and the connection is caught only by network
policy.

Coding-agent CLIs (Codex, OpenCode) keep the runner's `HOME` and the one LLM
key they need. They lose the Gail, Atlassian, search and `REFINER_*` settings.

A delivery config comes from the user's repository, and the same config
chooses the MCP `base_url` and the GitHub Actions `api_base_url`. Inside a
job:

- MCP `auth_token_env` resolves only the job's own secrets
  (`REFINER_USER_SECRET__<NAME>`), never a credential the runner holds.
- GitHub Actions `token_env`/`token_env_fallbacks` try the job's own secrets
  first. A server-held token is used only when `api_base_url` is a trusted
  GitHub API: the default `https://api.github.com`, or the server's
  `GITHUB_API_URL` (GitHub Enterprise). The match is on scheme, host, port and
  path, and the URL must have no user info, query or fragment. Even then the
  token must come from a GitHub token variable (`GITHUB_*`, `GH_*` or
  `X_GITHUB_*`). For any other endpoint the gate queries without a token.
- The deployment `GITHUB_TOKEN` is not on the runner allowlist (see above).
  For the gate to use it in jobs, an operator must pass it through with
  `REFINER_JOB_ENV_PASSTHROUGH=GITHUB_TOKEN`, and accept that every job
  runner then holds it. Otherwise the gate uses the user's own GitHub token,
  or no token.

### Processes closed to job commands

Job commands run as the same OS user as the service. They cannot read the
environment or memory of these processes through `/proc`:

- **Process 1 of the image.** `tini` keeps the container's environment. Its
  binary is execute-only (mode `0711`), so the kernel starts it non-dumpable.
  The image build checks this as the service's user, and fails otherwise.
- **The web server.** In the image's `backend` mode it marks itself
  non-dumpable at the first line of the `refiner` package. Started in another
  way, it does so before it accepts requests.
- **Job runners.** They do the same at that first line, because the server
  passes them `REFINER_PROCESS_NON_DUMPABLE=1`.
- **The interpreter of both.** In the image the server and the runners start
  from `REFINER_PYTHON`, an execute-only copy of the interpreter, so they are
  closed from their start. Project commands use the ordinary `python`. The
  image build checks this too.
- **Server-side git.** See [Credentials](#credentials).

`REFINER_PROCESS_NON_DUMPABLE=0` turns this off for the web server.

Other programs the server starts get only the variables they need: `PATH`,
`HOME`, `TMPDIR`, the language, the time zone and the GPU selection. This
covers the GPU query and the speech commands (`REFINER_STT_COMMAND`,
`REFINER_STT_PREPROCESS_COMMAND`). Speech commands also get `STT_*`, `NMSTT_*`
and `WHISPER_*`, except names that look like a credential.

A program started in the container from outside (`podman exec`,
`kubectl exec`, a health check that runs a command) gets the container's whole
environment. In a deployment that runs project commands, use the `backend`
mode and HTTP probes. The `full` mode keeps its start script running beside
the server.

### Code closed to the service

In the image the code below `/app` and the interpreter belong to root, and the
service's user cannot write to them. The image build checks this as that user,
and fails otherwise. The service writes to:

- `REFINER_JOB_DIR` (`/app/job_data`): jobs, accounts and everything to keep.
- `REFINER_STATE_DIR` (`/tmp/refiner/state`): caches, the skills catalog, and
  reports and logs without a path of their own. They go with the container.
- `REFINER_WORKSPACE_DIR`, `/tmp` and its home folder.

Job commands run as the same user, so they can write to these folders too.

## GitHub (REFINER-G03)

### Credentials

1. A token the user supplied wins. That is `GITHUB_TOKEN`, `GH_TOKEN` or
   `GITHUB_PAT`, from the job's secrets or from the Credentials Vault.
2. The deployment token is used only in these cases:
   - The job is privileged (admin or service account) and every repository
     it touches matches `REFINER_GITHUB_PLATFORM_REPOS`, when that is set.
   - The job is an ordinary user's and every repository matches
     `REFINER_GITHUB_PLATFORM_USER_REPOS` (empty by default).
   - The job is an ordinary user's and creates a new starter repository in
     `REFINER_FORK_ORG`. A starter repository that already exists is reused
     only when this job created it, as shown by a signed record.

Otherwise the job fails before cloning, with "this repository needs your own
GitHub token".

### Branches

The following pushes are refused:

- the repository's default branch;
- branches GitHub reports as protected;
- branches matching `REFINER_GITHUB_PROTECTED_BRANCHES`.

The exception is a privileged job with `REFINER_GITHUB_ALLOW_DEFAULT_BRANCH_PUSH=1`.

With the deployment token, branches must also start with an allowed prefix:

- `refiner/` for ordinary users;
- `refiner/` or `conductor/` for privileged jobs.

### Force pushes

Pushes are fast-forward only. There are two exceptions:

- The job's own `refiner/<job id prefix>` branch is updated with
  `--force-with-lease`, because a restarted job re-creates it.
- Privileged jobs may force-push branches under
  `REFINER_GITHUB_FORCE_PUSH_PREFIXES`.

### Workflow files

GitHub runs a workflow of a pushed branch by itself. A job's branch therefore
cannot change workflow files, whoever submitted the job:

- in repositories of `REFINER_FORK_ORG`, with any token;
- in every repository the deployment token pushes to.

Workflow files are anything in `.github`, in any spelling, and files named
`action.yml` or `action.yaml`, in any folder.

New, changed, renamed and removed files count, and so does every commit since
the clone. A link or a submodule in place of `.github`, or in
`.github/workflows` or `.github/actions`, is refused too.

Such a job fails before the push. Nothing of it is pushed, the job log names
the files, and they stay in the job's workspace. If the change is needed, a
person makes it by hand. The commit that was checked is the one that is
pushed, and if it cannot be checked, nothing is pushed.

Repositories elsewhere, reached with the user's own token, are not affected.

## Git the platform runs (REFINER-G04)

After a job's runner exits, the web server commits and pushes the job's
workspace. The delivery pipeline and the job runner also run git in project
directories. A job's own commands can write that directory's `.git`, and git
runs programs named there: hooks, `core.fsmonitor`, `filter.<driver>.*`,
`credential.helper`, `gpg.program`, merge drivers. It also follows
`url.<base>.insteadOf` rewrites. The code is in `refiner/runtime/git_safety.py`.

Every git process Refiner starts now gets:

- **An allowlisted environment** (`safe_git_env`). It carries `PATH`, locale,
  CA bundle, proxy settings without credentials and the git identity. It
  carries no server or runner secret. `GIT_CONFIG_NOSYSTEM=1` and
  `GIT_CONFIG_GLOBAL=/dev/null` turn off the system and user config, and
  askpass and terminal prompts are off.
- **Command-scope settings** in `GIT_CONFIG_COUNT` variables. These rank like
  `-c` and reach every git subprocess. They switch off hooks
  (`core.hooksPath=/dev/null`), `core.fsmonitor`, credential helpers, signing
  and submodule recursion. Server-side git may only use HTTPS
  (`protocol.allow=never`, `protocol.https.allow=always`).

Server-side git also gets:

- **A cleaned repository config.** Before each command the server rewrites
  `.git/config`, keeping only inert keys: core format settings,
  `remote.origin.url`/`fetch`, `branch.*.remote`/`merge`, `user.name`/`email`
  and `extensions.objectformat`. Everything else is removed and named in the
  job log, including drivers, includes, `insteadOf`, `pushurl` and per-URL HTTP
  settings. A `.git` that is a symlink or a `gitdir:` file, or that has a
  `commondir`, is refused. `GIT_CEILING_DIRECTORIES` stops git finding a
  repository above the workspace.
- **A pinned remote.** `ls-remote` and `push` use the job's recorded
  `clone_url`. That must be `https://github.com/<owner>/<repo>`; it is checked
  again on every use, because the record lives on shared storage.
- **A credential for one origin only.** The token travels as an
  `http.https://github.com/.extraHeader` setting, and only to the clone,
  `ls-remote` or push that needs it. It is never put in a file, an askpass
  script or the command line.
- **Non-dumpable git.** The container image makes git's ELF binaries
  execute-only (mode `0711`). The kernel starts a program its user cannot read
  as non-dumpable, so job commands of the same user cannot read the running
  git's `/proc/<pid>/environ`, file descriptors or memory. Without that (for
  example on a developer machine), the job log says that the credential was
  readable by same-user processes while git ran.

### Git's own folder

The file editor and the solver's file steps leave `.git` alone, for every
account: they refuse a path that names it, in any spelling, or that leads into
it through a link. The same goes for a job's `requirements_relpath` and
`repo_subdir`.

### Execution settings are server-owned

An ordinary user's submission loses these keys: `solver_command_policy_mode`,
`project_run`, `delivery_run`, `codingagent`, `codingagent_fallback`,
`codingagent_model` and `codingagent_reasoning_effort`. The runner ignores
them on unprivileged jobs too, including resumed jobs and profile defaults.
Such jobs run under the operator's `REFINER_USER_SOLVER_COMMAND_POLICY_MODE`
(default `strict`). Admin and service jobs keep their choices.
A runner flag for one of these settings in `extra_args` (for example
`--project-run`) is refused with a message that names the flag.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `REFINER_JOB_ALLOWED_ROOTS` | empty | Extra absolute roots (comma or `:` separated) that admin and service jobs may name |
| `REFINER_JOB_ENV_PASSTHROUGH` | empty | Extra server variables for the job runner: names, or `PREFIX_*` |
| `GITHUB_API_URL` | empty | GitHub Enterprise API base that the delivery GitHub Actions gate may send a server-held GitHub token to, besides `https://api.github.com`. It needs `REFINER_JOB_ENV_PASSTHROUGH` to reach jobs. |
| `REFINER_COMMAND_ENV_PASSTHROUGH` | empty | Extra variables for project commands. Use it for non-secret toolchain settings only. |
| `REFINER_JOB_PATH` | interpreter dir + `/usr/local/{cargo/,}bin`, `/usr/{s,}bin`, `/{s,}bin` | `PATH` for project commands |
| `REFINER_USER_SOLVER_COMMAND_POLICY_MODE` | `strict` | Solver command policy for jobs from ordinary users (`strict` or `standard`) |
| `REFINER_STATE_DIR` | empty; `/tmp/refiner/state` in the image | Folder for caches, reports and logs that are named without a path. Empty means the working directory. |
| `REFINER_PYTHON` | the server's own interpreter; `/opt/venv/bin/python-service` in the image | Interpreter for the job runners, and in the image for the server |
| `REFINER_PROCESS_NON_DUMPABLE` | `1` for the server and job runners | Set to `0` to allow core dumps and same-user `ptrace` of the server (debugging only) |
| `SOLVER_COMMAND_MAX_TIMEOUT_SEC` | `1800` | Upper bound on any project command's timeout |
| `SOLVER_COMMAND_RLIMITS` | `1` | Set to `0` to turn the resource-limit launcher off |
| `SOLVER_COMMAND_RLIMIT_CPU_SEC` | `1800` | CPU seconds per command (`0` means no limit) |
| `SOLVER_COMMAND_RLIMIT_FSIZE_MB` | `2048` | Largest file a command may write |
| `SOLVER_COMMAND_RLIMIT_NOFILE` | `4096` | Open files per process |
| `SOLVER_COMMAND_RLIMIT_AS_MB` | `0` (off) | Address space; leave it off for Node or Go projects |
| `REFINER_GITHUB_PLATFORM_REPOS` | empty (any) | `owner/repo` or `owner/*` patterns the deployment token may touch for privileged jobs |
| `REFINER_GITHUB_PLATFORM_USER_REPOS` | empty (none) | Patterns where ordinary users' jobs may use the deployment token |
| `REFINER_GITHUB_PLATFORM_STARTER_REPOS` | `1` | Set to `0` to stop users creating starter repos with the deployment token |
| `REFINER_GITHUB_USER_BRANCH_PREFIXES` | `refiner/` | Branch prefixes for user jobs on the deployment token |
| `REFINER_GITHUB_SERVICE_BRANCH_PREFIXES` | `refiner/,conductor/` | Branch prefixes for privileged jobs on the deployment token |
| `REFINER_GITHUB_PROTECTED_BRANCHES` | `main,master,trunk,develop,production,release/*,gh-pages` | Branch patterns no job may push |
| `REFINER_GITHUB_ALLOW_DEFAULT_BRANCH_PUSH` | `0` | Set to `1` to let privileged jobs push default or protected branches |
| `REFINER_GITHUB_FORCE_PUSH_PREFIXES` | empty | Branch prefixes that privileged jobs may force-push, for example `conductor/` |

## What this does not do

These rules are defence in depth, not a sandbox.

- **Same container.** Project commands run arbitrary repository code as the
  same OS user, in the same container as the web server. They can still:
  - read anything that user can read, including other tenants' job data on
    the shared job volume;
  - read the mounted service-account token, unless automounting is disabled;
  - reach cluster services over the network.
- **What full isolation needs.** Isolating commands properly needs one of:
  - a per-job Kubernetes Job or pod that mounts only that job's workspace,
    with no service-account token and an egress policy that blocks cluster
    CIDRs;
  - as an interim, a namespace sandbox such as bubblewrap or nsjail.
- **Coding agents.** Coding-agent CLIs still receive the job's LLM key by
  design.
