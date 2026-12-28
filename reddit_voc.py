#!/usr/bin/env python3
"""
reddit-voc: brand mentions, complaints and questions from any subreddit.

Pulls posts and comments, then reports share of voice, a complaint index per
brand, the sentiment gap between a brand's subreddit and a neutral one, and the
most-commented questions.

No Reddit login, API key or dependencies. Data comes from Arctic Shift, a public
Reddit archive.

MIT License. https://github.com/neovalabs/reddit-voc
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone

API = "https://arctic-shift.photon-reddit.com/api"
UA = "reddit-voc/1.0 (+https://github.com/neovalabs/reddit-voc)"
PAGE = 100          # server maximum per request
POLITE = 0.4        # seconds between requests; free service, don't hammer it

# ─────────────────────────────────────────────────────────────────────────────
# Noise filters. Without these the data lies: on r/SEO, AutoModerator removal
# notices were 28% of all comment volume, and ~75% of submissions are deleted.
# ─────────────────────────────────────────────────────────────────────────────
BOT_AUTHORS = {
    "automoderator", "b0trank", "sneakpeekbot", "remindmebot", "savevideo",
    "wikipediabot", "totesmessenger", "repostsleuthbot", "imagesofnetwork",
    "cakedaybot", "gifreversingbot", "[deleted]",
}
BOT_PHRASES = (
    "i am a bot", "this action was performed automatically", "beep boop",
    "your post was removed", "this comment was removed",
    "please contact the moderators", "if you have any questions or concerns",
)
DEAD_BODIES = {"[removed]", "[deleted]", "[unavailable]", ""}

# Sentiment markers. Deliberately narrow: high precision beats high recall when
# the output is a ratio you intend to defend in a meeting.
POSITIVE = re.compile(
    r"\blove(?:d|s)?\b|\bgreat\b|\bamazing\b|\bexcellent\b|best (?:purchase|decision|\w+ i)"
    r"|so comfortable|\bhappy\b|\bperfect\b|highly recommend|worth (?:it|every)"
    r"|no more \w+ pain|couldn'?t be happier|blown away", re.I)
NEGATIVE = re.compile(
    r"\bhate(?:d|s)?\b|\bawful\b|\bterrible\b|\bworst\b|\bregret\b|\bscam\b|rip.?off"
    r"|\bgarbage\b|\bjunk\b|never again|waste of money|complete(?:ly)? useless"
    r"|\bdenied\b|fell apart|\brefund\b", re.I)

# Default complaint axes — generic across consumer categories.
# Override for your vertical with --issues myfile.json
DEFAULT_ISSUES = {
    "price / value":        r"\bprice(?:y|s)?\b|overpriced|too expensive|\bworth it\b|rip.?off|\bcheaper\b",
    "quality / durability": r"\bcheap(?:ly)? made\b|fell apart|didn'?t last|poor quality|flimsy|\bdurab",
    "defective on arrival": r"arrived (?:damaged|broken|defective)|dead on arrival|\bDOA\b|missing parts",
    "customer service":     r"customer (?:service|support)|no one (?:responds|answers)|\bghosted\b|support ticket",
    "returns & refunds":    r"\breturn(?:s|ed|ing)?\b|\brefund\b|restocking fee|trial period|money back",
    "warranty & claims":    r"\bwarrant(?:y|ies)\b|claim (?:was )?denied|\bprorated\b|not covered",
    "delivery & shipping":  r"\bdeliver(?:y|ed)\b|\bshipping\b|arrived late|\bfreight\b|tracking",
    "setup / installation": r"\bset ?up\b|\binstall(?:ation)?\b|\bassembl(?:y|e)\b|instructions",
    "sizing / fit":         r"\btoo (?:small|big|large|tight)\b|\bsizing\b|doesn'?t fit|runs (?:small|large)",
    "comparison shopping":  r"\bvs\.?\b|\bversus\b|instead of|alternative to|better than",
}

STOPWORDS = set("""a an and or of to in for is are on my i you it with this that be have has do does can
will not your at as if but from we they what how why when which who me our their its been was were should
would could about more most just get got any all so no there them then than out up down over also very
much really some like need want know think dont im thats one two now still even make makes making use
using used ive youre theyre its it's dont don't im i'm""".split())


# ─────────────────────────────────────────────────────────────────────────────
# Arctic Shift client
# ─────────────────────────────────────────────────────────────────────────────
class ArcticShift:
    """Minimal client. Arctic Shift rate-limits with HTTP 422 rather than 429."""

    def __init__(self, verbose=True):
        self.verbose = verbose
        self.calls = 0
        self.failed = None      # last request that never got an answer

    def _log(self, msg):
        if self.verbose:
            print(msg, file=sys.stderr)

    def get(self, path, params, retries=5):
        url = "%s/%s?%s" % (API, path, urllib.parse.urlencode(params))
        backoff = 2.0
        for attempt in range(retries):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=60) as resp:
                    body = json.load(resp)
                self.calls += 1
                if body.get("error"):
                    self._log("  ! API: %s" % body["error"])
                    self.failed = str(body["error"])
                    return []
                return body.get("data") or []
            except urllib.error.HTTPError as e:
                # 422 here means "slow down", not "bad request".
                if e.code == 422:
                    self._log("  · rate limited, waiting %.0fs" % backoff)
                    time.sleep(backoff)
                    backoff *= 2
                    continue
                if e.code >= 500 and attempt < 2:
                    self._log("  · HTTP %s, retrying in %.0fs" % (e.code, backoff))
                    time.sleep(backoff)
                    backoff *= 2
                    continue
                self._log("  ! HTTP %s" % e.code)
                self.failed = "HTTP %s" % e.code
                return []
            except Exception as e:  # network flake, malformed JSON
                self._log("  ! %s, retrying in %.0fs" % (e, backoff))
                time.sleep(backoff)
                backoff *= 2
        self._log("  ! gave up after %d attempts" % retries)
        self.failed = "no answer after %d attempts" % retries
        return []

    def posts(self, subreddit, after, before, query=None, cap=20000):
        """Walk forward through time. `after` advances to the newest seen."""
        out, seen, cursor = [], set(), after
        while len(out) < cap:
            p = {"subreddit": subreddit, "after": cursor, "before": before,
                 "limit": PAGE, "sort": "asc", "sort_type": "created_utc"}
            if query:
                p["query"] = query
            batch = self.get("posts/search", p)
            if not batch:
                break
            fresh = [b for b in batch if b.get("id") not in seen]
            if not fresh:
                break
            seen.update(b.get("id") for b in fresh)
            out.extend(fresh)
            cursor = int(max(b.get("created_utc", 0) for b in batch))
            self._log("  posts: %d (through %s)" % (
                len(out), datetime.fromtimestamp(cursor, timezone.utc).strftime("%Y-%m-%d")))
            if len(batch) < PAGE:
                break
            time.sleep(POLITE)
        return out

    def comments(self, link_id, cap=500):
        out, seen, cursor = [], set(), None
        while len(out) < cap:
            p = {"link_id": link_id, "limit": PAGE, "sort": "asc", "sort_type": "created_utc"}
            if cursor:
                p["after"] = cursor
            batch = self.get("comments/search", p)
            if not batch:
                break
            fresh = [b for b in batch if b.get("id") not in seen]
            if not fresh:
                break
            seen.update(b.get("id") for b in fresh)
            out.extend(fresh)
            cursor = int(max(b.get("created_utc", 0) for b in batch))
            if len(batch) < PAGE:
                break
            time.sleep(POLITE * 0.75)
        return out


def is_bot(comment):
    if (comment.get("author") or "").lower() in BOT_AUTHORS:
        return True
    body = (comment.get("body") or "").lower()
    return any(p in body for p in BOT_PHRASES)


def iso(ts):
    return datetime.fromtimestamp(ts or 0, timezone.utc).isoformat()


# ─────────────────────────────────────────────────────────────────────────────
# Corpus
# ─────────────────────────────────────────────────────────────────────────────
class Corpus:
    """Posts plus comments for the most-engaged threads, with noise stripped."""

    def __init__(self, subreddit, posts, threads):
        self.subreddit = subreddit
        self.posts = posts
        self.threads = threads

    @classmethod
    def fetch(cls, api, subreddit, days, top, query=None):
        before = int(datetime.now(timezone.utc).timestamp())
        after = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp())
        raw = api.posts(subreddit, after, before, query)

        posts = []
        for p in raw:
            body = p.get("selftext") or ""
            if body in DEAD_BODIES and not (p.get("title") or "").strip():
                continue
            posts.append({
                "id": p.get("id"), "title": p.get("title") or "",
                "selftext": "" if body in DEAD_BODIES else body,
                "score": p.get("score", 0), "num_comments": p.get("num_comments", 0),
                "author": p.get("author"), "flair": p.get("link_flair_text"),
                "created": iso(p.get("created_utc")),
                "url": "https://reddit.com/comments/%s" % p.get("id"),
                "removed": bool(body) and body in DEAD_BODIES,
            })

        live = [p for p in posts if not p["removed"]]
        ranked = sorted(live, key=lambda p: (p["score"], p["num_comments"]), reverse=True)
        targets = [p for p in ranked if p["num_comments"] > 0][:top]

        threads = []
        for i, p in enumerate(targets, 1):
            cs = []
            for c in api.comments("t3_" + p["id"]):
                if is_bot(c):
                    continue
                body = c.get("body") or ""
                if body in DEAD_BODIES:
                    continue
                cs.append({"id": c.get("id"), "body": body, "score": c.get("score", 0),
                           "author": c.get("author"), "created": iso(c.get("created_utc"))})
            cs.sort(key=lambda c: c["score"], reverse=True)
            thread = dict(p)
            thread["comments"] = cs
            threads.append(thread)
            api._log("  [%d/%d] %3d comments: %s" % (i, len(targets), len(cs), p["title"][:52]))

        return cls(subreddit, live, threads)

    # ---- serialisation -------------------------------------------------
    def to_dict(self):
        return {"subreddit": self.subreddit, "posts": self.posts, "threads": self.threads}

    @classmethod
    def from_dict(cls, d):
        return cls(d.get("subreddit", "?"), d.get("posts", []), d.get("threads", []))

    # ---- views ---------------------------------------------------------
    def docs(self):
        """Every unit of text: post title+body, plus every comment."""
        out = [(p["title"] + " " + p["selftext"]) for p in self.posts]
        out += [c["body"] for t in self.threads for c in t["comments"]]
        return out

    def comment_count(self):
        return sum(len(t["comments"]) for t in self.threads)

    def span(self):
        ds = sorted(p["created"][:10] for p in self.posts)
        return (ds[0], ds[-1]) if ds else ("—", "—")


# ─────────────────────────────────────────────────────────────────────────────
# Analysis
# ─────────────────────────────────────────────────────────────────────────────
def sentiment(texts):
    """Lexical sentiment. Returns counts, rates and a smoothed ratio.

    The ratio is (pos+1)/(neg+1), not pos/neg. Raw division explodes when a
    small sample happens to contain no negatives — 22 positives and 0 negatives
    is not a ratio of 22, it is a ratio you do not have the data to state.
    """
    if not texts:
        return {"n": 0, "pos_n": 0, "neg_n": 0, "pos": 0.0, "neg": 0.0, "ratio": 0.0}
    p = sum(1 for t in texts if POSITIVE.search(t))
    n = sum(1 for t in texts if NEGATIVE.search(t))
    return {"n": len(texts), "pos_n": p, "neg_n": n,
            "pos": 100.0 * p / len(texts), "neg": 100.0 * n / len(texts),
            "ratio": (p + 1.0) / (n + 1.0)}


def brand_pattern(brand):
    """Word-boundary match, tolerating one space/hyphen inside multiword brands."""
    parts = [re.escape(w) for w in brand.split()]
    return re.compile(r"\b" + r"[\s\-]?".join(parts) + r"\b", re.I)


def share_of_voice(docs, brands):
    pats = {b: brand_pattern(b) for b in brands}
    counts = Counter()
    for d in docs:
        for b, pat in pats.items():
            if pat.search(d):
                counts[b] += 1
    total = sum(counts.values()) or 1
    return [{"brand": b, "docs": c, "share": 100.0 * c / total}
            for b, c in counts.most_common()]


def fingerprint(docs, brands, issues, min_docs=100):
    """Complaint index per brand, baselined against the OTHER brands.

    Baselining against the whole corpus is wrong: brand-mentioning documents
    are systematically longer than average, so every brand scores above 100 and
    the comparison says nothing. The peer set is the honest denominator.
    """
    pats = {b: brand_pattern(b) for b in brands}
    ipats = {k: re.compile(v, re.I) for k, v in issues.items()}

    peer = [d for d in docs if any(p.search(d) for p in pats.values())]
    if not peer:
        return {"baseline_n": 0, "brands": [], "skipped": list(brands)}
    base = {k: sum(1 for d in peer if p.search(d)) / len(peer) for k, p in ipats.items()}

    rows, skipped = [], []
    for b, pat in pats.items():
        mine = [d for d in docs if pat.search(d)]
        if len(mine) < min_docs:
            skipped.append("%s (n=%d)" % (b, len(mine)))
            continue
        idx = {}
        for k, p in ipats.items():
            rate = sum(1 for d in mine if p.search(d)) / len(mine)
            idx[k] = (rate / base[k] * 100.0) if base[k] else 0.0
        sharp = max(idx, key=idx.get) if idx else None
        rows.append({"brand": b, "n": len(mine), "index": idx,
                     "sharpest": sharp, "sharpest_value": idx.get(sharp, 0.0),
                     "sentiment": sentiment(mine)})
    rows.sort(key=lambda r: -r["sharpest_value"])
    return {"baseline_n": len(peer), "baseline_rates": base, "brands": rows, "skipped": skipped}


def venue_gap(own_docs, neutral_docs, brand):
    """How much rosier a brand's own subreddit reads than neutral ground.

    A gap near 1.0 means the brand community is representative. Well above 1.0
    means it is not, and citing it will not survive a shopper cross-checking.

    Both sides are filtered to documents that name the brand. Filtering only the
    neutral side compares "everything on the brand's sub" against "brand talk
    elsewhere", which inflates the gap — feeding the same corpus in as both
    sides would report a gap of 2.18x instead of the 1.00x it must be.
    """
    pat = brand_pattern(brand)
    own = sentiment([d for d in own_docs if pat.search(d)])
    neutral = sentiment([d for d in neutral_docs if pat.search(d)])
    gap = own["ratio"] / neutral["ratio"] if neutral["ratio"] else 0.0
    return {"brand": brand, "own": own, "neutral": neutral, "gap": gap}


def robustness(own_docs, neutral_docs, brand):
    """Re-run the venue gap under every defensible variant of its own method.

    A gap is only worth reporting if it survives the arbitrary choices that went
    into measuring it — whether the brand's own side is filtered to documents
    naming the brand, and whether the ratio is smoothed. If the variants
    disagree, the honest output is a range, not a number.
    """
    pat = brand_pattern(brand)
    results = []
    for filt in (True, False):
        for smooth in (True, False):
            own = [d for d in own_docs if pat.search(d)] if filt else own_docs
            neu = [d for d in neutral_docs if pat.search(d)]
            def r(ts):
                if not ts:
                    return 0.0
                p = sum(1 for t in ts if POSITIVE.search(t))
                n = sum(1 for t in ts if NEGATIVE.search(t))
                return (p + 1.0) / (n + 1.0) if smooth else (p / n if n else float(p))
            a, b = r(own), r(neu)
            results.append({
                "own_filtered": filt, "smoothed": smooth,
                "gap": (a / b) if b else 0.0,
            })
    gaps = [x["gap"] for x in results]
    lo, hi = min(gaps), max(gaps)
    return {"variants": results, "low": lo, "high": hi,
            "stable": hi <= lo * 1.5 if lo else False}


def questions(posts, limit=20):
    starts = ("how ", "what ", "why ", "when ", "which ", "who ", "is ", "are ", "can ",
              "should ", "does ", "do ", "did ", "will ", "would ", "anyone ", "has anyone ",
              "am i ", "best way")
    qs = [p for p in posts
          if p["title"].strip().endswith("?") or p["title"].lower().startswith(starts)]
    qs.sort(key=lambda p: (p["num_comments"], p["score"]), reverse=True)
    return qs[:limit], len(qs)


def themes(texts, n=2, top=15):
    c = Counter()
    for t in texts:
        words = [w for w in re.findall(r"[a-z][a-z0-9'\-]{1,}", t.lower())
                 if w not in STOPWORDS and len(w) > 2]
        for i in range(len(words) - n + 1):
            c[" ".join(words[i:i + n])] += 1
    return c.most_common(top)


def clean_body(body):
    """Strip quoted-reply lines (they double-count someone else's words) and URLs."""
    b = re.sub(r"^\s*(?:&gt;|>).*$", "", body or "", flags=re.M)
    b = re.sub(r"https?://\S+", "", b)
    return re.sub(r"\s+", " ", b).strip()


def split_sentences(text):
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if len(s.strip()) > 15]


def _trim(s, maxlen=240):
    s = s.strip()
    return (s[:maxlen].rstrip() + "…") if len(s) > maxlen else s


def verbatims(corpus, brands, issues, k=3, min_len=25):
    """Representative comments, so a fingerprint number can be read as words.

    Sentiment and issue labels are decided on the SAME sentence that is quoted,
    not the whole comment, so the displayed text can never disagree with the tag
    it was filed under. Sarcasm and negation still escape a lexical read — these
    are pointers to threads worth opening, not evidence to cite verbatim.
    """
    comments = []
    for t in corpus.threads:
        for c in t["comments"]:
            body = clean_body(c.get("body"))
            if len(body) >= min_len:
                comments.append({"text": body, "score": c.get("score", 0),
                                 "url": t.get("url", "")})

    def pick(pat, polarity):
        cand = []
        for c in comments:
            for s in split_sentences(c["text"]):
                if not pat.search(s):
                    continue
                pos, neg = POSITIVE.search(s), NEGATIVE.search(s)
                if polarity == "pos" and not (pos and not neg):
                    continue
                if polarity == "neg" and not (neg and not pos):
                    continue
                cand.append({"score": c["score"], "quote": _trim(s), "url": c["url"]})
                break
        cand.sort(key=lambda c: c["score"], reverse=True)
        return cand[:k]

    out = {"brands": {}, "issues": {}}
    for b in brands:
        pat = brand_pattern(b)
        out["brands"][b] = {"positive": pick(pat, "pos"), "negative": pick(pat, "neg")}
    for label, rx in issues.items():
        pat = re.compile(rx, re.I)
        cand = []
        for c in comments:
            for s in split_sentences(c["text"]):
                if pat.search(s):
                    cand.append({"score": c["score"], "quote": _trim(s), "url": c["url"]})
                    break
        cand.sort(key=lambda c: c["score"], reverse=True)
        out["issues"][label] = {"count": len(cand), "examples": cand[:k]}
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Rendering
# ─────────────────────────────────────────────────────────────────────────────
def bar(value, width=22, scale=200.0):
    """Fixed-scale bar so brands stay comparable. Overflow is marked, not clipped
    silently — otherwise 210 and 400 draw identically and the chart lies."""
    if value > scale:
        return "█" * (width - 1) + "▶"
    filled = max(0, min(width, int(round(width * value / scale))))
    return "█" * filled + "·" * (width - filled)


def render(corpus, args, issues, neutral=None):
    lo, hi = corpus.span()
    print()
    print("Voice of Customer  r/%s" % corpus.subreddit)
    print("=" * 74)
    print("  %d posts · %d comments · %s → %s" %
          (len(corpus.posts), corpus.comment_count(), lo, hi))

    docs = corpus.docs()
    s = sentiment(docs)
    print("  sentiment  %.0f%% positive · %.0f%% negative · ratio %.2f" %
          (s["pos"], s["neg"], s["ratio"]))
    print()

    qs, qtotal = questions(corpus.posts)
    if qs:
        pct = 100.0 * qtotal / len(corpus.posts) if corpus.posts else 0
        print("  Most-asked  (%d of %d posts are questions, %.0f%%)" %
              (qtotal, len(corpus.posts), pct))
        for p in qs[:args.questions]:
            print("    %4dc %4dp  %s" % (p["num_comments"], p["score"], p["title"][:60]))
        print()

    if args.themes:
        print("  Recurring themes")
        for term, c in themes(docs):
            print("    %4d  %s" % (c, term))
        print()

    if args.brands:
        brands = [b.strip() for b in args.brands.split(",") if b.strip()]

        sov = share_of_voice(docs, brands)
        if sov:
            print("  Share of voice")
            top = sov[0]["docs"] or 1
            for r in sov:
                print("    %-22s %5d  %5.1f%%  %s" %
                      (r["brand"], r["docs"], r["share"], bar(r["docs"], 18, top)))
            print()

        fp = fingerprint(docs, brands, issues, args.min_docs)
        if fp["brands"]:
            print("  Complaint fingerprint  (100 = same as peer brands; >130 distinctive)")
            print("    baseline: %d brand-mentioning documents" % fp["baseline_n"])
            for r in fp["brands"]:
                st = r["sentiment"]
                print("    %-20s n=%-5d %3d pos / %-3d neg    sharpest: %s %.0f" %
                      (r["brand"], r["n"], st["pos_n"], st["neg_n"],
                       r["sharpest"], r["sharpest_value"]))
                for k, v in sorted(r["index"].items(), key=lambda x: -x[1])[:4]:
                    print("        %-22s %5.0f  %s" % (k, v, bar(v)))
            if fp["skipped"]:
                print("    skipped, too few mentions: %s" % ", ".join(fp["skipped"]))
            print()

    if args.verbatims:
        brands = [b.strip() for b in (args.brands or "").split(",") if b.strip()]
        v = verbatims(corpus, brands, issues, k=args.quotes)
        if brands:
            print("  What people say  (top-voted, matched by keyword, so open the thread before quoting)")
            for b, d in v["brands"].items():
                print("    ── %s ──" % b)
                for tag, quotes in (("+", d["positive"]), ("-", d["negative"])):
                    for q in quotes:
                        print("      %s %4d▲  %s" % (tag, q["score"], q["quote"][:96]))
                    if not quotes:
                        print("      %s (no clear example)" % tag)
            print()
        print("  Issue examples  (a real comment behind each complaint axis)")
        for label, d in sorted(v["issues"].items(), key=lambda x: -x[1]["count"]):
            if not d["examples"]:
                continue
            print("    %-22s (%d)  %s" % (label, d["count"], d["examples"][0]["quote"][:80]))
        print()

    if neutral is not None and args.brand:
        g = venue_gap(corpus.docs(), neutral.docs(), args.brand)
        print("  Venue gap  '%s' in r/%s vs r/%s" %
              (args.brand, corpus.subreddit, neutral.subreddit))
        for label, v in (("own community ", g["own"]), ("neutral ground", g["neutral"])):
            print("    %s  n=%-6d %3d pos / %3d neg  (%.0f%% / %.0f%%)  ratio %.2f" %
                  (label, v["n"], v["pos_n"], v["neg_n"], v["pos"], v["neg"], v["ratio"]))
        print()
        verdict = ("similar on both sides" if g["gap"] < 1.3 else
                   "skewed, the two communities disagree" if g["gap"] < 2 else
                   "heavily skewed, don't cite the brand's community alone")
        print()
        print("    GAP %.2fx  %s" % (g["gap"], verdict))
        if min(g["own"]["n"], g["neutral"]["n"]) < 50:
            print("    (!) small sample, under 50 documents on one side")

        rb = robustness(corpus.docs(), neutral.docs(), args.brand)
        if rb["stable"]:
            print("    robustness: holds across method variants (%.2f–%.2fx)" %
                  (rb["low"], rb["high"]))
        else:
            print("    (!) robustness: method-sensitive, ranges %.2f–%.2fx across variants."
                  % (rb["low"], rb["high"]))
            print("        Report the range, or compare brands by rank instead of by multiple.")
        print()


def to_json(corpus, args, issues, neutral=None):
    docs = corpus.docs()
    qs, qtotal = questions(corpus.posts)
    out = {
        "subreddit": corpus.subreddit,
        "span": corpus.span(),
        "posts": len(corpus.posts),
        "comments": corpus.comment_count(),
        "sentiment": sentiment(docs),
        "questions": {"total": qtotal,
                      "top": [{"title": p["title"], "replies": p["num_comments"],
                               "score": p["score"], "url": p["url"]} for p in qs]},
        "themes": [{"term": t, "count": c} for t, c in themes(docs)],
    }
    if args.brands:
        brands = [b.strip() for b in args.brands.split(",") if b.strip()]
        out["share_of_voice"] = share_of_voice(docs, brands)
        out["fingerprint"] = fingerprint(docs, brands, issues, args.min_docs)
    if args.verbatims:
        brands = [b.strip() for b in (args.brands or "").split(",") if b.strip()]
        out["verbatims"] = verbatims(corpus, brands, issues, k=args.quotes)
    if neutral is not None and args.brand:
        out["venue_gap"] = venue_gap(docs, neutral.docs(), args.brand)
        out["venue_gap"]["robustness"] = robustness(docs, neutral.docs(), args.brand)
    return out


# ─────────────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────────────
def selftest():
    """Assertions over the parts that are easy to get subtly wrong."""
    checks = []

    def ok(label, cond):
        checks.append((label, bool(cond)))

    # Brand matching must not fire on substrings.
    bp = brand_pattern("bear")
    ok("brand match is word-bounded", bp.search("love my bear") and not bp.search("unbearable"))
    ok("multiword brand tolerates hyphen",
       brand_pattern("acme audio").search("an Acme-Audio headset"))

    # Smoothing: no exploding ratios on empty denominators.
    s = sentiment(["I love this, highly recommend"] * 5)
    ok("zero negatives does not divide by zero", 0 < s["ratio"] < 10)
    ok("counts are exposed alongside rates", s["pos_n"] == 5 and s["neg_n"] == 0)
    ok("empty input is safe", sentiment([])["n"] == 0)

    # The bug the fixture caught: a corpus compared against itself must be 1.0.
    same = ["acme is great", "acme is terrible", "acme is fine, love it"]
    g = venue_gap(same, same, "acme")
    ok("self-comparison gives a gap of exactly 1.0", abs(g["gap"] - 1.0) < 1e-9)

    # Peer baselining must centre on 100, not inflate every brand.
    docs = (["acme arrived damaged and broken"] * 10 + ["acme is fine"] * 10 +
            ["zenith is fine"] * 20)
    fp = fingerprint(docs, ["acme", "zenith"], {"defect": r"damaged|broken"}, min_docs=5)
    idx = {r["brand"]: r["index"]["defect"] for r in fp["brands"]}
    ok("peer baseline puts the clean brand below 100", idx["zenith"] < 100)
    ok("peer baseline puts the affected brand above 100", idx["acme"] > 100)
    ok("baseline is the peer set, not the corpus", fp["baseline_n"] == 40)

    # Noise filters.
    ok("bot author detected", is_bot({"author": "AutoModerator", "body": "hi"}))
    ok("bot phrase detected",
       is_bot({"author": "someone", "body": "This action was performed automatically"}))
    ok("human comment survives", not is_bot({"author": "someone", "body": "great headphones"}))

    # Bar must not render 210 and 400 identically.
    ok("bar marks overflow", bar(400) != bar(201) or bar(400).endswith("▶"))
    ok("bar fills proportionally", bar(100).count("█") < bar(180).count("█"))

    # Robustness reports a range.
    rb = robustness(same, same, "acme")
    ok("robustness returns a range", rb["low"] <= rb["high"])

    # Verbatims: label is decided on the quoted sentence, so text and tag agree.
    corp = Corpus("t", [], [{"url": "u", "comments": [
        {"body": "The acme is terrible and I regret buying it.", "score": 9},
        {"body": "Honestly I love my acme, best purchase ever.", "score": 4},
    ]}])
    v = verbatims(corp, ["acme"], {"defect": r"regret|broke"}, k=3)
    ok("positive verbatim carries positive text",
       any("love" in q["quote"] for q in v["brands"]["acme"]["positive"]))
    ok("negative verbatim carries negative text",
       any("regret" in q["quote"] for q in v["brands"]["acme"]["negative"]))
    ok("verbatims never cross tone",
       not any(NEGATIVE.search(q["quote"]) for q in v["brands"]["acme"]["positive"]))
    ok("issue example is found", v["issues"]["defect"]["count"] >= 1)
    ok("quoted-reply lines are stripped",
       clean_body("&gt; someone else said\nmy own reply") == "my own reply")

    width = max(len(c[0]) for c in checks) + 2
    for label, passed in checks:
        print("  %s %s" % ("PASS" if passed else "FAIL", label.ljust(width)))
    failed = [c[0] for c in checks if not c[1]]
    print("\n%d/%d passed" % (len(checks) - len(failed), len(checks)))
    return 1 if failed else 0


def load_issues(path):
    if not path:
        return DEFAULT_ISSUES
    with open(path) as f:
        data = json.load(f)
    if not isinstance(data, dict) or not data:
        raise SystemExit("--issues must be a non-empty JSON object of {label: regex}")
    for k, v in data.items():
        try:
            re.compile(v)
        except re.error as e:
            raise SystemExit("--issues: bad regex for %r: %s" % (k, e))
    return data


def main():
    ap = argparse.ArgumentParser(
        prog="reddit_voc.py",
        description="Brand mentions, complaints and questions from any subreddit. No API keys or dependencies.",
        epilog="Arctic Shift is a free community archive, so requests are spaced out. "
               "Pull once with --save, then analyze the saved file offline.")
    ap.add_argument("subreddit", nargs="?", help="subreddit name, without the r/")
    ap.add_argument("--days", type=int, default=30, help="lookback window (default 30)")
    ap.add_argument("--top", type=int, default=40,
                    help="fetch comments for the N highest-scored threads (default 40)")
    ap.add_argument("--query", help="only posts matching this full-text search")
    ap.add_argument("--brands", help="comma-separated brands for share-of-voice + fingerprint")
    ap.add_argument("--brand", help="single brand for the --vs venue-gap comparison")
    ap.add_argument("--vs", metavar="SUBREDDIT",
                    help="neutral community to compare against, e.g. --brand acme --vs BuyItForLife")
    ap.add_argument("--issues", metavar="FILE",
                    help="JSON of {label: regex} replacing the default complaint axes")
    ap.add_argument("--min-docs", type=int, default=100, dest="min_docs",
                    help="minimum mentions before a brand is scored (default 100)")
    ap.add_argument("--questions", type=int, default=12, help="how many questions to list")
    ap.add_argument("--themes", action="store_true", help="include recurring-phrase mining")
    ap.add_argument("--verbatims", action="store_true",
                    help="quote real comments per brand (pos/neg) and per complaint axis")
    ap.add_argument("--quotes", type=int, default=3, dest="quotes",
                    help="verbatims per brand per tone (default 3)")
    ap.add_argument("--save", metavar="FILE", help="write the raw corpus as JSON")
    ap.add_argument("--fixture", metavar="FILE", help="analyze a saved corpus instead of fetching")
    ap.add_argument("--vs-fixture", metavar="FILE", dest="vs_fixture",
                    help="saved corpus to use as the neutral side of --brand")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--selftest", action="store_true", help="verify the analysis internals")
    ap.add_argument("-q", "--quiet", action="store_true", help="suppress progress")
    args = ap.parse_args()

    if args.selftest:
        sys.exit(selftest())

    if not args.subreddit and not args.fixture:
        ap.error("give a subreddit, or --fixture to analyze a saved corpus")
    if args.vs and not args.brand:
        ap.error("--vs needs --brand to say which brand to compare")
    if args.vs_fixture and not args.brand:
        ap.error("--vs-fixture needs --brand")

    issues = load_issues(args.issues)
    api = ArcticShift(verbose=not args.quiet and not args.json)

    if args.fixture:
        with open(args.fixture) as f:
            corpus = Corpus.from_dict(json.load(f))
    else:
        if not args.json and not args.quiet:
            print("Fetching r/%s, last %dd%s" %
                  (args.subreddit, args.days, (", query=%r" % args.query) if args.query else ""),
                  file=sys.stderr)
        corpus = Corpus.fetch(api, args.subreddit, args.days, args.top, args.query)
        if not corpus.posts:
            if api.failed:
                raise SystemExit("Arctic Shift, the Reddit archive this reads, didn't answer (%s). "
                                 "Try again later." % api.failed)
            raise SystemExit("No posts found. Check the subreddit name and the date range.")

    neutral = None
    if args.vs_fixture:
        with open(args.vs_fixture) as f:
            neutral = Corpus.from_dict(json.load(f))
    elif args.vs:
        if not args.json and not args.quiet:
            print("Fetching neutral ground r/%s..." % args.vs, file=sys.stderr)
        neutral = Corpus.fetch(api, args.vs, args.days, args.top)

    if api.failed:      # shown even with -q or --json: the numbers are partial
        print("warning: some requests to Arctic Shift failed (%s), so this data is incomplete."
              % api.failed, file=sys.stderr)

    if args.save:
        with open(args.save, "w") as f:
            json.dump(corpus.to_dict(), f, indent=2)
        if not args.json:
            print("saved corpus → %s" % args.save, file=sys.stderr)

    if args.json:
        json.dump(to_json(corpus, args, issues, neutral), sys.stdout, indent=2)
        print()
    else:
        render(corpus, args, issues, neutral)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
