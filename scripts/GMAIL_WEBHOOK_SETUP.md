# Gmail → GitHub Breaking-News Trigger Setup (`The King Street Desk`)

This setup gives you **near-real-time updates** within ~5 minutes of any incoming GovDelivery or Wisconsin state press-release email — with **0 server cost**, **0 GitHub Actions minutes burned** when no emails arrive, and full **private-repo compatibility**.

---

## Step 1: Create a Gmail Filter (`KSD/Breaking`)
1. Open Gmail → click the search options slider icon.
2. In **To**, paste:
   ```
   jszczerb+ksd@gmail.com
   ```
   *(Equivalently, in the main Gmail search box: `to:jszczerb+ksd@gmail.com` — this catches **any** GovDelivery alert or news feed you sign up for with `+ksd`, not just `govdelivery.com`.)*
3. Click **Create filter**.
4. Check:
   - **Skip the Inbox (Archive it)**
   - **Apply the label:** → click **New label…** → name it exactly **`KSD/Breaking`**
5. Click **Create filter**.

---

## Step 2: Create a Fine-Grained GitHub Token (PAT)
1. Go to **GitHub → Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**.
2. Set:
   - **Token name:** `ksd-gmail-breaking-trigger`
   - **Expiration:** 90 days or 1 year (your choice)
   - **Repository access:** **Only select repositories** → choose **`jszczerb/wi-budget-legislative-tracker`**
   - **Repository permissions:**
     - **Contents:** **Read and write** *(required for `repository_dispatch`)*
     - **Metadata:** Read-only *(auto-selected)*
3. Click **Generate token** and copy it (starts with `github_pat_`).

*(Tip: After Step 5's `testDispatch()`, open the repo's **Actions** tab once to confirm the `Breaking News Trigger (The King Street Desk)` workflow kicked off cleanly.)*

---

## Step 3: Paste the Script into Google Apps Script
1. Go to **[script.google.com](https://script.google.com)** → **New project**.
2. Name the project **`KSD Breaking News Trigger`**.
3. Replace the default `Code.gs` contents with the entire contents of **`scripts/gmail_breaking_trigger.gs`**.
4. Click **Save** (`Ctrl+S` / `Cmd+S`).

---

## Step 4: Store `GITHUB_TOKEN` in Script Properties
1. In Apps Script, click the **gear icon (Project Settings)** on the left sidebar.
2. Scroll down to **Script Properties** → **Add script property**.
3. Set:
   - **Property:** `GITHUB_TOKEN`
   - **Value:** paste your `github_pat_...` token
4. Click **Save script properties**.

*(Never paste your token directly into `gmail_breaking_trigger.gs`.)*

---

## Step 5: Run `setupTrigger()` & `testDispatch()` Once
1. Return to the **Editor** (`< >` icon).
2. In the function dropdown at the top, select **`setupTrigger`** → click **Run**.
3. When Google prompts for permissions: click **Review permissions → your account → Advanced → Go to KSD Breaking News Trigger (unsafe) → Allow** *(standard prompt for personal Apps Script projects)*.
4. Now select **`testDispatch`** → click **Run**.
5. Check the **Execution log** for `GitHub dispatch HTTP 204` and verify the run appears in GitHub → **Actions → Breaking News Trigger (The King Street Desk)**.

From then on, Apps Script checks `KSD/Breaking` every 5 minutes, sends **one batched dispatch** per run whenever unread press releases land, and marks those emails read **only** after GitHub confirms HTTP `204`.

## Troubleshooting & Gotchas (`v7.9.17`)

- **Gmail filter rule:** Make sure Gmail filters `to:jszczerb+ksd@gmail.com` → apply label **`KSD/Breaking`** + **Skip the Inbox** (so all GovDelivery and forwarded breaking emails land under the label without cluttering your inbox).
- **Fine-grained GitHub PAT:** Must have **`Contents: Read and write`** permission scoped to `jszczerb/wi-budget-legislative-tracker`, stored only in Apps Script → **Project Settings → Script Properties** as `GITHUB_TOKEN`.
- **Execution log says `No unread threads under KSD/Breaking`:** `checkBreakingEmails()` only picks up threads that are **both** labeled `KSD/Breaking` **and** marked **unread**.
- **Multiple unread emails in one poll:** Starting in **`v7.9.17`**, Apps Script sends **one `repository_dispatch` per unread email** (up to `5` per 5-min run), each with its own cleaned `body` (up to `12,000` chars). Each thread is marked read individually only after its own HTTP `204` response, so no queued email is ever dropped.
- **Privacy / signature stripping:** Both Apps Script (`cleanPlainBody_()`) and Python (`_clean_breaking_body()`) strip email signatures starting at `\n--`, inline `<https://...>` link bloat, and WisPolitics breadcrumb lines before forwarding or feeding Gemini.
- **Auto-updating `cabinet_tracker` & per-person Special Reports:** Cabinet announcements automatically upsert `data["cabinet_tracker"]` (flipping `Pending` → `Announced` and adding missing seats like `DFI`, `DATCP`, and `DOA Division of Executive Budget & Finance`) and queue **one deduped Special Report per named person** (`cabinet-profile-<slug>`), up to `8` per run (`timeout-minutes: 8`).
- **Scheduled refresh protection:** `update.yml` preserves `source: "breaking_email"` rows in `governor_updates` and `data_origin: "auto_extracted"` entries in `cabinet_tracker` across scheduled runs.


---

## 2-Hour Multi-Story Digest Email Template (`v7.9.29`)

Send plain-text emails to **`jszczerb+ksd@gmail.com`** (labeled `KSD/Breaking`). Each story block is separated by `---` and processed independently (deduped by title + URL, checked for cabinet changes, and routed through Auggie Special Reports as needed). Empty digests (e.g., `"No new items"`) are skipped cleanly with zero churn.

```text
Subject: KSD Digest — 2027-01-02 10:00 CST (3 items)

Headline: Gov.-elect Crowley announces final cabinet picks
URL: https://www.wispolitics.com/2026/crowley-announces-final-cabinet-picks/
Source: WisPolitics
Date: 2026-12-30
Summary: Crowley named Shakita LaGrant-McClain (DHS), Kelly Westlund (DSPS), and Noah A. Fenceroy (OCI) to round out his incoming cabinet.
Body: Full plain-text excerpt or article text goes here.

---

Headline: Second story headline here
URL: https://example.org/second-story
Source: WPR
Date: 2027-01-02
Summary: Short 1–2 sentence summary of the second story.
Body: Optional fuller text for deeper Auggie reporting.

---

Headline: Third story headline here
URL: https://example.org/third-story
Source: Milwaukee Journal Sentinel
Date: 2027-01-02
Summary: Short 1–2 sentence summary of the third story.
```
