# Synthetic knowledge samples

Public-repository fixtures only. Do **not** place enterprise rules,
internal runbooks or production knowledge here.

Used by local tests and `oar knowledge-load` demos:

```sh
PYTHONPATH=src python3 -m oar knowledge-load \
  --root samples/knowledge \
  --mandatory always.md \
  --optional style.md
```
