"""Default pull request text derived from jj change descriptions."""

from jj_stack.commands.submit.default_pr_text import default_pr_body


def test_default_body_keeps_final_git_trailers_and_their_continuations() -> None:
    trailers = """Issue: ABC-123
Assisted-by: Some-Agent:model-1
  with additional details
Signed-off-by: Jane Doe <jane@example.com>"""
    description = f"Fix a thing\n\nSome body text that is\nwrapped.\n\n{trailers}\n"

    assert default_pr_body(description, template="") == (
        f"Some body text that is wrapped.\n\n{trailers}"
    )


def test_default_body_unwraps_labels_outside_a_final_trailer_block() -> None:
    description = """Fix a thing

Before: slow
After: fast

Note: this sentence
continues here."""

    assert default_pr_body(description, template="") == (
        "Before: slow After: fast\n\nNote: this sentence continues here."
    )


def test_default_body_unwraps_only_markdown_soft_line_breaks() -> None:
    description = """submit: describe a change

A prose paragraph that was
wrapped while composing it.

- A list item that was
  wrapped onto another line.
- A second item.

> A quote that was
> wrapped too.

An unmatched *marker still
unwraps without a parse error.

A deliberate hard break.\\
This stays separate.

| Name | Value |
| --- | --- |
| one | two |

```text
wrapped-looking
code stays
```
"""

    expected = """A prose paragraph that was wrapped while composing it.

- A list item that was wrapped onto another line.
- A second item.

> A quote that was wrapped too.

An unmatched *marker still unwraps without a parse error.

A deliberate hard break.\\
This stays separate.

| Name | Value |
| --- | --- |
| one | two |

```text
wrapped-looking
code stays
```"""

    assert default_pr_body(description, template="unused") == expected
