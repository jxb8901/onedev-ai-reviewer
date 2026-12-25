# Review result schema samples (OAR-08)

Canonical public example: `review_result.v1.example.json`
(`schema_id=oar.review_result.v1`). Knowledge suggestion example:
`knowledge_suggestions.example.json` (#49).

The V0.1 dry-run review engine still accepts a transitional model-output
shape (`version` / `coverage` / `findings`) validated structurally in
`oar.reviewer`. Installed-archive publish with `CommentPublisher` +
`MockTransport` is covered by synthetic acceptance tests (OAR-09 merged).
Treat these samples as the public result contract for
`oar validate-result`, not as live OneDev publish evidence.

Canonical `coverage` may carry additive optional `reason` and
`limitations` (#75); legacy payloads without them remain valid.
