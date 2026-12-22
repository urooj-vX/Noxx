# Reproducer harnesses

Noxx never writes its own reproducer. An issue is eligible only when an operator has supplied a failing test for
it, in the layout watch mode already uses: `<harness_dir>/<issue>.json` plus the files it names.

```
<owner>__<name>/<issue>.json        reproducer, tests (argv), expected_failure, protected, harness_files
<owner>__<name>/<issue>/...          the files listed in harness_files (paths relative to <owner>__<name>/)
```

The workspace looks in `~/.noxx-dev/workspace/harness/<owner>__<name>/` first, then here. This directory ships
the harness for `rbarrois/python-semanticversion#161`, so a new installation has one real, eligible public issue.
