# Synthetic acceptance fixtures

Public fixtures only. Used by automated mock acceptance tests
(`tests/test_acceptance.py`) and documented manual checklist steps.

Do **not** place enterprise diffs, credentials, gateway addresses or
review history here.

```sh
PYTHONPATH=src python3 -m oar review \
  --project group/name --pr-number 7 \
  --source-sha aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \
  --target-sha bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb \
  --merge-base-sha cccccccccccccccccccccccccccccccccccccccc \
  --diff-file samples/acceptance/synthetic.patch \
  --changed-path app.py --diff-complete
```
