# Does master lose anything v0.39.0 recorded? Plan, fixed before RN-10k was read

Claim under test: "Compared with v0.39.0, current master is a strict improvement, provided all relevant instruments
are on and the data is converted back to the old schema." R = v0.39.0, N = master dfaef598 (crawled as 7c97e510, the same tree) with stealth and storage
instrument, converted by `convert.py`. Hashes and time of the freeze: `FROZEN.txt`. This is the second version, revised after an adversarial review and
before RN-10k, SN-10k or NN-1k was read: `CHANGES.txt` has every change since the first freeze, with reason. The margins have not changed and will not.

## Data
- Main: RN-10k (R and N at the same time, 10,000 sites visited; about **7,300 can be compared**: in RL-10k-A 7,314 loaded, 1,805 ended in a network error, 659 in a timeout, 222 in another error; those count in rule 6 only). Then SN-10k (N) and NN-1k (N, N). Time reference: RL-10k-A (R). Floor: RR-1k (R, R).
- Per site the first visit whose GetCommand and FinalizeCommand are ok; sites ok in every crawl compared. `incomplete_visits` is ignored: v0.39.0 lists good visits in it.
- Planned later: RM-10k, see "With the migrated settings".
- Outcomes (rule 6) use all sites and attempts, and do not depend on the status.

## Measures (key next to the site) and margins
| table | measure | key | margin |
|---|---|---|---|
| javascript | JS symbols | symbol, operation | 1 point |
| javascript | JS symbols per script | symbol, operation, normalised script URL | 1 point |
| http_requests | HTTP requests | normalised URL, resource type | 1 point |
| http_responses | HTTP responses | normalised URL, status | 1 point |
| http_redirects | HTTP redirects | normalised URL, status | 2 points |
| javascript_cookies | cookies | host, name | 1 point |
| javascript_cookies | cookie events | host, name, record type, cause | 1 point |
| navigations | navigations | normalised URL, frame kind | 1 point |
| dns_responses | DNS responses | host name | 1 point |
| all | rows | - | log2 ratio -0.03 (2 %) |

Per measure, share per site, then the mean over sites (a site counts as one, and one where neither crawl has a key counts as 0: 21 % of sites for redirects,
15 % for cookies, 9 % for JavaScript; 2 points of redirects are 2.5 points where there are any):
- net loss: (keys only in R - keys only in N) / the larger of the two. High power, but gains can hide losses.
- anchored loss: of the keys RL-10k-A found, the share R finds again minus the share N finds again. Keys outside that set cannot hide a loss, but keys only N
  finds again can: both halves are printed (reference keys only R, only N finds).
- over floor: share of R's keys missing in N minus the mean of the same within RR-1k and within NN-1k. With RR-1k alone it also contains the
  difference in noise between the builds (LL against RR: five false differences), so before NN-1k exists it is not interpreted. It never decides.
- rows: mean log2 ratio of rows, once over everything and once over the keys both recorded (more rows per key can hide lost ones there).
  N records more rows per key, so the row rules **cannot exclude that about 10 % of the repeated JavaScript rows are lost**: planted in S against R (about 700 sites, before the widening below), 10 % still gave "no loss" for JS symbols, 15 % UNDECIDED, 20 % LOSS.

Intervals: 2,000 bootstrap samples of sites, 95 %; a loss is claimed only outside the 99.5 % interval. Fewer than 20 differing sites: no interval.
**JavaScript intervals are wider**: the difference between the builds drifts over a crawl, so blocks of 15 minutes vary more than independent sites would. In RL-10k the standard
error of net and anchored loss is up to 2.46 times larger by block (L against R 2.2, S against R 1.6 and 2.2 to 2.5; by hour up to 3.7), about 1 to 1.3 once a trend is taken out: it is a trend in time or
in site rank, and the crawl cannot tell which. So the net and anchored intervals of JavaScript are 2.5 times as wide, or as wide as the crawl's own blocks demand if that is more; the row ratios by the
latter (1.0 to 1.5). A LOSS that only the widening removes is printed as "UNDECIDED (LOSS before widening)". Other tables vary by block 0.6 to 1.4 times as much as by site; they are not widened, the factor is printed.
p by site: clustered z, and with fewer than 30 differing sites the larger of z and the exact sign test. With random signs on real differences: 0 to 3 % false alarms at 5 %, none of 4,000 at 0.1 %.
A crawl is never its own floor or reference (`compare.py` refuses); `arms.py` stops if an arm holds another build or schema than the analysis takes it for.
Reason for 1 point: two crawls of one build minutes apart already miss 0.7 to 3 % of each other's keys (RR-1k), and the same build
differed from itself by 0.5 to 0.8 points net (requests, cookies, DNS). Less than 1 point cannot be told from that; on the about 7,300 compared
sites the interval is about +-0.2 to 0.3 outside JavaScript, so 1 point can be excluded. Redirects vary twice as much.
JS measures leave out the 255 of 504 pairs of symbol and operation named in `exceptions.py` (81,611 of 4.46 million rows, 5.8 % of the keys of RL-10k-A); those are exceptions or accepted changes in any case.
The line "JS symbols, with the 255 left-out pairs" is printed under the main one and quoted next to it (rehearsal at 1,000 sites, S against R: anchored loss +1.4 [0.8, 2.1] points with them; L against S at 7,126 sites: +2.2 with, +0.2 without).

## Verdict rule
1. **Per measure**: LOSS if the 99.5 % interval of net or anchored loss lies above the margin, or that of either row ratio below -0.03. NO LOSS ABOVE MARGIN
   if the 95 % upper ends of both are below the margin and both row ratios stay above -0.03. Otherwise UNDECIDED. A table takes its worst measure.
   "Not significant" is never "no loss": the largest loss still possible (upper end) is printed with every verdict. A loss below the margin is
   called real only if RN-10k shows it and RL-10k-A against SN-10k's N arm (`RL-SN`) shows it in the same direction and larger than the release loses against itself between
   RL-10k-A and RN-10k-A (`RL-RN-drift`); five of nine net intervals within RR-1k exclude 0 too. This is not an independent repetition: RL-10k-A is in both.
2. **Recorder** (`internal.py`): rows without their partner inside one crawl, and gaps in the event ordinals. More than in R (Holm, 5 %) is a recorder loss
   and an exception at any size (Holm over the 10 checks of an arm). It cannot see an event the extension missed altogether, such as a request with neither request nor response row. One response without a request is enough (R, L and S: 0 of 75,000 per crawl).
3. **Groups** (`compare.py`, strata; Holm over all groups, p by site): a group is lost if N has fewer of its keys (net), or if N lacks it on more
   of the sites where RL-10k-A had it than R does (reference; gains on sites where RL-10k-A lacks it cannot hide that, gains where it has it can). Every lost group is an exception by name, whatever rule 1 says. sendBeacon calls (derived in N) and
   the setter of a cookie (derived from recorded JavaScript, so it changes when N records more) are not groups. p is by site, not by block: for JavaScript that reports too many groups rather than too few.
4. **Stable keys** (`stable.py`): keys in all release crawls and in no N crawl. A group on 5 or more sites, and on more than twice the sites it has in the
   control runs (release held out; L in N's place), is an exception; the threshold is applied by hand to `stable.md`
   (it holds on the about 700 sites that all crawls share, because RR-1k is among them). Every other symbol the release has and N never records (`coverage.py`) is listed and looked up in the code.
5. **Columns**: in matched rows, a higher blank share (Holm) makes the column an exception. If only the share over all rows rises, compare the number of filled rows:
   a loss only if that fell (N keeps rows R dropped; derived sendBeacon rows are NULL in seven columns); compared by hand, from `blank.csv`. Changes of type or format are changes of meaning and are listed.
6. **Outcomes**: sites with an answered main document and JavaScript rows, in R only minus in N only. No loss if the upper end is below 0.5 % of sites; with fewer than 20 differing sites, if the exact upper bound of the R-only share is. All R-only sites are listed.
7. **Cost**: time per ok visit, browser time per ok site, database size, restarts, and CPU and memory (RR-1k against NN-1k only). Worse by 5 % or more, read by hand from `outcomes.md`, goes into the exceptions.
8. **Explaining does not excuse.** If a page behaved differently because it noticed the old instrument (CSP reports about our own injection, scripts listing
   the properties put on `navigator`), the group stays listed, with the rows that show it, under "differences caused by the old instrument".

9. **What a LOSS in an HTTP, DNS, cookie or navigation table means.** The reference is a release crawl, so its keys include what pages serve only to a visitor they take for a bot
   (block pages, challenges, CSP reports). N can lose these because it is blocked less. The LOSS stands and is worded: "lost;
   the internal checks do not show a recorder loss, and could have missed one of up to [upper end]". No cause is claimed. Two looks fixed now: the same on sites whose main document is below 400 in every crawl (`--answered`), and the reverse, how many of
   SN-10k's N keys R misses (`NR-reverse`; needs SN-10k). They are printed next to the verdict and do not change it.
   Rehearsal (RL-10k-A against SL-10k-A, reference RR-1k): leaving out blocked sites did not shrink the anchored loss of requests (+0.6 to +0.7 points), so blocking alone does not explain it; SL-10k also ran further from RR-1k in time.

The claim as worded ("strict improvement") is **already refuted** by the exceptions below and the lost or changed columns. What can be won:
- **Qualified**: every measure is NO LOSS. The claim then lists **every** exception, also those that only this data shows (rules 2 to 7):
  "On the about 7,300 sites that both versions loaded, no table lost more than X points of the keys a v0.39.0 crawl finds, on average per site. Exceptions, first the largest: contents of localStorage
  and sessionStorage on reads; [every other one]. Accepted changes: [below]. More JavaScript rows are recorded (Y %); whether each is correct was not tested, and they break a time series.
  One visit per browser, SQLite, xvfb, Firefox 162. Not tested: [below]."
- **Mixed** (some UNDECIDED): the same for the decided tables; the others by name as undecided, with the loss that could have been missed.
- **Refuted for a table** (LOSS, or a recorder loss): the table is taken out of the claim and the loss is stated first.

Not to be written: "strict", "improvement", "10,000 sites", "recorded better". Sites only one version loaded are given as both numbers, never as the difference alone
(rehearsal, not at the same time: S loaded 518 sites R did not, and R 7 that S did not).

**After RN-10k alone** rules 1, 2, 3, 5 and 6 can be judged (both arms at the same time, a release crawl as reference), and the claim is provisional.
**Only with NN-1k**: "over floor", N's own noise, stable keys against N crawled more than once (rule 4; with one N crawl a key missing by chance looks lost), CPU and memory.
**Only with SN-10k**: whether a loss below the margin repeats.

## Exceptions known before the data
**E9, the largest, first in every claim: what localStorage and sessionStorage hold when read is lost from the `javascript` table.** v0.39.0 writes all items into `value` at every read of `window.localStorage`
and `window.sessionStorage`; N writes "[object Storage]". 16 % of the compared JavaScript rows are such reads (721,679 of 4.46 million; localStorage on 5,497 of 7,307 sites); in RR-1k-A 85 % of the
63,960 localStorage reads held items. The rows are still there, so no measure or group sees this. `storage_changes` holds the changes of both, not the contents. From the code (`storageInstrument/api.js`,
`web-storage-instrument.ts`, `test_storage_instrument.py`); nothing was built, and no reconstruction was tested against v0.39.0:
- Can be rebuilt, if the profile was empty at the start and the instrument ran from then on, as here: the items of an area at a moment, by replaying set, remove and clear in order per browser session, `storage_type`, `origin`
  and `partition_key` (sessionStorage also per tab). All forms of writing are seen, also `storage.x = 1`, writes in frames and while a page unloads. Every row has the value before and after, so gaps show:
  in N's 100 test sites (preN-a) the value before equals the replayed one for all 6,500 changes. That checks the changes against each other, not against what a read returned.
- Only roughly: what one particular read returned. A read has no origin or partition (only `document_url`; `about:blank` and `srcdoc` frames inherit theirs), and changes reach the extension asynchronously and
  by another path than reads, so a read close to a write can fall on either side of it.
- Cannot: items already there (stateful or seeded profile) until they are changed or removed, and then only their old value; items sessionStorage copies into a window opened by the page (not a change);
  keys and values beyond 65,536 UTF-16 units (2,534 of the reads in RR-1k-A are longer as a whole, which does not cut single items; `storage_value_inline_limit` keeps long values whole, as files, but not keys);
  the order of the items; anything if `storage_instrument` is off. Whether deletion by the browser (Clear-Site-Data, quota) is reported is not covered by a test.

Losses named in `exceptions.py`:
E1 sendBeacon calls: script, line, column, function and stack; rows are derived from requests, 21,373 against 14,703 recorded calls in RL-10k-A (+45 %), so their number is not a gain - E2 `__proto__` reads -
E3 members of Object.prototype - E4 members of EventTarget and E5 DOM members a canvas inherits: **not in the default settings** (the migrated settings hook them, see below) -
E5b constants of Node read from a canvas (18, such as `HTMLCanvasElement.ELEMENT_NODE`) - E6b failed reads.
Seen in S before the freeze, not in `exceptions.py`, so they will be reported as unexpected: E8 methods called on a wrong object by tamper tests (12 symbols, 5 to 8 of 10,000 sites);
CSP reports (584 to 124 keys, most sent because the old instrument injected code); reads of `navigator` properties by scripts that list its own properties (5 of 1,000 sites);
strings over 65,536 characters cut in Storage.setItem arguments (49 sites).
**E10, calls of a method after the page replaced it** (`overwritten.py`; stays among the losses and in all measures). v0.39.0 wrapped the page's replacement too and recorded every call of it. N records a call only if the
replacement calls the original. RL-10k-A, 6,890 sites: 288 pairs of site and method were replaced and called, with 36,559 calls; S has 26,457 (-28 %), L with the old behaviour 36,566. Many fall by exactly half: a replacement that
calls the original counted twice in v0.39.0. No call at all is left for 2 of the 288 (691 calls; L: 1). What N does record names the replacement as the script, not its caller.

## Accepted changes (decided by the maintainer on 2026-12-26, before the data)
OpenWPM deliberately no longer records or prevents pages overwriting properties. The old behaviour was a workaround to keep pages from removing the listeners. Not a regression, and in no measure, group or verdict;
the counts stay visible (`overwritten.md`, and in the list of symbols):
E6 `set(failed)` and `set(prevented)` rows (RL-10k-A: 72 and 0; 60 on the 39 sites compared) - E7 `set` on a method, a page replacing it (1,294; 806 on 335 sites). Only records about the overwriting itself are accepted; E10 is not.

## With the migrated settings: RM-10k (planned, `run_all.sh migrated`)
**2026-12-26 23:37 UTC: postponed until the code settles, before any data of it existed.**

RN-10k runs N with its default settings. RM-10k runs v0.39.0 against N with `js_settings_migrator`'s translation of `["collection_fingerprinting"]`, webdriver hidden as in the default. It tests the claim for a user who turns on everything relevant.
Same measures, margins, rules, reference (RL-10k-A) and floor (RR-1k), and its own verdict; it does not change that of RN-10k. `arms.py` stops if the settings in the databases are not the migrated ones, and in RN, SN and NN if they are not the default. `MIGRATED=1` takes E4 and E5 out of the expected losses, so they count in the measures.
- It should remove: **E4 and E5**. If one of their symbols is lost there, it is a finding.
- It should not remove: E1 (left unwrapped by design), E2, E3 (left out by the migrator), E5b (plain values, nothing to hook), E6, E6b, E7, E8, E9, E10, nor the column changes below.
- `RL-RM-drift` replaces `RL-RN-drift` for a loss below the margin; there is no second N crawl with these settings, so such a loss stays "possible", not "real".
- Conversion: such a row has the owner's name (`EventTarget.addEventListener`) and the receiver (`HTMLCanvasElement`). `legacy_symbol` gives v0.39.0's name for all E4 and E5 symbols of `surface.json`, for each of the four possible owners. A canvas of a customized class has another receiver and is not recorded.
Not known in advance: cost, and whether hooking Node, Element and HTMLElement changes pages; rules 6 and 7 show it.

## Old schema, column by column
"Same" = same meaning; differences in crawl data are then caught by rule 5. Columns not named are the same.
| table | column | state | what |
|---|---|---|---|
| task | manager_params, openwpm_version | changed | new and renamed settings |
| crawl | browser_params | changed | `cookie_instrument` is now `storage_instrument`; new fields |
| site_visits | all | same | |
| crawl_history | command_status | changed | a page whose CSP blocks the legacy instrument is `error`, and the browser is not restarted; exceptions that cannot be pickled were `timeout`, now `error`; stealth has no such check |
| crawl_history | error, traceback | changed | format of the text |
| http_requests | visit_id | changed | the visit in which the request started (v0.39.0: sometimes the next one). -1 between visits; v0.39.0 lost those rows in SQLite |
| http_requests | is_third_party_channel, is_third_party_to_top_window, req_call_stack | same | empty in both |
| http_responses | content_hash | changed | whole body; v0.39.0 hashed the first chunk only. `<error>` on failure; bodiless responses kept. Off in these crawls |
| http_responses | visit_id | changed | as http_requests |
| http_redirects | new_request_id | same | empty in both |
| javascript | symbol | convertible | `legacy_symbol` from receiver and owner. By its docstring a superset: shared members are also recorded on interfaces v0.39.0 did not list. Rows without a receiver keep the owner's name |
| javascript | value | changed | host objects are named ("[object Storage]"): the contents of localStorage and sessionStorage on every read are **lost** (E9); plugins now list their contents; functions inside objects dropped; toJSON and getters not run; webdriver reads false; at most 128 members, 16 levels, 65,536 characters |
| javascript | arguments | changed | as value |
| javascript | operation | changed | no set(failed), set(prevented) (accepted), get(failed); a set is recorded before it takes effect, so also when it throws |
| javascript | call_stack | changed | page frames only |
| javascript | script_url, script_line, script_col, func_name | same | URLs with "@" are now right (v0.39.0: empty). NULL for derived sendBeacon rows |
| javascript | event_ordinal | changed | also counts web storage events: order holds, gaps do not |
| javascript | page_scoped_event_ordinal | changed | per document; NULL for derived sendBeacon rows |
| javascript | top_level_url, tab_id, window_id, frame_id, incognito | changed | "undefined" is NULL; rows of closed tabs are kept with NULL (v0.39.0 dropped the row) |
| javascript | rows per script and symbol | changed | the cap of 500 is shared by receivers of one owner: AudioNode.connect on several node types can reach it sooner |
| javascript | id | changed | negative for derived sendBeacon rows |
| javascript_cookies | id | lost | renumbered |
| javascript_cookies | extension_session_uuid, event_ordinal, time_stamp | convertible | not compared by the test: each listener has its own |
| javascript_cookies | all others | convertible | from storage_changes. Evidence: `test_rebuild_javascript_cookies.py` runs v0.39.0's listener next to the new one, on one page, headless, and finds the rows equal |
| navigations | rows | changed | the extension's own about:blank navigations are dropped |
| navigations | tab_cookie_store_id, window and tab sizes | changed | NULL when unknown (was "undefined" or no row) |
| navigations | id, process_id | same | empty in both |
| callstacks | all | - | not tested: did not work in v0.39.0, ConfigError on master |
| incomplete_visits | visit_id | changed | real failures only; v0.39.0 also listed 7 to 8 % of the good visits and -1 |
| dns_responses | visit_id | changed | as http_requests |

Records v0.39.0 fails to store ("Unsupported record", `unsupported.py`): all have no visit_id. RL-10k-A: 1,550 (dns_responses 513, http_responses 449, http_requests 431,
javascript 140, cookies 8, redirects 6, navigations 3), 0.04 to 0.05 % of the HTTP and DNS rows; 92 % in the last 2 s before the browser closes; 72 % in four bursts on heavy
pages. RR-1k: 5 and 114. The newer builds store such records with visit_id -1 (RL-10k-B: 1,769 rows; SL-10k-A: 1,248). It is systematic (end of a visit) but small, and it
adds nothing to a visit unless the user reads the rows with -1. More visits per browser would make it matter more; no crawl here shows that.

Derived sendBeacon rows, checked where R recorded both (RL-10k-A): 95.6 % of 14,703 calls found again; 34 % of the derived rows have no recorded call.
Filled: visit, tab, frame, document_url, top_level_url, arguments (URL made absolute; body), time (of the request, 0.4 s later). NULL: script_url, script_line, script_col,
func_name, script_loc_eval, call_stack, page_scoped_event_ordinal. Not recoverable: calls that sent nothing. Marked by a negative id.
One stealth row where legacy writes two: only in a window reused from about:blank; at most 8 candidate rows in 268,000 (R).

## What these crawls cannot show
| not covered | tests | open |
|---|---|---|
| several visits per browser | test_storage_controller (records between and after visits), test_storage_instrument (writes while leaving), test_command_thread | a long real crawl; the change of visit_id is only visible there |
| stateful profiles | test_profile (save, load, seed, crash), test_browser_manager | profile growth over many visits |
| native and headless (these crawls used xvfb) | headless: most browser tests | native: nothing; headless: real pages |
| Parquet | storage/ (providers, arrow cache, compression), test_storage_instrument, test_rebuild_javascript_cookies; `convert.py` reads SQLite only | a crawl; symbol and sendBeacon conversion |
| correctness of the additional JavaScript rows | test_stealth and test_js_instrument on test pages | real pages: that a row is new does not show that it is right |
| save_content | test_http_instrumentation (hashes, whole body) | real pages, load |
| callstack_instrument | its one test is skipped | nothing |
| interaction | test_browse_command, test_simple_commands | real pages |
| other Firefox versions, legacy instrument on master | legacy: test_js_instrument, RL-10k | - |

## Rehearsals before the freeze, and what they changed
Same build against itself (RR, LL, SS): no LOSS, 0 of about 700 groups, no column; some measures UNDECIDED for lack of sites. RL-10k: no LOSS in nine measures, 1 of 3,607 groups.
**The first trial at full size** (`out/trial10k`, L in RL-10k-B against S in SL-10k-A, reference RL-10k-A, 7,126 sites, run at 16:03 UTC before the first freeze and not named in it) **gave LOSS** for requests (+1.31 [1.11, 1.52] points)
and responses (+1.34 [1.13, 1.57]), and still does. The reference was crawled together with the old arm, which favours that arm; for RN-10k both arms are equally far from it. It shows that rule 1 can say LOSS for a build
without a known recorder loss.
Planted losses: `out/planted`, `out/swapped`, `out/sweep-RR`, `out/sweep-RL`. Four changes came from this:
1. Shares were pooled over all keys; a few pages with hundreds of advertising redirects gave a false LOSS (RR, +10.6 % [2.5, 19.9]). Now a mean over sites.
2. p was the larger of z and sign test at any number of sites; that hid a difference with a clear interval in `internal.py`. Now the sign test only below 30 sites.
3. A random loss of 5 % of JavaScript rows was hidden by gains. Now the rows of keys found by both decide too.
4. A symbol missing on 10 % of its sites was hidden by gains on other sites. Now groups are also compared on the sites of the reference crawl.
What the rules notice (`out/sweep-RR`, 722 sites, and `out/sweep-RL`, 6,895; written at 16:14 and 16:17 UTC, just after the first freeze, and named here for that reason):
requests lost at random: LOSS from 2 %, "some loss" from 0.5 %. A symbol or resource type gone on some sites: reported from about 12 to 22 sites on. NULL in a column: from 0.1 % of rows.
JavaScript rows lost at random, with the wider intervals: LOSS from 5 to 10 % where the arms are otherwise alike (RR); 10 to 20 % in S against R. Below that, UNDECIDED.
JavaScript that is lost on a few sites is seen by rules 3 and 4, not by rule 1.
With the wider intervals the null pairs (RR, SS, LL) still give no LOSS; "JS symbols per script" is UNDECIDED in all of them for lack of sites, and in S against R at 7,300 sites too, so that may well be its verdict.
`MIGRATED=1` on S, which has the default settings, reports 38 symbols of E4 and E5 as lost; on L, which records them, none (`out/r2-migrated-*`).
Both stages were rehearsed on N's real build with 100 sites (`rehearsal/`); result in the report, not used for anything here.
