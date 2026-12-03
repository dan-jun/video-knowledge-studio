# Quality gates

Three layers run around the unit suite. Each answers a question the others
cannot, and each is wired into CI at a different tempo so pull requests stay
fast.

| Layer | Question it answers | Tool | When it runs |
| --- | --- | --- | --- |
| AI review | Would a reviewer object to this diff? | [OpenCodeReview](https://github.com/alibaba/open-code-review) | Every pull request |
| API contract | Does the HTTP surface still behave the way it is documented? | [Schemathesis](https://schemathesis.readthedocs.io/) | Every push / pull request |
| Mutation testing | If the code were subtly wrong, would the tests notice? | [cosmic-ray](https://github.com/sixty-north/cosmic-ray) | Weekly + on demand |

```
.github/workflows/ocr-review.yml   AI review on PRs (and /open-code-review comments)
.github/workflows/ci.yml           test, contract, docker jobs
.github/workflows/mutation.yml     mutation score gate
api/openapi.yaml                   the contract the API job runs against
scripts/mutation_score.py          picks modules, runs cosmic-ray, enforces a floor
```

## Local setup

Both test tools are a development-only extra; they are never installed by the
Docker image and the studio runs without them:

```bash
python -m venv .venv                       # or: uv venv .venv
.venv\Scripts\activate                     # Windows; macOS/Linux: . .venv/bin/activate
python -m pip install -e ".[dev,quality]"
```

`.venv/` is already ignored by git, so the environment stays out of the
repository. `dev` carries the test dependencies (`Pillow`); `quality` adds
Schemathesis and cosmic-ray.

## 1. AI review (`ocr-review.yml`)

Triggers on `pull_request_target` (opened, synchronized, reopened) and on
PR comments starting with `/open-code-review` or `@open-code-review`. Only
MEMBER / OWNER / COLLABORATOR comments can spend model quota on a re-review.

The action reads the diff and posts its findings as a PR comment; it never
executes code from the pull request, which is why `pull_request_target` is safe
and why secrets are available for forks.

Configure it once in **Settings → Secrets and variables → Actions**:

| Kind | Name | Meaning |
| --- | --- | --- |
| secret | `OCR_LLM_URL` | OpenAI-compatible base URL |
| secret | `OCR_LLM_AUTH_TOKEN` | API token for that endpoint |
| variable | `OCR_LLM_MODEL` | model name, for example `deepseek-chat` |
| variable | `OCR_LLM_USE_ANTHROPIC` | `false` for OpenAI-compatible, `true` for Anthropic |

Without those four values the job fails on the action's own configuration check
rather than producing a misleading "review passed".

## 2. API contract (`ci.yml`, job `contract`)

`api/openapi.yaml` is the machine-readable half of [api.md](api.md). The job
boots the real server (`python -m vks` with `VKS_AI_PROVIDER=mock` and an empty
`VKS_PASSWORD`, the same configuration the unit tests use) and lets Schemathesis
fuzz every documented operation, checking status codes, content types and
response bodies against the contract.

Two invocations, deliberately:

* the read surface runs `examples`, `coverage` and `fuzzing`;
* the two write operations (`writeAnnotation`, `writeRevision`) run `examples`
  and `fuzzing` only, because the coverage phase probes single-character
  unicode whitespace (U+0085) that Python's `str.strip()` and the JavaScript
  regex engine behind OpenAPI `pattern` disagree about. The whitespace-only
  rejection is covered by the unit suite instead.

`startDeepNote` is excluded: deep notes need a configured model provider, and
the mock provider used in CI cannot produce them. `tests/test_deep_notes.py`
covers that path.

Run it locally:

```bash
VKS_DATA=$(mktemp -d) VKS_AI_PROVIDER=mock VKS_PASSWORD="" VKS_PORT=17870 python -m vks &
schemathesis run api/openapi.yaml -u http://127.0.0.1:17870 \
  --max-time 120 --workers 4 \
  --exclude-operation-id writeAnnotation \
  --exclude-operation-id writeRevision \
  --exclude-operation-id startDeepNote
```

The contract has already paid for itself: it found dropped connections on
malformed JSON, `501` instead of `405` for unsupported verbs, `400` where a
well-formed but missing project id deserved a `404`, and a login that accepted
a non-string password. All four are fixed in `vks/server.py` with regression
tests in `tests/test_server.py`.

## 3. Mutation testing (`mutation.yml`)

```bash
python scripts/mutation_score.py --min-score 70
```

The script mutates one module at a time with the focused test file that should
catch it, then computes `killed / total` from the cosmic-ray session dump. It
reports `survived` mutants per module and exits non-zero when any module falls
below the floor. A mutant whose test run errors out is reported as a harness
fault instead of being counted as a survivor.

The floor is a ratchet: it sits just under the score the repository currently
holds, so deleting an assertion fails the weekly job instead of silently
lowering quality. Raise it when the score improves.

Note: `cr-rate` in cosmic-ray 8.x prints the *surviving* percentage, so a run
that kills 69% of mutants reports `31%`. The script reads the session dump
instead, which is why the numbers here and in `cr-rate` differ.

Current baseline (measured on 2026-12-02):

| Module | Mutants | Killed | Score |
| --- | --- | --- | --- |
| `vks/auth.py` | 51 | 39 | 76.5% |
| `vks/state.py` | 163 | 133 | 81.6% |

The cheap wins left are the string-comparison mutants in `state.py` that
Python's small-string interning makes indistinguishable from `==`, and the
`get(...) or default` guards whose fallback value is not asserted anywhere.
Raising the floor means adding those assertions, not widening the module list.
