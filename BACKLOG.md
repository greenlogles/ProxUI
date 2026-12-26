# ProxUI backlog

Reviewed at `2c94eec` (v0.16.1), 2026-12-25. Based on reading the code and checking
parameters against the PVE API schema of one homelab node. Nothing here was
reproduced against a live guest, and the UI was not clicked through (mobile
layout not assessed). Sizes: S < 1 day, M 1-3 days, L more.

## P0 - visible controls that fail or ignore input

| # | Item | Evidence | Size |
|---|------|----------|------|
| 1 | [#63] **Reset on a container fails.** LXC has no `status/reset`; it has `reboot`. | `app.py:2992`, button `templates/vm_detail.html:67` | S |
| 2 | [#64] **Migrate ignores the chosen target storage.** The value is never sent; QEMU needs `targetstorage`, LXC `target-storage`. The message says storage stays where it is. LXC also gets `with-local-disks`, which it does not accept, so it always takes the fallback path. | `app.py:2997-3062` | S |
| 3 | [#65] **"Create Blank" container cannot work.** PVE requires `ostemplate`. | `app.py:3195`, `templates/create_vm.html:44` | S |
| 4 | [#66] **"Use Template" ignores most of the form.** Only ID and name (plus the agent toggle) are applied; cores, memory, storage, disk size and bridge are dropped. | `app.py:3119-3135` | M |
| 5 | [#67] **Containers from the Create page get no password or SSH key**, so there is no way to log in over console or SSH. The ISOs & Templates dialog already has both. Merge the two LXC create paths. | `app.py:3195` vs `app.py:5401` | M |

## P1 - everyday actions that are missing

| # | Item | Notes | Size |
|---|------|-------|------|
| 6 | [#68] Graceful **Reboot** (VM and LXC) | Only hard Reset today | S |
| 7 | [#69] **Suspend / Resume / Hibernate** | A paused VM has no Resume button | S |
| 8 | [#70] **Clone** button for ordinary VMs, linked-clone option, LXC clone | Clone is linked only from templates; page is QEMU-only, full clone only | M |
| 9 | [#71] **Convert to template** | Only done inside the cloud-template job | S |
| 10 | [#72] Edit **notes, tags, startup order, protection** | Config PUT does not accept them (`app.py:5933`) | M |
| 11 | [#73] **Stop / cancel a running task** | No endpoint | S |
| 12 | [#74] **Move disk** to another storage | No endpoint | M |
| 13 | [#75] **Upload ISO / template** from the browser | URL download only | M |
| 14 | [#76] Show **task failures for power actions** | "Started successfully" is flashed before PVE finishes; use the Activity feed | M |

## P2 - UX

| # | Item | Size |
|---|------|------|
| 15 | [#77] VM list: status/node/type/tag filters, live refresh, IP column | M |
| 16 | [#79] VM list: bulk start / shutdown / migrate / backup | M |
| 17 | [#78] Power actions without full page reload, from list and detail | M |
| 18 | [#80] Create form: VLAN tag, CPU type (hardcoded `host`), start after create | S |
| 19 | [#81] Show pending config changes ("applies after reboot") with revert | M |
| 20 | [#82] Login page and logout; warn when the UI is running without authentication (off by default) | M |
| 21 | [#83] Persist job history across restarts | M |

## P3 - optional, likely outside "light-weight addition"

- [#85] PCI / USB passthrough for VMs (L)
- [#86] HA resources and replication, per guest (L)
- [#88] Cluster HA overview and placement rules (M); PVE 9 rules only, not the older groups
- [#89] PCI / USB resource mappings (M)
- [#84] Node disk SMART, syslog, services (M)
- Users, permissions, pools, Ceph management (L) - not done; left to the PVE UI

## Status, 2026-12-25

Items 1-21 and five P3 items have open PRs (numbers above); none merged.

Merge order within the stacks:

- 63, 68, 69, 70, 71, 76, 77, 78, 79 (merge 64 before 76)
- 65, 66, 67, 80
- 72, 74
- 88, 89
- 64, 73, 75, 81, 82, 83, 84, 85, 86 are independent

Merging all of them gives one conflict, in `run_clone_job()` (66 and 70): keep both
new parameters with `overrides` first, and keep the LXC early return.
