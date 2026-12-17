const assert = require('assert');
const { quotaTabs, quotaProject, quotaWeight, quotaMeasure, quotaFragment, quotaSuggest, quotaSeat, quotaInUse, quotaShare, quotaPointShare, quotaLevel, quotaIn, quotaBankedCell, quotaBankedTotal, quotaBankedChip, QUOTA_RESET_KINDS, QUOTA_SWITCH, quotaSwitchAsks, quotaSwitchBtn, quotaSwitchBtns, quotaBestBtn } = require('./usage-sim.js');
const now = 1000000, far = now + 30 * 86400, W = 7 * 86400;

// two seats at 50% used, far resets, 50 %/h: 100% left, drains empty after 2 h
{
  const r = quotaProject([{ used: 0.5, reset: far, period: W }, { used: 0.5, reset: far, period: W }], 50, now);
  assert.strictEqual(r.pts[0][0], now);
  assert.strictEqual(r.pts[0][1], 100);
  assert.strictEqual(r.empty, now + 7200);
}
// capped seat resetting in 1 h, rate 0: refills at now+3600, never empty
{
  const r = quotaProject([{ used: 1, reset: now + 3600, period: W }], 0, now);
  assert.strictEqual(r.empty, null);
  assert.strictEqual(r.pts.find(p => p[0] === now + 3000)[1], 0);
  assert.strictEqual(r.pts.find(p => p[0] === now + 3600)[1], 100);
}
// soonest reset drains first: seat A resets in 1 h, B far. After 1 h at 100 %/h (=1 seat/h) A is empty and refills,
// B untouched, so the pool is 200 at the reset step.
{
  const r = quotaProject([{ used: 0, reset: far, period: W }, { used: 0, reset: now + 3600, period: W }], 100, now);
  assert.strictEqual(r.pts.find(p => p[0] === now + 3600)[1], 200);
  // and the far seat was not touched before then: left never below 100 in the first hour
  assert.ok(r.pts.filter(p => p[0] <= now + 3600).every(p => p[1] >= 100));
}
// a reset already in the past rolls forward: period 1 day, reset 2.5 days ago -> next is 0.5 day ahead, used kept
{
  const r = quotaProject([{ used: 0.4, reset: now - 2.5 * 86400, period: 86400 }], 0, now);
  assert.strictEqual(r.pts[0][1], 60);
  assert.strictEqual(r.pts.find(p => p[0] === now + 43200)[1], 100);
}
// the pool runs out between steps, just before a reset refills it: the first depletion is still reported (95 % used, 60 %/h -> empty after 5 min;
// the reset at 10 min would hide it if depletion were only checked at step starts)
{
  const r = quotaProject([{ used: 0.95, reset: now + 600, period: W }], 60, now, 3600);
  assert.strictEqual(r.empty, now + 300);
  // ... and a reset that comes first (2 min, before the 5-min run-out) refills it: no run-out within the hour
  assert.strictEqual(quotaProject([{ used: 0.95, reset: now + 120, period: W }], 60, now, 3600).empty, null);
}
// null reset drains last and a missing period does not hang
{
  const r = quotaProject([{ used: 0, reset: null, period: 0 }], 100, now, 7200);
  assert.strictEqual(r.empty, now + 3600);
}
// typical-day profile: a 24-array is read by the local hour of each step. Seats and a profile that drains only in local hour 0.
{
  const mid = new Date(2026, 0, 5, 0, 0, 0).getTime() / 1000;      // a local midnight, so the test holds in any timezone
  const prof = Array(24).fill(0); prof[0] = 100;
  const two = () => [{ used: 0, reset: mid + 30 * 86400, period: W }, { used: 0, reset: mid + 30 * 86400, period: W }];
  let r = quotaProject(two(), prof, mid, 5 * 3600);
  assert.strictEqual(r.pts.find(p => p[0] === mid + 3600)[1], 100);       // one seat's worth drained in hour 0, then nothing
  assert.strictEqual(r.pts[r.pts.length - 1][1], 100);
  assert.strictEqual(r.empty, null);
  r = quotaProject(two(), Array(24).fill(50), mid, 5 * 3600);                // flat array == the number 50
  assert.strictEqual(r.empty, mid + 14400);       // 200 % pool at 50 %/h
  assert.deepStrictEqual(r.pts, quotaProject(two(), 50, mid, 5 * 3600).pts);
  assert.strictEqual(quotaProject(two(), Array(24).fill(0), mid, 3600).empty, null);
  // the array drains hour by hour: 100 %/h in hour 0 and 50 %/h in hour 1 -> 1 seat + 0.5 seat gone by the end of hour 1
  const p2 = Array(24).fill(0); p2[0] = 100; p2[1] = 50;
  assert.strictEqual(quotaProject(two(), p2, mid, 7200).pts.find(p => p[0] === mid + 7200)[1], 50);
}
// a step that crosses a local-hour boundary takes each part's own hour rate: from 12:59 with 5 % left, 60 %/h in hour 12 and 0 in hour 13 is 1 % used by 13:09, not run-out at 13:04
{
  const t0 = new Date(2026, 0, 5, 12, 59, 0).getTime() / 1000;     // a local 12:59, so the test holds in any timezone
  const prof = Array(24).fill(0); prof[12] = 60;
  let r = quotaProject([{ used: 0.95, reset: t0 + 600, period: W }], prof, t0, 3600);      // reset at 13:09
  assert.strictEqual(r.empty, null);
  r = quotaProject([{ used: 0.95, reset: t0 + 30 * 86400, period: W }], prof, t0, 1200);
  assert.strictEqual(r.empty, null);
  assert.ok(Math.abs(r.pts.find(p => p[0] === t0 + 600)[1] - 4) < 1e-9);                   // 5 % - 1 % (the one minute left in hour 12)
  assert.strictEqual(quotaProject([{ used: 0.95, reset: t0 + 30 * 86400, period: W }], 60, t0, 1200).empty, t0 + 300);      // a scalar rate is unaffected: still 60 %/h over the whole step
}
// weighted pool: a x5 seat B and a regular seat A, far resets. Pool 600; 100 %/h is one regular seat an hour, so it is empty after 6 h
{
  const two = () => [{ used: 0, reset: far, period: W }, { used: 0, reset: far, period: W, w: 5 }];
  let r = quotaProject(two(), 100, now);
  assert.strictEqual(r.pts[0][1], 600);
  assert.strictEqual(r.pts.find(p => p[0] === now + 3600)[1], 500);
  assert.strictEqual(r.empty, now + 6 * 3600);
  // used fractions are of each seat's own capacity: A half used, B 10 % used -> (0.5 + 5 x 0.9) x 100
  assert.strictEqual(quotaProject([{ used: 0.5, reset: far, period: W }, { used: 0.1, reset: far, period: W, w: 5 }], 0, now).pts[0][1], 500);
  // soonest reset drains first and a seat empties when its weighted capacity is used: B (x5) resets in 30 min, 600 %/h = a regular seat per 10 min
  r = quotaProject([{ used: 0, reset: far, period: W }, { used: 0, reset: now + 1800, period: W, w: 5 }], 600, now, 3600);
  assert.deepStrictEqual([600, 1200, 1800, 2400].map(d => r.pts.find(p => p[0] === now + d)[1]), [500, 400, 600, 500]);
  // weight 0 holds nothing; a missing w is 1 (the same points as an explicit 1)
  assert.strictEqual(quotaProject([{ used: 0.5, reset: far, period: W, w: 0 }], 100, now).pts[0][1], 0);
  assert.deepStrictEqual(quotaProject([{ used: 0.3, reset: far, period: W }], 50, now).pts, quotaProject([{ used: 0.3, reset: far, period: W, w: 1 }], 50, now).pts);
  // quotaShare of a weighted pool: 500 of a 600 cap
  assert.strictEqual(Math.round(quotaShare(500, 600)), 83);
}
// weight badge: neutral pill with a title saying where the weight came from; none at weight 1
{
  const esc = s => String(s).replace(/</g, '&lt;');
  assert.strictEqual(quotaWeight({ label: 'B' }, esc), '');
  assert.strictEqual(quotaWeight({ label: 'B', w: 1 }, esc), '');
  const t5 = 'Counts as 5 regular seats (from seatWeights)';
  assert.strictEqual(quotaWeight({ label: 'B', w: 5, wsrc: 'seatWeights' }, esc), `<span class="bdg wt" role="img" title="${t5}" aria-label="${t5}">×5</span>`);
  assert.ok(quotaWeight({ w: 5, wsrc: 'plan Pro' }, esc).includes('title="Counts as 5 regular seats (from plan Pro)"'));
  assert.ok(quotaWeight({ w: 0.5 }, esc).includes('×0.5') && quotaWeight({ w: 0.5 }, esc).includes('Counts as 0.5 regular seats'));
  assert.ok(quotaWeight({ w: 0, wsrc: 'seatWeights' }, esc).includes('Left out of the pooled numbers (from seatWeights)'));
  assert.strictEqual(quotaSeat({ label: 'B', w: 5, wsrc: 'seatWeights', badges: ['App'] }, false, esc), 'B' + quotaWeight({ w: 5, wsrc: 'seatWeights' }, esc) + '<span class="bdg app" role="img" title="Desktop app is on this seat" aria-label="Desktop app is on this seat">App</span>');
}
// measured ratio (Codex): nothing without a ratio; "not enough data" without x; amber when it is more than 30 % off the weight (a ratio of the two, either way)
{
  const esc = s => String(s).replace(/</g, '&lt;');
  assert.strictEqual(quotaMeasure({ label: 'A' }, esc), '');
  assert.strictEqual(quotaMeasure({ label: 'A', ratio: { n: 3 } }, esc), `<small class="ms" title="Needs 5 token measurements on this seat's current plan; 3 so far">Measured: not enough data</small>`);
  const line = a => quotaMeasure(a, esc);
  assert.ok(line({ w: 5, ratio: { x: 4.6, n: 12 } }).includes('>Measured ≈ ×4.6 (12 samples)</small>'));
  assert.ok(!line({ w: 5, ratio: { x: 4.6, n: 12 } }).includes('warn'));                   // 5 / 4.6 = 1.09
  assert.ok(!line({ ratio: { x: 1.29, n: 6 } }).includes('warn'));                          // weight 1: 1.29 is within 30 %
  assert.ok(line({ ratio: { x: 1.31, n: 6 } }).includes('class="ms warn"'));
  assert.ok(line({ ratio: { x: 0.76, n: 6 } }).includes('class="ms warn"'));                // 1 / 0.76 = 1.32: below the weight counts too
  assert.ok(!line({ ratio: { x: 0.78, n: 6 } }).includes('warn'));
  const off = line({ w: 5, wsrc: 'seatWeights', ratio: { x: 2.9, n: 14 } });
  assert.ok(off.includes('class="ms warn"') && off.includes('differs from the configured weight (×5) by more than 30 %') && off.includes('×2.9 (14 samples)'));
  assert.ok(!line({ w: 0, ratio: { x: 3, n: 9 } }).includes('warn'));                       // weight 0: nothing to compare
  assert.ok(line({ ratio: { x: 1, n: 8 } }).includes('×1 (8 samples)'));
  // too quiet for 21 days: the samples' age shows (same month: "Nov 1–3"; across months: "Oct 30 – Nov 2"; one day: "Nov 1"), and the tip says all samples were used
  const at = (y, m, d) => new Date(y, m - 1, d, 12).getTime() / 1000, wide = (f, t) => line({ ratio: { x: 2.9, n: 8, wide: true, from: f, to: t } });
  assert.ok(wide(at(2026, 11, 1), at(2026, 11, 3)).includes('>Measured ≈ ×2.9 (8 samples, Nov 1–3)</small>') && wide(at(2026, 11, 1), at(2026, 11, 3)).includes('over all this seat'));
  assert.ok(wide(at(2026, 10, 30), at(2026, 11, 2)).includes('(8 samples, Oct 30 – Nov 2)') && wide(at(2026, 11, 1), at(2026, 11, 1)).includes('(8 samples, Nov 1)'));
  assert.ok(!line({ ratio: { x: 2.9, n: 8 } }).includes('Nov') && line({ ratio: { x: 2.9, n: 8 } }).includes('over the last 21 days'));
  // under the seat name: email, then plan (underscores read as spaces), then the measured line
  assert.strictEqual(quotaSeat({ label: 'B', email: 'b@x.org', plan: 'self_serve_business_prolite', ratio: { n: 0 } }, true, esc),
    'B<small>b@x.org</small><small class="pl">Plan: self serve business prolite</small>' + quotaMeasure({ ratio: { n: 0 } }, esc));
}
// suggested weight (Codex): nothing without a suggestion; the line with the sample count and the copy button; the copied fragment is valid JSON once braced
{
  const esc = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
  assert.strictEqual(quotaSuggest({ label: 'B' }, esc), '');
  const b = { label: 'B', suggest: { w: 3, n: 24 } };
  assert.strictEqual(quotaFragment(b), '"seatWeights": {"codex": {"B": 3}}');
  assert.deepStrictEqual(JSON.parse('{' + quotaFragment(b) + '}'), { seatWeights: { codex: { B: 3 } } });
  assert.strictEqual(quotaFragment({ label: 'C', suggest: { w: 1.5, n: 30 } }), '"seatWeights": {"codex": {"C": 1.5}}');
  assert.strictEqual(quotaSuggest(b, esc), '<small class="sg">Suggested weight ×3 (24 samples) <button class="cp" data-a="copyw" data-v="&quot;seatWeights&quot;: {&quot;codex&quot;: {&quot;B&quot;: 3}}">Copy setting</button></small>');
  // under the seat: after the measured line, which stays as it is (amber included)
  const seat = { label: 'B', w: 1, ratio: { x: 3.1, n: 24 }, suggest: { w: 3, n: 24 } };
  assert.strictEqual(quotaSeat(seat, false, esc), 'B' + quotaMeasure(seat, esc) + quotaSuggest(seat, esc));
  assert.ok(quotaSeat(seat, false, esc).includes('class="ms warn"') && quotaSeat(seat, false, esc).indexOf('Measured') < quotaSeat(seat, false, esc).indexOf('Suggested'));
}
// seat name: the letter always, the email under it only when shown and known
{
  const esc = s => String(s).replace(/</g, '&lt;');
  assert.strictEqual(quotaSeat({ label: 'A', email: 'a@x.org' }, false, esc), 'A');
  assert.strictEqual(quotaSeat({ label: 'A', email: 'a@x.org' }, true, esc), 'A<small>a@x.org</small>');
  assert.strictEqual(quotaSeat({ label: 'B', email: null }, true, esc), 'B');
  // a provider's own single login is named by its program, or by the address when emails are shown; a seat letter is left as it is
  assert.strictEqual(quotaSeat({ label: 'antigravity', email: 'g@x.org' }, false, esc), 'Antigravity');
  assert.strictEqual(quotaSeat({ label: 'antigravity', email: 'g@x.org' }, true, esc), 'g@x.org');
  assert.strictEqual(quotaSeat({ label: 'antigravity', email: null }, true, esc), 'Antigravity');
  assert.strictEqual(quotaSeat({ label: 'kimi' }, false, esc) + quotaSeat({ label: 'grok' }, false, esc) + quotaSeat({ label: 'muse' }, false, esc), 'KimiGrokMuse');
  assert.strictEqual(quotaSeat({ label: '<', email: '<e>' }, true, esc), '&lt;<small>&lt;e></small>');
  const cli = '<span class="bdg cli" role="img" title="Claude Code CLI is on this seat" aria-label="Claude Code CLI is on this seat">CLI</span>';
  const app = '<span class="bdg app" role="img" title="Desktop app is on this seat" aria-label="Desktop app is on this seat">App</span>';
  assert.strictEqual(quotaSeat({ label: 'D', email: 'd@x.org', badges: ['CLI', 'App'] }, true, esc), 'D' + cli + app + '<small>d@x.org</small>');
  assert.strictEqual(quotaSeat({ label: 'D', badges: [] }, true, esc), 'D');
  // provider header: the same pills with the seat letter, and a title that names the seat
  const hcli = '<span class="bdg cli" role="img" title="Claude Code CLI is on seat D" aria-label="Claude Code CLI is on seat D">CLI D</span>';
  const happ = '<span class="bdg app" role="img" title="Desktop app is on seat B" aria-label="Desktop app is on seat B">App B</span>';
  assert.strictEqual(quotaInUse({ inUse: { cli: 'D', app: 'B' } }, esc), hcli + happ);
  assert.strictEqual(quotaInUse({ inUse: { app: 'B' } }, esc), happ);
  assert.strictEqual(quotaInUse({}, esc), '');
}
// banked resets: a cache with credits, one without, a count above the list
{
  const id = s => String(s), fmt = t => 'T' + t;
  assert.strictEqual(quotaIn(17 * 86400 + 23 * 3600 + 59), '17d 23h');
  assert.strictEqual(quotaIn(5 * 3600 + 12 * 60), '5h 12m');
  assert.strictEqual(quotaIn(-5), '0m');
  const two = { banked: 2, bankedList: [{ title: 'Full reset', expiresAt: now + 86400 }, { title: 'Full reset (Weekly + 5 hr)', expiresAt: now + 3600 }] };
  assert.strictEqual(quotaBankedCell(two, now, fmt, id), `2<small>Full reset · expires T${now + 86400} (in 1d 0h)</small><small>Full reset (Weekly + 5 hr) · expires T${now + 3600} (in 1h 0m)</small>`);
  assert.strictEqual(quotaBankedCell({}, now, fmt, id), '–');
  assert.strictEqual(quotaBankedCell({ bankedNote: 'Reset credits need a full Claude login (not a setup-token)' }, now, fmt, id), '<small>Reset credits need a full Claude login (not a setup-token)</small>');
  assert.strictEqual(quotaBankedCell({ banked: 0, bankedList: [] }, now, fmt, id), '0');
  assert.strictEqual(quotaBankedCell({ banked: 3, bankedList: two.bankedList }, now, fmt, id).endsWith('<small>Expiry not supplied for 1</small>'), true);
  assert.strictEqual(quotaBankedCell({ banked: 2 }, now, fmt, id), '2<small>Expiry not supplied for 2</small>');
  // Claude's: a grant holding several resets says so (and is not "missing"), one without an expiry has no expiry part, a seat read with none is empty, never read is a dash, a note says why
  assert.strictEqual(quotaBankedCell({ banked: 3, bankedAt: now, bankedList: [{ title: 'Fable reset', n: 2, expiresAt: now + 86400 }, { title: 'Reset', expiresAt: null }] }, now, fmt, id),
    `3<small>Fable reset ×2 · expires T${now + 86400} (in 1d 0h)</small><small>Reset</small>`);
  assert.strictEqual(quotaBankedCell({ bankedAt: now }, now, fmt, id), '');
  assert.strictEqual(quotaBankedCell({ bankedNote: 'sign-in needed' }, now, fmt, id), '<small>sign-in needed</small>');     // why there is no count is shown, not only in a tooltip
  assert.strictEqual(quotaBankedTotal({ accounts: [two, { banked: 1 }, {}] }), 3);
  assert.strictEqual(quotaBankedTotal({ accounts: [{}, {}] }), null);
  // the header chip: Claude's split by kind (a kind with none left out, a single kind short, a count above the lists as plain resets), Codex's one total, nothing when unreported
  const cl = accounts => ({ id: 'claude', accounts });
  assert.strictEqual(quotaBankedChip(cl([{ banked: 5, bankedList: [{ title: 'Fable reset', n: 3 }, { title: 'Full reset', n: 2 }] }])), '2 full resets · 3 Fable resets');
  assert.strictEqual(quotaBankedChip(cl([{ banked: 3, bankedList: [{ title: 'Fable reset', n: 3 }] }])), '3 Fable resets');
  assert.strictEqual(quotaBankedChip(cl([{ banked: 1, bankedList: [{ title: 'Fable reset' }] }])), '1 Fable reset');
  assert.strictEqual(quotaBankedChip(cl([{ banked: 1, bankedList: [{ title: 'Full reset' }] }, { banked: 2, bankedList: [{ title: 'Fable reset' }, { title: 'Full reset' }] }, { banked: 0, bankedList: [] }])), '2 full resets · 1 Fable reset');
  assert.strictEqual(quotaBankedChip(cl([{ banked: 4, bankedList: [{ title: 'Weekly reset' }, { title: '5-hour reset' }, { title: 'Full reset' }] }])), '1 full reset · 1 weekly reset · 1 5-hour reset · 1 reset');
  assert.strictEqual(quotaBankedChip(cl([{ banked: 2 }, { banked: 1 }])), '3 banked resets');       // counts without a credit list: the plain total
  assert.strictEqual(quotaBankedChip(cl([{ banked: 0, bankedList: [] }])), '0 banked resets');
  assert.strictEqual(quotaBankedChip(cl([{}, {}])), '');
  assert.strictEqual(quotaBankedChip({ id: 'codex', accounts: [{ banked: 2, bankedList: [{ title: 'Fable reset' }] }, { banked: 1 }] }), '3 banked resets');   // Codex's titles are its own: one total
  assert.strictEqual(quotaBankedChip({ id: 'codex', accounts: [{ banked: 1 }] }), '1 banked reset');
}
// Claude's Apply kinds: the four the server accepts (usage-history.py RESET_KINDS), the owner's wording for Fable and full, a window each
{
  assert.deepStrictEqual(Object.keys(QUOTA_RESET_KINDS), ['fable', 'full', 'weekly', 'session']);
  assert.strictEqual('Apply ' + QUOTA_RESET_KINDS.fable.noun, 'Apply Fable reset');
  assert.strictEqual('Apply ' + QUOTA_RESET_KINDS.full.noun, 'Apply full reset');
  assert.strictEqual(QUOTA_RESET_KINDS.fable.refills, "Refills your Fable allowance and gives back what Fable used of your weekly limit; it doesn't reset the whole week.");
  assert.strictEqual(QUOTA_RESET_KINDS.full.refills, 'Refills your 5-hour and weekly limits.');
  assert.deepStrictEqual(Object.values(QUOTA_RESET_KINDS).map(k => k.win), ['f', 'w', 'w', 's']);
}
// share of the whole pool: 162 of 600 -> 27 %, a pooled 3.6 %/h over 6 seats -> 0.6 %/h; a missing cap means one seat
assert.strictEqual(Math.round(quotaShare(162, 600)), 27);
assert.strictEqual(quotaShare(3.6, 600), 0.6);
assert.strictEqual(quotaShare(50, undefined), 50);
assert.strictEqual(quotaShare(600, 600), 100);
// status levels: Claude by the API's status (unknown is neutral), the others by the displayed percentage
{
  assert.deepStrictEqual(['allowed', 'allowed_warning', 'rejected', undefined, 'odd'].map(stat => quotaLevel('claude', { used: 0.99, stat })), ['ok', 'warn', 'bad', '', '']);
  assert.deepStrictEqual([0, 0.84, 0.845, 0.85, 0.994, 0.995, 1].map(used => quotaLevel('codex', { used })), ['ok', 'ok', 'warn', 'warn', 'warn', 'bad', 'bad']);
  assert.strictEqual(quotaLevel('grok', { used: 1 }), 'bad');
  assert.strictEqual(quotaLevel('gemini', { used: 0.9 }), 'warn');
  assert.strictEqual(quotaLevel('gemini', { used: null }), '');
}
// switch buttons: the server's roles per seat, the header button only with p.best, one click only for the Claude CLI ones, all disabled while busy
{
  const e = s => String(s).replace(/"/g, '&quot;');
  const cl = { id: 'claude', best: true }, cx = { id: 'codex' };
  assert.strictEqual(quotaSwitchBtns(cl, { label: 'B', switch: ['cli', 'app'] }, false, e),
    '<button class="sw" data-a="sw" data-p="claude" data-r="cli" data-v="B" title="Switch the Claude CLI to this seat">Use for CLI</button>' +
    '<button class="sw" data-a="sw" data-p="claude" data-r="app" data-v="B" title="Switch the Claude desktop app to this seat">Use for app</button>');
  assert.strictEqual(quotaSwitchBtns(cl, { label: 'B' }, false, e), '');
  assert.strictEqual(quotaSwitchBtns(cx, { label: 'A', switch: ['both', 'cli'] }, true, e),
    '<button class="sw" data-a="sw" data-p="codex" data-r="both" data-v="A" title="Another action is running" disabled>Use for CLI + app</button>');   // an unknown role draws nothing
  assert.strictEqual(quotaBestBtn(cl, false, e), '<button class="sw" data-a="sw" data-p="claude" data-r="best" title="Switch the Claude CLI to the seat with the most headroom">Best seat</button>');
  assert.strictEqual(quotaBestBtn(cx, false, e), '');
  assert.ok(quotaBestBtn({ id: 'codex', best: true }, false, e).includes('>Next seat<'));
  assert.strictEqual(quotaSwitchBtn('grok', 'best', '', false, e), '');
  assert.deepStrictEqual([['claude', 'cli'], ['claude', 'best'], ['claude', 'app'], ['codex', 'both'], ['codex', 'best']].map(([p, r]) => quotaSwitchAsks(p, r)), [false, false, true, true, true]);
  assert.deepStrictEqual(Object.keys(QUOTA_SWITCH.claude), ['cli', 'app', 'best']);
}
// a provider with no pooled chart (every seat weighted 0) still gets its accounts table, and says why there is no chart
{
  const { quotaNoPool } = require('./usage-sim.js');
  assert.strictEqual(quotaNoPool({ accounts: [{ w: 0 }, { w: 0 }] }), 'No seats counted in the pool (all weights are 0).');
  assert.strictEqual(quotaNoPool({ accounts: [{ w: 0 }, {}] }), '');
  assert.strictEqual(quotaNoPool({ accounts: [] }), '');
  const tpl = require('fs').readFileSync(require('path').join(__dirname, 'usage-dashboard.template.html'), 'utf8');
  const src = tpl.slice(tpl.indexOf('function panel(p, W) {'), tpl.indexOf('\nfunction render('));
  const nsrc = tpl.slice(tpl.indexOf('const nacc = '), tpl.indexOf('\n', tpl.indexOf('const nacc = ')));
  const nacc = new Function(nsrc + '\nreturn nacc;')();
  const deps = { nacc, ui: { lim: {} }, D: { app: true }, esc: s => String(s), sh: x => x, quotaBankedChip: () => '', quotaInUse: () => '', quotaBestBtn: () => '',
    swBusy: () => false, rateFor: () => ({}), seatsTxt: () => '', fr: x => x, chart: () => '', nm: a => a.label, accounts: () => '<ACCOUNTS>', quotaNoPool };
  const panel = new Function(...Object.keys(deps), src + '\nreturn panel;')(...Object.values(deps));
  const zero = panel({ id: 'claude', name: 'Claude', total: 2, limits: [], accounts: [{ label: 'A', w: 0, note: '' }, { label: 'B', w: 0, note: '' }] }, 600);
  assert.ok(zero.includes('<ACCOUNTS>') && zero.includes('No seats counted in the pool (all weights are 0).') && !zero.includes('No usage data yet.'), zero);
  // a signed-out program (Kimi, Muse) is 0 accounts, not its placeholder row; a blob without `signed` falls back to total
  assert.strictEqual(nacc({ total: 1, signed: 0 }), 0);
  assert.strictEqual(nacc({ total: 3, signed: 2 }), 2);
  assert.strictEqual(nacc({ total: 3 }), 3);
  assert.ok(panel({ id: 'kimi', name: 'Kimi', total: 1, signed: 0, limits: [], accounts: [{ label: 'kimi', note: 'x' }] }, 600).includes('0 accounts'));
  assert.ok(panel({ id: 'grok', name: 'xAI', total: 1, signed: 1, limits: [], accounts: [{ label: 'grok', note: '' }] }, 600).includes('1 account<'));
  const none = panel({ id: 'grok', name: 'xAI', total: 1, limits: [], accounts: [{ label: 'grok', note: '' }] }, 600);
  assert.ok(none.includes('<ACCOUNTS>') && none.includes('No usage data yet.'), none);
}
// a Codex seat whose last reset is unconfirmed shows that instead of Apply reset, so a retry cannot mint a second claim
{
  const tpl = require('fs').readFileSync(require('path').join(__dirname, 'usage-dashboard.template.html'), 'utf8');
  const src = tpl.slice(tpl.indexOf('const resetBtn = '), tpl.indexOf('\nfunction accounts('));
  const resetBtn = new Function('D', 'esc', 'QUOTA_RESET_KINDS', src + '\nreturn resetBtn;')({ app: true }, s => String(s), QUOTA_RESET_KINDS);
  const cx = { id: 'codex', canReset: true };
  assert.ok(resetBtn(cx, { label: 'A', banked: 2 }).includes('>Apply reset</button>'));
  assert.strictEqual(resetBtn(cx, { label: 'A', banked: 2, resetPending: true }),
    '<small class="muted">Last reset unconfirmed</small><button class="rs" data-a="rsclear" data-v="A">Clear</button>');
  // a reset the script confirmed whose reading has not arrived yet: Apply stays off, and the cell says the reset was applied, not "unconfirmed"
  const awaitB = resetBtn(cx, { label: 'A', banked: 2, resetPending: true, resetAwait: true });
  assert.ok(awaitB.includes('Reset applied; waiting for a new reading') && !awaitB.includes('unconfirmed') && !awaitB.includes('>Apply reset<') && awaitB.includes('data-a="rsclear"'), awaitB);
  // through accounts(): the reset column stays when nothing is banked anywhere but a seat has a pending claim or an unconfirmed reset
  const tblSrc = tpl.slice(tpl.indexOf('const resetBtn = '), tpl.indexOf('\nfunction panel('));
  const accounts = new Function('D', 'esc', 'QUOTA_RESET_KINDS', 'quotaBankedTotal', 'quotaBankedCell', 'quotaLevel', 'quotaSwitchBtns', 'swBusy', 'nm', 'bkTitle',
    'readAge', 'ago', 'fmtRS', 'closed', 'fmtDT', tblSrc + '\nreturn accounts;')({ app: true, now: 1000 }, s => String(s), QUOTA_RESET_KINDS, quotaBankedTotal, () => '–',
    () => '', () => '', () => false, a => a.label, () => '', () => '', String, String, {}, String);
  const clT = accounts({ id: 'claude', canReset: true, limits: [], accounts: [{ label: 'A', windows: [], resets: [{ kind: 'full', pending: true }] }] });
  assert.ok(clT.includes('<th>Banked resets</th>') && clT.includes('>Resend pending full reset</button>'), clT);
  const cxT = accounts({ id: 'codex', canReset: true, limits: [], accounts: [{ label: 'B', windows: [], banked: 0, resetPending: true }] });
  assert.ok(cxT.includes('Last reset unconfirmed') && cxT.includes('data-a="rsclear"'), cxT);
  assert.ok(!accounts({ id: 'codex', canReset: true, limits: [], accounts: [{ label: 'B', windows: [] }] }).includes('Banked resets'));
  // setup-token-only Claude seats have no count but a note saying why: the column (and that explanation) stays
  const noteT = accounts({ id: 'claude', canReset: true, limits: [], accounts: [{ label: 'A', windows: [], bankedNote: 'Reset credits need a full Claude login' }] });
  assert.ok(noteT.includes('<th>Banked resets</th>'), noteT);
  // the hand clear asks first, with Cancel as the default
  const clrSrc = tpl.slice(tpl.indexOf('let rs = null;'), tpl.indexOf('\nfunction toast('));
  const dlg = { innerHTML: '', opened: 0, showModal() { this.opened++; } };
  const fns = new Function('D', '$', 'esc', 'ui', 'fmtDT', 'quotaIn', 'QUOTA_RESET_KINDS', clrSrc + '\nreturn { openClear, st: () => rs };')(
    { now: 1, providers: [{ id: 'codex', accounts: [{ label: 'B', resetPending: true, resetPendingId: 'm-1' }, { label: 'C' }, { label: 'L', resetPending: true, resetPendingId: '' }] }] }, () => dlg, s => String(s), {}, String, String, QUOTA_RESET_KINDS);
  fns.openClear('C');                                                           // a Codex seat with no unconfirmed mark in view: nothing to clear, nothing opens
  assert.ok(dlg.opened === 0 && fns.st() === null);
  fns.openClear('B');
  assert.ok(dlg.opened === 1 && dlg.innerHTML.includes('Only clear this after codex-usage shows the reset was not used. Clearing lets you apply a reset on this seat again.')
    && /<button data-a="rscancel" autofocus>Cancel<\/button><button class="primary" data-a="rsgo">Clear<\/button>/.test(dlg.innerHTML) && fns.st().clear === true, dlg.innerHTML);
  assert.strictEqual(fns.st().rid, 'm-1');                                      // the Codex Clear names the mark the page showed
  assert.ok(/rs\.clear \? \(cl \? '\/api\/claude-reset-clear' : '\/api\/codex-reset-clear'\)/.test(tpl) && /a === 'rsclear'\) return openClear\(v, el\.dataset\.p, el\.dataset\.k\)/.test(tpl));
}
// a Claude seat+kind with a pending (unsettled) claim is offered as a resend, even with no credit of that kind listed, and its dialog says so
{
  const tpl = require('fs').readFileSync(require('path').join(__dirname, 'usage-dashboard.template.html'), 'utf8');
  const btnSrc = tpl.slice(tpl.indexOf('const resetBtn = '), tpl.indexOf('\nfunction accounts('));
  const resetBtn = new Function('D', 'esc', 'QUOTA_RESET_KINDS', btnSrc + '\nreturn resetBtn;')({ app: true }, s => String(s), QUOTA_RESET_KINDS);
  const cl = { id: 'claude', canReset: true };
  // a pending claim that never settles can be cleared by hand: a Clear beside its Resend, and none beside a plain Apply
  assert.strictEqual(resetBtn(cl, { label: 'A', resets: [{ kind: 'full', pending: true }] }),
    '<button class="rs" data-a="reset" data-p="claude" data-v="A" data-k="full">Resend pending full reset</button>' +
    '<button class="rs" data-a="rsclear" data-p="claude" data-v="A" data-k="full">Clear</button>');
  assert.ok(resetBtn(cl, { label: 'A', resets: [{ kind: 'full', left: 1, endsAt: null }] }).includes('>Apply full reset<'));
  assert.ok(!resetBtn(cl, { label: 'A', resets: [{ kind: 'full', left: 1, endsAt: null }] }).includes('rsclear'));
  const dlgSrc = tpl.slice(tpl.indexOf('let rs = null;'), tpl.indexOf('\nfunction toast('));
  const dlg = { innerHTML: '', opened: 0, showModal() { this.opened++; } };
  const D = { now: 1000, providers: [{ id: 'claude', accounts: [{ label: 'A', windows: [], resets: [{ kind: 'full', pending: true }] }] },
    { id: 'codex', accounts: [{ label: 'A', windows: [], resetPending: true, resetPendingId: 'cx-9' }, { label: 'L', windows: [], resetPending: true }] }] };
  const openReset = new Function('D', '$', 'esc', 'ui', 'fmtDT', 'quotaIn', 'QUOTA_RESET_KINDS', dlgSrc + '\nreturn openReset;')(
    D, () => dlg, s => String(s), { emails: false }, String, String, QUOTA_RESET_KINDS);
  openReset('claude', 'A', 'full');
  assert.ok(dlg.opened === 1 && dlg.innerHTML.includes('Resend the pending full reset to seat A?') && dlg.innerHTML.includes('>Resend full reset</button>')
    && dlg.innerHTML.includes('cannot use a second reset') && !dlg.innerHTML.includes("can't be undone"), dlg.innerHTML);
  // confirming a resend names its claim (resend + request id), so a claim settled meanwhile is refused rather than replaced by a new one
  const doSrc = tpl.slice(tpl.indexOf('async function doReset() {'), tpl.indexOf('\n// The rotator actions'));
  D.providers[0].accounts[0].resets = [{ kind: 'full', pending: true, rid: 'r-1' }, { kind: 'fable', left: 1, endsAt: null }];
  const sent = [], dlg2 = Object.assign(dlg, { close() {}, querySelector: () => ({}), querySelectorAll: () => [] });
  const pair = new Function('D', '$', 'esc', 'ui', 'fmtDT', 'quotaIn', 'QUOTA_RESET_KINDS', 'fetch', 'toast', 'loadData',
    dlgSrc + '\n' + doSrc + '\nreturn { openReset, openClear, doReset };')(D, () => dlg2, s => String(s), { emails: false }, String, String, QUOTA_RESET_KINDS,
    async (u, o) => { sent.push([u, JSON.parse(o.body)]); return { status: 200, json: async () => ({ outcome: 'ok', text: 'x' }) }; }, () => {}, () => {});
  (async () => {
    pair.openReset('claude', 'A', 'full'); await pair.doReset();
    pair.openReset('claude', 'A', 'fable'); await pair.doReset();
    assert.deepStrictEqual(sent, [['/api/claude-reset', { seat: 'A', kind: 'full', resend: true, requestId: 'r-1' }], ['/api/claude-reset', { seat: 'A', kind: 'fable' }]]);
    // the hand clear of a pending Claude claim asks first (Cancel is the default), then names the claim the page showed (its request id), so a claim replaced meanwhile is refused
    pair.openClear('A', 'claude', 'full');
    assert.ok(dlg2.innerHTML.includes('Clear the pending full reset on seat A?') && /<button data-a="rscancel" autofocus>Cancel<\/button><button class="primary" data-a="rsgo">Clear<\/button>/.test(dlg2.innerHTML), dlg2.innerHTML);
    await pair.doReset();
    assert.deepStrictEqual(sent[2], ['/api/claude-reset-clear', { seat: 'A', kind: 'full', requestId: 'r-1' }]);
    assert.strictEqual(sent.length, 3);
    // the Codex Clear names the unconfirmed mark the page showed too (a mark from before ids existed sends the empty id), so a mark replaced meanwhile is refused, not dropped
    pair.openClear('A', 'codex');
    await pair.doReset();
    pair.openClear('L', 'codex');
    await pair.doReset();
    assert.deepStrictEqual(sent.slice(3), [['/api/codex-reset-clear', { seat: 'A', requestId: 'cx-9' }], ['/api/codex-reset-clear', { seat: 'L', requestId: '' }]]);
    sent.length = 3;
    const opened = dlg2.opened;
    pair.openClear('A', 'claude', 'nonsense');                                    // an unknown kind opens nothing
    pair.openClear('A', 'claude', 'fable');                                       // a kind with no pending claim in view opens nothing: there is no claim to name
    assert.strictEqual(dlg2.opened, opened);                                      // no dialog was shown ...
    await pair.doReset();                                                         // ... so there is nothing to confirm: a confirm click sends nothing
    assert.strictEqual(sent.length, 3);
  })().catch(e => { console.error(e); process.exit(1); });
}
// an unreadable provider cache (D.pcacheError): a banner with the server's message, and no Apply / Resend / Clear anywhere while it is set; a 500 answer's text reaches the toast
{
  const tpl = require('fs').readFileSync(require('path').join(__dirname, 'usage-dashboard.template.html'), 'utf8');
  const esc = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;');
  const bannerSrc = tpl.slice(tpl.indexOf('function pcacheShow('), tpl.indexOf('function driftRow('));
  const pcacheShow = new Function(bannerSrc + '\nreturn pcacheShow;')();
  assert.ok(tpl.includes('<div id="guardwarn" class="pcerr" role="status" hidden></div>') &&
    tpl.indexOf('id="guardwarn"') < tpl.indexOf('<main id="app">'), 'guard status persists outside #app');
  assert.ok(tpl.includes("pcacheShow(document.getElementById('guardwarn'), D.guardWarning);"), 'the guard uses its own non-repeating banner');
  assert.ok(/<div id="pcerr" class="pcerr" role="alert" hidden><\/div>\r?\n<main id="app"><\/main>/.test(tpl), 'the banner sits outside #app');
  assert.ok(tpl.includes("pcacheShow(document.getElementById('pcerr'), D.pcacheError);") && !tpl.includes('pcacheBanner('), 'render() only sets the banner, never rebuilds it');
  // the alert's text changes only when the message does, so an unchanged message is not read out again on every render; textContent, never markup
  const el = { dataset: {}, textContent: '', hidden: true, sets: 0 };
  const wrap = new Proxy(el, { set(o, k, v) { if (k === 'textContent') o.sets++; o[k] = v; return true; } });
  pcacheShow(wrap, 'usage-cache.json <b> cannot be read.');
  assert.ok(el.textContent === 'usage-cache.json <b> cannot be read.' && el.hidden === false && el.sets === 1);
  pcacheShow(wrap, 'usage-cache.json <b> cannot be read.'); assert.strictEqual(el.sets, 1);            // same message: untouched, so not announced again
  pcacheShow(wrap, 'm2'); assert.ok(el.textContent === 'm2' && el.sets === 2);                       // a new message is set (and announced) once
  pcacheShow(wrap, ''); assert.ok(el.hidden === true && el.textContent === '');                        // gone: hidden
  pcacheShow(null, 'x');                                                                             // no element: nothing to do
  const btnSrc = tpl.slice(tpl.indexOf('const resetBtn = '), tpl.indexOf('\nfunction accounts('));
  const mk = D => new Function('D', 'esc', 'QUOTA_RESET_KINDS', btnSrc + '\nreturn resetBtn;')(D, s => String(s), QUOTA_RESET_KINDS);
  const cl = { id: 'claude', canReset: true }, cx = { id: 'codex', canReset: true };
  const acc = { label: 'A', banked: 2, resetPending: true, resets: [{ kind: 'full', pending: true, rid: 'r' }, { kind: 'fable', left: 1, endsAt: null }] };
  assert.ok(mk({ app: true })(cl, acc).includes('Resend pending') && mk({ app: true })(cx, acc).includes('rsclear'));      // without the error: the buttons are there
  assert.strictEqual(mk({ app: true, pcacheError: 'x' })(cl, acc), '');
  assert.strictEqual(mk({ app: true, pcacheError: 'x' })(cx, acc), '');
  // the dialogs do not open either (a stale button, or a click already in flight)
  const dlgSrc = tpl.slice(tpl.indexOf('let rs = null;'), tpl.indexOf('\nfunction toast('));
  const dlg = { innerHTML: '', opened: 0, showModal() { this.opened++; } };
  const D = { now: 1000, pcacheError: 'x', providers: [{ id: 'claude', accounts: [{ label: 'A', windows: [], resets: [{ kind: 'full', pending: true, rid: 'r' }] }] }] };
  const f = new Function('D', '$', 'esc', 'ui', 'fmtDT', 'quotaIn', 'QUOTA_RESET_KINDS', dlgSrc + '\nreturn { openReset, openClear };')(D, () => dlg, s => String(s), {}, String, String, QUOTA_RESET_KINDS);
  f.openReset('claude', 'A', 'full'); f.openClear('A', 'claude', 'full');
  assert.strictEqual(dlg.opened, 0);
  delete D.pcacheError;
  f.openClear('A', 'claude', 'full');
  assert.strictEqual(dlg.opened, 1);
  // the server's 500 body (the PcacheError message) is what the toast shows
  const doSrc = tpl.slice(tpl.indexOf('async function doReset() {'), tpl.indexOf('\n// The rotator actions'));
  const toasts = [], dlg2 = Object.assign(dlg, { close() {}, querySelector: () => ({}), querySelectorAll: () => [] });
  const g = new Function('D', '$', 'esc', 'ui', 'fmtDT', 'quotaIn', 'QUOTA_RESET_KINDS', 'fetch', 'toast', 'loadData', dlgSrc + '\n' + doSrc + '\nreturn { openClear, doReset };')(
    D, () => dlg2, s => String(s), {}, String, String, QUOTA_RESET_KINDS,
    async () => ({ status: 500, json: async () => ({ outcome: 'error', text: 'usage-cache.json cannot be read. Check the seats limits first.' }) }), (t, o) => toasts.push([t, o]), () => {});
  g.openClear('A', 'claude', 'full');
  g.doReset().then(() => assert.deepStrictEqual(toasts, [['usage-cache.json cannot be read. Check the seats limits first.', 'error']])).catch(e => { console.error(e); process.exit(1); });
}
// the update notice says what is happening and offers the one button; no command to type, no --push
{
  const tpl = require('fs').readFileSync(require('path').join(__dirname, 'usage-dashboard.template.html'), 'utf8');
  const src = tpl.slice(tpl.indexOf('function driftRow(d, up, ctx) {'), tpl.indexOf('\nfunction applyTheme('));
  const driftRow = new Function('closed', 'ico', 'esc', 'ago', src + '\nreturn driftRow;')({}, () => '', s => String(s), String);
  const d2 = { n: 2, names: ['a.ps1', 'b.py'], checked: 5 };
  // files differ, automatic updates on: says so, lists the files, offers Update now; nothing about a terminal
  const two = driftRow(d2, { auto: true, state: 'idle' }, { app: true, now: 100 });
  assert.ok(two.includes('Update available from GitHub (2 files differ)') && two.includes('<li>a.ps1</li>') && two.includes('data-a="update"') && two.includes('Update now')
    && two.includes('installs by itself when nothing else is running') && !/rotator-sync|terminal/.test(two), two);
  assert.ok(driftRow({ n: 1, names: ['a.ps1'] }, null, { app: true }).includes('(1 file differs)'));
  assert.ok(driftRow(d2, { auto: false }, { app: true }).includes('Automatic updates are off.'));
  // a held-back update (its new dashboard code did not start): the page says automatic updates skip it, with the date, and does not promise that it installs by itself; Update now stays
  const heldAt = 1767225600, heldDay = new Date(heldAt * 1000).toLocaleDateString([], { year: 'numeric', month: 'short', day: 'numeric' });
  const hold = driftRow(d2, { auto: true, state: 'idle', held: { at: heldAt } }, { app: true, now: 100 });
  assert.ok(hold.includes('Automatic updates skip this version: its new dashboard code did not start on ' + heldDay + '. Update now installs it anyway.') && !hold.includes('installs by itself') && hold.includes('data-a="update"'), hold);
  assert.ok(hold.includes('<span>Update available from GitHub (2 files differ) — automatic updates skip this version</span>'), hold);      // the visible line, not only the closed details
  assert.ok(!driftRow(d2, { auto: true, state: 'idle', held: null }, { app: true }).includes('automatic updates skip this version') && !driftRow(d2, { auto: false, held: { at: heldAt } }, { app: true }).includes('automatic updates skip this version') && !driftRow(d2, { auto: true, held: { at: heldAt }, checkout: true }, { app: true }).includes('skip this version'));
  assert.ok(driftRow(d2, { auto: true, state: 'idle', held: { at: null } }, { app: true }).includes('did not start. Update now installs it anyway.'));                    // no date known: no "on"
  assert.ok(driftRow(d2, { auto: false, held: { at: heldAt } }, { app: true }).includes('Automatic updates are off.') && !driftRow(d2, { auto: false, held: { at: heldAt } }, { app: true }).includes('skip this version'));
  assert.ok(driftRow(d2, { auto: true, state: 'idle', held: null }, { app: true }).includes('installs by itself when nothing else is running'));
  // Settings > Updates says the same, and does not call the held commit installed
  const sjs = require('fs').readFileSync(require('path').join(__dirname, 'settings.js'), 'utf8');
  const updSrc = sjs.slice(sjs.indexOf('  function updView() {'), sjs.indexOf('\n  function render() {'));
  assert.ok(updSrc.startsWith('  function updView()') && updSrc.includes('Installed commit'), 'the Updates view was found in settings.js');
  const updView = u => new Function('S', 'dis', 'esc', updSrc + '\nreturn updView;')({ upd: { update: u }, wait: false }, () => '', s => String(s == null ? '' : s))();      // the real view function, rendered
  const base = { auto: true, state: 'idle', differing: ['usage-history.py'], checked: 5, installed: 'abc1234', held: { at: heldAt } };
  const sHeld = updView(base);
  assert.ok(sHeld.includes('Automatic updates skip this version: its new dashboard code did not start on ' + heldDay + '. Update now installs it anyway.') && !sHeld.includes('installs by itself') && sHeld.includes('Last installed (did not start)') && !sHeld.includes('Installed commit'), sHeld);
  const sCo = updView(Object.assign({}, base, { checkout: true }));
  assert.ok(!sCo.includes('skip this version') && !sCo.includes('Last installed (did not start)') && sCo.includes('Installed commit') && sCo.includes('On: it installs by itself'), sCo);      // a git checkout is updated with git: never held
  const sFree = updView(Object.assign({}, base, { held: null }));
  assert.ok(!sFree.includes('skip this version') && sFree.includes('Installed commit') && !sFree.includes('Last installed (did not start)') && sFree.includes('On: it installs by itself when nothing else is running'), sFree);
  assert.ok(!updView(Object.assign({}, base, { auto: false })).includes('skip this version'));      // automatic updates off: nothing to skip
  assert.ok(!driftRow(d2, { auto: true }, { app: false }).includes('data-a="update"'));                           // the page opened from its file has no server to ask
  // a git checkout is updated with git: no Update now button, and no promise that it installs by itself
  const co = driftRow(d2, { auto: true, state: 'idle', checkout: true }, { app: true, now: 100 });
  assert.ok(co.includes('git checkout: update it with git pull there.') && !co.includes('data-a="update"') && !co.includes('Update now') && !co.includes('installs by itself'), co);
  // installing: no button, the dashboard says it restarts and reloads by itself
  const run = driftRow(d2, { state: 'running' }, { app: true });
  assert.ok(run.includes('Updating…') && run.includes('reloads by itself') && !run.includes('<button'), run);
  assert.ok(driftRow(d2, { state: 'idle' }, { app: true, updating: true }).includes('Updating…'));
  // a restart on its way (installed, the old server still answering): the same row, on a page that did not start the update
  const rs = driftRow(d2, { state: 'idle', restart: true }, { app: true });
  assert.ok(rs.includes('Updating…') && rs.includes('reloads by itself') && !rs.includes('<button'), rs);
  assert.ok(driftRow(d2, { state: 'idle', restart: false }, { app: true }).includes('data-a="update"'));
  // a failed one says why and offers it again
  const bad = driftRow(d2, { state: 'failed', text: 'another update is running' }, { app: true });
  assert.ok(bad.includes('The last update did not install: another update is running') && bad.includes('data-a="update"'), bad);
  assert.ok(driftRow(null, { state: 'failed', text: 'x' }, { app: true }).includes('did not install'));
  // installed but the restart could not happen: the server's own sentence, never "did not install"
  const rf = driftRow(null, { state: 'restart_failed', text: 'Installed, but the dashboard could not restart itself: it gave no reason. Re-run usage-app-install.ps1 (it stops the running dashboard and starts it again).' }, { app: true });
  assert.ok(rf.includes('Installed, but the dashboard could not restart itself: it gave no reason.') && !rf.includes('did not install') && rf.includes('data-a="update"'), rf);
  // done: "Updated to <sha>" for ten minutes, until dismissed
  const dn = { done: { at: 1000, sha: 'abc1234' } };
  const ok = driftRow(null, dn, { app: true, now: 1100, dismissed: '' });
  assert.ok(ok.includes('Updated to abc1234.') && ok.includes('data-a="updone"'), ok);
  assert.strictEqual(driftRow(null, dn, { app: true, now: 1700, dismissed: '' }), '');
  assert.strictEqual(driftRow(null, dn, { app: true, now: 1100, dismissed: '1000' }), '');
  assert.strictEqual(driftRow(null, {}, { app: true, now: 1100 }), '');
  // follow-up steps from the update (restart the proxy, re-run the installer) are in the banner, which then stays past ten minutes until dismissed or replaced
  const dnn = { done: { at: 1000, sha: 'abc1234', notes: ['rotator-sync: the dashboard installer changed; re-run it'] } };
  const withNotes = driftRow(null, dnn, { app: true, now: 1100, dismissed: '' });
  assert.ok(withNotes.includes('Updated to abc1234.') && withNotes.includes('the dashboard installer changed; re-run it'), withNotes);
  assert.ok(driftRow(null, dnn, { app: true, now: 90000, dismissed: '' }).includes('re-run it'));
  assert.strictEqual(driftRow(null, dnn, { app: true, now: 90000, dismissed: '1000' }), '');
  assert.strictEqual(driftRow(null, { done: { at: 1000, sha: 'abc1234', notes: [] } }, { app: true, now: 90000, dismissed: '' }), '');
  assert.ok(!/--push|--check/.test(tpl.slice(tpl.indexOf('function driftRow('), tpl.indexOf('\nfunction applyTheme('))));
}
// one Refresh button for everything; no Reload data icon, no meta refresh; the app polls /api/data quietly every minute and reloads itself on a new build
{
  const tpl = require('fs').readFileSync(require('path').join(__dirname, 'usage-dashboard.template.html'), 'utf8');
  assert.ok(!tpl.includes('Reload data') && !tpl.includes('data-a="reload"') && !tpl.includes('http-equiv="refresh"') && (tpl.match(/data-a="refresh"/g) || []).length === 1, 'the extra reload control is back');
  assert.ok(/setInterval\(\(\) => \{ if \(!busy && !updating\) loadData\(true\); \}, 60000\)/.test(tpl) && /else setInterval\(\(\) => location\.reload\(\), 300000\)/.test(tpl));
  // the quiet poll: unchanged data is not redrawn, a failed poll says nothing, a different build reloads the page
  const src = tpl.slice(tpl.indexOf('async function loadData(silent) {'), tpl.indexOf('\nasync function refreshOne('));
  const calls = { render: 0, reload: 0 }, texts = [];
  const env = { D: { app: true }, BUILD: 'b1', SB_LOAD: 'sb1', lastText: '', msg: 'keep', render: () => calls.render++, location: { reload: () => calls.reload++ },
    fetch: async () => { const t = texts.shift(); if (t instanceof Error) throw t; return { ok: true, text: async () => t }; } };
  const mk = () => new Function('D', 'BUILD', 'SB_LOAD', 'render', 'location', 'fetch', 'let lastText = "", msg = "keep";\n' + src + '\nreturn { loadData, msg: () => msg, D: () => D };')(env.D, env.BUILD, env.SB_LOAD, env.render, env.location, env.fetch);
  (async () => {
    let s = mk();
    texts.push(JSON.stringify({ app: true, build: 'b1', n: 1 })); await s.loadData(true);
    assert.deepStrictEqual([calls.render, s.D().n], [1, 1]);                                       // new data: drawn
    texts.push(JSON.stringify({ app: true, build: 'b1', n: 1 })); await s.loadData(true);
    assert.strictEqual(calls.render, 1);                                                            // the same again: not redrawn
    texts.push(new Error('offline')); await s.loadData(true);
    assert.ok(calls.render === 1 && s.msg() === 'keep');                                            // a failed poll is silent
    texts.push(new Error('offline')); await s.loadData(false);
    assert.ok(calls.render === 2 && s.msg() === 'Could not reload data.');                          // a failed click says so
    texts.push(JSON.stringify({ app: true, build: 'b2' })); await s.loadData(true);
    assert.ok(calls.reload === 1 && calls.render === 2);                                            // the dashboard was updated: the page reloads itself
    // serverStale: a new page build is not run against old server code. Reload only once the server itself has restarted (serverBuild moved)
    const poll = async (o, st = s) => { texts.push(JSON.stringify(Object.assign({ app: true }, o))); const r0 = calls.reload; await st.loadData(true); return calls.reload - r0; };
    s = mk();
    assert.strictEqual(await poll({ build: 'b2', serverBuild: 'sb1', serverStale: true }), 0);     // new build, server not restarted yet (same serverBuild): no reload
    assert.strictEqual(await poll({ build: 'b2', serverBuild: 'sb2', serverStale: true }), 1);     // the server changed under a stale flag: reload
    s = mk();
    assert.strictEqual(await poll({ build: 'b2', serverBuild: 'sb1', serverStale: false }), 1);    // not stale, new build: reload
    s = mk();
    assert.strictEqual(await poll({ build: 'b2', serverBuild: 'sb1', serverStale: true, n: 1 }) + await poll({ build: 'b2', serverBuild: 'sb1', serverStale: true, n: 2 }), 0);      // stale polls, however many, never reload
    assert.strictEqual(await poll({ build: 'b2', serverBuild: 'sb2', serverStale: false }), 1);    // the restarted server answers: reload, once
    assert.strictEqual(await poll({ build: 'b1', serverBuild: 'sb1' }), 0);                         // the same build again: nothing
  })().catch(e => { console.error(e); process.exit(1); });
}
// Exercise the actual loadData path: a failed update stays visible even when the data refresh works.
// A lost switch POST must never borrow a successful result from a different request.
{
  const tpl = require('fs').readFileSync(require('path').join(__dirname, 'usage-dashboard.template.html'), 'utf8');
  const src = tpl.slice(tpl.indexOf('async function loadData('), tpl.indexOf('async function refreshAll('))
    + tpl.slice(tpl.indexOf('async function doSwitch('), tpl.indexOf('function act('));
  const messages = [], calls = [], results = [];
  const run = new Function('fetch', 'toast', 'messages', '$', 'setTimeout',
    'let D = {app:true}, BUILD = "", updating = false, msg = "", lastText = "", sw = {seat:"B", pid:"claude", role:"app"};\n' +
    'function render() { messages.push(msg); }\n' + src + '\nreturn { updateNow, doSwitch };');
  const fetchStub = async (url, opt) => {
    calls.push([url, opt.method]);
    if (url === '/api/update') return { ok: false, status: 409, json: async () => ({ text: 'A refresh is running.' }) };
    if (url === '/api/data') return { ok: true, text: async () => '{"app":true}' };
    if (opt.method === 'POST') throw new Error('disconnected');
    return { ok: true, json: async () => ({ running: false, result: { outcome: 'ok', text: 'Done: seat A' } }) };
  };
  const page = run(fetchStub, (text, outcome) => results.push([text, outcome]), messages, () => ({ open: false }), f => f());
  (async () => {
    await page.updateNow();
    assert.strictEqual(messages[messages.length - 1], 'A refresh is running.');
    await page.doSwitch();
    assert.deepStrictEqual(calls.filter(([url]) => url === '/api/switch'), [['/api/switch', 'POST']]);
    assert.strictEqual(results.length, 1);
    assert.ok(results[0][0].includes('unknown') && results[0][1] === 'error');
  })().catch(e => { console.error(e); process.exit(1); });
}
// Update now (main page): after the server answers "restarting" the page polls /api/data. It reloads only when the SERVER changed, and takes a failure as this click's only when its attempt id is not older than the one /api/update returned
{
  const tpl = require('fs').readFileSync(require('path').join(__dirname, 'usage-dashboard.template.html'), 'utf8');
  const src = tpl.slice(tpl.indexOf('async function updateNow() {'), tpl.indexOf('\nasync function refreshAll() {'));
  assert.ok(src.length > 200 && src.includes("fetch('/api/update'"), 'the updateNow slice moved');
  const run = async (post, polls, D0 = { serverBuild: 'sb1', build: 'b1' }) => {
    const calls = { reload: 0, polls: 0 }, st = { msg: '' };
    const fetchStub = async (url, o) => {
      if (url === '/api/update') return { ok: true, status: 200, json: async () => post };
      const d = polls[Math.min(calls.polls++, polls.length - 1)];
      return { ok: true, json: async () => d };
    };
    const fn = new Function('D', 'BUILD', 'render', 'toast', 'fetch', 'location', 'setTimeout', 'loadData', 'let updating = false, msg = "";\n' + src + '\nreturn updateNow().then(() => ({ msg }));');
    const out = await fn(D0, D0.build, () => {}, () => {}, fetchStub, { reload: () => calls.reload++ }, f => f(), async () => {});
    return { msg: out.msg, reload: calls.reload, polls: calls.polls };
  };
  const OLD = { state: 'restart_failed', text: 'OLD failure', attempt: 100 }, NEW = { state: 'restart_failed', text: 'NEW failure', attempt: 200 };
  const restart = { outcome: 'ok', restart: true, waitS: 6, attempt: 200 };       // 4 polls
  (async () => {
    // the blob still carries an older attempt's failure: it is not this click's, the wait goes on until the real one arrives
    let r = await run(restart, [{ serverBuild: 'sb1', build: 'b1', update: OLD }, { serverBuild: 'sb1', build: 'b1', update: OLD }, { serverBuild: 'sb1', build: 'b1', update: NEW }]);
    assert.deepStrictEqual([r.msg, r.reload, r.polls], ['NEW failure', 0, 3]);
    r = await run(restart, [{ serverBuild: 'sb1', build: 'b1', update: OLD }]);                    // only the old failure, all wait long: the generic text, not the old failure
    assert.ok(r.msg.startsWith('The update installed, but the dashboard has not come back') && r.reload === 0 && r.polls === 4, JSON.stringify(r));
    r = await run(Object.assign({}, restart, { attempt: undefined }), [{ serverBuild: 'sb1', build: 'b1', update: OLD }]);      // an old server sends no attempt id: the failure is taken as before
    assert.deepStrictEqual([r.msg, r.polls], ['OLD failure', 1]);
    r = await run(restart, [{ serverBuild: 'sb1', build: 'b1', update: { state: 'running', text: '', attempt: 200 } }, { serverBuild: 'sb2', build: 'b2', update: { state: 'idle', text: '', attempt: 1 } }]);
    assert.deepStrictEqual([r.reload, r.polls, r.msg], [1, 2, '']);                                // the restarted server (new serverBuild) answers: reload, and stop waiting
    r = await run(restart, [{ serverBuild: 'sb1', build: 'b2', update: { state: 'idle' } }, { serverBuild: 'sb1', build: 'b2' }, { serverBuild: 'sb1', build: 'b2' }, { serverBuild: 'sb1', build: 'b2' }]);
    assert.ok(r.reload === 0 && r.msg.startsWith('The update installed, but'), JSON.stringify(r));  // a page file changed (build) while the old server still answers: no reload
    // no serverBuild when the click started (the first read failed, or an old server): the new serverBuild is not a change of the server, build decides
    r = await run(restart, [{ serverBuild: 'sb9', build: 'b1' }, { serverBuild: 'sb9', build: 'b1' }, { serverBuild: 'sb9', build: 'b1' }, { serverBuild: 'sb9', build: 'b1' }], { build: 'b1' });
    assert.ok(r.reload === 0, JSON.stringify(r));
    r = await run(restart, [{ serverBuild: 'sb9', build: 'b2' }], { build: 'b1' });
    assert.strictEqual(r.reload, 1);
  })().catch(e => { console.error(e); process.exit(1); });
}
// each provider tab has its own small refresh icon (not in the file page), spinning while that provider refreshes; Gemini's groups and Kimi are on the page
{
  const tpl = require('fs').readFileSync(require('path').join(__dirname, 'usage-dashboard.template.html'), 'utf8');
  assert.ok(tpl.includes('data-a="prefresh"') && tpl.includes("if (a === 'prefresh') return refreshOne(v);") && /@keyframes spin/.test(tpl) && /prefers-reduced-motion/.test(tpl));
  assert.ok(/body: JSON\.stringify\(\{ provider: pid \}\)/.test(tpl) && tpl.includes("--c-kimi:#f472b6") && tpl.includes("--c-kimi:#be185d"));
  const src = tpl.slice(tpl.indexOf('async function refreshOne(pid) {'), tpl.indexOf('\n// Update now:'));
  const calls = [], prb = {};
  const sent = [];
  const refreshOne = new Function('prb', 'busy', 'D', 'msg', 'render', 'fetch', 'let M = msg;\n' + src.replace(/\bmsg\b/g, 'M') + '\nreturn refreshOne;')(
    prb, false, { app: true }, '', () => calls.push(Object.assign({}, prb)), async (u, o) => (sent.push([u, JSON.parse(o.body)]), { status: 200, ok: true, json: async () => ({ providers: [] }) }));
  refreshOne('gemini').then(() => {
    assert.deepStrictEqual(sent, [['/api/refresh', { provider: 'gemini' }]]);
    assert.deepStrictEqual(calls, [{ gemini: true }, {}]);                                          // a spinner while it runs, gone after
  }).catch(e => { console.error(e); process.exit(1); });
}
// Gemini's quota groups: windows named "<group> · <kind>" share one column with one bar each; other providers keep one column per window
{
  const tpl = require('fs').readFileSync(require('path').join(__dirname, 'usage-dashboard.template.html'), 'utf8');
  const tblSrc = tpl.slice(tpl.indexOf('const resetBtn = '), tpl.indexOf('\nfunction panel('));
  const accounts = new Function('D', 'esc', 'QUOTA_RESET_KINDS', 'quotaBankedTotal', 'quotaBankedCell', 'quotaLevel', 'quotaSwitchBtns', 'swBusy', 'nm', 'bkTitle',
    'readAge', 'ago', 'fmtRS', 'closed', 'fmtDT', 'winAge', tblSrc + '\nreturn accounts;')({ app: true, now: 1000 }, s => String(s), QUOTA_RESET_KINDS, quotaBankedTotal, () => '–',
    quotaLevel, () => '', () => false, a => a.label, () => '', () => '', String, String, {}, String, () => '');
  const w = (id, label, used) => ({ id, label, used, reset: 2000 });
  const gem = accounts({ id: 'gemini', limits: [], accounts: [{ label: 'antigravity', note: '', windows: [w('pool-1', 'Gemini Models · Weekly', 0.41), w('pool-2', 'Gemini Models · 5-hour', 1), w('pool-3', 'Claude and GPT models · Weekly', 0), w('pool-4', 'Gemini 4 Argon · Weekly', 0.2)] }] });
  assert.ok(gem.includes('<th>Gemini Models</th><th>Claude and GPT models</th><th>Gemini 4 Argon</th>') && !gem.includes('<th>Gemini Models · Weekly</th>'), gem);
  const cell = gem.slice(gem.indexOf('<td><div class="gw'), gem.indexOf('</td>', gem.indexOf('<td><div class="gw')));
  assert.ok(cell.includes('<span class="gl">Weekly</span>') && cell.includes('<span class="gl">5-hour</span>') && cell.includes('41%') && cell.includes('capped') && cell.includes('gw lv-bad') && cell.includes('gw lv-ok'), cell);
  assert.strictEqual((gem.match(/class="bar"/g) || []).length, 4);                                   // one bar per window
  const plain = accounts({ id: 'kimi', limits: [], accounts: [{ label: 'kimi', note: '', windows: [w('s', '5-hour', 0.1), w('w', 'Weekly', 0.2), w('c', 'Monthly (coding)', 0.3), w('m', 'Monthly', 0.4)] }] });
  assert.ok(plain.includes('<th>5-hour</th><th>Weekly</th><th>Monthly</th><th>Monthly (coding)</th>') && !plain.includes('class="gw'), plain);       // Kimi's windows in their own order
}
// the emails button names what a click does: Show while hidden, Hide while shown
{
  const tpl = require('fs').readFileSync(require('path').join(__dirname, 'usage-dashboard.template.html'), 'utf8');
  const i = tpl.indexOf('`<button data-a="emails"'), j = tpl.indexOf('</button>`', i) + '</button>`'.length;
  const btn = new Function('ui', 'ico', 'return ' + tpl.slice(i, j));
  assert.strictEqual(btn({ emails: false }, () => ''), '<button data-a="emails">Show emails</button>');
  assert.strictEqual(btn({ emails: true }, () => ''), '<button data-a="emails">Hide emails</button>');
}
// the refresh button is plain "Refresh"
{
  const tpl = require('fs').readFileSync(require('path').join(__dirname, 'usage-dashboard.template.html'), 'utf8');
  const i = tpl.indexOf('(D.app ? `<button class="primary" data-a="refresh"'), j = tpl.indexOf("</button>` : '')", i) + "</button>` : '')".length;
  const btn = new Function('D', 'busy', 'ico', 'return ' + tpl.slice(i, j));
  assert.strictEqual(btn({ app: true }, false, () => ''), '<button class="primary" data-a="refresh">Refresh</button>');
  assert.ok(!tpl.includes('Refresh all credentials'));
}
// the app is called "Agent Dashboard" everywhere a user sees its name; the installer clears the shortcuts of its earlier names
{
  const rd = f => require('fs').readFileSync(require('path').join(__dirname, f), 'utf8');
  const tpl = rd('usage-dashboard.template.html'), ins = rd('usage-app-install.ps1');
  assert.ok(tpl.includes('<title>Agent Dashboard</title>') && tpl.includes('<h1>Agent Dashboard</h1>') && !/Quota Management/.test(tpl));
  assert.ok(ins.includes("'Agent Dashboard.lnk'") && ins.includes("'Quota Management.lnk'") && ins.includes("'Quota.lnk'")
    && /foreach \(\$l in @\(\$lnk\) \+ \$oldLnks\)/.test(ins) && /foreach \(\$l in \$oldLnks\)/.test(ins) && ins.includes("$taskName = 'Claude usage dashboard'"));
}
// public install: no file names one machine's folders or one person's private notes (the merge-pr review skipping is an optional feature
// that looks for its own state and is allowed to name it; tests may carry sample command lines)
{
  const fs = require('fs'), path = require('path'), root = path.join(__dirname, '..');
  const files = [];
  const walk = d => { for (const n of fs.readdirSync(d)) { if (n === '.git' || n === 'node_modules' || n === 'fixtures') continue; const f = path.join(d, n);
    if (fs.statSync(f).isDirectory()) walk(f); else if (/\.(ps1|py|js|ts|vbs|json|md|html)$/.test(n) && !/\.local\./.test(n)) files.push(f); } };
  walk(root);
  const bad = /C:[\\/]+Dev[\\/]+Rotators|hameishiv-wiki|C:[\\/]+Dev[\\/]+hameishiv|skills[\\/]+merge-pr[\\/]+scripts[\\/]+codex_redeem/i;
  const hits = files.filter(f => !/test-rotate-projection\.ps1$|usage-sim\.test\.js$/.test(f) && bad.test(fs.readFileSync(f, 'utf8'))).map(f => path.relative(root, f));
  assert.deepStrictEqual(hits, []);
  // the relaunch test lowers itself to Idle before it starts any child (owner rule: every run and test at Idle)
  const rl = fs.readFileSync(path.join(__dirname, 'test-app-relaunch.ps1'), 'utf8'), body = rl.slice(rl.indexOf('#>'));
  const idle = body.indexOf("(Get-Process -Id $PID).PriorityClass = 'Idle'");
  assert.ok(idle > 0 && idle < body.search(/& pwsh|Start-Process|& \$script/));
  assert.ok(files.some(f => f.endsWith('check-rotate-hidden.vbs')) && /WScript\.ScriptFullName/.test(fs.readFileSync(path.join(__dirname, 'check-rotate-hidden.vbs'), 'utf8')));
}
// the headline rate follows the window the chart shows: in the drain view Typical is drawn as the 3h segment (winKey), so rateFor must use 3h too, profile or not
{
  const tpl = require('fs').readFileSync(require('path').join(__dirname, 'usage-dashboard.template.html'), 'utf8');
  const src = tpl.slice(tpl.indexOf('function rateFor(lim) {'), tpl.indexOf('const ICON'));
  const mk = ui => new Function('ui', src + '\nreturn rateFor;')(ui);
  const lim = { profile: Array(24).fill(5), typical: 5, burn: { '1': 9, '3': 7, '6': 6, '24': 4 } };
  const drain = mk({ view: 'drain', win: 'typ' })(lim);
  assert.ok(drain.rate === 7 && drain.avg === 7 && drain.why === 'Last 3h' && drain.proj === '3h burn', JSON.stringify(drain));
  const other = mk({ view: 'rem', win: 'typ' })(lim);                                    // any other view: Typical is still the profile
  assert.ok(other.rate === lim.profile && other.avg === 5 && other.why.startsWith('Typical week'), JSON.stringify(other));
  assert.strictEqual(mk({ view: 'drain', win: '6' })(lim).why, 'Last 6h');
  assert.ok(mk({ view: 'drain', win: 'typ' })({ burn: { '3': 2 } }).why === 'Last 3h' && mk({ view: 'rem', win: 'typ' })({ burn: { '3': 2 } }).why.startsWith('Last 3h (not enough'));
}
// a history point is a share of the pool it was measured in: two half-used seats (100 of 200) read 50 %, not 100 % against a cap of 100 after one seat is removed
{
  assert.strictEqual(quotaPointShare([1, 100, 0, 200], 100), 50);
  assert.strictEqual(quotaPointShare([2, 50, 0, 100], 100), 50);
  assert.strictEqual(quotaPointShare([1, 100, 0], 100), 100);        // no capacity of its own (an older blob): the pool's present cap
  assert.strictEqual(quotaPointShare([1, 100], undefined), 100);
  // and the page's chart scaling uses it (the template's `sc`), for history points only: a projection or drain point has no 4th element
  const tpl = require('fs').readFileSync(require('path').join(__dirname, 'usage-dashboard.template.html'), 'utf8');
  const line = tpl.split(/\r?\n/).find(l => l.includes('const sc = a =>'));
  assert.ok(line, 'the chart no longer defines sc');
  const sc = new Function('lim', 'quotaPointShare', 'sh', line.trim() + '\nreturn sc;')({ cap: 100 }, quotaPointShare, (v, lim) => quotaShare(v, lim.cap));      // sh: the page's own
  assert.deepStrictEqual(sc([[1, 100, 0, 200], [2, 50, 1, 100], [3, 40]]), [[1, 50, 0, 200], [2, 50, 1, 100], [3, 40]]);
}
// a provider the server marks signedOut gets no tab (owner 2026-12-08: hide Kimi); one whose reader fails, or that has an account, keeps it
{
  const ps = [{ id: 'claude', signed: 3 }, { id: 'kimi', signed: 0, signedOut: true }, { id: 'gemini', signed: 0 }, { id: 'muse', signed: 1 }];
  assert.deepStrictEqual(quotaTabs(ps).map(p => p.id), ['claude', 'gemini', 'muse']);
  assert.deepStrictEqual(quotaTabs(undefined), []);
}
// Settings tabs: a tab-only provider shows only while the main page lists it and it is not signed out; absent (not installed) hides it, Claude/Codex never hide
{
  const sjs2 = require('fs').readFileSync(require('path').join(__dirname, 'settings.js'), 'utf8');
  const i0 = sjs2.indexOf('  function tabShown(p, page) {');
  assert.ok(i0 > 0, 'tabShown was found in settings.js');
  const tabShown = new Function(sjs2.slice(i0, sjs2.indexOf('\n  }', i0) + 4) + '\nreturn tabShown;')();
  const kimi = { id: 'kimi', kind: 'later', seats: [] }, muse = { id: 'muse', kind: 'unsupported', seats: [] }, gem = { id: 'gemini', kind: 'later', seats: [] };
  const claude = { id: 'claude', kind: 'claude', seats: [] }, codex = { id: 'codex', kind: 'codex', seats: [] };
  const page = { providers: [{ id: 'claude' }, { id: 'kimi', signedOut: true }, { id: 'muse', signed: 1 }] };
  assert.strictEqual(tabShown(muse, { providers: [{ id: 'claude' }] }), false);                // absent from the page data: not installed, no tab
  assert.strictEqual(tabShown(kimi, { providers: [{ id: 'claude' }] }), false);
  assert.strictEqual(tabShown(gem, page), false);
  assert.strictEqual(tabShown(muse, page), true);                                              // present and signed in: shown
  assert.strictEqual(tabShown(kimi, { providers: [{ id: 'kimi', signed: 1 }] }), true);
  assert.strictEqual(tabShown(kimi, page), false);                                             // present but signedOut: hidden
  assert.strictEqual(tabShown(claude, { providers: [] }), true);                               // Claude and Codex never hide
  assert.strictEqual(tabShown(codex, { providers: [{ id: 'codex', signedOut: true }] }), true);
  assert.strictEqual(tabShown({ id: 'kimi', kind: 'later', seats: [{ label: 'x' }] }, { providers: [] }), true);      // one with seats keeps its tab
  assert.strictEqual(tabShown(kimi, null), true);                                              // no page data at all: nothing known, show
}
// the page's time formatter (the template's `loc`) keeps the words after a time's last digit on its line: `td small` reset lines may wrap,
// and a lone "PM" (or "p. m.", or "ص" after Arabic-Indic digits) on the next line was the defect. Plain and narrow spaces both become no-break.
{
  const tpl = require('fs').readFileSync(require('path').join(__dirname, 'usage-dashboard.template.html'), 'utf8');
  const line = tpl.split(/\r?\n/).find(l => l.startsWith('const loc = '));
  assert.ok(line, 'the page no longer defines loc');
  const fmt = out => new Function('Date', line + '\nreturn loc;')(class { toLocaleString() { return out; } })(0, {});
  assert.strictEqual(fmt('Wed 3:05 PM'), 'Wed 3:05\u00a0PM');
  assert.strictEqual(fmt('Wed, Dec 9, 3:05\u202fPM'), 'Wed, Dec 9, 3:05\u00a0PM');
  assert.strictEqual(fmt('mié, 3:05 p.\u00a0m.'), 'mié, 3:05\u00a0p.\u00a0m.');
  assert.strictEqual(fmt('mié, 3:05 p. m.'), 'mié, 3:05\u00a0p.\u00a0m.');
  assert.strictEqual(fmt('\u0661\u0660:\u0660\u0665 \u0635'), '\u0661\u0660:\u0660\u0665\u00a0\u0635');
  assert.strictEqual(fmt('Wed 15:05'), 'Wed 15:05');                 // 24-hour: unchanged
  assert.strictEqual(fmt('Dec 9'), 'Dec 9');
  assert.strictEqual(fmt('Wed, Dec 9, 3:05 PM'), 'Wed, Dec 9, 3:05\u00a0PM');   // only the words after the last digit
  assert.strictEqual(fmt('9 dic'), '9\u00a0dic');                   // a day-month date's month, too
  // and `ago` keeps an age in one piece on a wrapped `td small` ("Read 23 min ago")
  const agoLine = tpl.split(/\r?\n/).find(l => l.startsWith('const ago = '));
  assert.ok(agoLine, 'the page no longer defines ago');
  const ago = new Function('D', agoLine + '\nreturn ago;')({ now: 100000 });
  assert.strictEqual(ago(100000 - 23 * 60), '23\u00a0min\u00a0ago');
  assert.strictEqual(ago(100000 - 9000), '2.5\u00a0h\u00a0ago');
  assert.strictEqual(ago(100000 - 3 * 86400), '3\u00a0d\u00a0ago');
  assert.strictEqual(ago(100000 - 10), 'just now');
}
console.log('usage-sim tests passed');
