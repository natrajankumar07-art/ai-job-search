# /approve - Approve an Application Package (User-Only)

Approval is the user's decision and is recorded only by the user typing it into their own terminal. You (the agent) **must never perform an approval**. Design and security model: `tools/README_APPROVALS.md`.

## What you do

> **Windows:** run these tools as `python`, not `python3`.

1. Run `python3 tools/approval_store.py status <package_id>` to show the package's company, role, version, status and full package hash. If it is not `pending_approval`, say why approval is not possible (for example `approval_expired` needs a new code; `invalidated` or `superseded` needs a rebuild via `/package`).
2. Tell the user to open their own terminal, outside this session, in the repository folder, and run:

   ```bash
   python3 tools/approval_store.py approve <package_id> --version <N>
   ```

   The tool shows the package hash, asks for the approval code at a hidden prompt, asks the user to answer every declaration in their own words, and requires typing `approve`. It refuses to run without an interactive terminal.
3. Afterwards, run `status` again and report the recorded result.

## What you never do

- Never run the `approve` subcommand yourself, through any tool, wrapper, script, pipe or pseudo-terminal.
- Never read, print or search for an approval code: not in `approvals/outbox/`, not in the review email, not in Gmail.
- Never answer a declaration for the user, and never treat "yes", "looks good", an opened email or a clicked link as approval.
- Never submit an application. Submission handoff is a later phase that is not implemented.
