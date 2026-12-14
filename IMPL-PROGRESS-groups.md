# IMPL-PROGRESS-groups.md (agent-dashboard #10 PR 2: sidebar GROUPS sync)

Plan (spec): C:\Dev\hameishiv-wiki\wiki\handoffs\sidebar-sync-issue10-groups-plan-20261213.md (v8, wiki 4e8818c11)
Repo EliePoltorak/agent-dashboard, worktree C:\Dev\Temp\wt-ad-groups10, branch `fix/sidebar-groups-sync-10`, start HEAD 43f6419.
Implementer: Sonnet 5.5 (started 2026-12-14 ~14:15 EST). No PR, no merge. Tests only in sandboxes under C:\Dev\Temp with --root.

## Steps (status: [ ] todo, [~] in progress, [x] done)
- [x] 1. wire_base: move from windows/sidebar-group-probe.py into the sync module (probe imports it); fixture test pins the key list
- [x] 2. group state file `.sidebar-groups-state.json` (load/save, edit log, cursor, deferred, gdeps, gids, names, dead); `--groups` flag
- [x] 3. read dframe-store from a seat stash (sidebar_ldb read), group read model per scope (groups, assignments, order, sections)
- [x] 4. baseline gains groups/assign/gscope/gconfirmed; departure diff -> ops (create/rename/move/order/delete/ungroup), identity rule, no-evidence guards, leaving-seat-wins/revive
- [x] 5. delivery: newest-op-per-key, cursor, deferred, never sent back; target-unknown bootstrap
- [x] 6. target projection (one scope, create/rename/order/move/delete/ungroup, unowned keys kept, sections only for order/delete)
- [x] 7. three-way upload (staged scope + wire_base of pre-op scope + sidebarSections), pending-marker/base write, existing-pending skip, 99,000 base limit
- [x] 8. stage eligibility, commit order (group state first, then pin state), report/dry-run text, summary counts
- [x] 9. confirmation at verify (disputed / elsewhere / H2 / gconfirmed), additive read of unconfirmed baseline, lineage (gobserved)
- [x] 10. --forget / --reset group parts
- [x] 11. rotator (code + PS test done; README + example done below): `sidebarGroups` from rotator.local.json -> `--groups`, ack of both state files for marker replacement, example json, README
- [x] 12. journey-sidebar-groups.ps1
- [~] 13. tests (test-sidebar-sync.py cases per rule + rotator-side test), all existing suites green
- [ ] 14. DONE section

## Log
(updated as work proceeds)

- 14:20-14:55 EST: engine written (sidebar-sync.py groups block), probe imports wire_base; first journey tests pass (create/move, rename, order, delete, ungroup); WIP commits 7b0326a + next pushed.
- Rotator: Get-SidebarGroupsOn / Test-DepAcknowledged / --groups passthrough / note text; windows/test-sidebar-groups-rotator.ps1 passes.
- Test run notes: use `py -3 -X utf8 -I` (isolated mode ignores PYTHONIOENCODING; one existing test name has a non-cp1255 char). The whole test-sidebar-sync.py takes ~10+ min at idle priority. `--groups-only` runs just the group tests.
- Open: README section, journey-sidebar-groups.ps1, batch-3 tests unrun at time of writing, full-suite + other suites, DONE section.

- 14:59-15:10 EST: HEAD 72474c1 pushed. --groups-only: 73 checks pass. Journey script + rotator + rotator-test parse clean. Real-seat READ-ONLY dry run (`--dry-run --groups --target D --leaving C`) works: reads F and C additively (baseline missing = bootstrap), reports 4 groups "zz3 ..." from seat F (leftovers of the owner's earlier probe) and 2 moves. Full suites started detached at idle priority, outputs in C:\Dev\Temp\wt-ad-groups10-out\ (full-sync, sandbox, probe, history ps1s, groups-rotator, relaunch; done.txt when all finished).
