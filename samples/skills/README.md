# Synthetic skill samples

Public-repository fixtures only. Do **not** place enterprise skills,
internal runbooks or production knowledge here.

Layout (stdlib JSON metadata; not a claim of full Agent Skills
compatibility):

```
samples/skills/
  always-on/SKILL.md
  always-on/skill.json
  python-style/SKILL.md
  python-style/skill.json
  python-style/references/naming.md
```

```sh
PYTHONPATH=src python3 -m oar skill-catalog --root samples/skills
PYTHONPATH=src python3 -m oar skill-load \
  --root samples/skills \
  --mandatory always-on \
  --optional python-style \
  --changed-path app.py
```

Sample `skill.json` files declare stable synthetic `rule_ids`
(`syn-bounds`, `syn-style`). Finding citations may use those IDs only
when the corresponding skill body was supplied.
```

Rule IDs may be uppercase (`[A-Za-z][A-Za-z0-9_-]{0,63}`, #77) with
exact case-sensitive identity; the synthetic samples keep lowercase
IDs, which remain valid.
