# Release note style

Follow the [release guide](../docs/internals/releasing.md#write-the-release-notes) for what to
include, how to format the notes, and what to verify.

Write for someone who knows jj and GitHub and wants to know what they can do after upgrading.
Address them as “you”. Assume they haven't read the PRs or followed the design discussions.

- Lead with the most useful changes. Put upgrade instructions first when something breaks.
  Say who needs to act, what will stop working, and what to do about it.
- Give a new workflow a heading that names the task, such as “Start using jj-stack midway
  through a review”. Start with a situation the reader recognizes, show the commands they
  need, then explain what happens next.
- Be specific about what changes locally and what others see on GitHub. “Keep an existing PR”
  leaves the reader guessing. Say “`jj-stack relink --adopt` links your local change to PR 42.
  When you edit that change and run `jj-stack submit`, reviewers see your edits on PR 42
  alongside their original comments.”
- For a fix, describe what the reader did, what went wrong, and what happens now. A single
  bullet is enough for a simple fix.
- Include a caveat if it changes what the reader should do or could lead to a surprise, such as
  opening extra PRs. Link to the relevant guide for detailed branch rules and edge cases.
