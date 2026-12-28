# Checkmate — Chainguard Checks Hackathon (WeMakeDevs × Chainguard)

## Contest Rules, Scoring & Guardrails

- **Event**: Checkmate — Chainguard Checks Hackathon (`https://www.wemakedevs.org/hackathons/checkmate`)
- **Track Classification**: Track A (Open-ended product/tool hackathon; 1 project enters 1 of 3 tracks — Track 01 Build Your Own Check, Track 02 Keep Your Agent in Check, Track 03 Secure Your Project with Checks — all competing on the same 100-point scorecard for the same prizes)
- **Prizes**: 1st $5,000 / 2nd $3,000 / 3rd $2,000 cash (per team; solo eligible) + Top 20 swag + public catalogue credit + private call with Chainguard
- **Timeline (Asia/Taipei)**:
  - Pre-work allowed (Rule 04): Explicit head start permitted before Jan 28 ("You can get a head start by trying Checks and building your idea before the hackathon begins, as long as you submit by the deadline").
  - Earlier work (Rule 06): "Existing projects are welcome, but you have to make significant changes and updates during the hackathon week. Mention them clearly when you submit, because we only judge the new work." Rule 04 allows a head start, and the rules do not say which of the two applies to a repository started before Jan 28. Keep visible, substantial work for Jan 28 to 31 and list it in the submission.
  - Official hacking window: `2027-01-28 02:30` to `2027-02-01 02:29` TPE (Jan 28 00:00 IST – Jan 31 23:59 IST). Late submissions are NOT accepted.
- **Registration & Submission Counting (Rule 01, 02, 05, 09)**:
  - 1 project per team (solo = team of 1).
  - Must sign up for Chainguard Checks using WeMakeDevs' tracking link (`https://console.chainguard.dev/signup?utm_source=wemakedevs&utm_medium=event&utm_campaign=fy27-gl-csd-wemakedevsjan2027&utm_content=checks`), obtain Organization UID (`chainctl iam organizations list -o table` or Console Settings), and register on `wemakedevs.org/hackathons/checkmate`.
  - Submission is via WeMakeDevs portal (GitHub push alone does NOT submit the entry). Final submitted portal version is judged.
- **Required Deliverables (Rule 09)**:
  1. Public `github.com` repository with at least one working Check in `.chainguard/` (either `.chainguard/ci.yaml` or `.chainguard/ci/<name>.yaml` — never both).
  2. Clear `README.md`: what the Check does, how to add it to another repo (`cp -r`), what to change, and every network host it reaches (or zero egress).
  3. Open-source license (MIT or Apache-2.0).
  4. **Best Save PR**: link to 1 pull request from the hackathon where Chainguard Checks catches a real (or clearly disclosed planted) problem and fails, then passes after fixing the actual problem. Invalid if it only passed on rerun, weakened/changed the Check to pass, or failed due to setup/merge conflict.
  5. **Demo Video (`<= 3 minutes`)**: shows the problem, the Check catching it on a PR, the fix and pass, and how others reuse it; verified playable in a signed-out/private window.
  6. **Feedback on Checks**: a few honest lines on what worked and what didn't.
- **100-Point Scorecard & Finalist Test**:
  - Useful to others: **30 pts** (1st tie-break)
  - Easy to reuse: **20 pts** — **Finalists are copied into an unseen repo**; failing there loses Easy to reuse points.
  - Well built: **20 pts** — fails when it should, passes when it should, points to `file` and `line` via `::error`/`::warning`, passes quietly when there is nothing to check, minimal `network.egress`.
  - Original idea: **20 pts** (2nd tie-break)
  - Clear demo: **10 pts**
- **Hard Guardrails**:
  - Check MUST run on real Chainguard Checks (`presubmit` on a `github.com` PR), validated with `chainctl checks validate .` and `chainctl checks explain`.
  - Free Starter plan only (30,000 vCPU min/mo, no credit card, max `medium` 4 vCPU / 16 GB RAM, max 4 concurrent VMs/run). Never upgrade or attach a credit card without explicit owner approval.
  - Personal accounts only (GitHub `GGGODLIN`, WeMakeDevs `@gggodlin`). Never commit real passwords, API keys, local machine paths, or personal emails.
  - Keep `.scratch/` gitignored and run `pre-submit-hygiene.py` + independent `task-verifier` before public GitHub publish and portal submission.
