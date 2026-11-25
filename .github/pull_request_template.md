## Summary

<!-- What does this PR do, and why? -->

## Related issue

<!-- e.g. Closes #123. Write "None" if there is no issue. -->

## Changes

-

## Testing performed

<!-- Commands you ran and their results. -->

- [ ] `uv run ruff check .` and `uv run ruff format --check .`
- [ ] `uv run mypy`
- [ ] `uv run pytest --cov=stackdoctor --cov-report=term-missing`
- [ ] `uv run pre-commit run --all-files`

## Security considerations

<!-- Does this touch secrets, redaction, external commands, network access,
     LLM inputs, or anything that could modify infrastructure? -->

- [ ] No real credentials, tokens, or sensitive data are included.
- [ ] Diagnostic behavior remains read-only by default.

## Documentation changes

<!-- README, docs/, CONTRIBUTING, SECURITY, CLAUDE.md. Write "None" if not needed. -->
