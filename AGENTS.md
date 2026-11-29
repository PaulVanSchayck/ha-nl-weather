# AI Agent Instructions

NL Weather is a Home Assistant custom integration for KNMI weather observations and forecasts, alerts, precipitation nowcasts, radar imagery, and MQTT notifications. The integration is in `custom_components/nl_weather/`; tests are in `tests/`.

## Before editing

1. Read [AI_POLICY.md](AI_POLICY.md) and [home-assistant.md](home-assistant.md), plus any applicable instructions in the directory hierarchy of the files being changed.
2. Inspect the relevant implementation, callers, tests, manifest, dependencies, and CI workflow. Check recent history if intent or compatibility is unclear.
3. Follow the task's acceptance criteria and keep the diff limited to the requested outcome. Do not perform unrelated refactors or add dependencies without evidence and justification.

## Pull request review workflow

1. Inspect the current PR head, changed files, complete relevant diff, all unresolved review threads, and workflow runs before editing. Read the applicable repository instructions for every changed path.
2. Verify each review finding against the current implementation and its callers. Classify it as valid, already fixed, invalid, or requiring more evidence; do not apply reviewer-supplied code without independent verification.
3. For each valid unresolved finding, make the smallest complete fix and add a focused regression test. Tests must exercise the reported execution order or failure mode, not only assert the helper implementation.
4. Push the change, inspect the resulting commit and diff, and verify the checks for that exact head commit. Distinguish pending, failed, and successful checks; an earlier green run does not validate a later commit.
5. Reply to every review thread with a concise, evidence-based disposition. For a valid finding, resolve only after the fix is present on the current PR head and relevant validation has passed. For a finding classified as invalid, obsolete, or already fixed, a code change is not required: document the specific source or test evidence in the reply, then resolve the thread. Keep findings that still need evidence open; never resolve a thread merely because a reply was posted. Refresh the thread list afterward and report any remaining unresolved threads.

## Validation and reporting

Run relevant checks from [home-assistant.md](home-assistant.md). Review the final diff for correctness, security, scope, and unintended changes. Report only commands actually run and their real outcomes; identify failures and checks that were unavailable or not run. Never claim unverified success.
