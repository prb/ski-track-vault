# Privacy and Local Data

Keep real user data out of Git history, pull requests, issues, and comments.

- Never commit user identifiers, activity IDs, activity titles, precise locations, email addresses, device names, private map URLs, CalTopo share tokens, Strava URLs, API credentials, or other personal data.
- Keep real data in gitignored `data/` and `scratch/`. Use synthetic placeholders in tracked code, tests, docs, commit messages, issues, and PR bodies, such as `https://caltopo.com/m/EXAMPLE1/SHAREKEY`, `https://caltopo.com/m/EXAMPLE2`, and activity IDs like `123`.
- Before committing, review `git diff --cached` for private values. If a secret or private URL appears in history, do not just delete it in a new commit: rewrite the affected history with the owner's approval and rotate the exposed link or credential.
- Treat PR descriptions, issue bodies, review comments, and chat summaries as public surfaces too. Report aggregate or synthetic results rather than private activity details.
- Ask before any history rewrite or force-push, and prefer `--force-with-lease` when rewriting a published branch.
