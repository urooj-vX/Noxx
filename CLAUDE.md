# Noxx: instructions for Claude Code

## Git publication

- Do not add `Co-authored-by: Claude` (or any other automatic AI attribution) trailers to commit messages.
- Do not add "Generated with Claude Code" footers to commit messages or pull request descriptions.
- Keep the repository's configured Git author name and email; never override them.
- Write professional, descriptive commit messages: a concise conventional subject, then a body explaining what changed and why.
- Before every push, inspect each new commit message (`git log --format=%B <remote>..HEAD`) and confirm it contains no automatic attribution trailer.
- Never rewrite published history, amend pushed commits or force-push.
- AI-tool use is disclosed where the hackathon rules require it (the submission and the project documentation), not through commit trailers.

`.claude/settings.json` sets `attribution` to empty values so Claude Code adds no trailer or footer itself.
