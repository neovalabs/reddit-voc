<h1 align="center">reddit-voc</h1>

<p align="center">
  <strong>Brand mentions, complaints and common questions from any subreddit.</strong>
</p>

<p align="center">
  <img alt="Python 3.8+" src="https://img.shields.io/badge/python-3.8%2B-blue">
  <img alt="Zero dependencies" src="https://img.shields.io/badge/dependencies-0-brightgreen">
  <img alt="No API key" src="https://img.shields.io/badge/API%20key-none-orange">
  <img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-black">
  <img alt="Status: beta" src="https://img.shields.io/badge/status-beta-yellow">
</p>

<p align="center"><em><strong>Beta.</strong> It runs end to end and passes its <code>--selftest</code>, but flags and output formats may still change. Issues and feedback welcome.</em></p>

---

You give it a subreddit and, if you like, a list of brands. It pulls posts and comments and reports:

- the most-commented questions
- share of voice between your brands
- a complaint index per brand, compared with all documents that mention any of the listed brands (100 is average)
- optionally, how much more positive a brand's own subreddit reads than a neutral one

The data comes from [Arctic Shift](https://arctic-shift.photon-reddit.com), a public Reddit archive. You don't need a Reddit login, API key or OAuth, and nothing connects to reddit.com. It also means the tool only works when Arctic Shift is up.

Before counting, it drops AutoModerator and other bot comments and removed or deleted content. In one subreddit tested, AutoModerator removal notices were 28% of comment volume.

Sample from the bundled fixture (fictional brands), shortened to three questions and two complaint profiles:

```
Voice of Customer  r/SyntheticGear
==========================================================================
  150 posts · 289 comments · 2026-01-01 → 2026-06-28
  sentiment  51% positive · 7% negative · ratio 7.26

  Most-asked  (58 of 150 posts are questions, 39%)
      22c   12p  Should I return my Acme Audio?
      21c   41p  Anyone using Zenith for long flights?
      21c   24p  Acme Audio vs Northwind — which holds up better?

  Share of voice
    Acme Audio                51   27.3%  ██████████████████
    Northwind                 48   25.7%  █████████████████·
    Kestrel                   44   23.5%  ████████████████··
    Zenith                    44   23.5%  ████████████████··

  Complaint fingerprint  (100 = same as peer brands; >130 distinctive)
    baseline: 150 brand-mentioning documents
    Zenith               n=44     19 pos / 5   neg    sharpest: customer service 320
        customer service         320  █████████████████████▶
        returns & refunds        146  ████████████████······
        warranty & claims        126  ██████████████········
        comparison shopping      114  ████████████··········
    Northwind            n=48     13 pos / 7   neg    sharpest: defective on arrival 278
        defective on arrival     278  █████████████████████▶
        quality / durability     238  █████████████████████▶
        comparison shopping      125  ██████████████········
        price / value            104  ███████████···········
```

## Install

You need Python 3.8+ and the single `reddit_voc.py` file.

```bash
# Option A: clone the repo
git clone https://github.com/neovalabs/reddit-voc.git
cd reddit-voc

# Option B: grab just the one file
curl -O https://raw.githubusercontent.com/neovalabs/reddit-voc/main/reddit_voc.py
```

Check that it runs. This needs no network:

```bash
python3 reddit_voc.py --selftest        # expect: 20/20 passed
```

Then try it on the bundled fixture, which has generated text and no real Reddit content:

```bash
python3 reddit_voc.py --fixture fixtures/sample-corpus.json \
  --brands "Acme Audio,Zenith,Northwind,Kestrel" --min-docs 25
```

## Usage

```bash
python3 reddit_voc.py SEO --days 30                       # what a community talks about
python3 reddit_voc.py SEO --days 90 --query "core update" # narrow to a topic
python3 reddit_voc.py headphones --brands "sony,bose,sennheiser,anker"
python3 reddit_voc.py headphones --brands "sony,bose" --themes --json
python3 reddit_voc.py headphones --brands "sony,bose" --verbatims       # real quotes
```

Compare a brand community with a neutral one:

```bash
python3 reddit_voc.py acmeaudio --brand acme --vs headphones
```

Save a pull and analyze it again later. Arctic Shift is free, so don't re-fetch what you already have:

```bash
python3 reddit_voc.py headphones --days 180 --save headphones.json
python3 reddit_voc.py --fixture headphones.json --brands "sony,bose" --min-docs 50
```

`--save` keeps the main subreddit only. `--vs-fixture` loads a saved corpus as the neutral side.

| Flag | Default | What it does |
|---|---|---|
| `--days` | 30 | Lookback window |
| `--top` | 40 | Threads to fetch comments for, highest score first |
| `--min-docs` | 100 | Mentions a brand needs before it gets a complaint index |
| `--questions` | 12 | Questions listed |
| `--quotes` | 3 | With `--verbatims`, quotes per brand per tone |
| `-q` | off | Hide progress messages |

`--verbatims` shows the top-voted comments behind the numbers, split into positive and negative, plus one example per complaint category. The tone is judged on the same sentence that's quoted.

### Your own complaint categories

The defaults are generic: price, quality, defects on arrival, customer service, returns, warranty, delivery, setup, sizing and comparisons. Replace them with a JSON file of `{label: regex}`:

```json
{
  "battery life":   "battery (life|drain)|dies after|won't hold a charge",
  "comfort":        "clamp(ing)? force|hurts my ears|too tight|sore after",
  "bluetooth drop": "drops? (out|connection)|keeps disconnecting|pairing"
}
```

```bash
python3 reddit_voc.py headphones --brands "sony,bose" --issues audio-issues.json
```

## Reading the output

- Sentiment is keyword matching, not classification. It misses sarcasm and negation. Use it to compare brands or communities, not as a satisfaction score.
- The ratio is smoothed: `(positive+1)/(negative+1)`. Without that, 22 positives and no negatives would read as a ratio of 22.
- The venue gap is re-run four ways (brand filter on or off for the own side, smoothing on or off). If the results differ by more than 1.5x, report the range or compare by rank.
- Under 50 documents on either side of a venue gap you get a warning. Brands under `--min-docs` mentions are listed as skipped.
- Moderators remove complaints as well as spam, and removed content is gone. One subreddit tested deletes roughly three quarters of submissions, so read every rate as a rate among surviving posts.
- Link, image and title-only posts are kept, with the title as their only text. Posts whose body shows as removed or deleted are dropped.
- Check that the subreddit is what you think it is. `r/Java` is about the programming language, not coffee.

## Notes

Arctic Shift rate-limits with HTTP 422 instead of 429. The script backs off and retries, and spaces its requests. It tries three times on a 5xx answer and five times on a network error. If that leaves it with no posts, it says the archive didn't answer. `--query` searches posts only.

## License

MIT license. Made by [Neova Labs](https://neovalabs.net), first published by [SEO ProCheck](https://seoprocheck.com).
