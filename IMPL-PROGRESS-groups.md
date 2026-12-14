# IMPL-PROGRESS-groups.md (agent-dashboard #10 PR 2: sidebar GROUPS sync)

Plan (spec): C:\Dev\hameishiv-wiki\wiki\handoffs\sidebar-sync-issue10-groups-plan-20261213.md (v8, wiki 4e8818c11)
Repo EliePoltorak/agent-dashboard, worktree C:\Dev\Temp\wt-ad-groups10, branch `fix/sidebar-groups-sync-10`, start HEAD 43f6419.
Implementer: Sonnet 5.5 (started 2026-12-14 ~14:15 EST). No PR, no merge. Tests only in sandboxes under C:\Dev\Temp with --root.

## Steps (status: [ ] todo, [~] in progress, [x] done)
- [ ] 1. wire_base: move from windows/sidebar-group-probe.py into the sync module (probe imports it); fixture test pins the key list
- [ ] 2. group state file `.sidebar-groups-state.json` (load/save, edit log, cursor, deferred, gdeps, gids, names, dead); `--groups` flag
- [ ] 3. read dframe-store from a seat stash (sidebar_ldb read), group read model per scope (groups, assignments, order, sections)
- [ ] 4. baseline gains groups/assign/gscope/gconfirmed; departure diff -> ops (create/rename/move/order/delete/ungroup), identity rule, no-evidence guards, leaving-seat-wins/revive
- [ ] 5. delivery: newest-op-per-key, cursor, deferred, never sent back; target-unknown bootstrap
- [ ] 6. target projection (one scope, create/rename/order/move/delete/ungroup, unowned keys kept, sections only for order/delete)
- [ ] 7. three-way upload (staged scope + wire_base of pre-op scope + sidebarSections), pending-marker/base write, existing-pending skip, 99,000 base limit
- [ ] 8. stage eligibility, commit order (group state first, then pin state), report/dry-run text, summary counts
- [ ] 9. confirmation at verify (disputed / elsewhere / H2 / gconfirmed), additive read of unconfirmed baseline, lineage (gobserved)
- [ ] 10. --forget / --reset group parts
- [ ] 11. rotator: `sidebarGroups` from rotator.local.json -> `--groups`, ack of both state files for marker replacement, example json, README
- [ ] 12. journey-sidebar-groups.ps1
- [ ] 13. tests (test-sidebar-sync.py cases per rule + rotator-side test), all existing suites green
- [ ] 14. DONE section

## Log
(updated as work proceeds)
