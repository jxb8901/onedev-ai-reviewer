# Review result schema samples (OAR-08)

Canonical public example: `review_result.v1.example.json`
(`schema_id=oar.review_result.v1`).

The V0.1 dry-run review engine still accepts a transitional model-output
shape (`version` / `coverage` / `findings`) validated structurally in
`oar.reviewer`. Full engine→OAR-08 integration and end-to-end installed
archive publish with `CommentPublisher` + `MockTransport` land after
OAR-09 (#10 / PR #27). Until then, treat these samples as the public
result contract for `oar validate-result`, not as live publish evidence.
