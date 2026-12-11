# yggterm documentation

Start with [getting-started.md](getting-started.md), then [workspace-guide.md](workspace-guide.md).
If a session ever hangs, [troubleshooting.md](troubleshooting.md) is the page you will want, ideally
before you restart anything.

Most of what else lives here is design specifications written while features were built, and
working notes kept in the open because the reasoning is often the only record of why something is
shaped the way it is. Both are folded away below.

## Using it

- [getting-started.md](getting-started.md): how to install the desktop app and the `ygg`
  command line, and how updates reach you.
- [release-bundle.md](release-bundle.md): how to install `ygg` on a server from one signed bundle, and
  how to build that bundle.
- [workspace-guide.md](workspace-guide.md): what you can do in the desktop app, from the sidebar
  tree to SSH connections and papers.
- [background-service.md](background-service.md): why sessions survive switching views, closing
  the app and updating, and when they do not.
- [troubleshooting.md](troubleshooting.md): how to diagnose a hung, slow or missing session,
  including over SSH.
- [split-view.md](split-view.md): how to show two sessions side by side or stacked.
- [alt-keytips.md](alt-keytips.md): the keyboard shortcut hints shown when you hold Alt.
- [web-surfaces.md](web-surfaces.md): how a program running in a terminal can turn that view into
  a web page.
- [swarm-introspection.md](swarm-introspection.md): how to explore the `ygg` inspection commands
  and read their output safely.
- [operating-python-status.md](operating-python-status.md): what the 4.0 `ygg` components can and
  cannot do yet.
- [ynpm.md](ynpm.md): the package tool that installs and updates yggterm and related programs.
- [working-ledgers.md](working-ledgers.md): keeping local working notes with `ygg ledger`.
- [system1-search.md](system1-search.md): optional relevance ranking for `ygg-memory search`.

## How it works

- [ygg-system.md](ygg-system.md): how the agent coordination side is divided, and the words it
  uses.
- [sessions.md](sessions.md): what a session is and who owns its identity.
- [protocol.md](protocol.md): the runtime rules that must hold across launches, restarts and
  updates.
- [daemon-handoff.md](daemon-handoff.md): how an updated background service takes over without
  losing sessions.
- [shell-persistence-host-daemon.md](shell-persistence-host-daemon.md): the design for keeping
  plain shells alive without tmux.
- [terminal-backends.md](terminal-backends.md): why the terminal view is xterm.js on a
  service-owned terminal, and what the alternatives were.
- [observability.md](observability.md): which probes exist, what each measures, and which ones
  mislead.

<details>
<summary>Design specifications (37 pages)</summary>

- [spec-hot-restart-relay-gate.md](spec-hot-restart-relay-gate.md): when a background service may
  be swapped, and what it owes its sessions.
- [spec-bidirectional-version-convergence.md](spec-bidirectional-version-convergence.md): how
  background services also bring an older app up to date.
- [spec-app-row-survival.md](spec-app-row-survival.md): why restarting the terminal must not
  close apps running in it.
- [stability.md](stability.md): the contract written to stop session-state bugs from recurring.
- [xterm.md](xterm.md): how the xterm.js terminal view is wired up.
- [theme.md](theme.md): what the theme engine may and may not colour.
- [presentation-policy.md](presentation-policy.md): which display backend, GPU path and video
  decoding each platform uses, and why.
- [telemetry.md](telemetry.md): the terminal incident log and what it records.
- [spec-trace-plane-contract.md](spec-trace-plane-contract.md): the trace format shared across
  languages.
- [idle-cost-model.md](idle-cost-model.md): what the running system costs when nobody is using it.
- [spec-server-cost-verb.md](spec-server-cost-verb.md): the planned command that reports what a
  machine is spending.
- [spec-sweep-policy.md](spec-sweep-policy.md): what may be deleted to reclaim disk space, and in
  what order.
- [spec-yggterm-fs.md](spec-yggterm-fs.md): how the `~/.yggterm` directory is organised.
- [spec-ygg-fs.md](spec-ygg-fs.md): file locations, compatibility and retention for `~/.ygg`.
- [spec-ygg-sync.md](spec-ygg-sync.md): how information is shared between machines.
- [spec-ygg-steer.md](spec-ygg-steer.md): portable agent instruction files.
- [spec-ygg-steer-compiled-authority.md](spec-ygg-steer-compiled-authority.md): a proposal for
  compiled agent instructions.
- [spec-ygg-steer-legacy-import.md](spec-ygg-steer-legacy-import.md): importing older instruction
  sources, read-only.
- [spec-ygg-verb-dispersal.md](spec-ygg-verb-dispersal.md): how `ygg` commands are installed on
  each machine.
- [spec-session-and-role-ledgers.md](spec-session-and-role-ledgers.md): the session inventory and
  role records.
- [spec-review-dispatch.md](spec-review-dispatch.md): how agent work is sent for independent
  review.
- [spec-worker-entry.md](spec-worker-entry.md): the checks that must pass before an agent is
  started.
- [spec-composer-evidence-versions.md](spec-composer-evidence-versions.md): how evidence about
  past agent runs is stored and versioned.
- [spec-unified-fleet-memory.md](spec-unified-fleet-memory.md): a shared memory across different
  agent tools.
- [spec-claude-context-calibration.md](spec-claude-context-calibration.md): how the context gauge
  measures how full a Claude Code session is.
- [cli-integration-layer.md](cli-integration-layer.md): how yggterm recognises an agent
  command-line session and keeps it across service swaps.
- [spec-agent-cli-harness.md](spec-agent-cli-harness.md): one launch path shared by every agent
  command-line tool.
- [spec-agent-cli-install-modal.md](spec-agent-cli-install-modal.md): the settings dialog for
  installing agent tools on each machine.
- [spec-agent-cli-extra-args-modal.md](spec-agent-cli-extra-args-modal.md): the settings dialog
  for extra arguments per agent tool.
- [spec-settings-model-providers.md](spec-settings-model-providers.md): the model provider
  settings.
- [spec-human-agent-interface-divergence.md](spec-human-agent-interface-divergence.md): where
  what a person sees and what an agent reads can differ.
- [agent-control-plane.md](agent-control-plane.md): the design for letting agents drive any app
  surface.
- [agent-row-hygiene.md](agent-row-hygiene.md): the policy for what may clear a live session from
  the sidebar.
- [automations.md](automations.md): the automation layer for `yggui` apps.
- [web-under-glass.md](web-under-glass.md): drawing web views beneath the terminal window.
- [optimization-pass.md](optimization-pass.md): the plan for not rendering what nobody is looking
  at.
- [spec-ytop-design.md](spec-ytop-design.md): a proposed monitoring tool for machines and agents.

</details>

## Working on it

- [building.md](building.md): how to build, package and find your way around the source.
- [integration-testing.md](integration-testing.md): the reproducible end-to-end test harness.
- [23-smoke-tests.md](23-smoke-tests.md): the release smoke tests.
- [spec-mock-tui-opentui.md](spec-mock-tui-opentui.md): a scripted fake agent tool used in tests.
- [spec-cli-integration-verification.md](spec-cli-integration-verification.md): checking what the
  app shows against what is actually stored.
- [spec-adding-an-agent-cli.md](spec-adding-an-agent-cli.md): the steps for supporting a new
  agent command-line tool.
- [spec-ygg-ci.md](spec-ygg-ci.md): the shared build service and compile caching.
- [deploy-spec.md](deploy-spec.md): how to confirm that what is running is what you built.
- [agent-field-guide.md](agent-field-guide.md): how to measure, deploy and verify without fooling
  yourself.
- [yggui-click-grid.md](yggui-click-grid.md): a labelled grid overlay that lets agents click
  precisely.
- [vendor-upgrade-path.md](vendor-upgrade-path.md): how to move the vendored `wry` and Dioxus
  forks forward.
- [DEPENDENCY-LICENCES.md](DEPENDENCY-LICENCES.md): the licence of every dependency.
- [repository-completion.md](repository-completion.md): the default steps for finishing work in a
  repository.
- [docs-ssot.md](docs-ssot.md): which document answers which question.
- [demos/ARCHITECTURE.md](demos/ARCHITECTURE.md), [demos/FORMAT.md](demos/FORMAT.md) and
  [demos/STYLE.md](demos/STYLE.md): the evidence pipeline behind release notes.
- Experiments in `spikes/`, each answering one feasibility question:
  [phase-f-under-glass](spikes/phase-f-under-glass/README.md),
  [pty-fd-handoff](spikes/pty-fd-handoff/README.md),
  [slice2a-istrusted-inject](spikes/slice2a-istrusted-inject/README.md) and
  [wpe-lane-a](spikes/wpe-lane-a/README.md).

## Working notes

<details>
<summary>Internal queues, decision records and dated investigations</summary>

Written for the people working on the project and not maintained as user documentation.

- [pending-bugs.md](pending-bugs.md) (internal): the queue of open bugs.
- [archive/](archive/) (internal): closed bug write-ups, kept for their reasoning.
- [triage-queue.md](triage-queue.md) (internal): older diagnosed threads not yet checked against
  the current build.
- [xterm-bugs.md](xterm-bugs.md) (internal): every xterm.js bug that needed a workaround here.
- [cli-integration.md](cli-integration.md) (internal): per agent tool, what is promised and what
  still falls short.
- [settled-calls.md](settled-calls.md) (internal): design decisions already made, so they are not
  reopened.
- [owner-attention.md](owner-attention.md) (internal): items waiting on the maintainer.
- [architecture-audit-2026-05-16.md](architecture-audit-2026-05-16.md) (internal, dated): why
  certain regressions kept returning.
- [protocol-shape-stamp-drift-2026-09-19.md](protocol-shape-stamp-drift-2026-09-19.md)
  (internal, dated): an inventory of protocol changes across versions.
- [web-surface-tearing-2026-07-31.md](web-surface-tearing-2026-07-31.md) (internal, dated): an
  investigation into screen tearing in web views.
- [agent-bg-sessions-dream-2026-08-02.md](agent-bg-sessions-dream-2026-08-02.md) (internal,
  dated): gaps found while running background agent sessions by hand.
- [agent-browser-workflow-retrospective-2026-08-27.md](agent-browser-workflow-retrospective-2026-08-27.md)
  (internal, dated): friction found while agents used the browser.
- [agent-cobrowse-gaps-2026-07-28.md](agent-cobrowse-gaps-2026-07-28.md),
  [agent-cobrowse-gaps-2026-08-06.md](agent-cobrowse-gaps-2026-08-06.md),
  [agent-cobrowse-gaps-2026-08-07.md](agent-cobrowse-gaps-2026-08-07.md) and
  [agent-cobrowse-gaps-2026-08-08.md](agent-cobrowse-gaps-2026-08-08.md) (internal, dated): field
  reports on agents driving web pages.
- [agent-passkey-gap-2026-07-28.md](agent-passkey-gap-2026-07-28.md) (internal, dated): why
  passkeys could not be used from an agent-created web view.
- [agent-row-plane-gaps-2026-08-09.md](agent-row-plane-gaps-2026-08-09.md) (internal, dated):
  defects found while coordinating several agent sessions.
- [agent-row-unreachable-versioned-socket-split-2026-08-07.md](agent-row-unreachable-versioned-socket-split-2026-08-07.md)
  (internal, dated): why sessions became unreachable by name after an automatic update.

</details>
