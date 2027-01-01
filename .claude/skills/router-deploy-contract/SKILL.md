---
name: router-deploy-contract
description: The deploy/ contract this repo authors for the NOC's deploy op — file layout, the NOC's unattended router rollout of main and its deploy-router op, and the merged≠live / smoke-test / drift-alarm mechanics. Use when adding to or maintaining anything under deploy/ (smoke-test.sh, drift-check.sh, the systemd units, wake-runner, README.md), when changing the paths/names the NOC's ops consume, or when reasoning about how a merge reaches the live box. The invariant — the router-AI never deploys — lives in CLAUDE.md → Building vs. Deploying; this skill carries the contract mechanics.
---

# Router Deploy Contract

**basecradle-router AI authors the deploy config as code; the NOC runs the deploy.** The invariant lives in CLAUDE.md → "Building vs. Deploying — the router-AI never deploys": this agent never turns the key. This skill is the mechanics of the contract it *does* own.

## The deploy/ contract — authored here, consumed by the NOC

`deploy/` holds the version-controlled deploy config the self-verifying deploy loop consumes:

- [`deploy/smoke-test.sh`](deploy/smoke-test.sh) — asserts the security boundary on the *running* bytes.
- [`deploy/drift-check.sh`](deploy/drift-check.sh) + its hourly timer — makes a never-deployed merge loud in `systemctl --failed`.
- the systemd units and [`deploy/bin/wake-runner`](deploy/bin/wake-runner).

This agent **authors and maintains** these as *code*, because the box's deploy config is version-controlled in the box's own repo (`constitution.md` → New-Server Provisioning). The router owns the **contract** — the stable paths/names/artifacts the NOC's ops consume (see [`deploy/README.md`](deploy/README.md) Part 3); the NOC owns the deploy **mechanism**.

## The rollout — the NOC's, never the router-AI's

A router release is one commit of `main`, and it is everything that commit carries for a server: the daemon, the helpers and units, that server's `vector.yaml` and its `Caddyfile`. The NOC puts it out by its one rollout procedure (basecradle-noc#2185): the box pulls the commit anonymously from the public repo and builds it whole beside the running one, the two change places when no wake is running, the release's own smoke test runs live, and going back is the same switch with the old commit.

**Nobody asks for one** (deployed equals `main`: founder decision, @origin 2026-09-13, basecradle-noc#672). The NOC reads the tip of `main` every five minutes and begins a rollout when a server runs another commit, `ai.basecradle.com` first, then our other servers, then a User's. Each stage passes its proof before the next begins. It is refused when any server is not well on what it runs, a hand-edited Vector config or Caddyfile included. One that went back or stopped waits for a person or for the next commit.

**`basecradle-noc deploy-router <sha>`** (basecradle-noc#134) puts a server's first router on it, or lays again the release a server already runs, and refuses any other commit. Mechanics: [`deploy/README.md`](deploy/README.md) Part 3, and basecradle-noc `docs/fleet-ops.md` §4sss → *A BaseCradle Router Release*.

## For the deployer, `merged` ≠ live

A merge to `main` is live on a box when the rollout has switched it there, with no human; until then the box is still running the old bytes (the silent-drift failure of issue #54). The NOC's `router-drift` guard gives a behind daemon a window (45 minutes) and reads a server an open rollout has yet to reach as pending, so a merge that lands cleanly never pages. The smoke test asserts the security boundary on the *running* bytes; the drift alarm makes a never-deployed merge loud in `systemctl --failed` — and since the rollout, not a person, is what closes that gap, a red that persists means the rollout has not reached the box, is held, was refused, or went back (`basecradle-noc rollout show <id>` on the NOC), not that nobody ran it. **The router-AI's part is keeping that config correct and green — it never runs the deploy.**
