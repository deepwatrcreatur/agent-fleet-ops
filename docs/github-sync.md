# Publish a beads-q queue in five minutes

These templates assume GitHub.com, a default branch named `main`, and an
orphan `beads-queue` with tracked `.beads/issues.jsonl`. Enable Actions and
Issues. Restrict pushes to both branches to trusted maintainers. Queue writers
can change the caller workflow, and Jekyll processes queue text as markup.
Review titles, assignees, notes and close reasons for public disclosure first.

## 1. Install the default-branch files

From a feature branch in the adopting repo, point AFO at this checkout.

```sh
mkdir -p .github/workflows scripts docs
cp "$AFO/templates/github-workflows/pages.yml" .github/workflows/
cp "$AFO/templates/github-workflows/beads-sync.yml" .github/workflows/
cp "$AFO/scripts/render_queue.py" "$AFO/scripts/sync_beads_to_github.py" scripts/
```

Merge these files via PR. Reconcile existing Pages workflows first so only one
workflow publishes the site. Jekyll builds all of `docs/` and creates
`queue.html` from a temporary `docs/queue.md`. Link it from your index.
Adjust the renderer's research brief and compatibility links if your docs
have a different layout. Put `Bead: demo-1` on its own PR body line for links
on the next build. Require the `no-beads-on-main` check in main's branch rules
after its first PR run.

## 2. Configure Pages

In **Settings → Pages → Build and deployment → Source**, select **GitHub Actions**.
Under **Settings → Environments → github-pages → Deployment branches and tags**,
allow both `main` and `beads-queue` as selected branches. Create the environment
if absent. The caller's branch determines deployment eligibility even when
the reusable workflow comes from main.

## 3. Install the push trigger on the orphan branch

In a separate clean checkout of `beads-queue`, add only the caller alongside
the existing queue. Replace `my-org/my-project` with the adopting repository.

```sh
mkdir -p .github/workflows
sed 's|OWNER/REPO|my-org/my-project|g' \
  "$AFO/templates/github-workflows/on-beads-queue.yml" > .github/workflows/on-beads-queue.yml
git add .github/workflows/on-beads-queue.yml
git commit -m "Project queue pushes to Pages and Issues"
git push origin HEAD:beads-queue
```

The literal repository slug is required in `uses`. Keep this file across
queue exports. Push with credentials allowed to update workflows. Pushes
made with Actions' own `GITHUB_TOKEN` normally won't trigger another run.

## 4. Verify both projections

Check **Actions → Project queue** and open the deployed site's `/queue.html`
under its project base path. Compare the displayed SHA with the queue tip.
Both workflows also support **Run workflow** on main. Main pushes refresh
Pages. Each run reads the latest branch tips with read-only contents access.
Neither projection commits files.

Issue sync validates IDs, dependencies and cycles before writing. Set a bead's
`external_ref` to `gh-42` to mirror to existing issue #42. Sync replaces managed
status and gate labels, preserves unrelated labels, closes or reopens issues
and comments on state transitions. Missing issues produce warnings. No issues
are created and edits never flow back. To preview before installing the caller,
run from the default-branch checkout with an authenticated GitHub CLI:

```sh
GH_TOKEN="$(gh auth token)" python3 scripts/sync_beads_to_github.py \
  --repo my-org/my-project --jsonl "$QUEUE/.beads/issues.jsonl" --dry-run
```

Use `--check-only` instead for offline validation. For a 403, check repository
and organization Actions permissions for Issues writes or Pages and OIDC,
and check the environment branch rules for a rejected deployment.
