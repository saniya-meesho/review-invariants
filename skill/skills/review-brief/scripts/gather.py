#!/usr/bin/env python3
"""Collect everything a Review Brief needs, so the model only does the judgment work.

Run from inside a local clone of the repo under review.

  gather.py 1234                       # PR number (repo = current clone's GitHub remote)
  gather.py https://github.com/O/R/pull/1234
  gather.py --local origin/develop HEAD  # a branch before it is a PR (no GitHub calls needed)

Options:
  --fast              skip blame history and caller search (quick triage only)
  --repo OWNER/REPO   override the GitHub repo
  --out DIR           output folder (default ~/.cache/review-brief/<owner__repo>/<pr-or-branch>)
  --no-gh             never call GitHub (history then relies on '(#123)' in commit subjects)
  --store DIR         central invariant store (see invariants.py)

Writes to the output folder:
  digest.md    compact facts for the brief (read this first)
  digest.json  the same, structured
  focus.patch  diff of the files that need a human read (generated, test, format-only,
               pure-rename files removed)
  tests.patch  diff of test files
Every section that could not be computed says so under "Couldn't check".
"""
import argparse
import collections
import datetime as dt
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import invariants as inv_store  # noqa: E402

# ----------------------------------------------------------------------------- limits
MAX_FILES_FORMAT_CHECK = 300
MAX_BLAME_CALLS = 80
MAX_PR_LOOKUPS = 15
MAX_HISTORY_PRS = 8
MAX_SIGNAL_HITS = 8
MAX_SYMBOLS = 10
SNIPPET = 140

BOT_HINTS = ("[bot]", "coderabbit", "mreview", "m-review", "agentic-review", "sonar", "codecov",
             "github-actions", "dependabot", "renovate")

# ----------------------------------------------------------------------------- file classes
GENERATED = [
    r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|go\.sum|gradle\.lockfile|poetry\.lock)$",
    r"\.pb\.go$", r"_gen\.go$", r"\.gen\.go$", r"zz_generated", r"(^|/)mock_[^/]*\.go$",
    r"(^|/)mocks?/", r"(^|/)generated/", r"(^|/)gen/", r"(^|/)(target|build|dist|out)/",
    r"\.min\.(js|css)$", r"(^|/)vendor/", r"_pb2(_grpc)?\.py$",
    # python / frontend
    r"(^|/)(poetry\.lock|uv\.lock|Pipfile\.lock)$", r"(^|/)__snapshots__/", r"\.snap$",
    r"\.generated\.[jt]sx?$", r"(^|/)__generated__/", r"\.map$",
]
ASSETS = [r"\.(svg|png|jpe?g|gif|webp|ico|woff2?|ttf|eot|otf|mp4|mp3|lottie)$"]
I18N = [r"(^|/)(locales?|i18n|translations?|lang)/.*\.(json|ya?ml|po)$"]
TESTS = [r"_test\.go$", r"(^|/)src/test/", r"Tests?\.java$", r"IT\.java$", r"(^|/)testdata/",
         r"(^|/)tests?/.*\.py$", r"_test\.py$", r"(^|/)conftest\.py$", r"\.stories\.[jt]sx?$", r"(^|/)(cypress|e2e|playwright)/",
         r"(^|/)__tests__/", r"\.(spec|test)\.[jt]sx?$", r"(^|/)test_[^/]*\.py$"]
DOCS = [r"\.(md|rst|txt|adoc)$", r"(^|/)docs?/"]

PATH_SIGNALS = [
    ("db-migration", r"(db/migration|migrations?/|liquibase|flyway|changelog.*\.(xml|ya?ml|sql)$|\.sql$)",
     "Schema/data migration: irreversible in prod; check locking, backfill, rollback and both services sharing the DB."),
    ("app-config", r"(application[^/]*\.(ya?ml|properties)$|(^|/)cac/|(^|/)config/.*\.(ya?ml|json|properties)$|values[^/]*\.ya?ml$|\.conf$)",
     "Runtime config: check env overrides, defaults, and that every deployable has the key."),
    ("dependency", r"(^|/)(pom\.xml|build\.gradle(\.kts)?|settings\.gradle|go\.mod|package\.json|requirements[^/]*\.txt|pyproject\.toml|setup\.py|setup\.cfg|Pipfile)$",
     "Dependency change: check version jumps, transitive conflicts, licence, and why it is needed."),
    ("api-contract", r"(\.proto$|openapi|swagger|(^|/)(dto|request|response|contract|api)s?/|Controller\.java$|_handler\.go$|(^|/)handlers?/)",
     "Public contract: callers in other services may break; check backward compatibility."),
    ("es-mapping", r"(mapping[^/]*\.json$|(^|/)(es|elastic|elasticsearch)/.*\.json$|index[^/]*template)",
     "Elasticsearch mapping/template: field type changes need a reindex; sort/aggregate fields need keyword/doc_values."),
    ("mq-schema", r"(\.avsc$|(^|/)(events?|schemas?|messages?)/)",
     "Event schema: every consumer must handle the new shape; check ordering and replay."),
    ("build-config", r"(^|/)(webpack[^/]*\.[jt]s|vite\.config\.[jt]s|next\.config\.[jt]s|tsconfig[^/]*\.json|babel\.config\.[jt]s|\.babelrc|module-federation[^/]*|\.env[^/]*)$",
     "Build/bundler/env config: affects every page or microfrontend that builds with it."),
    ("ci-deploy", r"(Jenkinsfile|Dockerfile|\.github/workflows/|helm/|k8s/|deploy/|databricks[^/]*\.(ya?ml|json)$|(^|/)jobs?/.*\.(ya?ml|json)$)",
     "Build/deploy change: affects every release of this service."),
]

# ----------------------------------------------------------------------------- line signals
# (id, side '+', '-' or '±', regex, language filter or None, why)
LINE_SIGNALS = [
    ("limits-changed", "±",
     r"(?i)\b\w*(retr(y|ies)|timeout|ttl|max_?attempts|backoff|limit|batch_?size|pool_?size|concurrency|threads?|deadline|expir\w*)[\w.-]*\b\s*\"?\s*(?<![<>!=])(:|=|:=)\s*\"?-?\d",
     None, "Retry/timeout/limit/size value touched: check the old vs new value and the load it allows."),
    ("error-handling", "+",
     r"(catch\s*\(|\.exceptionally\(|\.onErrorResume|recover\(\)|errors\.(Is|As)\(|panic\()",
     None, "Error path added/changed: check the original cause is kept, nothing is silently swallowed, and the caller sees the right error."),
    ("swallowed-error", "+",
     r"(catch\s*\([^)]*\)\s*\{\s*\}|catch\s*\([^)]*\)\s*\{\s*(//.*)?$|if err != nil \{\s*return nil\s*\}|_\s*=\s*err\b)",
     None, "Looks like an error is ignored."),
    ("error-cause-dropped", "+",
     r"(fmt\.Errorf\((?!.*%w).*\berr\b|throw new \w*(Exception|Error)\(\s*\"[^\"]*\"\s*\))",
     None, "A new error is created without wrapping the original (no %w / no cause): the real failure gets hidden in logs and alerts."),
    ("null-guard-removed", "-",
     r"(!=\s*null|==\s*null|Objects\.(isNull|nonNull|requireNonNull)|Optional\.ofNullable|!=\s*nil|==\s*nil|StringUtils\.is(Not)?(Empty|Blank))",
     None, "A null/nil/empty guard was removed: confirm the value can no longer be missing."),
    ("transaction", "±",
     r"(@Transactional|TransactionTemplate|\.Begin(Tx)?\(|\.Commit\(\)|\.Rollback\(\)|isolation\s*=|propagation\s*=)",
     None, "Transaction boundary touched: check atomicity, isolation and what happens on partial failure."),
    ("concurrency", "+",
     r"(synchronized|ConcurrentHashMap|CompletableFuture|@Async|ExecutorService|parallelStream|\bgo func\b|\bgo [\w.]+\(|sync\.(Mutex|RWMutex|WaitGroup|Once)|chan\s+\w+|atomic\.)",
     None, "Concurrency: check shared state, ordering, and goroutine/thread leaks."),
    ("cache", "±",
     r"(?i)(redis|jedis|lettuce|@Cacheable|@CacheEvict|caffeine|\bsetex\b|\.expire\(|\.Set\(ctx|hset|lpush|rpush|cache\w*\.(put|get|set))",
     None, "Cache read/write: check key format, TTL, append-vs-overwrite, and stale data after deploy."),
    ("messaging", "±",
     r"(@KafkaListener|@MqListener|KafkaTemplate|\.send\(|producer\.|consumer\.|\btopic\b|sarama|confluent|ack(nowledge)?\()",
     None, "Message produce/consume: check idempotency, retries/DLQ, ordering and payload compatibility."),
    ("elasticsearch", "±",
     r"(?i)(SearchRequest|BoolQuery|QueryBuilders|\.sort\(|SortOrder|aggregation|\.index\(|BulkRequest|elastic|_mapping|scroll|search_after)",
     None, "ES query/index code: check field types in the mapping, sort on keyword fields, and paging limits."),
    ("db-access", "±",
     r"(@Query|@Entity|@Column|@Table|JdbcTemplate|createQuery|\bSELECT\b|\bUPDATE\b|\bDELETE\b|\bINSERT\b|gorm\.|sqlx\.|\.Exec\(|\.QueryRow)",
     None, "Database access: check indexes, N+1 queries, locking and missing WHERE clauses."),
    ("http-client", "+",
     r"(RestTemplate|WebClient|FeignClient|@FeignClient|OkHttp|http\.(Get|Post|NewRequest)|resty\.)",
     None, "New outbound call: check timeout, retry, circuit breaker and fallback."),
    ("auth-security", "±",
     r"(?i)(@PreAuthorize|@Secured|permitAll|authenticat|authoriz|\bjwt\b|\btoken\b|secret|password|api[_-]?key|csrf|cors)",
     None, "Auth/secret handling: check access control (IDOR), and that no secret is hardcoded or logged."),
    ("pii-logging", "+",
     r"(?i)(log(ger)?\.\w+\(|fmt\.Print|zap\.|logrus).*\b(phone|mobile|email|address|pan|aadhaar|gst|bank|upi)\b",
     None, "Possible PII in logs."),
    ("feature-flag", "±",
     r"(?i)(feature_?flag|isEnabled\(|ab_?test|experiment|toggle|rollout|\bgate\b)",
     None, "Feature flag/experiment: check the default, the off-path, and cleanup."),
    # ---- Python
    ("py-swallowed-error", "+",
     r"^\s*except\s*(Exception|BaseException)?\s*(as\s+\w+)?\s*:\s*(pass|continue|return\b.*)?\s*$",
     ("python",), "Broad except: check the error is re-raised or deliberately absorbed, and that it is logged and counted."),
    ("null-guard-removed", "-", r"\bis (not )?None\b|\bif not \w+\s*:", ("python",),
     "A None/empty guard was removed: confirm the value can no longer be missing."),
    ("py-http-no-timeout", "+", r"\b(requests|httpx)\.(get|post|put|patch|delete|request)\((?!.*timeout)", ("python",),
     "HTTP call without a timeout can hang the worker or job."),
    ("py-mutable-default", "+", r"^\s*def\s+\w+\(.*=\s*(\[\]|\{\}|set\(\))", ("python",),
     "Mutable default argument is shared across calls."),
    ("py-unsafe", "+", r"\b(eval|exec)\(|pickle\.loads?\(|yaml\.load\((?!.*Loader)|subprocess\.\w+\(.*shell\s*=\s*True", ("python",),
     "Unsafe evaluation/deserialisation or shell=True: check the input can't be controlled by a user."),
    ("py-concurrency", "+", r"\b(threading|multiprocessing|concurrent\.futures|asyncio)\b|\bawait\b|ThreadPool|ProcessPool", ("python",),
     "Concurrency: check shared state, event-loop blocking and that pools are closed."),
    ("spark-driver", "+", r"\.(collect|toPandas)\(\)|\.count\(\)\s*(==|>|<|!=)", ("python",),
     "Pulls data to the Spark driver: check the size is bounded, or it can OOM the job."),
    ("spark-cache", "±", r"\.(persist|cache|unpersist)\(", ("python",),
     "Spark cache: check every persist is unpersisted on all paths (including errors), and that cached frames aren't recomputed differently."),
    ("spark-write", "+", r"\.mode\(\s*[\"'](overwrite|append)[\"']|saveAsTable\(|insertInto\(|MERGE\s+INTO|\bDELETE\s+FROM|\bTRUNCATE\b|\bvacuum\b",
     ("python",), "Table write: check the target, overwrite vs append, idempotency on rerun, and schema drift."),
    ("sql-fstring", "+", r"spark\.sql\(\s*f[\"']|\.execute\(\s*f[\"']|f[\"'][^\"']*\b(SELECT|INSERT|UPDATE|DELETE|MERGE)\b[^\"']*\{", ("python",),
     "SQL built with an f-string: check no value comes from user or upstream data (injection, quoting)."),
    ("py-datetime", "+", r"datetime\.(now|utcnow|today)\(\)|time\.time\(\)", ("python",),
     "Wall-clock time: check the time zone (IST vs UTC) and that reruns/backfills get the right date."),
    # ---- Frontend (JS/TS/React)
    ("fe-xss", "+", r"dangerouslySetInnerHTML|\.innerHTML\s*=|\beval\(|new Function\(|document\.write", ("ts",),
     "Raw HTML/eval: check the content is sanitised and never user-controlled."),
    ("fe-storage-secret", "+", r"(localStorage|sessionStorage)\.setItem\(.*(token|auth|jwt|session|password)", ("ts",),
     "Credentials in web storage are readable by any script on the page."),
    ("fe-effect", "+", r"\buse(Effect|LayoutEffect|Callback|Memo)\(", ("ts",),
     "Hook with dependencies: check the dependency array (stale values, render loops) and cleanup."),
    ("fe-timer", "+", r"\bset(Timeout|Interval)\(", ("ts",),
     "Timer: check it is cleared on unmount and long delays (>24.8 days) are chunked."),
    ("fe-list-key", "+", r"key=\{\s*(i|idx|index)\s*\}", ("ts",),
     "Array index as React key: items re-render wrongly when the list is reordered or filtered."),
    ("fe-debug", "+", r"\bconsole\.(log|debug)\(|\bdebugger\b", ("ts",), "Debug output left in."),
    ("fe-env", "+", r"process\.env\.|import\.meta\.env\.|window\.__\w+", ("ts",),
     "Env/global config: check every environment defines it and nothing secret ships to the browser."),
    ("fe-api", "±", r"\b(fetch|axios(\.\w+)?|useQuery|useMutation|apiClient\.\w+|http\.\w+)\(|/api/v?\d", ("ts",),
     "API call: check error and loading states, retries, and that the backend contract matches."),
    ("fe-routing", "±", r"\b(navigate|router\.(push|replace)|history\.push|window\.location|<Route\b|path\s*:\s*[\"'`]/)", ("ts",),
     "Navigation/route change: check deep links, back button and analytics on the old path."),
    ("fe-analytics", "±", r"\b(track|logEvent|sendEvent|analytics\.\w+|gtag|dataLayer\.push)\(", ("ts",),
     "Analytics event: check name and payload match what dashboards expect; renames break funnels."),
    ("fe-a11y", "+", r"<img(?![^>]*\balt=)[^>]*>|<(div|span)[^>]*\bonClick=", ("ts",),
     "Accessibility: image without alt, or a click handler on a non-interactive element."),
    ("time-money", "+",
     r"(?i)(LocalDateTime\.now|new Date\(|time\.Now\(\)|ZoneId|TimeZone|\bdouble\b.*(price|amount|mrp)|float64.*(price|amount|mrp)|BigDecimal|RoundingMode)",
     None, "Time zone or money arithmetic: check IST/UTC, and that money is not a float."),
]

JAVA_SIG = re.compile(r"^\s*(public|protected)\s+(static\s+)?(final\s+)?[\w<>\[\],.?\s]+?\s+(\w+)\s*\(")
JAVA_TYPE = re.compile(r"^\s*public\s+(final\s+|abstract\s+)?(class|interface|record|enum)\s+(\w+)")
GO_SIG = re.compile(r"^func\s+(\([^)]*\)\s*)?([A-Z]\w*)\s*\(")
JIRA_KEY = re.compile(r"\b([A-Z][A-Z0-9]{1,9}-\d+)\b")
PR_IN_SUBJECT = re.compile(r"(?:\(#(\d+)\)|Merge pull request #(\d+))")
STRONG_FIX = re.compile(r"(?i)\b(revert(ed|s)?|hotfix|hot-fix|rollback|roll back|incident|outage|sev[0-9]|postmortem|rca|urgent|prod issue)\b")
FIX_WORDS = re.compile(r"(?i)(\b(revert|hotfix|hot-fix|rollback|incident|outage|fix(es|ed)?|bug)\b|^fix(\(|:))")


# ----------------------------------------------------------------------------- helpers
def run(cmd, check=False, cwd=None, timeout=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, errors="replace", timeout=timeout)
    except FileNotFoundError:
        return 127, "", cmd[0] + " not found"
    except subprocess.TimeoutExpired:
        return 124, "", " ".join(cmd[:3]) + " timed out"
    if check and p.returncode != 0:
        raise RuntimeError(" ".join(cmd) + ": " + p.stderr.strip())
    return p.returncode, p.stdout, p.stderr


def git(*args, check=False):
    return run(["git"] + list(args), check=check)


def gh_ok():
    code, _, _ = run(["gh", "auth", "status"])
    return code == 0


def gh_json(args, want=None):
    """Run gh and parse JSON. want=list/dict drops results of the wrong shape.
    `gh api --paginate` prints one JSON array per page back to back; merge them."""
    code, out, err = run(["gh"] + args)
    if code != 0 or not out.strip():
        return None
    try:
        data = json.loads(out)
    except ValueError:
        data, dec, i, text = [], json.JSONDecoder(), 0, out.strip()
        try:
            while i < len(text):
                part, i = dec.raw_decode(text, i)
                data.extend(part if isinstance(part, list) else [part])
                while i < len(text) and text[i].isspace():
                    i += 1
        except ValueError:
            return None
    if want is not None and not isinstance(data, want):
        return None
    return data


def any_match(path, patterns):
    return any(re.search(p, path) for p in patterns)


def lang_of(path):
    if path.endswith(".java") or path.endswith(".kt"):
        return "java"
    if path.endswith(".go"):
        return "go"
    if path.endswith((".py", ".pyi")):
        return "python"
    if path.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue")):
        return "ts"
    return "other"


def clip(s, n=SNIPPET):
    s = s.strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def repo_from_remote():
    code, out, _ = git("remote", "get-url", "origin")
    if code != 0:
        return None
    m = re.search(r"github\.com[:/]+([^/]+)/([^/]+?)(\.git)?$", out.strip())
    return m.group(1) + "/" + m.group(2) if m else None


# ----------------------------------------------------------------------------- diff parsing
def parse_diff(text):
    """Unified diff (git diff -M) -> list of file dicts with hunks and numbered lines."""
    files, cur, hunk = [], None, None
    old_ln = new_ln = 0
    for raw in text.splitlines():
        if raw.startswith("diff --git "):
            m = re.match(r"diff --git a/(.*) b/(.*)$", raw)
            cur = {"old": m.group(1) if m else "", "path": m.group(2) if m else "", "status": "M",
                   "similarity": None, "binary": False, "hunks": []}
            files.append(cur)
            hunk = None
            continue
        if cur is None:
            continue
        if raw.startswith("new file mode"):
            cur["status"] = "A"
        elif raw.startswith("deleted file mode"):
            cur["status"] = "D"
        elif raw.startswith("similarity index"):
            cur["similarity"] = int(re.findall(r"\d+", raw)[0])
        elif raw.startswith("rename from "):
            cur["status"] = "R"
            cur["old"] = raw[len("rename from "):]
        elif raw.startswith("rename to "):
            cur["path"] = raw[len("rename to "):]
        elif raw.startswith("copy from "):
            cur["status"] = "C"
            cur["old"] = raw[len("copy from "):]
        elif raw.startswith("Binary files"):
            cur["binary"] = True
        elif raw.startswith("@@"):
            m = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)", raw)
            if not m:
                continue
            old_ln, new_ln = int(m.group(1)), int(m.group(3))
            hunk = {"old_start": old_ln, "old_len": int(m.group(2) or 1),
                    "new_start": new_ln, "new_len": int(m.group(4) or 1),
                    "context": m.group(5).strip(), "lines": []}
            cur["hunks"].append(hunk)
        elif hunk is not None and raw[:1] in "+- " and not raw.startswith(("+++", "---")):
            kind = raw[0]
            if kind == "+":
                hunk["lines"].append(("+", new_ln, raw[1:]))
                new_ln += 1
            elif kind == "-":
                hunk["lines"].append(("-", old_ln, raw[1:]))
                old_ln += 1
            else:
                old_ln += 1
                new_ln += 1
    return files


def is_trivial(line, lang):
    s = line.strip()
    if not s or s in "{}();,":
        return True
    if s.startswith(("//", "/*", "*", "#")):
        return True
    if lang == "java" and (s.startswith("import ") or s.startswith("package ") or s.startswith("@Override")):
        return True
    if lang == "go" and (s.startswith("import") or s.startswith("package ") or re.fullmatch(r'(\w+\s+)?"[\w./-]+"', s)):
        return True
    if lang == "python" and (re.match(r"(import\s|from\s+\S+\s+import\s)", s) or s in ('"""', "'" * 3, "else:", "try:", "pass")):
        return True
    if lang == "ts" and (re.match(r"(import\s|export\s+\*\s+from\s|\}\s*from\s+['\"])", s)
                         or re.fullmatch(r"</?[\w.]*\s*/?>|/>|\)\}?;?|\}\)?;?|\]\)?;?|[\w-]+=\{?[\w.'\"]*\}?", s)):
        return True
    return False


# ----------------------------------------------------------------------------- main stages
def classify(files, base, head, use_git, notes):
    checked = 0
    for f in files:
        p = f["path"]
        f["lang"] = lang_of(p)
        f["added"] = sum(1 for h in f["hunks"] for l in h["lines"] if l[0] == "+")
        f["removed"] = sum(1 for h in f["hunks"] for l in h["lines"] if l[0] == "-")
        if f["binary"]:
            f["kind"] = "binary"
        elif any_match(p, GENERATED):
            f["kind"] = "generated"
        elif any_match(p, ASSETS):
            f["kind"] = "asset"
        elif any_match(p, I18N):
            f["kind"] = "i18n"
        elif any_match(p, TESTS):
            f["kind"] = "test"
        elif any_match(p, DOCS):
            f["kind"] = "docs"
        else:
            f["kind"] = "prod"
        if f["kind"] == "prod" and f["status"] in ("A", "M") and f["added"]:
            head_lines = [l[2] for h in f["hunks"][:1] for l in h["lines"][:8] if l[0] == "+"]
            if any(re.search(r"(?i)(code generated|auto-?generated).*(do not edit|DO NOT EDIT)?", l) for l in head_lines):
                f["kind"] = "generated"
        f["pure_rename"] = f["status"] in ("R", "C") and not f["hunks"]
        f["format_only"] = False
        if use_git and f["kind"] == "prod" and f["status"] == "M" and checked < MAX_FILES_FORMAT_CHECK:
            checked += 1
            code, out, _ = git("diff", "-w", "--ignore-blank-lines", base, head, "--", p)
            f["format_only"] = code == 0 and not out.strip()
    if use_git and checked >= MAX_FILES_FORMAT_CHECK:
        notes.append("Formatting-only check stopped after %d files." % MAX_FILES_FORMAT_CHECK)


ENV_FILE = re.compile(r"^(.*?)[-_.](dev|int|lcl|local|prd|prod|stg|staging|tst|test|qa|uat|preprod|sandbox)(\.(ya?ml|properties|json|conf|env))$", re.I)


def group_env_configs(files):
    """application-dev.yml, -stg.yml, -prd.yml … carrying the same edit are read once.
    Returns groups with the files that differ from the representative (usually prd)."""
    groups = collections.defaultdict(list)
    for f in files:
        m = ENV_FILE.match(f["path"])
        if m and f["kind"] == "prod" and f["hunks"]:
            groups[m.group(1) + "<env>" + m.group(3)].append((m.group(2).lower(), f))
    out = []
    for key, members in groups.items():
        if len(members) < 2:
            continue
        def sig(f, kind):
            return collections.Counter(l[2].strip() for h in f["hunks"] for l in h["lines"] if l[0] == kind and l[2].strip())
        rep_f = next((f for env, f in members if env in ("prd", "prod")), members[0][1])
        rp, rm = sig(rep_f, "+"), sig(rep_f, "-")
        same, differ = [], []
        for env, f in members:
            if f is rep_f:
                continue
            fp, fm = sig(f, "+"), sig(f, "-")
            if fp == rp and fm == rm:
                f["env_dup_of"] = rep_f["path"]
                same.append(f["path"])
            else:
                differ.append({"file": f["path"],
                               "only_here": sorted(((fp - rp) + (fm - rm)).elements())[:6],
                               "only_in_rep": sorted(((rp - fp) + (rm - fm)).elements())[:6]})
        out.append({"group": key, "rep": rep_f["path"], "same": same, "differ": differ})
    return out


def find_copies(files):
    """Files whose edit is an exact copy of another file's edit (e.g. a helper duplicated into two
    packages) are read once. Same-named files with mostly the same added lines are flagged as
    near-copies so the reviewer compares them instead of reading both in full."""
    def sig(f, kind):
        return collections.Counter(l[2].strip() for h in f["hunks"] for l in h["lines"] if l[0] == kind and l[2].strip())
    prod = [f for f in files if f["kind"] == "prod" and not f.get("env_dup_of") and f["status"] != "D" and f["hunks"]]
    seen, out = {}, []
    for f in sorted(prod, key=lambda f: f["path"]):
        plus, minus = sig(f, "+"), sig(f, "-")
        if sum(plus.values()) < 8:
            continue
        key = (frozenset(plus.items()), frozenset(minus.items()))
        if key in seen:
            f["env_dup_of"] = seen[key]
            out.append({"file": f["path"], "copy_of": seen[key], "exact": True})
        else:
            seen[key] = f["path"]
    by_name = collections.defaultdict(list)
    for f in prod:
        if not f.get("env_dup_of"):
            by_name[re.sub(r"[^a-z0-9]", "", f["path"].rsplit("/", 1)[-1].lower())].append(f)
    for group in by_name.values():
        if len(group) < 2:
            continue
        group.sort(key=lambda f: -f["added"])
        rep_f = group[0]
        rp = sig(rep_f, "+")
        for f in group[1:]:
            fp = sig(f, "+")
            if sum(fp.values()) < 8 or sum(rp.values()) < 8:
                continue
            common = sum((rp & fp).values())
            if common and common >= 0.5 * min(sum(rp.values()), sum(fp.values())):
                f["near_copy_of"] = rep_f["path"]
                out.append({"file": f["path"], "copy_of": rep_f["path"], "exact": False,
                            "shared": common, "lines": sum(fp.values())})
    return out


def mark_moved(files):
    """Added lines whose exact (whitespace-normalised) text was removed elsewhere = moved code."""
    pool = collections.Counter()
    for f in files:
        if f["kind"] != "prod":
            continue
        for h in f["hunks"]:
            for kind, _, text in h["lines"]:
                key = re.sub(r"\s+", " ", text.strip())
                if kind == "-" and len(key) >= 15:
                    pool[key] += 1
    for f in files:
        f["moved"] = 0
        f["careful"] = 0
        f["removed_logic"] = sum(1 for h in f["hunks"] for k, _, t in h["lines"] if k == "-" and not is_trivial(t, f.get("lang", "other")))
        if f["kind"] != "prod" or f["format_only"] or f["pure_rename"] or f.get("env_dup_of"):
            continue
        for h in f["hunks"]:
            for kind, _, text in h["lines"]:
                if kind != "+":
                    continue
                key = re.sub(r"\s+", " ", text.strip())
                if len(key) >= 15 and pool[key] > 0:
                    pool[key] -= 1
                    f["moved"] += 1
                elif not is_trivial(text, f["lang"]):
                    f["careful"] += 1


def needs_read(f):
    return f["kind"] == "prod" and not f["format_only"] and not f["pure_rename"] and not f.get("env_dup_of")


GO_DEF = re.compile(r"^(?:func\s+(?:\([^)]*\)\s*)?|type\s+|var\s+|const\s+)([A-Za-z_]\w*)|^\s+([A-Z]\w*)\s*(?:=|\s+\w[\w.\[\]*]*\s*=)")
JAVA_DEF = re.compile(r"\b(?:class|interface|record|enum)\s+(\w+)")
PY_DEF = re.compile(r"^(?:async\s+)?def\s+([A-Za-z_]\w*)|^class\s+([A-Za-z_]\w*)|^([A-Z][A-Z0-9_]{3,})\s*[:=]")
PY_SIG = re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(")
TS_DEF = re.compile(r"^\s*export\s+(?:default\s+)?(?:async\s+)?(?:function\*?|const|let|class|interface|type|enum)\s+([A-Za-z_$][\w$]*)"
                    r"|^\s*(?:const|function)\s+([A-Z][\w$]*)\b")
TS_IMPORT = re.compile(r"""(?:from\s+|import\s*\(\s*|require\(\s*)['"](\.{1,2}/[^'"]+)['"]""")
PY_IMPORT = re.compile(r"^\s*from\s+(\.+[\w.]*)\s+import\s")
CONFIG_KEY_DEF = re.compile(r"(?:mapstructure|yaml|json|koanf):\"([\w.-]+)\"|@Value\(\"\$\{([\w.-]+)|prefix\s*=\s*\"([\w.-]+)\"")
YAML_KEY = re.compile(r"^\s*([\w-]{4,}):")
COMMON = {"main", "init", "String", "Error", "New", "Get", "Set", "Close", "Run", "Start", "Stop", "Name", "Value",
          "ctx", "err", "nil", "true", "false", "this", "Test", "Config", "Builder", "Service", "Client", "Handler"}


def test_target(f, files):
    """foo_test.go -> foo.go, FooTest.java -> Foo.java, test_foo.py -> foo.py,
    Foo.test.tsx / Foo.stories.tsx -> Foo.tsx (same name somewhere in the PR)."""
    name = f["path"].rsplit("/", 1)[-1]
    cands = [re.sub(r"_test\.go$", ".go", name), re.sub(r"(Test|Tests|IT)\.java$", ".java", name),
             re.sub(r"^test_(.+\.py)$", r"\1", name), re.sub(r"_test\.py$", ".py", name),
             re.sub(r"\.(test|spec|stories)\.([jt]sx?)$", r".\2", name)]
    cands += [c.replace(".ts", ".tsx") for c in cands if c.endswith(".ts")] + [c[:-1] for c in cands if c.endswith(".tsx")]
    for g in files:
        if g is not f and g["kind"] == "prod" and g["path"].rsplit("/", 1)[-1] in cands:
            return g["path"]
    return None


def reading_order(files):
    """Order the files that need a read so definitions come before the code that uses them.
    Edges: a symbol (Go func/type/const, Java class) added in file A and referenced in added lines of
    file B; a config key bound in code (mapstructure/@Value) and set in a YAML file."""
    prod = [f for f in files if needs_read(f)]
    added = {f["path"]: "\n".join(l[2] for h in f["hunks"] for l in h["lines"] if l[0] == "+") for f in prod}
    defines, keys = {}, {}
    for f in prod:
        syms, ks = set(), set()
        for line in added[f["path"]].splitlines():
            if f["lang"] == "go":
                m = GO_DEF.match(line)
                if m:
                    syms.add(m.group(1) or m.group(2))
            elif f["lang"] == "java":
                syms.update(JAVA_DEF.findall(line))
                m = JAVA_SIG.match(line)
                if m:
                    syms.add(m.group(4))
            elif f["lang"] == "python":
                m = PY_DEF.match(line)
                if m:
                    syms.add(m.group(1) or m.group(2) or m.group(3))
            elif f["lang"] == "ts":
                m = TS_DEF.match(line)
                if m:
                    syms.add(m.group(1) or m.group(2))
            for km in CONFIG_KEY_DEF.findall(line):
                ks.update(k.split(".")[-1] for k in km if k)
        defines[f["path"]] = {x for x in syms if x and len(x) >= 4 and x not in COMMON}
        keys[f["path"]] = ks
    before = collections.defaultdict(set)  # path -> files that should be read before it
    used_by = collections.defaultdict(set)
    paths = {f["path"] for f in prod}

    def resolve(src, spec, lang):
        base_dir = os.path.dirname(src)
        if lang == "python":  # from .x.y import z  /  from ..pkg import z
            dots = len(spec) - len(spec.lstrip("."))
            rel = spec.lstrip(".").replace(".", "/")
            d = base_dir
            for _ in range(dots - 1):
                d = os.path.dirname(d)
            stem = os.path.normpath(os.path.join(d, rel)) if rel else d
            cands = [stem + ".py", stem + "/__init__.py"]
        else:
            stem = os.path.normpath(os.path.join(base_dir, spec))
            cands = [stem] + [stem + e for e in (".ts", ".tsx", ".js", ".jsx")] + [stem + "/index" + e for e in (".ts", ".tsx", ".js")]
        return next((c for c in cands if c in paths and c != src), None)
    for g in prod:
        if g["lang"] not in ("python", "ts"):
            continue
        text = "\n".join(l[2] for h in g["hunks"] for l in h["lines"] if l[0] in "+ ")
        specs = PY_IMPORT.findall(text) if g["lang"] == "python" else TS_IMPORT.findall(text)
        for spec in specs:
            dep = resolve(g["path"], spec, g["lang"])
            if dep:
                before[g["path"]].add(dep)
                used_by[dep].add((g["path"], "import"))
    for f in prod:
        for g in prod:
            if f is g:
                continue
            gtext = added[g["path"]]
            hit = [x for x in defines[f["path"]] - defines[g["path"]] if re.search(r"\b%s\b" % re.escape(x), gtext)]
            if g["lang"] in ("python", "ts") and f["lang"] == g["lang"]:
                hit = []  # for these, the import graph below is the reliable signal
            if g["path"].endswith((".yml", ".yaml", ".properties")):
                ykeys = {m.group(1) for m in map(YAML_KEY.match, gtext.splitlines()) if m}
                hit += sorted(keys[f["path"]] & ykeys)
            if hit:
                before[g["path"]].add(f["path"])
                used_by[f["path"]].add((g["path"], ", ".join(sorted(hit)[:3])))
    tests = collections.defaultdict(list)
    for f in files:
        if f["kind"] == "test":
            tests[test_target(f, files) or ""].append(f["path"])
    # tests without a same-name file: attach to the changed file whose new symbols they use most
    for t in list(tests.get("", [])):
        tf = next(f for f in files if f["path"] == t)
        ttext = "\n".join(l[2] for h in tf["hunks"] for l in h["lines"] if l[0] == "+")
        score = {pth: sum(1 for x in syms if re.search(r"\b%s\b" % re.escape(x), ttext)) for pth, syms in defines.items()}
        best = max(score, key=score.get) if score else None
        if best and score[best]:
            tests[""].remove(t)
            tests[best].append(t)

    def rank(f):  # ties: config/schema last, then the file with more careful lines first
        cfg = f["path"].endswith((".yml", ".yaml", ".properties", ".json"))
        return (cfg, -f["careful"], f["path"])
    tail = [f for f in prod if f["status"] == "D" or f["careful"] == 0]
    tail_paths = {f["path"] for f in tail}
    copies_ = {f["path"] for f in prod if f.get("near_copy_of")}  # placed right after their original
    order, done = [], set(tail_paths) | copies_
    left = {f["path"]: f for f in prod if f["path"] not in tail_paths and f["path"] not in copies_}
    while left:
        ready = [f for p_, f in left.items() if not (before[p_] - done)]
        nxt = min(ready or left.values(), key=rank)  # a cycle falls back to rank
        order.append(nxt)
        done.add(nxt["path"])
        del left[nxt["path"]]
    order += sorted(tail, key=lambda f: (f["status"] == "D", f["path"]))
    by_path = {f["path"]: f for f in files}
    dups, near = collections.defaultdict(list), collections.defaultdict(list)
    for f in files:
        if f.get("env_dup_of"):
            dups[f["env_dup_of"]].append(f["path"])
        if f.get("near_copy_of"):
            near[f["near_copy_of"]].append(f["path"])
    out, placed = [], set()

    def entry(path, read, why, **extra):
        f = by_path[path]
        placed.add(path)
        e = {"path": path, "status": f["status"], "added": f["added"], "removed": f["removed"], "careful": f["careful"],
             "read": read, "why": why}
        e.update(extra)
        out.append(e)

    # 1. files that need a read, definitions first; each followed by its identical env copies and its tests
    for f in order:
        if f["path"] in placed:  # already listed as a near-copy right after its original
            continue
        if f["status"] == "D":
            entry(f["path"], "skim", "deleted: check nothing still imports or calls it (see Blast radius)")
            continue
        if f["careful"] == 0:  # nothing new to read: comments/imports, moved code, or removals only
            if f["removed_logic"]:
                label = "only removes code (%d lines): check nothing still uses it" % f["removed_logic"]
            else:
                label = "moved code only" if f["moved"] else "comments/imports only"
            entry(f["path"], "skim", label)
            for t in tests.get(f["path"], []):
                entry(t, "skim", "tests " + f["path"].rsplit("/", 1)[-1])
            continue
        entry(f["path"], "careful", "", defines=sorted(defines[f["path"]])[:6], uses_from=sorted(before[f["path"]]),
              used_by=sorted("%s (%s)" % u for u in used_by[f["path"]])[:5], tests=tests.get(f["path"], []))
        for d in sorted(dups.get(f["path"], [])):
            entry(d, "skim", "same change as " + f["path"])
        for d in sorted(near.get(f["path"], [])):
            if d in by_path and d not in placed:
                entry(d, "careful", "near-copy of %s: review only the differences" % f["path"],
                      defines=[], uses_from=[f["path"]], used_by=[], tests=tests.get(d, []))
        for t in tests.get(f["path"], []):
            entry(t, "skim", "tests " + f["path"].rsplit("/", 1)[-1])
    # 2. everything else, most useful first
    rest = [f for f in files if f["path"] not in placed]
    group = {"test": 0, "prod": 1, "i18n": 2, "docs": 3, "asset": 4, "generated": 5, "binary": 6}

    def why(f):
        if f["kind"] == "test":
            tgt = test_target(f, files)
            return "tests " + tgt.rsplit("/", 1)[-1] if tgt else "test"
        if f.get("env_dup_of"):
            return "same change as " + f["env_dup_of"].rsplit("/", 1)[-1]
        if f["format_only"]:
            return "formatting only"
        if f["pure_rename"]:
            return "renamed, no content change"
        if f["status"] == "D":
            return "deleted %s" % f["kind"]
        return {"docs": "docs", "generated": "generated", "binary": "binary", "asset": "image/font/asset",
                "i18n": "translations: check keys exist in every locale"}.get(f["kind"], f["kind"])
    for f in sorted(rest, key=lambda f: (group.get(f["kind"], 9), f["path"])):
        entry(f["path"], "skim" if f["kind"] in ("test", "prod", "i18n") else "skip", why(f))
    return {"all": out, "unmatched_tests": tests.get("", [])}


def risk_signals(files, sensitive_paths):
    hits = collections.OrderedDict()

    def add(sig_id, why, file, line, text):
        entry = hits.setdefault(sig_id, {"id": sig_id, "why": why, "hits": [], "more": 0})
        if len(entry["hits"]) < MAX_SIGNAL_HITS:
            entry["hits"].append({"file": file, "line": line, "text": clip(text)})
        else:
            entry["more"] += 1

    for f in files:
        if f["kind"] in ("generated", "binary", "docs") or f.get("env_dup_of"):
            continue
        for sig_id, pattern, why in PATH_SIGNALS:
            if re.search(pattern, f["path"], re.I) and f["kind"] != "test":
                changed = [l for h in f["hunks"] for l in h["lines"] if l[2].strip()]
                if sig_id == "dependency" and f["path"].endswith(("package.json", "setup.py", "pyproject.toml", "setup.cfg")):
                    vers = [l for l in changed if re.match(r'\s*"?version"?\s*[:=]', l[2])]
                    if changed and len(vers) == len(changed):
                        val = lambda t: re.split(r"[:=]", t, 1)[1].strip(" \"',")  # noqa: E731
                        old = next((val(l[2]) for l in vers if l[0] == "-"), "?")
                        new = next((val(l[2]) for l in vers if l[0] == "+"), "?")
                        add("version-bump", "Version bump only: check it follows the repo's release convention.",
                            f["path"], None, "%s → %s" % (old, new))
                        continue
                    deps = [l for l in changed if re.match(r'\s*"[@\w./-]+"\s*:\s*"[~^<>=*\d]', l[2])]
                    if deps:
                        for l in deps[:6]:
                            add("dependency", why, f["path"], l[1] if l[0] == "+" else None, ("+ " if l[0] == "+" else "- ") + l[2])
                        continue
                add(sig_id, why, f["path"], None, "%s file (%s, +%d/-%d)" % (sig_id, f["status"], f["added"], f["removed"]))
        for sp in sensitive_paths:
            if inv_store.glob_match(f["path"], sp.get("glob", "")):
                add("team-sensitive", "Marked sensitive by the team: " + sp.get("why", ""), f["path"], None, sp.get("glob", ""))
        if not needs_read(f):
            continue
        added_blob = "\n".join(l[2] for h in f["hunks"] for l in h["lines"] if l[0] == "+")
        in_doc = False  # inside a Python docstring: prose, not code
        if f["lang"] == "python":
            for h in f["hunks"]:
                except_indent = None
                for kind, ln, t in h["lines"]:
                    if kind == "-":
                        continue
                    indent = len(t) - len(t.lstrip())
                    if re.match(r"\s*except\b", t):
                        except_indent = indent
                    elif except_indent is not None and t.strip() and indent <= except_indent:
                        except_indent = None
                    elif (kind == "+" and except_indent is not None and re.match(r"\s*raise\s+\w+\(", t)
                          and " from " not in t):
                        add("py-cause-dropped", "A new exception raised inside an except without `from e`: the original cause is lost.",
                            f["path"], ln, "+ " + t.strip())
        if f["lang"] == "go":
            for h in f["hunks"]:
                plus = [(ln, t) for k, ln, t in h["lines"] if k == "+"]
                for i, (ln, t) in enumerate(plus[:-1]):
                    nxt = plus[i + 1][1].strip()
                    if re.match(r"\s*if\s+(\w+,\s*)?err\s*!=\s*nil", t) and (
                            nxt in ("return nil", "return nil, nil", "continue", "break", "return") or nxt.startswith("_ =")):
                        add("swallowed-error", "Go error checked and then dropped: the caller never learns about the failure.",
                            f["path"], ln, "+ " + t.strip() + " → " + nxt)
        for h in f["hunks"]:
            in_doc = False
            for kind, ln, text in h["lines"]:
                if f["lang"] == "python":
                    st = text.strip()
                    quotes = st.count('"""') + st.count("\'\'\'")
                    if in_doc or quotes:
                        if quotes % 2 == 1:
                            in_doc = not in_doc
                        continue
                if is_trivial(text, f["lang"]) and not text.strip().startswith("@"):
                    continue
                for sig_id, side, pattern, langs, why in LINE_SIGNALS:
                    if langs and f["lang"] not in langs:
                        continue
                    if side != "±" and side != kind:
                        continue
                    m = re.search(pattern, text)
                    if not m:
                        continue
                    if sig_id == "null-guard-removed" and m.group(0) in added_blob:
                        continue  # the same guard is still present in the new code
                    where = ln if kind == "+" else "old L%d" % ln
                    add(sig_id, why, f["path"], where, ("+ " if kind == "+" else "- ") + text)
    return list(hits.values())


def is_partial_clone():
    return run(["git", "config", "--get", "remote.origin.promisor"])[1].strip() == "true"


def grep_scope(path):
    """The package/workspace around a file: its first two folders (e.g. ds-batch/brand_infringement,
    client/supplier-panel-plugins). Used to bound caller searches in a partial clone."""
    parts = path.split("/")
    return "/".join(parts[:2]) if len(parts) > 2 else (parts[0] if len(parts) > 1 else ".")


def prefetch_tree(head, scopes):
    """Fetch every file under `scopes` at `head` in one batch, so git grep doesn't download them one by one."""
    code, out, _ = run(["git", "ls-tree", "-r", "--object-only", head, "--"] + sorted(scopes), timeout=120)
    if code != 0:
        code, out, _ = run(["git", "ls-tree", "-r", head, "--"] + sorted(scopes), timeout=120)
        out = "\n".join(l.split()[2] for l in out.splitlines() if len(l.split()) >= 3)
    oids = [o.strip() for o in out.splitlines() if o.strip()]
    for i in range(0, len(oids), 2000):
        try:
            subprocess.run(["git", "-c", "fetch.negotiationAlgorithm=noop", "fetch", "-q", "origin", "--no-tags",
                            "--no-write-fetch-head", "--recurse-submodules=no", "--filter=blob:none", "--stdin"],
                           input="\n".join(oids[i:i + 2000]) + "\n", capture_output=True, text=True, timeout=300)
        except subprocess.TimeoutExpired:
            return


GREP_STATE = {"timed_out": False}


def git_grep(args, head, scopes):
    """git grep with a time limit; after one timeout the remaining searches are skipped."""
    if GREP_STATE["timed_out"]:
        return ""
    cmd = ["git", "grep", "-n"] + args + [head]
    if scopes:
        cmd += ["--"] + sorted(scopes)
    code, out, _ = run(cmd, timeout=120)
    if code == 124:
        GREP_STATE["timed_out"] = True
    return out if code in (0, 1) else ""


def api_changes(files, head, use_git, changed_paths, notes=None):
    """Public Java methods/types, exported Go funcs, Python defs/classes and exported TS symbols whose
    signature changed or were removed; plus deleted modules that something still imports."""
    found = collections.OrderedDict()
    for f in files:
        if not needs_read(f) or f["lang"] not in ("java", "go", "python", "ts"):
            continue
        if f["status"] == "D" and f["lang"] in ("python", "ts"):
            continue  # whole module gone: checked by import path below
        added, removed = {}, {}
        for h in f["hunks"]:
            for kind, ln, text in h["lines"]:
                name = None
                if f["lang"] == "java":
                    m = JAVA_TYPE.match(text) or JAVA_SIG.match(text)
                    if m:
                        name = m.group(3) if m.re is JAVA_TYPE else m.group(4)
                elif f["lang"] == "go":
                    m = GO_SIG.match(text)
                    if m:
                        name = m.group(2)
                elif f["lang"] == "python":
                    m = PY_SIG.match(text) or PY_DEF.match(text)
                    if m:
                        name = next((g for g in m.groups() if g), None)
                        if name and name.startswith("__") and name.endswith("__"):
                            name = None
                else:
                    m = TS_DEF.match(text)
                    if m:
                        name = m.group(1) or m.group(2)
                if name and name not in ("if", "for", "while", "switch", "return", "new"):
                    (added if kind == "+" else removed)[name] = (ln, text.strip())
        for name in removed:
            change = "signature changed" if name in added else "removed or renamed"
            if name not in added:
                elsewhere = next((g["path"] for g in files if g is not f and any(
                    l[0] == "+" and re.search(r"\b(def|class|function|const|let|type|interface|enum|func)\s+%s\b|^\s*%s\s*[:=]"
                                              % (re.escape(name), re.escape(name)), l[2])
                    for h in g["hunks"] for l in h["lines"])), None)
                if elsewhere:
                    change = "moved to " + elsewhere
            found[(f["path"], name)] = {"file": f["path"], "symbol": name, "change": change,
                                        "old": clip(removed[name][1]),
                                        "new": clip(added[name][1]) if name in added else None}
    # props/params changes of a kept TS component are caught as "signature changed" above only when the
    # export line itself changes; deleted modules are checked by import path below
    results = list(found.values())[:MAX_SYMBOLS]
    scopes = None
    deleted = [f for f in files if f["status"] == "D" and f["lang"] in ("ts", "python")]
    if use_git and (results or deleted) and is_partial_clone():
        scopes = {grep_scope(r["file"]) for r in results} | {grep_scope(f["path"]) for f in deleted}
        prefetch_tree(head, scopes)
        if notes is not None:
            notes.append("Caller search was limited to %s (cached partial clone; run from your own clone to search the whole repo)."
                         % ", ".join(sorted(scopes)))
    if use_git:
        for f in deleted:
            stem = re.sub(r"\.(tsx?|jsx?|py)$", "", f["path"].rsplit("/", 1)[-1])
            if stem in ("index", "__init__"):
                stem = f["path"].rsplit("/", 2)[-2]
            pattern = (r"""(from|import|require\()\s*\(?\s*['"][^'"]*/%s['"]""" % re.escape(stem) if f["lang"] == "ts"
                       else r"(from|import)\s+[\w.]*\b%s\b" % re.escape(stem))
            out = git_grep(["-E", pattern], head, scopes)
            users = []
            for line in out.splitlines():
                parts = line[len(head) + 1:].split(":", 2) if line.startswith(head + ":") else line.split(":", 3)[1:]
                if len(parts) == 3:
                    users.append("%s:%s `%s`" % (parts[0], parts[1], clip(parts[2], 90).replace("`", "'")))
            if users:
                results.append({"file": f["path"], "symbol": stem, "change": "module deleted but still imported",
                                "old": None, "new": None, "other_callers": len(users), "examples": users[:5],
                                "checked": True})
    if use_git:
        for r in results:
            if r.get("checked"):
                continue
            out = git_grep(["-w", r["symbol"]], head, scopes)
            users = []
            for line in out.splitlines():
                parts = line[len(head) + 1:].split(":", 2) if line.startswith(head + ":") else line.split(":", 3)[1:]
                if len(parts) == 3 and parts[0] != r["file"]:
                    tag = " (changed in this PR)" if parts[0] in changed_paths else ""
                    users.append("%s:%s%s `%s`" % (parts[0], parts[1], tag, clip(parts[2], 90).replace("`", "'")))
            r["other_callers"] = len(users)
            r["examples"] = users[:5]
    if GREP_STATE["timed_out"] and notes is not None:
        notes.append("Caller search timed out; some Blast radius counts are missing.")
    return results


def prefetch_history_blobs(paths, base, notes):
    """In a partial (blob-less) clone, blame downloads each old file version on demand, one round trip
    at a time. Fetch the versions of the touched files from recent history in one batch first."""
    if run(["git", "config", "--get", "remote.origin.promisor"])[1].strip() != "true" or not paths:
        return
    code, out, _ = run(["git", "rev-list", "--objects", "--missing=print", "--max-count=300", base, "--"] + sorted(paths),
                       timeout=120)
    missing = [l[1:].strip() for l in out.splitlines() if l.startswith("?")]
    if not missing:
        return
    for i in range(0, len(missing), 2000):
        chunk = "\n".join(missing[i:i + 2000]) + "\n"
        try:
            p = subprocess.run(["git", "-c", "fetch.negotiationAlgorithm=noop", "fetch", "-q", "origin", "--no-tags",
                                "--no-write-fetch-head", "--recurse-submodules=no", "--filter=blob:none", "--stdin"],
                               input=chunk, capture_output=True, text=True, timeout=300)
        except subprocess.TimeoutExpired:
            notes.append("Prefetching file history timed out; blame fetched versions one by one.")
            return
        if p.returncode != 0:
            return  # blame will still fetch lazily


def history(files, base, repo, use_gh, notes):
    prefetch_history_blobs({f["old"] for f in files if needs_read(f) and f["status"] in ("M", "R")}, base, notes)
    blame_calls = 0
    commits = {}
    for f in files:
        if not needs_read(f) or f["status"] not in ("M", "R"):
            continue
        for h in f["hunks"]:
            if blame_calls >= MAX_BLAME_CALLS:
                break
            start = h["old_start"]
            length = max(h["old_len"], 1)
            if h["old_len"] == 0:  # pure insertion: blame the surrounding lines
                start, length = max(start - 2, 1), 5
            blame_calls += 1
            code, out, _ = git("blame", "--porcelain", "-w", "-L", "%d,+%d" % (start, length), base, "--", f["old"])
            if code != 0:
                continue
            sha = None
            for line in out.splitlines():
                m = re.match(r"^([0-9a-f]{40}) \d+ \d+", line)
                if m:
                    sha = m.group(1)
                    c = commits.setdefault(sha, {"sha": sha[:10], "lines": 0, "files": set()})
                    c["lines"] += 1
                    c["files"].add(f["path"])
                elif sha and line.startswith("summary "):
                    commits[sha]["summary"] = line[8:]
                elif sha and line.startswith("author "):
                    commits[sha]["author"] = line[7:]
                elif sha and line.startswith("author-time "):
                    commits[sha]["date"] = dt.datetime.fromtimestamp(int(line[12:]), dt.timezone.utc).strftime("%Y-%m-%d")
    if blame_calls >= MAX_BLAME_CALLS:
        notes.append("Blame stopped after %d hunks; history covers the first part of the PR only." % MAX_BLAME_CALLS)
    commits.pop("0" * 40, None)

    # commit -> PR
    pr_lookups = 0
    prs = {}
    for sha, c in sorted(commits.items(), key=lambda kv: -kv[1]["lines"]):
        num = None
        m = PR_IN_SUBJECT.search(c.get("summary", ""))
        if m:
            num = int(m.group(1) or m.group(2))
        elif use_gh and repo and pr_lookups < MAX_PR_LOOKUPS:
            pr_lookups += 1
            data = gh_json(["api", "repos/%s/commits/%s/pulls" % (repo, sha)], list)
            if data:
                num = data[0].get("number")
                c["pr_title"] = data[0].get("title")
        c["pr"] = num
        if num:
            p = prs.setdefault(num, {"number": num, "lines": 0, "files": set(), "title": c.get("pr_title") or c.get("summary", ""),
                                     "date": c.get("date"), "author": c.get("author")})
            p["lines"] += c["lines"]
            p["files"] |= c["files"]

    # review comments on those PRs, limited to files in this PR
    changed = {f["path"] for f in files} | {f["old"] for f in files}
    top = sorted(prs.values(), key=lambda p: -p["lines"])[:MAX_HISTORY_PRS]
    for p in top:
        p["comments"] = []
        if use_gh and repo:
            data = gh_json(["api", "--paginate", "repos/%s/pulls/%d/comments" % (repo, p["number"])], list) or []
            replies = collections.defaultdict(list)
            for cm in data:
                if cm.get("in_reply_to_id"):
                    replies[cm["in_reply_to_id"]].append(cm)
            for cm in data:
                body = (cm.get("body") or "").strip()
                if cm.get("in_reply_to_id") or cm.get("path") not in changed or not useful_comment(body):
                    continue
                login = (cm.get("user") or {}).get("login", "")
                answer = next((r for r in reversed(replies.get(cm.get("id"), [])) if useful_comment(r.get("body") or "", 25)), None)
                p["comments"].append({"by": login, "bot": any(b in login.lower() for b in BOT_HINTS),
                                      "path": cm.get("path"), "body": clip(body.replace("\n", " "), 300),
                                      "reply": clip(((answer or {}).get("user") or {}).get("login", "") + ": " +
                                                    (answer or {}).get("body", "").replace("\n", " "), 200) if answer else None,
                                      "url": cm.get("html_url")})
            # people before bots, then longest first; at most 4 per PR
            p["comments"].sort(key=lambda c: (c["bot"], -len(c["body"])))
            p["comments"] = p["comments"][:4]
            pr = gh_json(["api", "repos/%s/pulls/%d" % (repo, p["number"])], dict) or {}
            p["title"] = pr.get("title", p["title"])
            p["url"] = pr.get("html_url")
            p["jira"] = sorted(set(JIRA_KEY.findall((pr.get("title") or "") + " " + (pr.get("body") or ""))))
        else:
            p["jira"] = sorted(set(JIRA_KEY.findall(p["title"] or "")))
    if not use_gh:
        notes.append("GitHub not used: past PRs found only from '(#123)' in commit subjects; their review comments were not read.")

    # reverts / hotfixes / churn per file
    churn = []
    since = (dt.date.today() - dt.timedelta(days=540)).isoformat()
    code, out, _ = git("rev-list", "--count", "--since=" + since, base)
    window_total = int(out.strip() or 0) if code == 0 else 0
    for f in files:
        if not needs_read(f) or f["status"] == "A":
            continue
        code, out, _ = git("log", "--since=" + since, "--format=%h%x09%as%x09%s", base, "--", f["old"])
        if code != 0:
            continue
        lines = [l.split("\t", 2) for l in out.splitlines() if l.count("\t") >= 2]
        if window_total >= 20 and len(lines) >= 0.5 * window_total:
            notes.append("%s is touched by %d of %d recent commits (deploy/metadata file?); its churn was ignored." % (f["path"], len(lines), window_total))
            continue
        strong = [{"sha": a, "date": d, "subject": clip(s)} for a, d, s in lines if STRONG_FIX.search(s)]
        weak = [{"sha": a, "date": d, "subject": clip(s)} for a, d, s in lines if FIX_WORDS.search(s) and not STRONG_FIX.search(s)]
        churn.append({"file": f["path"], "commits_18m": len(lines), "strong": len(strong), "fix_like": len(weak),
                      "examples": (strong + weak)[:4]})
    churn.sort(key=lambda c: (-c["strong"], -c["fix_like"], -c["commits_18m"]))

    for p in top:
        p["files"] = sorted(p["files"])
    # PRs with past review comments or fix-like titles are the useful ones; show them first
    top.sort(key=lambda p: (not p.get("comments"), not STRONG_FIX.search(p.get("title") or ""),
                            not FIX_WORDS.search(p.get("title") or ""), -p["lines"]))
    return {"prs": top, "churn": [c for c in churn if c["strong"] or c["fix_like"] or c["commits_18m"] >= 10][:10]}


NIT = re.compile(r"(?i)^\W*(\[?nit\]?|nit:|nitpick|minor:|typo|style:)")
ACK = re.compile(r"(?i)^\W*(done|fixed|ack(ed)?|thanks|thank you|ok(ay)?|sure|resolved|addressed|updated|good catch|lgtm|\+1)\b")
CUT_DOWN = re.compile(r"(?i)\b(cut (this|each|it) (down|short)|one line|rename|naming|spelling|formatting|indent)")


def useful_comment(body, min_len=40):
    """Keep comments that carry review knowledge; drop nits, acks and style asks."""
    b = (body or "").strip()
    if len(b) < min_len or NIT.match(b) or CUT_DOWN.search(b[:120]):
        return False
    if ACK.match(b) and len(b) < 80:
        return False
    return True


GQL_THREADS = """
query($owner: String!, $name: String!, $n: Int!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $n) {
      author { login }
      reviewThreads(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes { isResolved isOutdated path line originalLine
          comments(first: 30) { nodes { author { login } body url } } }
      }
      reviews(last: 60) { nodes { author { login } state body submittedAt } }
    }
  }
}"""


def is_bot(login):
    return any(b in (login or "").lower() for b in BOT_HINTS)


def existing_comments(repo, number, use_gh):
    """Open review threads (resolved ones dropped), the latest summary per bot, and human review verdicts."""
    if not (use_gh and repo and number):
        return None
    owner, name = repo.split("/", 1)
    threads, reviews, author, cursor, ok = [], [], None, None, False
    for _ in range(5):
        args = ["api", "graphql", "-f", "query=" + GQL_THREADS, "-F", "owner=" + owner, "-F", "name=" + name, "-F", "n=%d" % number]
        if cursor:
            args += ["-F", "cursor=" + cursor]
        data = gh_json(args, dict)
        pr = (((data or {}).get("data") or {}).get("repository") or {}).get("pullRequest")
        if not pr:
            break
        ok = True
        author = (pr.get("author") or {}).get("login")
        rt = pr["reviewThreads"]
        threads += rt["nodes"]
        reviews = pr["reviews"]["nodes"]
        if not rt["pageInfo"]["hasNextPage"]:
            break
        cursor = rt["pageInfo"]["endCursor"]
    if not ok:
        return existing_comments_rest(repo, number)
    out = {"resolution": True, "total": len(threads), "resolved": sum(1 for t in threads if t["isResolved"]),
           "open": [], "bot_summaries": {}, "human_reviews": []}
    for t in threads:
        if t["isResolved"]:
            continue
        cs = (t.get("comments") or {}).get("nodes") or []
        if not cs:
            continue
        first, last = cs[0], cs[-1]
        fb, lb = (first.get("author") or {}).get("login", ""), (last.get("author") or {}).get("login", "")
        out["open"].append({"path": t.get("path"), "line": t.get("line") or t.get("originalLine"), "outdated": t.get("isOutdated"),
                            "by": fb, "bot": is_bot(fb), "body": clip(first.get("body", "").replace("\n", " "), 220),
                            "author_replied": len(cs) > 1 and lb == author,
                            "last": clip(lb + ": " + last.get("body", "").replace("\n", " "), 220) if len(cs) > 1 else None,
                            "url": first.get("url")})
    for rv in reviews:
        login = (rv.get("author") or {}).get("login", "")
        body = (rv.get("body") or "").strip()
        if is_bot(login):
            if body:  # reviews come oldest first: keep the latest run per bot
                out["bot_summaries"][login] = ("latest run found no new issues" if re.search(r"(?i)no new issues", body)
                                               else clip(re.sub(r"[#*|&;\-]+|nbsp", " ", body).replace("\n", " "), 220))
        elif rv.get("state") in ("APPROVED", "CHANGES_REQUESTED") or body:
            out["human_reviews"].append({"by": login, "state": rv.get("state"), "body": clip(body.replace("\n", " "), 200)})
    # newest verdict per human
    latest = {}
    for r in out["human_reviews"]:
        latest[r["by"]] = r
    out["human_reviews"] = list(latest.values())
    out["open"].sort(key=lambda o: (o["author_replied"], o["bot"], o["outdated"]))
    return out


def existing_comments_rest(repo, number):
    """Fallback when GraphQL fails: top-level inline comments and reviews, no resolution state.
    The caller has already checked that gh is usable."""
    out = {"resolution": False, "inline": [], "reviews": []}
    for cm in gh_json(["api", "--paginate", "repos/%s/pulls/%d/comments" % (repo, number)], list) or []:
        if cm.get("in_reply_to_id"):
            continue
        login = (cm.get("user") or {}).get("login", "")
        out["inline"].append({"by": login, "bot": any(b in login.lower() for b in BOT_HINTS),
                              "path": cm.get("path"), "line": cm.get("line"),
                              "body": clip((cm.get("body") or "").replace("\n", " "), 200)})
    for rv in gh_json(["api", "--paginate", "repos/%s/pulls/%d/reviews" % (repo, number)], list) or []:
        login = (rv.get("user") or {}).get("login", "")
        if rv.get("body"):
            out["reviews"].append({"by": login, "state": rv.get("state"),
                                   "bot": any(b in login.lower() for b in BOT_HINTS),
                                   "body": clip(rv["body"].replace("\n", " "), 300)})
    return out


# ----------------------------------------------------------------------------- output
def annotate_patch(raw):
    """Prefix every diff line with its real line number, so a brief never cites a patch-file line.
        143 +added line           (line 143 of the file at the PR head)
        144  context line         (line 144 at the PR head)
       o97 -removed line          (line 97 of the file at the base; gone at the head)
    Headers and @@ lines are kept as they are."""
    out, old_ln, new_ln, in_hunk = [], 0, 0, False
    for line in raw.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            out.append(line)
            continue
        m = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        if m:
            old_ln, new_ln, in_hunk = int(m.group(1)), int(m.group(2)), True
            out.append(line)
            continue
        if not in_hunk or line.startswith(("+++", "---", "\\")):
            out.append(line)
            continue
        tag, text = line[:1], line[1:]
        if tag == "+":
            out.append("%6d +%s" % (new_ln, text))
            new_ln += 1
        elif tag == "-":
            out.append("%6s -%s" % ("o%d" % old_ln, text))
            old_ln += 1
        else:
            out.append("%6d  %s" % (new_ln, text))
            old_ln += 1
            new_ln += 1
    return "\n".join(out) + "\n"


PATCH_HEADER = ("# Line numbers on the left are real file lines, not lines of this patch file.\n"
                "#   '143 +' = line 143 at the PR head; '143  ' = unchanged line 143 at the PR head;\n"
                "#   'o97 -' = line 97 at the base (removed). Cite only head line numbers in the brief.\n")


def write_patch(path, files, pick, base, head, use_git, raw_by_path):
    chosen = [f for f in files if pick(f)]
    with open(path, "w") as fh:
        fh.write(PATCH_HEADER)
        for f in chosen:
            fh.write(annotate_patch(raw_by_path.get(f["path"], "")))
    with open(path.replace(".patch", ".raw.patch"), "w") as fh:  # untouched unified diff, for tools
        for f in chosen:
            fh.write(raw_by_path.get(f["path"], ""))
    return len(chosen)


def split_raw(diff_text):
    out, cur, buf = {}, None, []
    for line in diff_text.splitlines(keepends=True):
        if line.startswith("diff --git "):
            if cur:
                out[cur] = "".join(buf)
            m = re.match(r"diff --git a/(.*) b/(.*)$", line.rstrip("\n"))
            cur, buf = (m.group(2) if m else line), [line]
        else:
            buf.append(line)
    if cur:
        out[cur] = "".join(buf)
    # renames: key by new path
    fixed = {}
    for k, v in out.items():
        m = re.search(r"^rename to (.*)$", v, re.M)
        fixed[m.group(1) if m else k] = v
    return fixed


def sync_store(store, notes):
    """Fast-forward the central invariant store so new team rules are seen."""
    if not store or not os.path.isdir(os.path.join(store, ".git")):
        return
    branch = run(["git", "-C", store, "rev-parse", "--abbrev-ref", "HEAD"])[1].strip()
    if branch not in ("main", "master"):
        notes.append("Invariant store is on branch '%s', not main: rules merged since may be missing (git -C %s checkout main)." % (branch, store))
        return
    code, _, err = run(["git", "-C", store, "pull", "--ff-only", "-q"], timeout=20)
    if code != 0:
        notes.append("Could not update the invariant store (%s); using the local copy." % clip(" ".join((err or "git pull failed").split()), 120))


def cached_clone(repo, notes):
    """A partial clone under ~/.cache for PRs in repos the reviewer has no working copy of."""
    path = os.path.expanduser("~/.cache/review-brief/repos/" + repo.replace("/", "__"))
    if os.path.isdir(os.path.join(path, ".git")) or os.path.isfile(os.path.join(path, "HEAD")):
        code, _, err = run(["git", "-C", path, "fetch", "-q", "origin"], timeout=300)
    else:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        code, _, err = run(["gh", "repo", "clone", repo, path, "--", "--filter=blob:none", "--no-checkout", "-q"], timeout=600)
    if code != 0:
        notes.append("Could not clone %s into the cache (%s)." % (repo, clip(err.strip(), 120)))
        return None
    notes.append("Used a cached partial clone of %s at %s (not your working copy)." % (repo, path))
    return path


def render_md(d):
    L = []
    meta = d["meta"]
    L.append("# Review digest: %s" % meta["title"])
    L.append("")
    L.append("- Ref: %s  |  author: %s  |  base: %s  |  head: %s" % (meta.get("url") or meta["ref"], meta.get("author") or "?", meta["base"], meta["head"]))
    L.append("- Jira keys: %s" % (", ".join(meta["jira"]) or "none found"))
    s = d["size"]
    L.append("- Size: +%d/-%d in %d files. Needs a careful read: ~%d lines in %d files (est. %d min). "
             "Set aside: generated %d, test %d, docs %d, format-only %d, pure renames %d, moved lines %d."
             % (s["added"], s["removed"], s["files"], s["careful_lines"], s["careful_files"], s["est_minutes"],
                s["generated_files"], s["test_files"], s["docs_files"], s["format_only_files"], s["renamed_files"], s["moved_lines"]))
    L.append("")
    L.append("## PR description")
    L.append((meta.get("body") or "(empty)").strip()[:2500])
    L.append("")
    L.append("## Reading order for every file (script: definitions before the code that uses them; then copies, tests, docs, generated)")
    for i, r in enumerate(d["reading_order"]["all"], 1):
        bits = ["%s, +%d/-%d" % ({"A": "new", "M": "modified", "R": "renamed", "D": "deleted"}.get(r["status"], r["status"]),
                                 r["added"], r["removed"])]
        if r["read"] != "careful":
            L.append("%d. [%s] %s — %s; %s" % (i, r["read"].upper(), r["path"], bits[0], r["why"]))
            continue
        bits[0] += ", careful %d" % r["careful"]
        if r.get("why"):
            bits.append(r["why"])
        if r["defines"]:
            bits.append("defines " + ", ".join(r["defines"]))
        if r["uses_from"]:
            bits.append("builds on " + ", ".join(x.rsplit("/", 1)[-1] for x in r["uses_from"]))
        if r["used_by"]:
            bits.append("used by " + "; ".join(x.rsplit("/", 1)[-1] if "/" in x.split(" (")[0] else x for x in r["used_by"]))
        if r["tests"]:
            bits.append("tests: " + ", ".join(t.rsplit("/", 1)[-1] for t in r["tests"]))
        L.append("%d. [READ] %s — %s" % (i, r["path"], "; ".join(bits)))
    L.append("")
    if d.get("copies"):
        L.append("## Copied code")
        for c in d["copies"]:
            if c["exact"]:
                L.append("- %s: identical edit to %s (read once)" % (c["file"], c["copy_of"]))
            else:
                L.append("- %s: near-copy of %s (%d of %d added lines identical; review the differences)"
                         % (c["file"], c["copy_of"], c["shared"], c["lines"]))
        L.append("")
    if d.get("env_config"):
        L.append("## Per-environment config")
        for g in d["env_config"]:
            L.append("- %s: read %s; identical edit in %d other env file(s)%s" % (
                g["group"], g["rep"], len(g["same"]), "" if not g["differ"] else "; **%d differ**" % len(g["differ"])))
            for df in g["differ"]:
                L.append("  - %s only: %s | missing vs %s: %s" % (df["file"], "; ".join("`%s`" % x for x in df["only_here"]) or "-",
                                                                g["rep"].rsplit("/", 1)[-1], "; ".join("`%s`" % x for x in df["only_in_rep"]) or "-"))
        L.append("")
    L.append("## Risk signals (script, unverified: confirm each in the diff)")
    if not d["signals"]:
        L.append("- none")
    for sg in d["signals"]:
        L.append("- **%s**: %s" % (sg["id"], sg["why"]))
        for h in sg["hits"]:
            L.append("  - %s%s  `%s`" % (h["file"], (":%s" % h["line"]) if h["line"] else "", h["text"].replace("`", "'")))
        if sg["more"]:
            L.append("  - …and %d more" % sg["more"])
    L.append("")
    L.append("## Changed public API and other callers")
    if not d["api"]:
        L.append("- none detected")
    for a in d["api"]:
        L.append("- %s `%s`: %s; other references in repo: %s" % (a["file"], a["symbol"], a["change"], a.get("other_callers", "?")))
        L.append("  - old: `%s`  new: `%s`" % ((a["old"] or "").replace("`", "'"), (a["new"] or "-").replace("`", "'")))
        for e in a.get("examples", []):
            L.append("  - " + e)
    L.append("")
    L.append("## History on the touched lines")
    hist = d["history"]
    if hist is None:
        L.append("- not computed")
    else:
        if not hist["prs"]:
            L.append("- no earlier PRs found for these lines")
        quiet = []
        for p in hist["prs"]:
            if not p.get("comments") and not FIX_WORDS.search(p.get("title") or ""):
                quiet.append("#%s" % p["number"])
                continue
            L.append("- PR #%s %s (%s, %s) — %d blamed lines; jira: %s %s" % (p["number"], clip(p["title"] or "", 90), p.get("author"), p.get("date"),
                                                                       p["lines"], ", ".join(p.get("jira") or []) or "-", p.get("url") or ""))
            for c in p.get("comments", []):
                L.append("  - %s%s on %s: %s %s" % (c["by"], " (bot)" if c["bot"] else "", c["path"], c["body"], c.get("url") or ""))
                if c.get("reply"):
                    L.append("    - reply %s" % c["reply"])
        if quiet:
            L.append("- Also last changed these lines (no review comments worth showing): " + ", ".join(quiet))
        if hist["churn"]:
            L.append("")
            L.append("Fix-like commits / churn in the last 18 months:")
            for c in hist["churn"]:
                L.append("- %s: %d commits; %d revert/hotfix/incident, %d other fixes" % (c["file"], c["commits_18m"], c["strong"], c["fix_like"]))
                for e in c["examples"]:
                    L.append("  - %s %s %s" % (e["sha"], e["date"], e["subject"]))
    L.append("")
    L.append("## Saved team invariants that apply")
    if d["invariants"] is None:
        L.append("- invariant store not configured (see SKILL.md setup)")
    elif not d["invariants"]:
        L.append("- none match")
    for i in d["invariants"] or []:
        L.append("- [%s] %s%s (matched by %s; source %s)" % (i["id"], i["rule"], (" — " + i["why"]) if i.get("why") else "",
                                                         "; ".join(i["matched_by"]), i.get("source") or "-"))
    L.append("")
    L.append("## Already said on this PR")
    ec = d["existing_comments"]
    if ec is None:
        L.append("- not fetched")
    if ec is not None and ec.get("resolution"):
        waiting = [o for o in ec["open"] if not o["author_replied"]]
        replied = [o for o in ec["open"] if o["author_replied"]]
        L.append("- Review threads: %d total, %d resolved, %d open (%d waiting on the author, %d answered by the author but not resolved)"
                 % (ec["total"], ec["resolved"], len(ec["open"]), len(waiting), len(replied)))
        for o in waiting[:10]:
            L.append("  - WAITING %s%s %s:%s%s %s" % (o["by"], " (bot)" if o["bot"] else "", o["path"], o["line"],
                                                    " (outdated)" if o["outdated"] else "", o["body"]))
        for o in replied[:10]:
            L.append("  - ANSWERED %s%s %s:%s: %s\n    - %s" % (o["by"], " (bot)" if o["bot"] else "", o["path"], o["line"], o["body"], o["last"]))
        for bot, body in ec["bot_summaries"].items():
            L.append("- latest %s summary: %s" % (bot, body))
        for r in ec["human_reviews"]:
            L.append("- %s: %s %s" % (r["by"], r["state"], r["body"]))
    elif ec is not None:
        L.append("- (thread resolution unavailable; showing all top-level comments)")
        by = collections.Counter(c["by"] for c in ec["inline"])
        L.append("- inline comments by author: " + (", ".join("%s %d" % kv for kv in by.most_common()) or "none"))
        for c in ec["inline"][:15]:
            L.append("  - %s%s %s:%s %s" % (c["by"], " (bot)" if c["bot"] else "", c["path"], c["line"], c["body"]))
        seen = set()
        for r in reversed(ec["reviews"]):
            if r["by"] in seen:
                continue
            seen.add(r["by"])
            L.append("- latest review by %s (%s): %s" % (r["by"], r["state"], r["body"]))
    L.append("")
    L.append("## Couldn't check")
    L.extend("- " + n for n in d["notes"]) if d["notes"] else L.append("- nothing")
    return "\n".join(L) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pr", nargs="?")
    ap.add_argument("--local", nargs=2, metavar=("BASE", "HEAD"))
    ap.add_argument("--repo")
    ap.add_argument("--out")
    ap.add_argument("--no-gh", action="store_true")
    ap.add_argument("--store")
    ap.add_argument("--fast", action="store_true")
    a = ap.parse_args()
    if not a.pr and not a.local:
        ap.error("give a PR number/URL or --local BASE HEAD")

    notes = []
    in_git = git("rev-parse", "--is-inside-work-tree")[0] == 0
    use_gh = not a.no_gh and gh_ok()
    if not a.no_gh and not use_gh:
        notes.append("gh is not logged in: PR metadata, past review comments and existing comments were skipped.")
    repo = a.repo
    meta = {"title": "", "body": "", "author": None, "url": None, "ref": a.pr or "%s..%s" % tuple(a.local)}
    number = None

    if a.pr:
        m = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)", a.pr)
        if m:
            repo, number = repo or m.group(1), int(m.group(2))
        elif a.pr.isdigit():
            number = int(a.pr)
        repo = repo or (repo_from_remote() if in_git else None)
        if not use_gh:
            sys.exit("Reviewing a PR needs gh logged in (gh auth login). For a local branch use --local BASE HEAD.")
        here = repo_from_remote() if in_git else None
        if not here or here.lower() != (repo or "").lower():
            path = cached_clone(repo, notes) if repo else None
            if path:
                os.chdir(path)
                in_git = True
            else:
                in_git = False
        pr = gh_json(["pr", "view", str(number), "--repo", repo, "--json",
                      "number,title,body,author,url,baseRefName,headRefName,headRefOid,additions,deletions,changedFiles"])
        if not pr:
            sys.exit("Could not read PR %s in %s." % (number, repo))
        meta.update(title=pr["title"], body=pr.get("body") or "", author=(pr.get("author") or {}).get("login"),
                    url=pr["url"], branch=pr["headRefName"])
        if in_git:
            git("fetch", "-q", "origin", "+refs/pull/%d/head:refs/review-brief/pr-%d" % (number, number),
                "+refs/heads/%s:refs/review-brief/base-%d" % (pr["baseRefName"], number))
            head = "refs/review-brief/pr-%d" % number
            code, mb, _ = git("merge-base", "refs/review-brief/base-%d" % number, head)
            base = mb.strip() if code == 0 else "refs/review-brief/base-%d" % number
            if git("rev-parse", "--verify", "-q", head)[0] != 0:
                in_git = False
                notes.append("Could not fetch the PR head into this clone; using GitHub's diff and skipping history.")
        if in_git:
            meta["base"], meta["head"] = pr["baseRefName"] + "@" + base[:10], head
        else:
            base, head = pr["baseRefName"], pr["headRefOid"]
            meta["base"], meta["head"] = base, head[:10]
            notes.append("Not run inside a clone of %s: no blame history, format-only check or caller search." % repo)
    else:
        if not in_git:
            sys.exit("--local needs to run inside a git clone.")
        base_ref, head = a.local
        code, mb, err = git("merge-base", base_ref, head)
        if code != 0:
            sys.exit("merge-base failed: " + err.strip())
        base = mb.strip()
        repo = repo or repo_from_remote()
        subj = git("log", "-1", "--format=%s", head)[1].strip()
        n_commits = int(git("rev-list", "--count", base + ".." + head)[1].strip() or 0)
        if n_commits == 1:  # e.g. a squash-merged PR: its message is the PR description
            body = git("log", "-1", "--format=%b", head)[1]
        else:
            body = "Commits on this branch:\n" + git("log", "--format=- %s", base + ".." + head)[1]
        branch = git("rev-parse", "--abbrev-ref", head)[1].strip()
        branch = "" if branch in ("HEAD", head) and not git("show-ref", "--verify", "-q", "refs/heads/" + head)[0] == 0 else branch
        m = PR_IN_SUBJECT.search(subj)
        meta["pr_from_subject"] = int(m.group(1) or m.group(2)) if m else None
        meta.update(title=subj + (" (branch %s)" % branch if branch else ""), body=body, branch=branch,
                    base=base_ref + "@" + base[:10], head=head)

    if in_git:
        diff_text = git("diff", "-M", "-C", "--no-color", "--no-ext-diff", base, head, check=True)[1]
    else:
        diff_text = run(["gh", "pr", "diff", str(number), "--repo", repo], check=True)[1]
    files = parse_diff(diff_text)
    classify(files, base, head, in_git, notes)
    env_groups = group_env_configs(files)
    copies = find_copies(files)
    mark_moved(files)

    meta["jira"] = sorted(set(JIRA_KEY.findall(" ".join([meta.get("title") or "", meta.get("body") or "", meta.get("branch") or ""]))))
    changed_paths = {f["path"] for f in files}
    store = inv_store.store_dir(a.store)
    sync_store(store, notes)
    repo_inv = inv_store.load(store, repo) if (store and repo and os.path.isdir(store)) else {}
    sensitive = repo_inv.get("sensitive_paths", [])

    walk = reading_order(files)
    signals = risk_signals(files, sensitive)
    api = api_changes(files, head, in_git and not a.fast, changed_paths, notes)
    hist = history(files, base, repo, use_gh, notes) if in_git and not a.fast else None
    if a.fast:
        notes.append("Run with --fast: blame history and caller search were skipped.")
    added_text = "\n".join(l[2] for f in files if needs_read(f) for h in f["hunks"] for l in h["lines"])
    invs = inv_store.match(store, repo, sorted(changed_paths), added_text) if repo else None
    if invs is None:
        notes.append("Invariant store not configured or not cloned; team invariants were not checked.")
    ec = existing_comments(repo, number, use_gh) if number else None
    if not meta["jira"]:
        notes.append("No Jira key in the title, description or branch: intent check can only use the PR description.")

    careful = sum(f["careful"] for f in files)
    size = {
        "files": len(files), "added": sum(f["added"] for f in files), "removed": sum(f["removed"] for f in files),
        "careful_lines": careful, "careful_files": sum(1 for f in files if needs_read(f) and f["careful"]),
        "est_minutes": max(5, round(careful / 5)),  # ~300 lines/hour of careful reading
        "generated_files": sum(1 for f in files if f["kind"] == "generated"),
        "test_files": sum(1 for f in files if f["kind"] == "test"),
        "docs_files": sum(1 for f in files if f["kind"] == "docs"),
        "format_only_files": sum(1 for f in files if f["format_only"]),
        "renamed_files": sum(1 for f in files if f["pure_rename"]),
        "moved_lines": sum(f["moved"] for f in files),
    }
    file_rows = [{k: f[k] for k in ("path", "old", "status", "lang", "kind", "added", "removed", "careful", "moved", "format_only", "pure_rename")}
                 | {"needs_read": needs_read(f), "env_dup_of": f.get("env_dup_of"),
                    "hunks": [[h["new_start"], h["new_len"]] for h in f["hunks"]]} for f in files]
    file_rows.sort(key=lambda r: (not r["needs_read"], -r["careful"]))
    meta["head_ref"] = head
    meta["repo_dir"] = os.getcwd() if in_git else None
    digest = {"meta": meta, "repo": repo, "size": size, "files": file_rows, "signals": signals, "api": api,
              "history": hist, "reading_order": walk, "env_config": env_groups, "copies": copies, "invariants": invs, "existing_comments": ec, "notes": notes}

    pr_label = number or meta.get("pr_from_subject")
    label = ("pr-%d" % pr_label) if pr_label else re.sub(r"[^\w.-]+", "_", meta.get("branch") or head)
    out = a.out or os.path.expanduser("~/.cache/review-brief/%s/%s" % ((repo or "unknown").replace("/", "__"), label))
    os.makedirs(out, exist_ok=True)
    raw = split_raw(diff_text)
    with open(os.path.join(out, "digest.json"), "w") as fh:
        json.dump(digest, fh, indent=2, default=lambda o: sorted(o) if isinstance(o, set) else str(o))
    with open(os.path.join(out, "digest.md"), "w") as fh:
        fh.write(render_md(digest))
    n_focus = write_patch(os.path.join(out, "focus.patch"), files, needs_read, base, head, in_git, raw)
    n_test = write_patch(os.path.join(out, "tests.patch"), files, lambda f: f["kind"] == "test", base, head, in_git, raw)
    print(json.dumps({"out": out, "digest": os.path.join(out, "digest.md"), "focus_patch_files": n_focus,
                      "test_patch_files": n_test, "careful_lines": careful, "total_added": size["added"],
                      "signals": len(signals), "notes": len(notes)}, indent=2))


if __name__ == "__main__":
    main()
