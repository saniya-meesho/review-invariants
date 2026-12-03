# Brief template

Use these sections in this order. Leave out a section only if it would be empty, except
"Couldn't check", which always appears. The order is fixed: executive summary, reading plan, risky
spots, history, blast radius, questions, already raised, walkthrough, team invariants, out of scope,
couldn't check.

Keep it to about 1,400 words, not counting links and file paths. Most of that is the walkthrough.

```markdown
## Review brief: <PR title> (#<n>)

### Executive summary
**In one line:** <what the PR does, in plain words>.
**Size:** +<added>/-<removed> in <files> files → about **<careful> lines need a careful read** (~<min> min).
Set aside: <generated n · tests n · docs n · identical env configs n · format-only n · moved lines n>.
**Risk:** Low | Medium | High: <one clause naming the main reason>.

### Reading plan
1. **<Story name>**: READ CAREFULLY, ~<min> min
   <file:lines>, <file:lines>. <One line on what it does.>
2. **<Story name>**: SKIM, ~<min> min
   ...

### Risky spots
- **<file:line>: <what could go wrong, concretely>.** <evidence: signal, history, invariant or caller>.

### History on these lines
- <PR #n / incident KEY-n, date>: "<short quote of the past comment or fix>". <link>

### Blast radius
- `<Symbol>` <signature changed/removed>: <n> other references; <updated or NOT updated: file:line>.

### Questions only you can answer
1. <question> (<file:line>)
2. ...

### Already raised
<threads: N open of M (W waiting on the author, A answered but not resolved)>.
- Waiting: <who, file:line, the ask in a few words>.
- Answered, not resolved: <who asked what> → author: <their reasoning>. Say if you agree with the pushback.
<latest bot verdict per bot in one line; human approvals / change requests>.

### Walkthrough (every file, in the order to read it)
1. `<path>` (<new|modified|deleted|renamed>, +<a>/-<r>) · READ: <what this file does in this PR, 1–2 sentences>.
   **Look for:** <the one thing to check here, with file:line>.
2. `<path>` (…) · SKIM: <one line: what it covers or why it needs little attention, e.g. "tests X: …", "same change as application-prd.yml", "comments only">.
...
N. `<path>` (…) · SKIP: <generated / docs / lock file>.

### Team invariants
- [<id>] <rule>. **<Holds / Looks violated / Can't tell>** at <file:line>.

### Out of scope (not in the ticket)
- <change> (<file:line>): <CAT-123 / the description doesn't mention it>.

### Couldn't check
- <source that failed or was skipped>.
```

Walkthrough rules:
- Every file in the PR appears exactly once, numbered, in the order a reviewer reading the whole PR
  should open them. Start from the digest's "Reading order for every file".
- READ files get what the file does plus one **Look for**. SKIM and SKIP files get one line.
- Put a test right after the file it covers, and identical env configs right after the one you read.
- With many docs or generated files, you can list several on one numbered line under a shared
  reason, but every path must still be named.

## Example (abridged)

```markdown
## Review brief: CAT-519 Switch price validation to style code (#7)

### Executive summary
**In one line:** Price validation now looks up Redis by seller style code instead of catalog ID, and records which supplier last used each style code.
**Size:** +27/-16 in 7 files → about **14 lines need a careful read** (~5 min).
Set aside: generated 1 · tests 1 · format-only 1 · moved lines 3.
**Risk:** High: the change goes against a saved team invariant on the same code, and one caller no longer compiles.

### Reading plan
1. **Lookup key change**: READ CAREFULLY, ~3 min
   PriceValidator.java:11-18. Switches the key from catalogId to styleCode, adds a `seen:` write, wraps the body in try/catch.
2. **Key normalisation moved**: SKIM, ~1 min
   KeyUtil.java (moved from PriceValidator, unchanged).
3. **Config and worker**: READ CAREFULLY, ~1 min
   application.yml:2-3, cmd/worker/main.go:5-8.

### Risky spots
- **PriceValidator.java:16: empty `catch (Exception e) {}`.** Redis failures now return `false` with no log, so sellers get "invalid price" during a Redis outage.
- **PriceValidator.java:12: null guard on the ID was removed.** A null styleCode will throw a NullPointerException inside the try, which the empty catch then hides.
- **main.go:7: `go fmt.Println(it)` with no wait.** The function returns before the goroutines finish, and the `workers` argument is never used.

### History on these lines
- PR #117 (hotfix, CAT-482): "Empty hash from Redis means the key was evicted, not that price is valid." https://github.com/Meesho/catalog-pricing/pull/117#discussion_r9

### Blast radius
- `validate(String, double)` → `validate(String, double, String)`: 1 other reference, **NOT updated**: UploadService.java:6 still passes 2 arguments (build will fail).

### Questions only you can answer
1. Is the invariant still valid, or does CAT-519 intend to replace it? If it does, should the invariant be updated? (PriceValidator.java:13)
2. Can two suppliers share a style code? If they can, `seen:<styleCode>` gets overwritten. (PriceValidator.java:14)
3. Is a 24h price cache TTL acceptable when sellers change prices during the day? (application.yml:2)

### Already raised
1 open thread of 1, waiting on the author: mReview, empty catch at PriceValidator.java:16. CodeRabbit: walkthrough only.

### Walkthrough (every file, in the order to read it)
1. `KeyUtil.java` (new, +8) · SKIM: the key normaliser moved out of PriceValidator unchanged. Read first because the lookup key is built with it.
2. `PriceValidator.java` (modified, +8/-11) · READ: `validate` now takes a style code and supplier id, reads `price:<normalised styleCode>` from Redis, writes `seen:<styleCode>`, and wraps everything in try/catch.
   **Look for:** the empty catch (:16), the removed null guard (old :12), and the key change against the saved invariant (:13).
3. `PriceValidatorTest.java` (new, +2) · SKIM: tests PriceValidator, but has no assertions.
4. `UploadService.java` (modified, +1/-1) · SKIM: formatting only, but it still calls the old 2-argument `validate` (:6).
5. `application.yml` (modified, +2/-1) · READ: cache TTL 1h → 24h and a new `retry-limit: 10`.
   **Look for:** whether 24h is acceptable for prices that change during the day (:2).
6. `cmd/worker/main.go` (modified, +3/-3) · READ: `ProcessBatch` gains a `workers` argument and starts a goroutine per item.
   **Look for:** no WaitGroup, so it returns before the work finishes (:7); `workers` is never used.
7. `internal/gen/mock_redis.go` (new, +3) · SKIP: generated mock.

### Team invariants
- [inv-324482] Key price lookups on system catalog ID, never on seller Style Code. **Looks violated** at PriceValidator.java:13.

### Out of scope (not in the ticket)
- MAX_RETRIES 3 → 10 (PriceValidator.java:6) and redis-ttl 3600 → 86400 (application.yml:2): CAT-519 covers only the lookup key.
- ProcessBatch now starts one goroutine per item (main.go:7): unrelated to pricing.

### Couldn't check
- Nothing skipped.
```
