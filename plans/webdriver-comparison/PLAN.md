# Analysis plan: does hiding `navigator.webdriver` alone change what websites send to an otherwise detectable crawler?

**In five lines.**
*Question:* do websites send something else to an automated browser that hides the one flag saying "a program is controlling me"?
*Compare:* two browsers that hide the flag and two that show it open the same website at the same moment.
*How many:* 1,500 websites that look for the flag, twice each (once each in the smallest version of the study).
*Yes,* if the checks hold: the two kinds contact different servers more than two equal browsers do, or one kind gets more or fewer answers. *No:* neither, the answer counts agree within 3 %, and the controls rule out that the browsers disturb each other.
*Undecided:* anything else.

## 1. Question and hypotheses

A crawler built on Firefox can hide `navigator.webdriver` from pages. It remains recognisable in other ways (virtual display, fixed window size, empty profile, no interaction, one busy address, a changed order of names on `window`, the recorder's own timing). We ask what hiding **this one property alone** changes.

**Part A (confirmatory).** Our recorder only. `stealth` hides the property; `stealth-webdriver` ("visible") shows it. The two differ in one entry of one explicit settings list (the override can itself be timed).

On sites whose scripts test the property:

- **H1a (hosts).** The sets of request hosts differ more between a hidden and a visible visit than between two visits of the same variant made at the same moment. One-sided by construction.
- **H1b (responses).** The mean over sites of the clipped log2 difference in HTTP responses, hidden minus visible (§4), is not 0. Two-sided: we expect more when hidden, but block and challenge pages or bot-only scripts can act either way.

H1b **replicates** an exploratory result on new visits: an earlier comparison of the same two configurations on 1,000 sites found +0.049 log2 [0.020, 0.085] more responses with the property hidden. That number was known when the margin (§6) was chosen. 143 of the 1,500 detector sites below were in that comparison.

**Part B (secondary, descriptive).** Three recorders: `legacy` (old, inside the page, property visible), `wpmhide` (a published hardened recorder ported by us, hidden), ours. `legacy` differs in the recorder **and** the property: every comparison with it is **confounded**.

## 2. Sites

Frame: a top-10,000 popularity list crawled shortly before this study. Three strata, random draws with a fixed seed from that crawl:

| stratum | definition | drawn (of eligible) | role |
|---|---|---|---|
| detector | completed, main document below 400, and a received script contains `navigator.webdriver` or `navigator["webdriver"]` (comments removed) | 1,500 (2,812) | primary |
| no text match | completed, below 400, no such text. Such pages may still read the property | 300 (4,239) | secondary |
| refused | completed, but every main document had an error status (includes plain 404s) | 200 (721) | reported separately, exploratory |

Sites whose connection failed in that crawl are not in the frame: they could not be told apart from dead names. Results are about eligible sites of this list, front pages, from this address, in this week.

## 3. Design

- All visits run on a server the author has been given access to for research, in a university network, from one address. A **group** is four visits to one site whose navigations start together; browser slot and dispatch order are random. Fresh profile per visit, **30 s** on the page after the release, 60 s load limit, virtual display, nothing clicked.
- **A group:** 2 hidden + 2 visible. **All-same groups:** 4 hidden, and separately 4 visible, on the same random 400 detector sites in the same round, at random other times. **B group:** `legacy`, `wpmhide`, `stealth`, `stealth-webdriver`, on 500 **other** detector sites, round 1. No site is in two of: all-same, B, refused. A site gets at most 24 visits (groups repeated after our failures aside) and the job order keeps two groups of a site at least 20 jobs apart.
- **Two rounds**, the second in the same job order. The number of parallel groups is fixed before the start and kept.
- A group is repeated (up to 3 attempts) **only after a failure of ours** (crash, launch, command time-out, storage, broken or unsynchronised gate). What the site does, including a 4xx/5xx answer, a reset, refused or failed connection, or a page that hangs or closes its window after loading, is an **outcome of that attempt** and is not repeated. A hung or closed page counts with the responses recorded. It is a failed visit for the caveat and for "without failed visits" (§6, §9), but not in the share of refused or failed visits (§6, S2).
- **Network:** if all four visits end in a connection error or a load time-out, two fixed hosts outside the sample are probed. If neither answers, it is a failure of ours: the group is repeated and the try is not counted. A group cut off because the runner was stopped does not count either.

## 4. Primary outcomes

**Tables:** `http_requests` (`visit_id`, `url`), `http_responses` (`visit_id`), both of `openwpm/storage/schema.sql`; the runner's `lockstep_groups` and `lockstep_visits` (`group_id`, `kind`, `attempt`, `variant`, `outcome`, `synced`, `left_together`). Per site and round: the first attempt without a failure of ours.

**(a) Host-set excess.** H = set of host names of a visit's requests. For a 2+2 group: mean Jaccard distance of the 4 hidden–visible pairs **minus** the mean distance of the 2 same-variant pairs. Each group thus carries its own noise floor from the same second. Site value: mean over rounds.

**(b) Responses.** n = rows of `http_responses` of a visit (redirect hops are in another table and not counted; cached responses count; an error page counts with what it got; a failed connection usually 0). For a group: mean of log2(1+n) over the two hidden visits minus that over the two visible, cut to [−2, +2]. Site value: mean over rounds. Its exponential, 2^mean, is a **clipped geometric mean ratio**.

**Why these.** (b) is comparable with earlier work; (a) sees reactions that cancel in a mean. Neither sees a different page from the same hosts with as many requests.

## 5. Tests

The site is the unit.

- **(a):** randomisation test. Within each group, independently, the two "variants" are relabelled (3 possible 2+2 splits; 20,000 draws); p = share of draws with a mean at least as large as observed. Exact under "the property changes nothing", since the labels were assigned to the slots at random.
- **(b):** two-sided sign-flip permutation test on the site values (20,000 draws). Exact if the property changes nothing, whatever sites share; for a zero clipped mean with varying effects it is approximate. Not a test of the median or of the uncut mean.
- **Correction:** Holm over (a) and (b), 0.05.
- Intervals: percentile bootstrap over sites, 95 % and 90 %. Code: `analysis/analyze.py`; its `verdicts` are the confirmatory result.

## 6. Margin, verdicts and checks, all computed by the code

**Margin for (b): 3 %**, ±log2(1.03) = ±0.0426. A published comparison reported 2 to 5 % more requests with a hardened recorder.

| (b) | reported as |
|---|---|
| Holm p < 0.05 | **different** (or **different, below the margin** if also equivalent) |
| else: 90 % interval inside the margin, **with and without failed visits**, and ≥ 1,200 sites | **mean count equivalent within 3 %** |
| else | **inconclusive** (marked underpowered below 750 sites) |

(a) is reported as "differ more between than within" or "not shown" (underpowered below 750), with its interval. **"No change found"** only if (a) is not shown, (b) is equivalent **and interference is ruled out beyond the tolerances**; the sentence gives the upper 95 % bound of (a). If only the last is missing: "no change shown, interference not ruled out". In every other case, also if (b) depends on the cut, the joint verdict is "see the two statements". The headline also says if the tests with and without the cut disagree, or (a) is not shown without failed visits.

**One vendor.** Only for a positive result: the mean is recomputed without the sites of each of the ten most common hosts of scripts reading the property. If one of these is under half the full mean or has the other sign, the code adds "carried largely by the sites of one vendor". No floor or verdict applies to these subsets.

Checks that replace or mark the verdicts:

- **Invalid:** more than 1 % of visits reading `navigator.webdriver` (`javascript.value`) in `stealth` or `stealth-webdriver` see the wrong value, or none reads it.
- **Unreliable:** interference is shown or could not be measured: comparing group means of the same site and round, hidden in A against all-hidden, visible in A against all-visible, and the hidden–visible difference against (all-hidden − all-visible): a 95 % interval excludes 0 and the mean exceeds the margin; the first two comparisons also for the share of refused or failed visits with 1 point as the tolerance.
- *Ruled out* means every such 90 % interval lies inside its tolerance.
- **Always reported (secondary):** all-hidden minus all-visible, responses and refused or failed visits. No visit there shares a group with the other kind, but the two are not simultaneous. If interference is shown, this is the estimate we discuss.
- **Caveat:** failed visits (connection failed, page hung or closed) differ between hidden and visible (p < 0.05 or more than 1 point).
- Part B comparisons with a variant failing the value check are marked invalid.

## 7. Secondary outcomes

**W (hidden − visible, A groups, detector sites unless stated), Holm over the four at 0.05**, "shown" or "not shown", no equivalence: S1 log2(1+distinct (host, cookie name) in `Set-Cookie` of `http_responses.headers`); S2 share refused or failed (no main document answer, status ≥ 400, or connection failure); S3 outcome (b) on sites where a visit of the group recorded a read of the property; S4 outcome (b) on the no-text-match stratum.

**Part B (B groups), descriptive: means with intervals, no tests.** Pairs `stealth`−`wpmhide`, `stealth`−`legacy` (confounded), `wpmhide`−`legacy` (confounded): responses, and log2(1+distinct members recorded) from `javascript.symbol`, `.operation`, restricted to the reads and calls all three record by default (`analysis/properties.tsv`, 230 names). The latter says who saw more members, not which records are correct. A page that blocks the old recorder counts, with nothing recorded; also shown without such visits. `wpmhide` can break pages, which mixes with detection.

## 8. Sample size and power

Planning spread, from earlier crawls (spreads only): per-site value of (b) over two rounds, SD 0.33. Sites needed for 90 %:

| goal | SD 0.33 | SD 0.49 (×1.5) |
|---|---|---|
| detect a 3 % difference (α 0.025) | 750 | 1,640 |
| "equivalent", true effect 0 | 650 | 1,430 |
| "equivalent", true effect 1 % | 1,170 | 2,580 |
| "equivalent", true effect 2 % | 4,700 | 10,400 |

So a true effect of 1–2 % may end as "different, below the margin" or "inconclusive". With 1,500 detector sites (only failures of ours remove one) the design has room for a spread somewhat above plan. The code reports the power reached with the observed spread, for difference and for equivalence.

Simulation of the whole decision (`analysis/simulate.py`, 300 repetitions; 1,500 sites, 400 per all-same kind, 2 rounds). Share of runs:

| situation | (a) rejects | (b) rejects | (b) equivalent | "no change found" | interference shown |
|---|---|---|---|---|---|
| no effect | 0.02 | 0.01 | 1.00 | 0.96 | 0.00 |
| shift at margin | 0.06 | 1.00 | 0.05 | 0.00 | 0.00 |
| vendors react in random directions, mean 0 over vendors | 0.03 | 0.15 | 0.99 | 0.81 | 0.00 |
| 3 extra hosts on 2 % of sites | 0.85 | 0.05 | 0.99 | 0.15 | 0.00 |
| 3 % refuse visible, reset | 1.00 | 1.00 | 0.00 | 0.00 | 0.00 |
| 3 % reset, spoils the address | 0.03 | 0.03 | 0.00 | 0.00 | 1.00 |
| 1 % reset, spoils the address | 0.04 | 0.02 | 0.63 | 0.07 | 0.37 |
| no effect, 300 control sites | 0.04 | 0.04 | 1.00 | 0.90 | 0.00 |

With no effect, error rates stay below 0.05. (a) finds a host change on 2 % of sites that (b) misses. Blocking that spreads to the hidden browser is seen at 3 % of sites; at 1 % it mostly is not, but "no change found" is then given in only 7 % of runs.

A rejection means the property changed the outcome on these sites, with the vendors active in this week. It does not say other vendors or weeks give the same mean; intervals and equivalence have the same limit.

## 9. Exclusions, missing data, sensitivity

- Only failures of ours remove data: a round without a usable group after 3 attempts is missing; nothing is imputed; a site with one round counts with it. Load time-outs are kept. No site is removed by hand; the cut at ±2 is the only outlier rule.
- Reported: groups tried and usable per kind; visits and failures (ours, the site's) per variant; failures of ours per variant within A groups.
- Sensitivity, never replacing the primary: without groups with a failed visit; without the cut; without sites of the earlier comparison; median and shares up/down; by round; without each of the ten vendors. Descriptive: status classes and resource types per variant.

## 10. Stopping rule and run

Collection ends when both rounds are done or on **2027-01-02 23:59 local time**. Jobs are in random order, so a truncated round is a random subset. No outcome is looked at before the end; only counts of attempts and failures and the health check are watched. Nothing is added afterwards.

**Health check**, automatic, every 10 minutes. For each variant with at least 20 successful visits in the last hour, three **recording checks**: 90 % of them recorded a request; 50 % of those whose main document came with a status below 400 recorded a JavaScript row; `navigator.webdriver` was read, with the declared value in 99 % of reads. It prints only "ok" or which check failed for which variant: no numbers, no comparison between variants. Every line is kept in a log that is released. Other warnings (disk, memory, network, stalled or repeated groups) discard nothing. **If a recording check fails:** stop, fix, log a deviation. All groups, of every kind and variant, that started later than one hour before the last line in which that check was made and passed for that variant (without one: from the start) and before the stop are discarded, whatever they recorded, also if no fault is found. These times come only from the log. They are run again after the fix; what the deadline does not allow stays missing (`--discard` in the analysis).

Before the first counted visit (all discarded): one image with all recorders; local pages with more than one parallel group, the value check, a page that answers differently to the visible browser and one that resets it, run through the analysis; seconds per group on at most 50 sites outside the sample.

**Size of the study.** At most 45 hours of crawling. With the measured s seconds per group and G parallel groups, the largest tier with attempts × s / (3,600 × G) ≤ 45 is taken, **before registration**:

| tier | strata drawn | all-same sites per kind | B sites | rounds | groups | visits |
|---|---|---|---|---|---|---|
| full | 1,500 + 300 + 200 | 400 | 500 | 2 | 6,100 | 24,400 |
| reduced | 1,500 + 200 | 300 | 300 | 2 | 4,900 | 19,600 |
| minimum | 1,500 + 200 | 400 | 300 | 1 | 2,800 | 11,200 |

Attempts are taken as groups × 1.1 (6,710; 5,390; 3,080).

**Registered tier: full ; G: 4 ; SHA-256 of its `strata.csv` and job files:** `strata.csv` 1b4916cc8afe828ab8c82613310a23a58f82644bf25f9464aee071621c9874ee; `jobs-round1.tsv` 46239cfa8410c89930098a4ead5f682d82fd50edc864093fb4e66cc5f043578b; `jobs-round2.tsv` d1cbab7f276d9e6309207f151bbed025a514fabab3a2357176f31f992f019436.

A pilot of 50 sites outside the sample was used for timing and recording checks; no hidden–visible comparison was computed and its data was deleted.

## 11. Exploratory, limits, deviations

**Exploratory:** arrival and dispatch order; refused stratum; first/third party; resource types; block lists; storage; effects by rank or category; overlap with a published study's detector list, if obtained; anything not named above.

**Limits.** One address, network and week; front pages, no clicks (consent banners may hold back traffic in every variant). Detection by text misses obfuscated code and includes scripts that never act. The crawler stays recognisable otherwise, so a null says only that this property adds nothing **given the rest**. Interference is measured within simultaneous groups; a reputation that lasts hours or crosses sites is not. If about 1 % of sites spoil the address, it is seldom shown, and a wrong "no change found" remains possible (7 % in simulation). No browser without a recorder is run: results hold for a crawler with our recorder running. The maintainer of the crawler and of our recorder is the author, who also ported the competing one (conflict of interest; see the registration).

**Deviations** are written down with date, reason and whether outcomes had been seen; the planned analysis is still run and reported. A **bug** is a place where code differs from this text; only then may the code change, and both outputs are kept.
